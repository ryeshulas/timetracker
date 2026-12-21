"""Mark invoices paid from BILL (bill.com) payment emails in your Gmail.

When a client pays you through BILL, BILL emails you a notice such as
"Your payment from <Client> is on its way!" (or a deposit notice) listing each
invoice number with the amount paid. This module reads those notices from your
mailbox over IMAP, using the same SMTP_USER / SMTP_PASSWORD app password used for
sending, and matches them to your invoices:

* invoice number found AND that invoice's total found  -> marked Paid automatically
* anything less certain                               -> listed on the dashboard to confirm

Each email is handled once (tracked by its Message-ID). Nothing is changed in the mailbox.
"""
import email
import html
import imaplib
import os
import re
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

from . import invoicing, mailer
from .db import ex, q
from .util import today

SENDER_FILTER = os.environ.get("BILLPAY_FROM", "bill.com")
PAYMENT_WORDS = ("payment", "paid", "deposit")


def imap_host():
    return os.environ.get("IMAP_HOST", "imap.gmail.com")


def _text(msg):
    """Plain text of an email; HTML parts are turned into text."""
    plain, htm = [], []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() != "text" or part.get_filename():
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            s = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            continue
        (htm if part.get_content_subtype() == "html" else plain).append(s)
    # use both: some senders put the invoice table only in the HTML part
    s = "\n".join(htm)
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", s)
    s = re.sub(r"(?i)</t[dh]>", " \t ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return "\n".join(plain) + "\n" + html.unescape(s)


def _header(msg, name):
    try:
        return str(make_header(decode_header(msg.get(name, ""))))
    except Exception:  # noqa: BLE001
        return msg.get(name, "") or ""


def amounts_in(text):
    """All dollar amounts in the text, e.g. '$1,474.99' -> 1474.99."""
    out = []
    for m in re.finditer(r"\$\s?([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?|[0-9]+(?:\.[0-9]{2})?)", text):
        try:
            out.append(round(float(m.group(1).replace(",", "")), 2))
        except ValueError:
            pass
    return out


def _number_in(number, text):
    """Is this invoice number in the text as a whole token? '009' also matches '9' and '#009'."""
    n = (number or "").strip()
    if not n:
        return False
    forms = {re.escape(n)}
    if n.isdigit():
        forms.add(re.escape(str(int(n))))
    # not part of a date (12/09/2026), an amount ($1,009.00) or a longer number
    before, after = r"(?<![A-Za-z0-9,./$\-])", r"(?![A-Za-z0-9,/\-]|\.\d)"
    pattern = before + r"#?" + (r"0*" if n.isdigit() else "") + "(?:" + "|".join(forms) + ")" + after
    return re.search(pattern, text) is not None


def payer_in(subject, text):
    m = re.search(r"payment from (.+?) (?:is on its way|has been|was)", subject + "\n" + text, re.I)
    return m.group(1).strip() if m else ""


def match(text, subject):
    """Decide what a notice pays. Returns (status, invoice_row_or_None, amount, detail)."""
    amts = amounts_in(text)
    payer = payer_in(subject, text)
    open_invs = q("""SELECT i.*, c.name AS client_name FROM invoices i LEFT JOIN clients c ON c.id = i.client_id
                     WHERE i.status IN ('created', 'sent') ORDER BY i.invoice_date""")
    sure, maybe = [], []
    for i in open_invs:
        total = invoicing.totals(i["id"])["total"]
        num_hit = _number_in(i["number"], text)
        amt_hit = round(total, 2) in amts
        name_hit = bool(payer and i["client_name"] and
                        (payer.lower() in i["client_name"].lower() or i["client_name"].lower() in payer.lower()))
        if num_hit and amt_hit:
            sure.append((i, total))
        elif num_hit or (amt_hit and name_hit):
            maybe.append((i, total))
    if len(sure) == 1:
        i, total = sure[0]
        return "matched", i, total, f"Invoice #{i['number']} and ${total:,.2f} found in the email"
    if len(sure) > 1:
        # one email can pay several invoices: every invoice with number and amount present is paid
        return "multi", [s[0] for s in sure], [s[1] for s in sure], "Several invoices paid in one email"
    if maybe:
        i, total = maybe[0]
        return "review", i, (max(amts) if amts else total), "Partly matches: check the invoice number and amount"
    return "review", None, (max(amts) if amts else None), "No invoice matched this payment"


def _record(message_id, received, subject, payer, amount, invoice_id, status, detail):
    ex("""INSERT OR IGNORE INTO payment_notices(message_id, received_at, subject, payer, amount, invoice_id, status, detail)
          VALUES (?,?,?,?,?,?,?,?)""", (message_id, received, subject, payer, amount, invoice_id, status, detail))


def handle_message(raw):
    """Process one raw email. Returns a short result string, or None if it isn't a payment notice."""
    msg = email.message_from_bytes(raw)
    mid = (msg.get("Message-ID") or "").strip() or f"nomid:{hash(raw)}"
    if q("SELECT 1 FROM payment_notices WHERE message_id = ?", (mid,), one=True):
        return None
    subject = _header(msg, "Subject")
    sender = _header(msg, "From")
    if SENDER_FILTER.lower() not in sender.lower():
        return None
    text = _text(msg)
    if not any(w in subject.lower() for w in PAYMENT_WORDS) or not amounts_in(text):
        return None
    try:
        received = parsedate_to_datetime(msg.get("Date")).astimezone().date().isoformat()
    except Exception:  # noqa: BLE001
        received = today().isoformat()
    payer = payer_in(subject, text)
    status, inv, amount, detail = match(text, subject)
    if status == "matched":
        invoicing.set_status(inv["id"], "paid", paid_date=received, paid_amount=amount, method="BILL")
        _record(mid, received, subject, payer, amount, inv["id"], "matched", detail)
        return f"#{inv['number']} paid"
    if status == "multi":
        for i, a in zip(inv, amount):
            invoicing.set_status(i["id"], "paid", paid_date=received, paid_amount=a, method="BILL")
        _record(mid, received, subject, payer, sum(amount), inv[0]["id"], "matched",
                "Paid invoices " + ", ".join("#" + i["number"] for i in inv))
        return "paid " + ", ".join("#" + i["number"] for i in inv)
    _record(mid, received, subject, payer, amount, inv["id"] if inv else None, "review", detail)
    return "needs review"


def fetch(days=45):
    """Read recent BILL emails from the mailbox and process them. Returns a list of result strings."""
    c = mailer.config()
    if not mailer.configured():
        raise RuntimeError("Email isn't set up. Add SMTP_USER and SMTP_PASSWORD to the .env file and restart.")
    results = []
    box = imaplib.IMAP4_SSL(imap_host(), 993, timeout=30)
    try:
        box.login(c["user"], c["password"])
        box.select("INBOX", readonly=True)
        since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
        typ, data = box.search(None, "FROM", f'"{SENDER_FILTER}"', "SINCE", since)
        ids = (data[0] or b"").split() if typ == "OK" else []
        for num in ids[-200:]:
            typ, parts = box.fetch(num, "(BODY.PEEK[])")  # PEEK: leaves the email unread
            if typ != "OK":
                continue
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if raw:
                r = handle_message(raw)
                if r:
                    results.append(r)
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass
    ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('billpay_last_check', ?)",
       (datetime.now().strftime("%Y-%m-%d %H:%M"),))
    return results


def pending():
    return q("""SELECT n.*, i.number AS invoice_number FROM payment_notices n
                LEFT JOIN invoices i ON i.id = n.invoice_id WHERE n.status = 'review' ORDER BY n.received_at""")


def recent(limit=15):
    return q("""SELECT n.*, i.number AS invoice_number FROM payment_notices n
                LEFT JOIN invoices i ON i.id = n.invoice_id ORDER BY n.id DESC LIMIT ?""", (limit,))


def friendly_error(e):
    if isinstance(e, imaplib.IMAP4.error):
        return ("Gmail refused the sign-in for reading mail. Check that IMAP is turned on in Gmail settings "
                "(See all settings > Forwarding and POP/IMAP) and that the app password is correct.")
    return mailer.friendly_error(e)
