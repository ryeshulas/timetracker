"""Small date/time/money helpers."""
import calendar
import re
from datetime import date, datetime, timedelta


def now():
    return datetime.now().replace(microsecond=0)


def today():
    return date.today()


def parse_date(s):
    if not s:
        return None
    if isinstance(s, date):
        return s
    return datetime.strptime(s[:10], "%Y-%m-%d").date()


def parse_dt(s):
    return datetime.fromisoformat(s) if s else None


def add_months(d, n):
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def month_bounds(year, month):
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    return first, last


def next_day_of_month(day, start=None):
    """Next date on or after `start` whose day-of-month is `day` (clamped to month end)."""
    start = start or today()
    y, m = start.year, start.month
    for _ in range(2):
        cand = date(y, m, min(day, calendar.monthrange(y, m)[1]))
        if cand >= start:
            return cand
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return cand


def fmt_hm(seconds):
    seconds = int(seconds or 0)
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    return f"{sign}{seconds // 3600}:{(seconds % 3600) // 60:02d}"


def fmt_hms(seconds):
    seconds = int(seconds or 0)
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    return f"{sign}{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def hours(seconds, places=2):
    return round((seconds or 0) / 3600.0, places)


def parse_hm(text):
    """Accept '1:30', '1.5', '90m' -> seconds."""
    text = (text or "").strip().lower()
    if not text:
        return 0
    neg = text.startswith("-")
    text = text.lstrip("-")
    if ":" in text:
        h, m = text.split(":", 1)
        secs = int(h or 0) * 3600 + int(m or 0) * 60
    elif text.endswith("m"):
        secs = int(float(text[:-1]) * 60)
    else:
        secs = int(round(float(text.rstrip("h")) * 3600))
    return -secs if neg else secs


def money(v):
    v = float(v or 0)
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def long_date(d):
    d = parse_date(d)
    return f"{d.strftime('%B')} {d.day}, {d.year}" if d else ""


def short_date(d):
    d = parse_date(d)
    return d.strftime("%m/%d/%Y") if d else ""


def format_phone(text):
    """US numbers -> (555) 555-1234 x 123. Anything starting with + is left as typed."""
    text = (text or "").strip()
    if not text or text.startswith("+"):
        return text
    parts = re.split(r"\s*(?:x|ext\.?|extension|#)\s*", text, maxsplit=1, flags=re.I)
    digits = re.sub(r"\D", "", parts[0])
    ext = re.sub(r"\D", "", parts[1]) if len(parts) > 1 else ""
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) > 10 and not ext:
        digits, ext = digits[:10], digits[10:]
    if len(digits) != 10:
        return text
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" + (f" x {ext}" if ext else "")
