"""Task timers: start / pause / resume / stop / adjust.

One timer row per task. A timer can be running or paused. Starting a timer
pauses any other running timer, so only one clock ticks at a time.
"""
from .db import ex, q
from .util import now, parse_dt


def elapsed(timer, at=None):
    at = at or now()
    secs = (timer["accumulated_seconds"] or 0) + (timer["adjust_seconds"] or 0)
    if timer["run_started_at"]:
        secs += int((at - parse_dt(timer["run_started_at"])).total_seconds())
    return max(0, secs)


def active_timers():
    rows = q(
        """SELECT t.*, k.name AS task_name, k.project_id, p.name AS project_name
           FROM timers t JOIN tasks k ON k.id = t.task_id JOIN projects p ON p.id = k.project_id
           ORDER BY t.started_at"""
    )
    out = []
    for r in rows:
        d = dict(r)
        d["elapsed"] = elapsed(r)
        d["running"] = bool(r["run_started_at"])
        # flag timers that were probably forgotten: over 8 hours, or started before today
        d["long"] = d["elapsed"] > 8 * 3600 or parse_dt(r["started_at"]).date() < now().date()
        out.append(d)
    return out


def timer_for(task_id):
    return q("SELECT * FROM timers WHERE task_id = ?", (task_id,), one=True)


def _pause_row(t):
    n = now()
    acc = (t["accumulated_seconds"] or 0) + int((n - parse_dt(t["run_started_at"])).total_seconds())
    ex("UPDATE timers SET accumulated_seconds = ?, run_started_at = NULL WHERE id = ?", (acc, t["id"]))


def pause_others(task_id):
    for t in q("SELECT * FROM timers WHERE run_started_at IS NOT NULL AND task_id != ?", (task_id,)):
        _pause_row(t)


def start(task_id):
    pause_others(task_id)
    t = timer_for(task_id)
    n = now().isoformat()
    if t is None:
        ex("INSERT INTO timers(task_id, started_at, run_started_at) VALUES (?, ?, ?)", (task_id, n, n))
    elif not t["run_started_at"]:
        ex("UPDATE timers SET run_started_at = ? WHERE id = ?", (n, t["id"]))
    ex("UPDATE tasks SET status = 'in_progress' WHERE id = ? AND status = 'planned'", (task_id,))


def pause(task_id):
    t = timer_for(task_id)
    if t and t["run_started_at"]:
        _pause_row(t)


def adjust(task_id, minutes):
    t = timer_for(task_id)
    if not t:
        return
    # never let the adjustment push the total below zero
    new_adj = (t["adjust_seconds"] or 0) + minutes * 60
    base = elapsed(t) - (t["adjust_seconds"] or 0)
    new_adj = max(new_adj, -base)
    ex("UPDATE timers SET adjust_seconds = ? WHERE id = ?", (new_adj, t["id"]))


def stop(task_id):
    """Stop the timer and save a time entry. Returns the new entry id (or None)."""
    t = timer_for(task_id)
    if not t:
        return None
    end = now()
    secs = elapsed(t, end)
    started = parse_dt(t["started_at"])
    ex("DELETE FROM timers WHERE id = ?", (t["id"],))
    if secs <= 0:
        return None
    return ex(
        "INSERT INTO time_entries(task_id, entry_date, start_time, end_time, seconds) VALUES (?, ?, ?, ?, ?)",
        (task_id, started.date().isoformat(), started.strftime("%H:%M"), end.strftime("%H:%M"), secs),
    )


def discard(task_id):
    ex("DELETE FROM timers WHERE task_id = ?", (task_id,))
