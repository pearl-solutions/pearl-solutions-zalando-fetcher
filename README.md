<div align="center">
  <img src="https://github.com/Pearl-Solutions/.github/blob/main/Pearl_Solutions__Tavola_disegno_1-02.png?raw=true" alt="Pearl Solutions Banner" />
  <h1>Zalando Promo Code Extractor</h1>
</div>

Extract Zalando 20%, 25%, and 30% promo codes over IMAP in read-only mode. Requires Python 3.10+ and uses the standard library.

## Usage

Copy [`config.example.json`](config.example.json) to `config.json` beside `main.py` and fill in your `email`. Set `password` in that local file or leave it blank to enter it at a hidden prompt when the script runs. For Gmail, use an [app password](https://support.google.com/accounts/answer/185833).

The example uses Gmail's `imap.gmail.com` on port `993`. For another provider, set `imap_server` and `imap_port` to its IMAP-over-TLS settings. The provider must support sign-in with a password or app password over IMAP.

From the project directory, run:

```bash
python main.py --since 2026-11-03
```

The start date is inclusive and uses your computer's local time zone. The script scans `INBOX` and the spam folder when it can find it.

To stay fast on large mailboxes, the server search keeps only mail mentioning Zalando and one of the words "code", "promo", "discount", or "coupon" (plus, on Gmail, mail with attachments, which may be forwards). The script then reads only the headers of each candidate, then downloads Zalando messages whose subject looks like an offer (a percentage, or a word such as "code", "promo", or "réduction") and every candidate from another sender, which may be a forward. A Zalando message with a code but none of these in its subject is skipped. When the subject announces another discount such as 10% or 15%, its code is ignored.

Mail relayed by an alias service such as iCloud Hide My Email is treated as Zalando mail when the sender name is "Zalando" and the receiving server reports a Zalando DKIM signature. The alias address is exported as the recipient. Use `--mailbox` once per folder to specify folder names, or `--output path/to/codes.csv` to set the destination.

If `config.json` is absent, the script prompts for the server and credentials. To use a different local profile, pass `--config config.work.json`. Git ignores `config.json`, local `config.*.json` profiles, the entire `template/` directory, and CSV exports. The example config is intended for GitHub.

## CSV output

```csv
email,code,receive_date,promo_type,order_type,notes
customer@example.com,ABC1234XYZ,2026-11-04T09:03:00+01:00,20,premiere_commande,
```

The `order_type` column contains `premiere_commande` for a first order, `prochaine_commande` for a next order, or `indetermine` when the order type cannot be confirmed. The extractor checks the original subject and body for French or English wording. For ambiguous reminders, it checks earlier emails for the same recipient, code, and discount. The exported rows still follow the requested start date.

The recipient comes from the original message when available, including inline and attached forwards. The IMAP receipt timestamp is formatted in the local time zone with its UTC offset. Repeated copies of the same code for the same address are consolidated under the earliest receipt timestamp found in the scan. Each successful run replaces the output file and initializes the notes column empty.

## License

MIT. See [LICENSE](LICENSE).
