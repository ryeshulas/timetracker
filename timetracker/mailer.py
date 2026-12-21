"""Send email through your own mailbox (Google Workspace / Gmail by default) over SMTP.

Settings come from environment variables (set them in the .env file next to
docker-compose.yml), never from the database, so the password is not in backups:

  SMTP_USER       your full email address, e.g. you@yourcompany.com
  SMTP_PASSWORD   a Google app password (16 characters, spaces are fine)
  SMTP_FROM_NAME  optional display name, e.g. "Ron Smith"
  SMTP_HOST       optional, default smtp.gmail.com
  SMTP_PORT       optional, default 587 (STARTTLS); 465 uses SSL
"""
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid


def config():
    return {
        "user": os.environ.get("SMTP_USER", "").strip(),
        "password": os.environ.get("SMTP_PASSWORD", "").replace(" ", "").strip(),
        "from_name": os.environ.get("SMTP_FROM_NAME", "").strip(),
        "host": os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com",
        "port": int(os.environ.get("SMTP_PORT", "587") or 587),
    }


def configured():
    c = config()
    return bool(c["user"] and c["password"])


def sender():
    c = config()
    return formataddr((c["from_name"], c["user"])) if c["from_name"] else c["user"]


def split_addresses(text):
    """'a@x.com, Bob <b@y.com>; c@z.com' -> ['a@x.com', 'b@y.com', 'c@z.com']"""
    text = (text or "").replace(";", ",").replace("\n", ",")
    out = []
    for _, addr in getaddresses([text]):
        addr = addr.strip()
        if addr and "@" in addr and addr.lower() not in (a.lower() for a in out):
            out.append(addr)
    return out


def send(to, subject, body, cc=(), bcc=(), attachments=()):
    """Send one message. attachments: [(filename, bytes, mimetype)]. Raises on failure."""
    c = config()
    if not configured():
        raise RuntimeError("Email isn't set up. Add SMTP_USER and SMTP_PASSWORD to the .env file and restart.")
    to, cc, bcc = list(to), list(cc), list(bcc)
    if not to:
        raise ValueError("Add at least one address to send to.")
    msg = EmailMessage()
    msg["From"] = sender()
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=c["user"].split("@")[-1] or None)
    msg.set_content(body)
    for name, data, mime in attachments:
        main, _, sub = (mime or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=main, subtype=sub or "octet-stream", filename=name)
    ctx = ssl.create_default_context()
    if c["port"] == 465:
        server = smtplib.SMTP_SSL(c["host"], c["port"], context=ctx, timeout=30)
    else:
        server = smtplib.SMTP(c["host"], c["port"], timeout=30)
    try:
        if c["port"] != 465:
            server.starttls(context=ctx)
        server.login(c["user"], c["password"])
        server.send_message(msg, to_addrs=to + cc + bcc)
    finally:
        try:
            server.quit()
        except Exception:  # noqa: BLE001
            pass
    return msg["Message-ID"]


def friendly_error(e):
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return ("Google refused the sign-in. Check SMTP_USER is your full address and SMTP_PASSWORD is an app password "
                "(not your normal password), and that 2-Step Verification is on.")
    if isinstance(e, (OSError, smtplib.SMTPConnectError)) and not isinstance(e, smtplib.SMTPException):
        return f"Couldn't reach the mail server ({e}). Check the server can make outgoing connections on port 587."
    return str(e)
