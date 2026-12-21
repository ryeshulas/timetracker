"""Import time entries and tasks from CSV exports of another time tracker.

Column names are matched loosely (case and spacing ignored), so exports from
most tools work as long as they have the expected columns:

Time entries: Project, Task, Start Time, End Time, Duration (hours), Notes, Paid, ID
Tasks:        Name, Description, Status, Due Date, Created At
"""
import csv
import io
import re
from datetime import datetime

from .db import get_db

STATUS_MAP = {"todo": "planned", "to do": "planned", "planned": "planned", "backlog": "planned", "open": "planned",
              "in_progress": "in_progress", "in progress": "in_progress", "doing": "in_progress", "review": "in_progress",
              "done": "completed", "completed": "completed", "closed": "completed", "cancelled": "completed"}


def _key(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def read_csv(text):
    text = text.lstrip("\ufeff")
    rows = list(csv.DictReader(io.StringIO(text)))
    return [{_key(k): (v or "").strip() for k, v in r.items() if k is not None} for r in rows]


def _dt(s):
    if not s:
        return None
    s = s.strip().replace("Z", "")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%Y-%m-%d"):
        try:
            return datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _yes(s):
    return (s or "").strip().lower() in ("yes", "y", "true", "1", "paid")


def _norm(name):
    return " ".join((name or "").split()).lower()


def _task_id(db, project_id, name, cache):
    k = (project_id, _norm(name))
    if k not in cache:
        row = db.execute("SELECT id FROM tasks WHERE project_id = ? AND lower(trim(name)) = ?",
                         (project_id, _norm(name))).fetchone()
        if row:
            cache[k] = row[0]
        else:
            pos = db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM tasks WHERE project_id = ?", (project_id,)).fetchone()[0]
            cache[k] = db.execute("INSERT INTO tasks(project_id, name, status, position) VALUES (?, ?, 'planned', ?)",
                                  (project_id, name.strip(), pos)).lastrowid
            cache.setdefault("_created", []).append(name.strip())
    return cache[k]


def plan_entries(rows, fallback_project_id, use_rounded=True, unpaid_as="unbilled", source="import"):
    """Work out what an import would do, without writing. Returns (items, summary)."""
    db = get_db()
    projects = {_norm(r["name"]): r["id"] for r in db.execute("SELECT id, name FROM projects")}
    seen = {r[0] for r in db.execute("SELECT imported_ref FROM time_entries WHERE imported_ref IS NOT NULL")}
    items, problems = [], []
    summary = {"total": len(rows), "new": 0, "duplicate": 0, "paid": 0, "unpaid": 0, "seconds": 0, "problems": problems,
               "projects": {}, "unmatched_projects": set()}
    for n, r in enumerate(rows, start=2):
        start, end = _dt(r.get("starttime")), _dt(r.get("endtime"))
        if not start or not r.get("task"):
            problems.append(f"Row {n}: missing start time or task, skipped")
            continue
        ref = f"{source}:{r['id']}" if r.get("id") else None
        if ref and ref in seen:
            summary["duplicate"] += 1
            continue
        pname = r.get("project", "")
        pid = projects.get(_norm(pname))
        if not pid:
            summary["unmatched_projects"].add(pname or "(blank)")
            pid = fallback_project_id
        if not pid:
            problems.append(f"Row {n}: project '{pname}' not found and no project chosen, skipped")
            continue
        exact = int((end - start).total_seconds()) if end else 0
        try:
            rounded = int(round(float(r.get("durationhours") or 0) * 3600))
        except ValueError:
            rounded = 0
        secs = rounded if (use_rounded and rounded) else (exact or rounded)
        paid = _yes(r.get("paid"))
        state = "paid" if paid else (None if unpaid_as == "unbilled" else "billed")
        items.append({"project_id": pid, "task": r["task"], "date": start.date().isoformat(),
                      "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M") if end else None,
                      "seconds": max(0, secs), "notes": r.get("notes") or None, "state": state, "ref": ref})
        summary["new"] += 1
        summary["paid" if paid else "unpaid"] += 1
        summary["seconds"] += max(0, secs)
        summary["projects"][pid] = summary["projects"].get(pid, 0) + 1
    return items, summary


def import_entries(items):
    db = get_db()
    cache = {}
    for it in items:
        tid = _task_id(db, it["project_id"], it["task"], cache)
        db.execute("""INSERT INTO time_entries(task_id, entry_date, start_time, end_time, seconds, notes,
                                               imported_state, imported_ref) VALUES (?,?,?,?,?,?,?,?)""",
                   (tid, it["date"], it["start"], it["end"], it["seconds"], it["notes"], it["state"], it["ref"]))
    db.commit()
    return cache.get("_created", [])


def plan_tasks(rows, project_id):
    db = get_db()
    existing = {_norm(r["name"]): r for r in db.execute("SELECT * FROM tasks WHERE project_id = ?", (project_id,))}
    items, problems = [], []
    for n, r in enumerate(rows, start=2):
        name = r.get("name") or r.get("task") or r.get("title")
        if not name:
            problems.append(f"Row {n}: no task name, skipped")
            continue
        created, due = _dt(r.get("createdat")), _dt(r.get("duedate"))
        items.append({"name": name.strip(), "description": r.get("description") or None,
                      "status": STATUS_MAP.get((r.get("status") or "").lower(), "planned"),
                      "start_date": created.date().isoformat() if created else None,
                      "end_date": due.date().isoformat() if due else None,
                      "existing": existing.get(_norm(name))})
    return items, problems


def import_tasks(items, project_id):
    db = get_db()
    added = updated = 0
    pos = db.execute("SELECT COALESCE(MAX(position), 0) FROM tasks WHERE project_id = ?", (project_id,)).fetchone()[0]
    for it in items:
        ex_ = it["existing"]
        if ex_:
            db.execute("""UPDATE tasks SET status = ?, description = COALESCE(description, ?),
                          start_date = COALESCE(start_date, ?), end_date = COALESCE(end_date, ?) WHERE id = ?""",
                       (it["status"], it["description"], it["start_date"], it["end_date"], ex_["id"]))
            updated += 1
        else:
            pos += 1
            db.execute("""INSERT INTO tasks(project_id, name, description, start_date, end_date, status, position)
                          VALUES (?,?,?,?,?,?,?)""",
                       (project_id, it["name"], it["description"], it["start_date"], it["end_date"], it["status"], pos))
            added += 1
    db.commit()
    return added, updated
