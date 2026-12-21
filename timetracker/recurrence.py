"""Recurring tasks.

A recurring task comes back to Planned on its next occurrence after it has been
completed, so its time keeps adding up on the same task (and the same invoice line).

Kinds:
  daily     every day
  weekly    on a weekday (0 = Monday ... 6 = Sunday)
  monthly   on a day of the month (1-31, clamped to the month's last day)
  interval  every N days, counting from a start date
"""
import calendar
from datetime import date, timedelta

from .db import ex, q
from .util import parse_date, today

KINDS = {"": "Does not repeat", "daily": "Daily", "weekly": "Weekly", "monthly": "Monthly", "interval": "Every N days"}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def next_occurrence(task, after):
    """First occurrence strictly after `after` (a date)."""
    kind = task["recur_type"]
    if kind == "daily":
        return after + timedelta(days=1)
    if kind == "weekly":
        wd = int(task["recur_weekday"] if task["recur_weekday"] is not None else 0)
        return after + timedelta(days=((wd - after.weekday() - 1) % 7) + 1)
    if kind == "monthly":
        day = int(task["recur_monthday"] or 1)
        y, m = after.year, after.month
        for _ in range(3):
            cand = date(y, m, min(day, calendar.monthrange(y, m)[1]))
            if cand > after:
                return cand
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    if kind == "interval":
        n = max(1, int(task["recur_interval"] or 1))
        start = parse_date(task["recur_start"]) or after
        if start > after:
            return start
        steps = (after - start).days // n + 1
        return start + timedelta(days=steps * n)
    return None


def describe(task):
    kind = task["recur_type"]
    if kind == "daily":
        return "Every day"
    if kind == "weekly":
        return "Every " + WEEKDAYS[int(task["recur_weekday"] or 0)]
    if kind == "monthly":
        d = int(task["recur_monthday"] or 1)
        suffix = "th" if 11 <= d <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")
        return f"Monthly on the {d}{suffix}"
    if kind == "interval":
        return f"Every {task['recur_interval'] or 1} days"
    return ""


def refresh(task_id):
    """Recalculate a task's next occurrence after its repeat settings change."""
    t = q("SELECT * FROM tasks WHERE id = ?", (task_id,), one=True)
    nxt = next_occurrence(t, today() - timedelta(days=1)) if t and t["recur_type"] else None
    ex("UPDATE tasks SET next_due = ? WHERE id = ?", (nxt.isoformat() if nxt else None, task_id))


def run():
    """Bring completed recurring tasks back to Planned when their next occurrence arrives."""
    t0 = today()
    reopened = 0
    for t in q("""SELECT * FROM tasks WHERE recur_type IS NOT NULL AND recur_type != '' AND status = 'completed'
                  AND next_due IS NOT NULL AND next_due <= ?""", (t0.isoformat(),)):
        nxt = next_occurrence(t, t0)
        ex("UPDATE tasks SET status = 'planned', next_due = ? WHERE id = ?", (nxt.isoformat(), t["id"]))
        reopened += 1
    # keep next_due moving forward for recurring tasks that aren't completed yet
    for t in q("""SELECT * FROM tasks WHERE recur_type IS NOT NULL AND recur_type != '' AND status != 'completed'
                  AND next_due IS NOT NULL AND next_due < ?""", (t0.isoformat(),)):
        ex("UPDATE tasks SET next_due = ? WHERE id = ?", (next_occurrence(t, t0 - timedelta(days=1)).isoformat(), t["id"]))
    return reopened
