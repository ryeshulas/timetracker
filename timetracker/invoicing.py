"""Invoice creation, numbering, totals and the automatic billing run."""
import math
import re
from datetime import timedelta

from .db import ex, get_db, q, settings
from .util import add_months, parse_date, short_date, today

CYCLES = {"hourly": "Hourly", "monthly": "Monthly", "yearly": "Yearly", "adhoc": "Ad hoc"}
INVOICE_STATUSES = ["created", "sent", "received", "payment initiated", "paid", "cancelled"]
OUTSTANDING = ("sent", "received", "payment initiated")  # with the client, not paid yet
OUTSTANDING_SQL = "('sent', 'received', 'payment initiated')"
CHASE_SQL = "('sent', 'received')"  # overdue and reminders: once a payment is on its way there is nothing to chase


UNBILLED = "e.invoice_id IS NULL AND e.imported_state IS NULL"


def billing_state(invoice_id, invoice_status, imported_state=None):
    if not invoice_id:
        return imported_state or ""
    return "paid" if invoice_status == "paid" else "billed"


def line_amount(line):
    qty = line["qty"]
    price = line["unit_price"] or 0
    return round((1 if qty in (None, "") else qty) * price, 2)


def next_invoice_number(project_id):
    """One running sequence per client. The project's starting number sets the floor."""
    p = q("SELECT client_id, start_invoice_number FROM projects WHERE id = ?", (project_id,), one=True)
    start = (p["start_invoice_number"] if p else 1) or 1
    highest = start - 1
    if p and p["client_id"]:
        rows = q("SELECT number FROM invoices WHERE client_id = ?", (p["client_id"],))
    else:
        rows = q("SELECT number FROM invoices WHERE project_id = ?", (project_id,))
    for r in rows:
        m = re.search(r"(\d+)\s*$", r["number"] or "")
        if m:
            highest = max(highest, int(m.group(1)))
    width = int(settings().get("invoice_number_width") or 3)
    return str(highest + 1).zfill(width)


def period_label(first, last):
    first, last = parse_date(first), parse_date(last)
    if not first:
        return None
    if (first.year, first.month) == (last.year, last.month):
        return f"Services for {first.strftime('%B %Y')}"
    if first.year == last.year:
        return f"Services for {first.strftime('%B')} - {last.strftime('%B %Y')}"
    return f"Services for {first.strftime('%B %Y')} - {last.strftime('%B %Y')}"


def rounded_hours(seconds):
    step = int(settings().get("rounding_minutes") or 0)
    minutes = seconds / 60.0
    if step > 0:
        minutes = math.ceil(round(minutes, 6) / step) * step
    return round(minutes / 60.0, 2)


def unbilled_entries(project_id, date_from=None, date_to=None, task_ids=None, before=None):
    sql = """SELECT e.*, k.name AS task_name FROM time_entries e JOIN tasks k ON k.id = e.task_id
             WHERE k.project_id = ? AND e.invoice_id IS NULL AND e.imported_state IS NULL AND k.billable = 1"""
    args = [project_id]
    if date_from:
        sql += " AND e.entry_date >= ?"
        args.append(str(date_from))
    if date_to:
        sql += " AND e.entry_date <= ?"
        args.append(str(date_to))
    if before:
        sql += " AND e.entry_date < ?"
        args.append(str(before))
    if task_ids:
        sql += f" AND e.task_id IN ({','.join('?' * len(task_ids))})"
        args.extend(task_ids)
    return q(sql + " ORDER BY e.entry_date, e.start_time", args)


def unbilled_expenses(project_id, before=None):
    sql = "SELECT * FROM expenses WHERE project_id = ? AND invoice_id IS NULL AND billable = 1"
    args = [project_id]
    if before:
        sql += " AND expense_date < ?"
        args.append(str(before))
    return q(sql + " ORDER BY expense_date", args)


class IncompleteEntries(ValueError):
    """Raised instead of making an invoice when time entries on it are missing details."""

    def __init__(self, entries):
        self.entries = entries
        n = len(entries)
        super().__init__(f"Invoice not created: {n} time {'entry' if n == 1 else 'entries'} on it "
                         f"{'is' if n == 1 else 'are'} missing details.")


# What every time entry needs before it can go on an invoice: (column, name shown to the user)
REQUIRED = [("client_name", "client"), ("project_name", "project"), ("task_name", "task"), ("entry_date", "date"),
            ("start_time", "start time"), ("end_time", "end time"), ("seconds", "total time")]


def incomplete_entries(project_id=None, task_id=None, client_id=None, entry_ids=None, invoice_id=None, before=None,
                       include_test=True):
    """Time entries missing something an invoice needs, as dicts with a `missing` list.

    Looks at billable time not invoiced yet, or at one invoice's entries when invoice_id is given.
    entry_ids limits it to the entries picked for an invoice.
    """
    sql = """SELECT e.*, k.name AS task_name, k.project_id, p.name AS project_name, c.name AS client_name
             FROM time_entries e JOIN tasks k ON k.id = e.task_id JOIN projects p ON p.id = k.project_id
             LEFT JOIN clients c ON c.id = p.client_id WHERE """
    args = []
    if invoice_id:
        sql += "e.invoice_id = ?"
        args.append(invoice_id)
    else:
        sql += UNBILLED
        if entry_ids is None:
            sql += " AND k.billable = 1"
    for col, val in (("k.project_id", project_id), ("e.task_id", task_id), ("p.client_id", client_id)):
        if val:
            sql += f" AND {col} = ?"
            args.append(val)
    if before:
        sql += " AND e.entry_date < ?"
        args.append(str(before))
    if not include_test:
        sql += " AND COALESCE(p.is_test, 0) = 0"
    picked = None if entry_ids is None else set(entry_ids)
    out = []
    for e in q(sql + " ORDER BY e.entry_date, e.start_time, e.id", args):
        if picked is not None and e["id"] not in picked:
            continue
        missing = [name for col, name in REQUIRED if not str(e[col] or "").strip()]
        if missing:
            out.append(dict(e, missing=missing))
    return out


def entry_line(e):
    """One incomplete entry as text: '- 11/03/2026, Weekly Meetings: missing start time'."""
    return (f"- {short_date(e['entry_date']) or 'No date'}, {e['task_name'] or 'no task name'}: "
            f"missing {', '.join(e['missing'])}")


BASE_DATE = "0000-01-01"


def rate_history(project_id):
    return q("SELECT * FROM project_rates WHERE project_id = ? ORDER BY effective_from", (project_id,))


def rate_for(project_id, day, default=None):
    """Hourly rate for work on this day. Without any rate changes it is the project's rate."""
    r = q("""SELECT rate FROM project_rates WHERE project_id = ? AND effective_from <= ?
             ORDER BY effective_from DESC LIMIT 1""", (project_id, str(day)), one=True)
    if r:
        return r["rate"]
    if default is None:
        p = q("SELECT hourly_rate FROM projects WHERE id = ?", (project_id,), one=True)
        default = (p["hourly_rate"] if p else 0) or 0
    return default


def add_rate_change(project_id, rate, start):
    """New rate for work from `start` on. Earlier work keeps the rate it had."""
    if not q("SELECT 1 FROM project_rates WHERE project_id = ?", (project_id,), one=True):
        cur = q("SELECT hourly_rate FROM projects WHERE id = ?", (project_id,), one=True)["hourly_rate"] or 0
        ex("INSERT INTO project_rates(project_id, rate, effective_from) VALUES (?,?,?)", (project_id, cur, BASE_DATE))
    ex("DELETE FROM project_rates WHERE project_id = ? AND effective_from = ?", (project_id, str(start)))
    ex("INSERT INTO project_rates(project_id, rate, effective_from) VALUES (?,?,?)", (project_id, rate, str(start)))
    sync_current_rates()


def sync_current_rates():
    """Keep each project's shown hourly rate equal to today's rate (future rate changes take over on their day)."""
    for r in q("SELECT DISTINCT project_id FROM project_rates"):
        ex("UPDATE projects SET hourly_rate = ? WHERE id = ?", (rate_for(r["project_id"], today()), r["project_id"]))


def create_invoice(project_id, entry_ids, expense_ids, invoice_date=None, due_date=None,
                   auto=False, fixed_fee=None, fee_label=None, number=None, period=None, commit=True,
                   allow_incomplete=False):
    """Make an invoice. Raises IncompleteEntries, saving nothing, if any time entry on it is missing details.

    allow_incomplete is only for previews that are rolled back.
    """
    incomplete = [] if allow_incomplete else incomplete_entries(entry_ids=entry_ids or [])
    if incomplete:
        raise IncompleteEntries(incomplete)
    db = get_db()
    p = q("""SELECT p.*, c.due_days, c.payment_terms FROM projects p LEFT JOIN clients c ON c.id = p.client_id
             WHERE p.id = ?""", (project_id,), one=True)
    invoice_date = parse_date(invoice_date) or today()
    if not due_date:
        due_date = invoice_date + timedelta(days=p["due_days"] if p["due_days"] is not None else 14)
    number = number or next_invoice_number(project_id)
    entry_ids = list(entry_ids or [])
    if entry_ids and not period:
        marks = ",".join("?" * len(entry_ids))
        span = db.execute(f"SELECT MIN(entry_date), MAX(entry_date) FROM time_entries WHERE id IN ({marks})",
                          entry_ids).fetchone()
        period = period_label(span[0], span[1])
    cur = db.execute(
        """INSERT INTO invoices(project_id, client_id, number, invoice_date, due_date, auto_generated, period_label, terms)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (project_id, p["client_id"], number, invoice_date.isoformat(), str(due_date), 1 if auto else 0,
         period, p["payment_terms"]),
    )
    inv_id = cur.lastrowid
    pos = 0
    if fixed_fee:
        db.execute("""INSERT INTO invoice_lines(invoice_id, kind, description, qty, unit_price, position)
                      VALUES (?, 'other', ?, NULL, ?, ?)""", (inv_id, fee_label or "Fee", fixed_fee, pos))
        pos += 1

    # one line per task name (tasks with the same name are merged), hours summed then rounded
    if entry_ids:
        marks = ",".join("?" * len(entry_ids))
        rows = db.execute(
            f"""SELECT e.id, e.task_id, e.seconds, e.entry_date, k.name FROM time_entries e
                JOIN tasks k ON k.id = e.task_id
                WHERE e.id IN ({marks}) AND e.invoice_id IS NULL AND e.imported_state IS NULL
                ORDER BY e.entry_date, k.name""",
            entry_ids,
        ).fetchall()
        groups = {}
        for r in rows:
            rate = rate_for(project_id, r["entry_date"], p["hourly_rate"] or 0)
            key = (" ".join((r["name"] or "").split()).lower(), rate)
            g_ = groups.setdefault(key, {"name": r["name"].strip(), "secs": 0, "ids": [], "task_id": r["task_id"],
                                         "rate": rate})
            g_["secs"] += r["seconds"]
            g_["ids"].append(r["id"])
        names = [k[0] for k in groups]
        for g_ in groups.values():
            split = names.count(" ".join(g_["name"].split()).lower()) > 1  # same task at two rates
            desc = g_["name"] + (f" (at ${g_['rate']:,.2f}/hr)" if split else "")
            line_id = db.execute(
                """INSERT INTO invoice_lines(invoice_id, kind, description, qty, unit_price, task_id, position)
                   VALUES (?, 'time', ?, ?, ?, ?, ?)""",
                (inv_id, desc, rounded_hours(g_["secs"]), g_["rate"], g_["task_id"], pos),
            ).lastrowid
            pos += 1
            m2 = ",".join("?" * len(g_["ids"]))
            db.execute(f"UPDATE time_entries SET invoice_id = ?, invoice_line_id = ? WHERE id IN ({m2})",
                       [inv_id, line_id, *g_["ids"]])

    if expense_ids:
        marks = ",".join("?" * len(expense_ids))
        for e in db.execute(f"SELECT * FROM expenses WHERE id IN ({marks}) AND invoice_id IS NULL AND billable = 1 ORDER BY expense_date",
                            expense_ids).fetchall():
            desc = e["name"] + (f" - {e['description']}" if e["description"] else "")
            db.execute(
                """INSERT INTO invoice_lines(invoice_id, kind, description, qty, unit_price, expense_id, position)
                   VALUES (?, 'expense', ?, NULL, ?, ?, ?)""",
                (inv_id, desc, e["amount"], e["id"], pos),
            )
            pos += 1
        db.execute(f"UPDATE expenses SET invoice_id = ? WHERE id IN ({marks}) AND invoice_id IS NULL AND billable = 1",
                   [inv_id, *expense_ids])
    if commit:
        db.commit()
    return inv_id


def invoice_lines(invoice_id):
    return q("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY position, id", (invoice_id,))


def totals(invoice_id):
    lines = invoice_lines(invoice_id)
    work = [l for l in lines if l["kind"] != "expense"]
    exp = [l for l in lines if l["kind"] == "expense"]
    sub = round(sum(line_amount(l) for l in work), 2)
    exp_sub = round(sum(line_amount(l) for l in exp), 2)
    return {"work": work, "expenses": exp, "subtotal": sub, "expense_subtotal": exp_sub,
            "total": round(sub + exp_sub, 2), "hours": round(sum((l["qty"] or 0) for l in work if l["kind"] == "time"), 2)}


def time_detail(invoice_id):
    """An invoice's time entries grouped by the line that bills them, in the invoice's order.

    `line` is None for entries that aren't tied to a line, such as those of an imported invoice.
    """
    lines = {l["id"]: l for l in invoice_lines(invoice_id)}
    groups = {}
    for e in q("""SELECT e.*, k.name AS task_name FROM time_entries e JOIN tasks k ON k.id = e.task_id
                  WHERE e.invoice_id = ? ORDER BY e.entry_date, e.start_time, e.id""", (invoice_id,)):
        line = lines.get(e["invoice_line_id"])
        g = groups.setdefault(line["id"] if line else e["task_name"],
                              {"title": line["description"] if line else e["task_name"], "line": line,
                               "entries": [], "seconds": 0})
        g["entries"].append(e)
        g["seconds"] += e["seconds"]
    order = list(lines)
    return sorted(groups.values(), key=lambda g: order.index(g["line"]["id"]) if g["line"] else len(order))


def release(invoice_id):
    ex("UPDATE time_entries SET invoice_id = NULL, invoice_line_id = NULL WHERE invoice_id = ?", (invoice_id,))
    ex("UPDATE expenses SET invoice_id = NULL WHERE invoice_id = ?", (invoice_id,))


def delete_invoice(invoice_id):
    release(invoice_id)
    ex("DELETE FROM invoices WHERE id = ?", (invoice_id,))


def set_status(invoice_id, status, paid_date=None, paid_amount=None, method=None):
    if status not in INVOICE_STATUSES:
        return
    before = q("SELECT status FROM invoices WHERE id = ?", (invoice_id,), one=True)
    ex("UPDATE invoices SET status = ? WHERE id = ?", (status, invoice_id))
    if status == "created":
        ex("UPDATE invoices SET sent_date = NULL WHERE id = ?", (invoice_id,))  # not sent after all
    if status == "sent" and before and before["status"] == "created":
        ex("UPDATE invoices SET sent_date = ? WHERE id = ?", (today().isoformat(), invoice_id))
    if status == "paid":
        inv = q("SELECT paid_date, paid_amount FROM invoices WHERE id = ?", (invoice_id,), one=True)
        ex("UPDATE invoices SET paid_date = ?, paid_amount = ?, payment_method = COALESCE(?, payment_method) WHERE id = ?",
           (paid_date or inv["paid_date"] or today().isoformat(),
            paid_amount if paid_amount is not None else (inv["paid_amount"] if inv["paid_amount"] is not None
                                                         else totals(invoice_id)["total"]),
            method, invoice_id))
    if status == "cancelled":
        # a cancelled invoice frees its time and expenses so they can be billed again
        release(invoice_id)


def advance(d, cycle):
    return add_months(d, 12) if cycle == "yearly" else add_months(d, 1)


def _projects_due(day):
    return q("""SELECT * FROM projects WHERE status IN ('open', 'paused') AND billing_cycle != 'adhoc'
                AND next_billing_date IS NOT NULL AND next_billing_date != '' AND next_billing_date <= ?""",
             (day.isoformat(),))


def on_hold(project_id=None, include_test=True):
    """Projects whose automatic invoice is due but waiting for incomplete time entries to be fixed."""
    return [p for p in _projects_due(today())
            if project_id in (None, p["id"]) and (include_test or not p["is_test"])
            and incomplete_entries(project_id=p["id"], before=parse_date(p["next_billing_date"]).replace(day=1))]


def run_auto_invoices():
    """Create invoices for every open project whose billing date has arrived.

    An automatic invoice covers unbilled work dated before the first day of the
    billing date's month (an invoice made on December 4 covers November and
    anything older still unbilled). It is left in "created" status for review.
    If any of that time is missing details, the project's invoice waits (its billing
    date is kept) and is made on the first run after the entries are fixed.
    """
    created = []
    t = today()
    for p in _projects_due(t):
        bill_date = parse_date(p["next_billing_date"])
        cutoff = bill_date.replace(day=1)
        if incomplete_entries(project_id=p["id"], before=cutoff):
            continue
        prev_month = add_months(cutoff, -1)
        entries = [e["id"] for e in unbilled_entries(p["id"], before=cutoff)]
        expenses = [e["id"] for e in unbilled_expenses(p["id"], before=cutoff)]
        fee = p["fixed_fee"] if p["billing_cycle"] in ("monthly", "yearly") and p["fixed_fee"] else None
        label = None
        if fee:
            label = ("Monthly fee - " + prev_month.strftime("%B %Y")) if p["billing_cycle"] == "monthly" \
                else ("Annual fee - " + str(bill_date.year))
        if entries or expenses or fee:
            period = None if entries else period_label(prev_month, prev_month)
            created.append(create_invoice(p["id"], entries, expenses, bill_date, auto=True,
                                          fixed_fee=fee, fee_label=label, period=period))
        nxt = bill_date
        while nxt <= t:
            nxt = advance(nxt, p["billing_cycle"])
        ex("UPDATE projects SET next_billing_date = ? WHERE id = ?", (nxt.isoformat(), p["id"]))
    return created


def awaiting_review():
    return q("""SELECT i.*, c.name AS client_name, p.name AS project_name, COALESCE(p.is_test, 0) AS is_test FROM invoices i
                LEFT JOIN clients c ON c.id = i.client_id LEFT JOIN projects p ON p.id = i.project_id
                WHERE i.status = 'created' ORDER BY i.invoice_date""")


def overdue():
    return q("""SELECT i.*, c.name AS client_name, COALESCE(p.is_test, 0) AS is_test FROM invoices i
                LEFT JOIN clients c ON c.id = i.client_id LEFT JOIN projects p ON p.id = i.project_id
                WHERE i.status IN """ + CHASE_SQL + """ AND i.due_date < ? ORDER BY i.due_date""", (today().isoformat(),))
