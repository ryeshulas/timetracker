"""Time entries that claim the same clock time, so the same hour would be billed twice.

Start and end times crossing isn't enough to be a problem: pausing a timer to work on another task leaves an
entry from 9:00 to 12:00 with 2 hours on it and another from 10:00 to 11:00, and both are right. What can't be
right is more recorded time than there was on the clock, so that is what gets reported.
"""
import hashlib
from datetime import date

from .db import ex, q
from .util import fmt_hm

SLACK = 60  # start and end times are kept without seconds


def _span(e):
    """Start and end in seconds on one running scale, or None if a time is missing or unreadable."""
    try:
        day = date.fromisoformat(e["entry_date"][:10]).toordinal() * 86400
        first, last = (int(t[:2]) * 3600 + int(t[3:5]) * 60 for t in (e["start_time"], e["end_time"]))
    except (TypeError, ValueError):
        return None
    if last < first:
        last += 86400  # ends the next day
    return (day + first, day + last) if last > first else None


def _clusters(entries):
    """Entries joined by crossing times, as lists of (start, end, seconds, entry)."""
    items = []
    for e in entries:
        span = _span(e)
        if span:
            # time added beyond the entry's own start and end isn't about any other entry
            items.append((*span, min(e["seconds"] or 0, span[1] - span[0]), e))
    items.sort(key=lambda x: (x[0], x[1], x[3]["id"]))
    group, end = [], None
    for x in items:
        if group and x[0] >= end:
            if len(group) > 1:
                yield group
            group, end = [], None
        group.append(x)
        end = x[1] if end is None else max(end, x[1])
    if len(group) > 1:
        yield group


def _too_full(group):
    """The smallest stretches of the clock with more time recorded inside them than they have."""
    found = []
    windows = sorted({(a[0], b[1]) for a in group for b in group if b[1] > a[0]}, key=lambda w: (w[1] - w[0], w[0]))
    for lo, hi in windows:
        if any(lo <= f[0] and f[1] <= hi for f in found):
            continue
        inside = [x for x in group if lo <= x[0] and x[1] <= hi]
        extra = sum(x[2] for x in inside) - (hi - lo)
        if len(inside) > 1 and extra > SLACK:
            found.append((lo, hi, extra, inside))
    return found


def _key(entries):
    """Changes when any of the entries changes, so an "OK" only covers what was looked at."""
    text = "|".join(f"{e['id']},{e['task_id']},{e['entry_date']},{e['start_time']},{e['end_time']},{e['seconds']}"
                    for e in sorted(entries, key=lambda e: e["id"]))
    return hashlib.sha256(text.encode()).hexdigest()


def find(project_id=None, task_id=None, client_id=None, invoice_id=None, include_test=True):
    """Overlaps to look at: [{"key", "entries", "extra"}], newest first.

    Compares billable time in all projects, already billed time included, but only reports an overlap while some
    of it can still be changed before the client is billed: not invoiced yet, or on an invoice that isn't sent.
    """
    rows = q("""SELECT e.*, k.name AS task_name, k.project_id, p.name AS project_name, p.client_id,
                       COALESCE(p.is_test, 0) AS is_test, i.number AS invoice_number, i.status AS invoice_status
                FROM time_entries e JOIN tasks k ON k.id = e.task_id JOIN projects p ON p.id = k.project_id
                LEFT JOIN invoices i ON i.id = e.invoice_id WHERE k.billable = 1""")
    accepted = {r["key"] for r in q("SELECT key FROM overlaps_ok")}
    scope = [(c, v) for c, v in (("project_id", project_id), ("task_id", task_id), ("client_id", client_id),
                                 ("invoice_id", invoice_id)) if v]
    out = []
    for test in (0, 1) if include_test else (0,):  # practice time never clashes with real time
        for group in _clusters(r for r in rows if r["is_test"] == test):
            for _, _, extra, inside in _too_full(group):
                entries = [x[3] for x in inside if any(y is not x and x[0] < y[1] and y[0] < x[1] for y in inside)]
                is_open = any(e["invoice_status"] == "created" or not (e["invoice_id"] or e["imported_state"])
                              for e in entries)
                if not is_open or not any(all(e[c] == v for c, v in scope) for e in entries):
                    continue
                key = _key(entries)
                if key not in accepted:
                    out.append({"key": key, "entries": entries, "extra": fmt_hm(extra)})
    return sorted(out, key=lambda o: (o["entries"][0]["entry_date"], o["entries"][0]["start_time"]), reverse=True)


def accept(key):
    ex("INSERT OR IGNORE INTO overlaps_ok(key) VALUES (?)", (key,))
