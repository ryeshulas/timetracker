"""SQLite storage. All data lives in one file (see data_path())."""
import os
import sqlite3
from pathlib import Path

from flask import g

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    number TEXT,
    name TEXT NOT NULL,
    address TEXT,
    invoice_day INTEGER,          -- day of month invoices are created (1-31)
    due_days INTEGER DEFAULT 14,  -- days between invoice date and due date
    payment_terms TEXT,           -- terms / payment instructions printed on this client's invoices
    invoice_email TEXT,           -- group address that receives invoices (e.g. ap@client.com)
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    title TEXT,
    address TEXT,
    receive_invoices INTEGER DEFAULT 0,
    invoice_email TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS contact_phones (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    number TEXT NOT NULL,
    type TEXT DEFAULT 'business'  -- business, mobile, home, other
);

CREATE TABLE IF NOT EXISTS contact_emails (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    is_primary INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    billing_cycle TEXT DEFAULT 'monthly',  -- hourly, monthly, yearly, adhoc
    next_billing_date TEXT,                -- when the next automatic invoice is created
    hourly_rate REAL DEFAULT 0,
    fixed_fee REAL,                        -- optional flat fee per monthly/yearly cycle
    start_invoice_number INTEGER DEFAULT 1,
    status TEXT DEFAULT 'open',            -- open, paused, closed
    is_test INTEGER DEFAULT 0,
    color TEXT,                            -- border color for the dashboard tile
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT,
    start_date TEXT,
    end_date TEXT,
    status TEXT DEFAULT 'planned',  -- planned, in_progress, completed
    billable INTEGER DEFAULT 1,
    recur_type TEXT,                -- '', daily, weekly, monthly, interval
    recur_weekday INTEGER,          -- weekly: 0 = Monday
    recur_monthday INTEGER,         -- monthly: 1-31
    recur_interval INTEGER,         -- interval: every N days
    recur_start TEXT,               -- interval: counting from this date
    next_due TEXT,                  -- next occurrence
    completed_at TEXT,              -- date the task was last moved to completed
    position INTEGER DEFAULT 0,
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
    number TEXT NOT NULL,
    invoice_date TEXT NOT NULL,
    due_date TEXT,
    status TEXT DEFAULT 'created',  -- created, sent, received, payment initiated, paid, cancelled
    auto_generated INTEGER DEFAULT 0,
    period_label TEXT,              -- e.g. "Services for November 2026"
    terms TEXT,                     -- payment terms copied from the client when created
    sent_date TEXT,                 -- day it was marked sent; blank if not known
    paid_date TEXT,
    paid_amount REAL,
    payment_method TEXT,
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    kind TEXT DEFAULT 'time',  -- time, expense, other
    description TEXT,
    qty REAL,                  -- hours for time lines; blank = 1 (flat fee)
    unit_price REAL DEFAULT 0,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    expense_id INTEGER,
    position INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS time_entries (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    entry_date TEXT NOT NULL,    -- YYYY-MM-DD
    start_time TEXT,             -- HH:MM
    end_time TEXT,               -- HH:MM
    seconds INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    invoice_line_id INTEGER REFERENCES invoice_lines(id) ON DELETE SET NULL,
    imported_state TEXT,         -- 'billed' or 'paid' for history imported from another app (never re-invoiced)
    imported_ref TEXT,           -- id in the app it was imported from, to skip duplicates
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    expense_date TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    amount REAL NOT NULL DEFAULT 0,
    receipt_file TEXT,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
    started_at TEXT NOT NULL,     -- first start (local ISO datetime)
    run_started_at TEXT,          -- set while running, NULL while paused
    accumulated_seconds INTEGER DEFAULT 0,
    adjust_seconds INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS project_rates (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    rate REAL NOT NULL,
    effective_from TEXT NOT NULL      -- work dated on/after this day bills at this rate
);

CREATE TABLE IF NOT EXISTS business_expenses (
    id INTEGER PRIMARY KEY,
    expense_date TEXT NOT NULL,
    name TEXT NOT NULL,
    category TEXT,
    amount REAL NOT NULL DEFAULT 0,
    notes TEXT,
    receipt_file TEXT
);

CREATE TABLE IF NOT EXISTS payment_notices (
    id INTEGER PRIMARY KEY,
    message_id TEXT UNIQUE,
    received_at TEXT, subject TEXT, payer TEXT, amount REAL,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    status TEXT,          -- matched / review / confirmed / dismissed
    kind TEXT,            -- the invoice status the email reports: received / payment initiated / paid
    detail TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS email_log (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE CASCADE,
    sent_at TEXT DEFAULT CURRENT_TIMESTAMP,
    to_addrs TEXT, cc_addrs TEXT, subject TEXT, body TEXT, files TEXT,
    ok INTEGER DEFAULT 1, error TEXT
);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,        -- name as uploaded
    stored TEXT NOT NULL,          -- file name under data/attachments
    size INTEGER,
    uploaded_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS alerts (   -- phone alerts (Pushover), see alerts.py
    id INTEGER PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,      -- what the alert is about, so it is sent only once
    title TEXT, message TEXT,
    created_at TEXT,
    sent_at TEXT                   -- empty while waiting to be sent
);

CREATE TABLE IF NOT EXISTS overlaps_ok (   -- overlapping time entries you said are right, see overlaps.py
    key TEXT PRIMARY KEY
);

CREATE INDEX IF NOT EXISTS ix_entries_task ON time_entries(task_id);
CREATE INDEX IF NOT EXISTS ix_entries_date ON time_entries(entry_date);
CREATE INDEX IF NOT EXISTS ix_entries_invoice ON time_entries(invoice_id);
"""

# Record when a task is completed (used to show only this month's completed tasks on the board)
TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS task_completed_upd AFTER UPDATE OF status ON tasks
WHEN NEW.status IS NOT OLD.status
BEGIN
    UPDATE tasks SET completed_at = CASE WHEN NEW.status = 'completed' THEN date('now', 'localtime') END
    WHERE id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS task_completed_ins AFTER INSERT ON tasks
WHEN NEW.status = 'completed' AND NEW.completed_at IS NULL
BEGIN
    UPDATE tasks SET completed_at = date('now', 'localtime') WHERE id = NEW.id;
END;
"""

DEFAULT_SETTINGS = {
    "my_name": "",
    "my_address1": "",
    "my_address2": "",
    "my_phone": "",
    "my_email": "",
    "invoice_footer": "Thank you for your business!",
    "invoice_number_width": "3",
    "rounding_minutes": "15",  # round each task's invoiced hours up to this many minutes (0 = exact)
    "email_subject": "Invoice {number} from {my_name}",
    "email_body": ("Hello,\n\nAttached is invoice {number}{period} for {total}, due {due_date}.\n\n"
                   "Please let me know if you have any questions.\n\nThank you,\n{my_name}"),
    "email_signature": "",
    "email_bcc_me": "0",
    "reminder_subject": "Reminder: invoice {number} is past due",
    "reminder_body": ("Hello,\n\nThis is a friendly reminder that invoice {number}{period} for {total} was due on "
                      "{due_date} ({days_overdue} days ago). A copy is attached.\n\nIf it has already been paid, "
                      "please disregard this note. Thank you!\n\n{my_name}"),
    "reminder_auto": "0",
    "reminder_after_days": "3",
    "reminder_every_days": "7",
    "reminder_max": "3",
    "billpay_enabled": "0",
    "backup_hour": "2",
    "backup_keep": "30",
}


def data_path() -> Path:
    env = os.environ.get("TIMETRACKER_DB")
    if env:
        return Path(env).expanduser()
    return Path.home() / "TimeTracker" / "timetracker.db"


def data_dir() -> Path:
    return data_path().parent


def connect(path=None):
    path = Path(path or data_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(path, detect_types=0)
    except sqlite3.OperationalError as e:
        raise RuntimeError(f"Can't open the database at {path}. Check that the folder exists and this "
                           f"process (uid {os.getuid()}) can write to it.") from e
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Columns added after the first release. init_db adds any that an existing database lacks.
MIGRATIONS = [
    ("expenses", "billable", "INTEGER NOT NULL DEFAULT 1"),
    ("clients", "invoice_email", "TEXT"),
    ("time_entries", "imported_state", "TEXT"),
    ("time_entries", "imported_ref", "TEXT"),
    ("projects", "color", "TEXT"),
    ("tasks", "recur_type", "TEXT"),
    ("tasks", "recur_weekday", "INTEGER"),
    ("tasks", "recur_monthday", "INTEGER"),
    ("tasks", "recur_interval", "INTEGER"),
    ("tasks", "recur_start", "TEXT"),
    ("tasks", "next_due", "TEXT"),
    ("tasks", "completed_at", "TEXT"),
    ("expenses", "category", "TEXT"),
    ("email_log", "kind", "TEXT"),
    ("invoices", "sent_date", "TEXT"),
    ("payment_notices", "kind", "TEXT"),
]

# Run once, right after the column is added, to fill it in for existing records.
BACKFILLS = {
    # the first time the invoice was emailed to the client (test copies have no kind and a [Test] subject)
    ("invoices", "sent_date"): """
        UPDATE invoices SET sent_date = (
            SELECT date(MIN(m.sent_at), 'localtime') FROM email_log m WHERE m.invoice_id = invoices.id AND m.ok = 1
            AND (m.kind = 'invoice' OR (m.kind IS NULL AND COALESCE(m.subject, '') NOT LIKE '[Test]%')))
        WHERE status != 'created'""",
    # notices still waiting to be confirmed get the status their subject reports
    ("payment_notices", "kind"): """
        UPDATE payment_notices SET kind = CASE WHEN subject LIKE '%on its way%' OR subject LIKE '%sent you a payment%'
                                               THEN 'payment initiated' ELSE 'paid' END""",
}


def init_db(path=None):
    conn = connect(path)
    conn.executescript(SCHEMA)
    for table, col, ddl in MIGRATIONS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            if (table, col) in BACKFILLS:
                conn.execute(BACKFILLS[table, col])
    conn.executescript(TRIGGERS)
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def q(sql, args=(), one=False):
    cur = get_db().execute(sql, args)
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def ex(sql, args=()):
    db = get_db()
    cur = db.execute(sql, args)
    db.commit()
    return cur.lastrowid


def settings():
    return {r["key"]: r["value"] for r in q("SELECT key, value FROM settings")}
