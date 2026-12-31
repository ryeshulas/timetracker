"""Update invoice statuses from BILL (bill.com) emails in your Gmail.

When a client pays you through BILL, BILL emails you as an invoice moves along: when the invoice
is received ("<Client> received your invoice #010"), when a payment is initiated ("<Client> sent you a
payment arriving Dec 30") and when it is deposited ("Your payment from <Client> will be deposited today"). This module reads those emails from your mailbox over IMAP, using the same
SMTP_USER / SMTP_PASSWORD app password used for sending, and matches them to your invoices:

* the kind of email decides the status: Received, Payment Initiated or Paid
* invoice number found AND that invoice's total found  -> the status is set automatically
* anything less certain                               -> listed on the dashboard to confirm

A status only moves forward: an older email never undoes a later status. Each email is handled
once (tracked by its Message-ID). Nothing is changed in the mailbox.
"""
import email
import hashlib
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
    """All dollar amounts in the text, e.g. '$1,474.99' or 'USD 1474.99' -> 1474.99."""
    out = []
    for m in re.finditer(r"(?:\$|\bUSD)\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{2})?|[0-9]+(?:\.[0-9]{2})?)", text):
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
    m = (re.search(r"^(.+?) (?:received your invoice|sent you a payment)", subject, re.I) or
         re.search(r"payment from (.+?) (?:is on its way|has been|was|will be)", subject + "\n" + text, re.I))
    return m.group(1).strip() if m else ""


RECEIVED = re.compile(r"\breceived\s+(?:(?:your|an|a|the|new)\s+)*(?:invoice|bill)\b|"
                      r"\b(?:invoice|bill)\b(?!\.com).{0,80}\b(?:received|delivered)\b", re.I)
INITIATED = re.compile(r"sent you a payment|on (?:its|the) way|initiated|scheduled|being processed", re.I)
DEPOSITED = re.compile(r"deposited|deposit (?:is )?complete|payment (?:was |has been )?(?:received|completed?)", re.I)
RANK = {"created": 0, "sent": 1, "received": 2, "payment initiated": 3, "paid": 4}


def classify(subject, text):
    """Which invoice status an email reports: (status, sure), or (None, False) if it reports none.

    The subject decides when it can, since the body of one kind of email often mentions the others.
    """
    if INITIATED.search(subject):
        return "payment initiated", True
    if DEPOSITED.search(subject):
        return "paid", True
    if RECEIVED.search(subject):
        return "received", True
    if any(w in subject.lower() for w in PAYMENT_WORDS):
        for pattern, status in ((INITIATED, "payment initiated"), (DEPOSITED, "paid")):
            if pattern.search(text):
                return status, True
        return "paid", False  # about a payment, but not clear which stage
    return None, False


def match(text, subject, kind):
    """Decide which invoices an email is about. Returns (status, [(invoice, total)], amount, detail).

    status is "matched" when sure, else "review" (with the likeliest invoice, if any).
    """
    amts = amounts_in(text)
    payer = payer_in(subject, text)
    sure, maybe, done = [], [], []
    for i in q("""SELECT i.*, c.name AS client_name FROM invoices i LEFT JOIN clients c ON c.id = i.client_id
                  WHERE i.status != 'cancelled' ORDER BY i.invoice_date"""):
        total = invoicing.totals(i["id"])["total"]
        num_hit = _number_in(i["number"], text)
        amt_hit = round(total, 2) in amts
        name_hit = bool(payer and i["client_name"] and
                        (payer.lower() in i["client_name"].lower() or i["client_name"].lower() in payer.lower()))
        if RANK.get(i["status"], 0) >= RANK[kind]:
            if num_hit and amt_hit:
                done.append((i, total))
        elif num_hit and amt_hit:
            sure.append((i, total))
        elif num_hit or (amt_hit and name_hit):
            maybe.append((i, total))
    if sure:
        found = ", ".join(f"#{i['number']} (${t:,.2f})" for i, t in sure)
        return "matched", sure, round(sum(t for _, t in sure), 2), f"Found in the email: {found}"
    if done:
        i, total = done[-1]
        return "matched", [(i, total)], total, f"Invoice #{i['number']} was already marked {i['status']}"
    amount = max(amts) if amts else None
    if maybe:
        return "review", maybe[:1], amount, "Partly matches: check the invoice number and amount"
    return "review", [], amount, "No invoice matched this email"


def _record(message_id, received, subject, payer, amount, invoice_id, status, detail, kind):
    ex("""INSERT OR IGNORE INTO payment_notices(message_id, received_at, subject, payer, amount, invoice_id, status, detail, kind)
          VALUES (?,?,?,?,?,?,?,?,?)""", (message_id, received, subject, payer, amount, invoice_id, status, detail, kind))


def handle_message(raw):
    """Process one raw email. Returns a short result string, or None if there is nothing to report."""
    msg = email.message_from_bytes(raw)
    mid = (msg.get("Message-ID") or "").strip() or "nomid:" + hashlib.sha256(raw).hexdigest()
    if q("SELECT 1 FROM payment_notices WHERE message_id = ?", (mid,), one=True):
        return None
    subject = " ".join(_header(msg, "Subject").split())
    if SENDER_FILTER.lower() not in _header(msg, "From").lower():
        return None
    text = _text(msg)
    kind, clear = classify(subject, text)
    if not kind or not amounts_in(text):
        return None
    try:
        received = parsedate_to_datetime(msg.get("Date")).astimezone().date().isoformat()
    except Exception:  # noqa: BLE001
        received = today().isoformat()
    status, found, amount, detail = match(subject + "\n" + text, subject, kind)
    if status == "matched" and not clear:
        status, detail = "review", "Not clear if this payment is initiated or deposited"
    _record(mid, received, subject, payer_in(subject, text), amount, found[0][0]["id"] if found else None,
            status, detail, kind)
    if status == "review":
        return "needs review"
    moved = [(i, t) for i, t in found if RANK.get(i["status"], 0) < RANK[kind]]
    for i, total in moved:
        if kind == "paid":
            invoicing.set_status(i["id"], "paid", paid_date=received, paid_amount=total, method="BILL")
        else:
            invoicing.set_status(i["id"], kind)
    return ", ".join(f"#{i['number']} {kind}" for i, _ in moved) or None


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
