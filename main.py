"""Extract Zalando promotions from Gmail without modifying the mailbox."""

import argparse
import csv
import imaplib
import json
import re
import ssl
import time
from collections import Counter
from datetime import date, timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from getpass import getpass
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile

# A SEARCH answer is one line of UIDs; imaplib's 1 MB default fails past ~120,000 matches.
imaplib._MAXLINE = 100_000_000

FIELDS = ("email", "code", "receive_date", "promo_type", "order_type", "notes")
PARSER = BytesParser(policy=policy.default)
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
ADDRESS = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ZALANDO_DOMAIN = re.compile(
    r"(?:[a-z0-9-]+\.)*zalando\.(?:[a-z]{2,3}|co\.[a-z]{2})", re.IGNORECASE
)
PROMO_TYPE = re.compile(r"(?<![\d.,])(30|25|20)\s*%")
ANY_PERCENT = re.compile(r"(?<![\d.,])\d{1,3}\s*%")
# Subjects worth downloading in full; everything else is skipped from its headers.
OFFER_SUBJECT = re.compile(
    r"%|\b(?:code|coupon|promo|r[ée]duction|discount|rabatt|gutschein)", re.IGNORECASE
)
SIGNING_DOMAIN = re.compile(r"\bheader\.[id]=@?([A-Za-z0-9.-]+)")
HEADER_ITEMS = "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT AUTHENTICATION-RESULTS)])"
MESSAGE_ITEMS = "(UID INTERNALDATE BODY.PEEK[])"
# Each IMAP command costs a round trip, so batches are large.
HEADER_BATCH = 5000
MESSAGE_BATCH = 100
ORDER_TYPE = re.compile(
    r"\b(?:(?P<premiere_commande>(?:premi[eè]re|1(?:re|ère))\s+commande"
    r"|premier\s+achat|first\s+(?:order|purchase))"
    r"|(?P<prochaine_commande>prochaine\s+commande"
    r"|prochain\s+achat|next\s+(?:order|purchase)))\b",
    re.IGNORECASE,
)
UNKNOWN_ORDER = "indetermine"
PROMO_CODE = re.compile(
    r"(?i:\b(?:votre\s+code(?:\s+(?:promo(?:tionnel)?|de\s+r[ée]duction))?"
    r"|your\s+code|(?:your\s+)?(?:promo(?:tional)?\s+code|discount\s+code|coupon\s+code)"
    r"|(?:code(?:\s+promo)?|promo|discount|coupon)(?=\s*[:：])))"
    r"\s*\**\s*[:：]?\s*\**\s*([A-Z0-9]{10})(?![\w-])"
)
FORWARD_FROM = re.compile(r"^\s*(?:De|From|Von)\s*:\s*([^\n]+)", re.I | re.M)
FORWARD_TO = re.compile(r"^\s*(?:À|A|To|An)\s*:\s*([^\n]+)", re.I | re.M)
FORWARD_SUBJECT = re.compile(r"^\s*(?:Objet|Subject|Betreff)\s*:\s*([^\n]+)", re.I | re.M)


class VisibleText(HTMLParser):
    """Keep line breaks so inline forwarded headers remain distinguishable."""

    blocks = {"br", "div", "p", "tr", "td", "li", "blockquote", "h1", "h2", "h3"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "style", "script"}:
            self.hidden = tag
        elif tag in self.blocks and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif tag in self.blocks and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def extract_email_from_header(header):
    if hasattr(header, "addresses"):
        return next(
            (address.addr_spec for address in header.addresses if address.domain),
            None,
        )
    match = ADDRESS.search(str(header or ""))
    return match.group() if match else None


def is_zalando_sender(header):
    sender = extract_email_from_header(header)
    return sender is not None and ZALANDO_DOMAIN.fullmatch(sender.rsplit("@", 1)[1]) is not None


def is_relayed_zalando(msg):
    """Recognize mail relayed by an alias service such as iCloud Hide My Email.

    The relay rewrites From to its own address, keeps the "Zalando" display
    name, and leaves Zalando's DKIM signature for the receiving server to report.
    """
    sender = msg.get("From")
    if hasattr(sender, "addresses"):
        names = " ".join(address.display_name or "" for address in sender.addresses)
    else:
        names = str(sender or "").split("<")[0]
    if "zalando" not in names.lower():
        return False
    results = " ".join(str(value) for value in msg.get_all("Authentication-Results", []))
    return any(
        ZALANDO_DOMAIN.fullmatch(domain.rstrip("."))
        for domain in SIGNING_DOMAIN.findall(results)
    )


def is_zalando_message(msg):
    return is_zalando_sender(msg.get("From")) or is_relayed_zalando(msg)


def extract_recipient_email(msg, imap_email):
    for header in ("X-Original-To", "To", "Envelope-To", "Delivered-To"):
        recipient = extract_email_from_header(msg.get(header))
        if recipient:
            return recipient
    return imap_email


def decode_body(part):
    data = part.get_payload(decode=True) or b""
    try:
        body = data.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        body = data.decode("utf-8", errors="replace")
    if part.get_content_type() == "text/html":
        parser = VisibleText()
        parser.feed(body)
        parser.close()
        body = "".join(parser.parts)
    return re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff]", "", body)


def message_parts(msg):
    """Yield only parts at this message level, leaving forwarded messages intact."""
    if msg.get_content_maintype() == "multipart":
        for part in msg.iter_parts():
            yield from message_parts(part)
    else:
        yield msg


def forwarded_sections(body, imap_email):
    # Quoted text forwards can prefix each line with one or more ">" characters.
    body = re.sub(r"(?m)^[ \t]*(?:>[ \t]*)+", "", body)
    headers = list(FORWARD_FROM.finditer(body))
    for index, header in enumerate(headers):
        if not is_zalando_sender(header.group(1)):
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(body)
        section = body[header.end():end]
        # Outlook and Gmail can put blank lines between forwarded header fields.
        header_lines = [line for line in section.splitlines() if line.strip()][:8]
        header_block = "\n".join(header_lines)
        to_match = FORWARD_TO.search(header_block)
        subject_match = FORWARD_SUBJECT.search(header_block)
        recipient = extract_email_from_header(to_match.group(1)) if to_match else None
        subject = subject_match.group(1) if subject_match else ""
        yield recipient or imap_email, subject, section


def order_type_in(text):
    types = {match.lastgroup for match in ORDER_TYPE.finditer(text)}
    return types.pop() if len(types) == 1 else None


def promotions_in_body(recipient, subject, body):
    subject_discount = PROMO_TYPE.search(subject)
    if not subject_discount and ANY_PERCENT.search(subject):
        # The subject announces another discount (10%, 15%...): a 20/25/30%
        # found elsewhere in the body does not describe this code.
        return
    order_type = None
    for match in PROMO_CODE.finditer(body):
        discount = subject_discount
        if not discount:
            # The templates put the advertised discount shortly before the code.
            preceding = list(PROMO_TYPE.finditer(body, 0, match.start()))
            discount = preceding[-1] if preceding else PROMO_TYPE.search(body, match.end())
        if discount:
            if order_type is None:
                order_type = order_type_in(subject) or order_type_in(body) or UNKNOWN_ORDER
            yield recipient, match.group(1), discount.group(1), order_type


def extract_promotions(msg, imap_email):
    """Return the recipient, code, discount, and order type for each offer."""
    direct = is_zalando_message(msg)
    subject = str(msg.get("Subject", ""))
    parts = list(message_parts(msg))
    for part in parts:
        if part.get_content_type() == "message/rfc822":
            for attached in part.get_payload():
                yield from extract_promotions(attached, imap_email)
        elif (part.get_filename() or "").lower().endswith(".eml"):
            data = part.get_payload(decode=True)
            if data:
                yield from extract_promotions(PARSER.parsebytes(data), imap_email)

    # HTML can supply the order type when the plain rendition omits it.
    promotions = {}
    for content_type in ("text/plain", "text/html"):
        for part in parts:
            if part.get_content_type() != content_type or part.is_attachment():
                continue
            body = decode_body(part)
            if direct:
                sections = [(extract_recipient_email(msg, imap_email), subject, body)]
            else:
                sections = forwarded_sections(body, imap_email)
            for recipient, original_subject, section in sections:
                for promotion in promotions_in_body(recipient, original_subject, section):
                    key = promotion[:2]
                    if key not in promotions or promotions[key][3] == UNKNOWN_ORDER:
                        promotions[key] = promotion
        if promotions and all(promotion[3] != UNKNOWN_ORDER for promotion in promotions.values()):
            break
    yield from promotions.values()


def connect_imap(config):
    for attempt in range(2):
        mail = imaplib.IMAP4_SSL(
            config.get("imap_server", "imap.gmail.com"),
            port=config.get("imap_port", imaplib.IMAP4_SSL_PORT),
            ssl_context=ssl.create_default_context(),
            timeout=60,
        )
        try:
            mail.login(config["email"], config["password"])
            return mail
        except imaplib.IMAP4.error as error:
            mail.shutdown()
            if attempt or "too many simultaneous connections" not in str(error).lower():
                raise
            print("Connection limit reached. Retrying in 30 seconds.", flush=True)
            time.sleep(30)


def mailboxes(mail, requested):
    if requested:
        return ['"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"' for folder in requested]
    status, folders = mail.list()
    if status != "OK":
        raise RuntimeError("Could not list IMAP folders")
    for folder in folders:
        match = re.match(rb'^\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(.+)$', folder or b"")
        if match and b"\\junk" in match.group(1).lower().split():
            return ["INBOX", match.group(2).decode("ascii")]
    if "X-GM-EXT-1" in mail.capabilities:
        return ["INBOX", '"[Gmail]/Spam"']
    return ["INBOX"]


def format_imap_date(day):
    return f"{day.day:02}-{MONTHS[day.month - 1]}-{day.year:04}"


def search_uids(mail, since):
    # IMAP compares the server's calendar date. Include the adjacent day and
    # apply the exact local date to INTERNALDATE below.
    imap_date = format_imap_date(since - timedelta(days=1))
    # PROMO_CODE needs one of these words, so the server can drop the newsletters.
    criteria = [
        '(OR FROM "zalando" TEXT "zalando"'
        ' OR OR OR BODY "code" BODY "promo" BODY "discount" BODY "coupon")'
    ]
    if "X-GM-EXT-1" in mail.capabilities:
        criteria = ["OR", *criteria, "X-GM-RAW", '"has:attachment"']
    status, data = mail.uid("SEARCH", None, "SINCE", imap_date, *criteria)
    if status != "OK":
        raise RuntimeError("IMAP message search failed")
    return sorted((data[0] or b"").split(), key=int)


def uid_set(uids):
    """Write sorted UIDs as an IMAP sequence set, folding consecutive runs."""
    runs = []
    for uid in map(int, uids):
        if runs and uid == runs[-1][1] + 1:
            runs[-1][1] = uid
        else:
            runs.append([uid, uid])
    return ",".join(str(a) if a == b else f"{a}:{b}" for a, b in runs)


def fetch_batch(mail, uids, items=MESSAGE_ITEMS):
    """Yield the UID, receipt time, and requested bytes of each message."""
    status, data = mail.uid("FETCH", uid_set(uids), items)
    if status != "OK":
        raise RuntimeError("IMAP message download failed")
    found = set()
    for index, item in enumerate(data):
        if not isinstance(item, tuple):
            continue
        metadata, raw = item
        # Servers may send some attributes after the literal.
        if index + 1 < len(data) and isinstance(data[index + 1], bytes):
            metadata += data[index + 1]
        uid = re.search(rb"\bUID (\d+)\b", metadata)
        internal_date = re.search(rb'\bINTERNALDATE "([^"]+)"', metadata)
        if not uid or not internal_date:
            raise RuntimeError("IMAP response is missing a UID or receipt date")
        found.add(uid.group(1))
        received = parsedate_to_datetime(internal_date.group(1).decode("ascii"))
        yield uid.group(1), received.astimezone(), raw
    if found != set(uids):
        raise RuntimeError("Some IMAP messages changed folders during the download")


def classify_from_earlier_messages(mail, folders, rows, since, imap_email):
    """Look for the original offer behind a reminder without exporting earlier messages."""
    unknown = {key: row[3] for key, row in rows.items() if row[4] == UNKNOWN_ORDER}
    if not unknown:
        return
    codes = sorted({code for _, code in unknown})
    print(f"Checking earlier messages for {len(codes)} unclassified codes.", flush=True)
    before = format_imap_date(since + timedelta(days=1))
    evidence = {}
    for folder in folders:
        status, _ = mail.select(folder, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Could not open {folder}")
        candidates = set()
        for offset in range(0, len(codes), 12):
            batch = codes[offset:offset + 12]
            criteria = ["OR"] * (len(batch) - 1)
            for code in batch:
                criteria.extend(["BODY", f'"{code}"'])
            status, data = mail.uid("SEARCH", None, "BEFORE", before, *criteria)
            if status != "OK":
                raise RuntimeError("IMAP search for earlier offers failed")
            candidates.update((data[0] or b"").split())
        uids = sorted(candidates, key=int)
        for offset in range(0, len(uids), MESSAGE_BATCH):
            for _, received, raw in fetch_batch(mail, uids[offset:offset + MESSAGE_BATCH]):
                if received.date() >= since:
                    continue
                msg = PARSER.parsebytes(raw)
                for recipient, code, discount, order_type in extract_promotions(msg, imap_email):
                    key = recipient.casefold(), code
                    if unknown.get(key) == discount and order_type != UNKNOWN_ORDER:
                        evidence.setdefault(key, set()).add(order_type)

    resolved = 0
    for key, order_types in evidence.items():
        if len(order_types) == 1:
            rows[key] = (*rows[key][:4], order_types.pop())
            resolved += 1
    print(f"Classified {resolved} codes from earlier messages.", flush=True)


def extract_codes(config, since, requested_folders=None):
    rows = {}
    with connect_imap(config) as mail:
        folders = mailboxes(mail, requested_folders)
        for folder in folders:
            status, _ = mail.select(folder, readonly=True)
            if status != "OK":
                raise RuntimeError(f"Could not open {folder}")
            uids = search_uids(mail, since)
            print(f"{folder}: {len(uids)} candidates", flush=True)
            accepted = matched = unparsed_offers = 0
            # Read the small headers of every candidate, then download only the
            # messages that can hold an offer: Zalando mail (direct or relayed)
            # with an offer-like subject, and mail from anyone else (forwards).
            selected = []
            for offset in range(0, len(uids), HEADER_BATCH):
                for uid, received, raw in fetch_batch(mail, uids[offset:offset + HEADER_BATCH], HEADER_ITEMS):
                    if received.date() < since:
                        continue
                    accepted += 1
                    headers = PARSER.parsebytes(raw)
                    if (
                        not is_zalando_message(headers)
                        or OFFER_SUBJECT.search(str(headers.get("Subject", "")))
                    ):
                        selected.append(uid)
                if len(uids) > HEADER_BATCH:
                    checked = min(offset + HEADER_BATCH, len(uids))
                    print(f"{folder}: {checked}/{len(uids)} headers read", flush=True)
            print(f"{folder}: downloading {len(selected)} messages", flush=True)
            for offset in range(0, len(selected), MESSAGE_BATCH):
                for _, received, raw in fetch_batch(mail, selected[offset:offset + MESSAGE_BATCH]):
                    msg = PARSER.parsebytes(raw)
                    promotions = list(extract_promotions(msg, config["email"]))
                    if promotions:
                        matched += 1
                    elif (
                        is_zalando_message(msg)
                        and PROMO_TYPE.search(str(msg.get("Subject", "")))
                    ):
                        unparsed_offers += 1
                    for recipient, code, promo_type, order_type in promotions:
                        key = recipient.casefold(), code
                        row = received, recipient, code, promo_type, order_type
                        if key in rows:
                            row, other = sorted((rows[key], row), key=lambda item: item[0])
                            if row[4] == UNKNOWN_ORDER:
                                row = (*row[:4], other[4])
                        rows[key] = row
            print(
                f"{folder}: {accepted} candidates in range, {matched} promo messages, "
                f"{unparsed_offers} Zalando messages with a percentage in the subject "
                "and no recognized code.",
                flush=True,
            )
        classify_from_earlier_messages(mail, folders, rows, since, config["email"])
    return sorted(rows.values())


def save_codes_to_csv(rows, path):
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", suffix=".csv",
            dir=path.parent, delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            writer = csv.writer(stream)
            writer.writerow(FIELDS)
            for received, recipient, code, promo_type, order_type in rows:
                writer.writerow(
                    [recipient, code, received.isoformat(timespec="seconds"), promo_type, order_type, ""]
                )
        temporary_path.replace(path)
    finally:
        if temporary_path:
            temporary_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.json"),
                        help="Local JSON configuration file (default: config.json)")
    parser.add_argument("--since", type=date.fromisoformat, help="Inclusive local date (YYYY-MM-DD)")
    parser.add_argument("--output", type=Path, default=Path("codes.csv"))
    parser.add_argument("--mailbox", action="append", help="Override IMAP folders (repeatable)")
    args = parser.parse_args()

    if args.config.is_file() or args.config != Path("config.json"):
        try:
            config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError):
            parser.error(f"Cannot read configuration file {args.config} as UTF-8.")
        except json.JSONDecodeError as error:
            parser.error(f"Invalid JSON in {args.config} at line {error.lineno}, column {error.colno}.")
        if not isinstance(config, dict):
            parser.error("The configuration must be a JSON object.")
    else:
        config = {
            "imap_server": input("IMAP server [imap.gmail.com]: ").strip() or "imap.gmail.com",
            "email": input("Email address: ").strip(),
        }
    server = config.get("imap_server", "imap.gmail.com")
    if not isinstance(server, str) or not server.strip():
        parser.error("imap_server must be a non-empty hostname.")
    config["imap_server"] = server.strip()
    port = config.get("imap_port", imaplib.IMAP4_SSL_PORT)
    if type(port) is not int or not 1 <= port <= 65535:
        parser.error("imap_port must be an integer between 1 and 65535.")
    address = config.get("email")
    if not isinstance(address, str) or not address.strip():
        parser.error("The configuration needs a non-empty email address.")
    config["email"] = address.strip()
    password = config.get("password", "")
    if not isinstance(password, str):
        parser.error("password must be a string.")
    config["password"] = password or getpass("Password or app password: ")
    if not config["password"]:
        parser.error("A password or app password is required.")
    since = args.since or date.fromisoformat(
        config.get("start_date") or input("Start date (YYYY-MM-DD): ").strip()
    )
    for attempt in range(2):
        try:
            rows = extract_codes(config, since, args.mailbox)
            break
        except (imaplib.IMAP4.abort, OSError):
            if attempt:
                raise
            print("IMAP connection interrupted. Retrying the scan.", flush=True)
            time.sleep(2)
    save_codes_to_csv(rows, args.output)
    counts = Counter(row[3] for row in rows)
    print(f"{len(rows)} unique codes written to {args.output} ({dict(sorted(counts.items()))}).")


if __name__ == "__main__":
    main()
