"""Flask web app: routes and page handlers."""
import base64
import csv
import hmac
import io
import json
import os
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from . import alerts, attachments, backups, billpay, importer, invoicing, mailer, overlaps, recurrence, timers
from .db import close_db, connect, data_dir, ex, get_db, init_db, q, settings
from .exports import detail_pdf, detail_xlsx, to_pdf, to_xlsx
from .util import (format_phone, fmt_hm, fmt_hms, hours, long_date, money, month_bounds, next_day_of_month,
                   parse_date, parse_hm, short_date, today)

TASK_STATUSES = [("planned", "Planned"), ("in_progress", "In progress"), ("completed", "Completed")]
PHONE_TYPES = ["business", "mobile", "home", "other"]
PROJECT_COLORS = [("#2563eb", "Blue"), ("#0d9488", "Teal"), ("#16a34a", "Green"), ("#ca8a04", "Gold"),
                  ("#ea580c", "Orange"), ("#dc2626", "Red"), ("#db2777", "Pink"), ("#7c3aed", "Purple"),
                  ("#6b7280", "Gray"), ("#1d2730", "Black")]


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    conn = connect()
    row = conn.execute("SELECT value FROM settings WHERE key = 'secret_key'").fetchone()
    if row:
        key = row[0]
    else:
        key = secrets.token_hex(32)
        conn.execute("INSERT INTO settings(key, value) VALUES ('secret_key', ?)", (key,))
        conn.commit()
    conn.close()
    return key


# Roughly the expense lines of IRS Schedule C, plus a few common ones for a consulting business
EXPENSE_CATEGORIES = ["Advertising", "Bank and payment fees", "Car and truck", "Commissions and fees", "Contract labor",
                      "Education and training", "Equipment", "Insurance", "Legal and professional services",
                      "Meals", "Office expense", "Phone and internet", "Rent or lease", "Repairs and maintenance",
                      "Software and subscriptions", "Supplies", "Taxes and licenses", "Travel", "Utilities", "Other"]


def create_app():
    init_db()
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=_secret_key(),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        # set TIMETRACKER_HTTPS=1 when the app is served over https (recommended on the internet)
        SESSION_COOKIE_SECURE=os.environ.get("TIMETRACKER_HTTPS") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        MAX_CONTENT_LENGTH=100 * 1024 * 1024,  # largest upload: 100 MB
    )
    app.teardown_appcontext(close_db)

    # Cache busting: static links carry a hash of the file, so browsers always load the current
    # app.js / app.css after an update instead of a stale cached copy.
    import hashlib
    _asset_v = {}

    def asset(filename):
        if filename not in _asset_v:
            try:
                data = (Path(app.static_folder) / filename).read_bytes()
                _asset_v[filename] = hashlib.md5(data).hexdigest()[:10]  # noqa: S324 - not security
            except OSError:
                _asset_v[filename] = "0"
        return url_for("static", filename=filename, v=_asset_v[filename])
    app.jinja_env.globals["asset"] = asset
    app.jinja_env.globals["EXPENSE_CATEGORIES"] = EXPENSE_CATEGORIES
    if os.environ.get("TIMETRACKER_BEHIND_PROXY", "1") == "1":
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.jinja_env.filters.update(hm=fmt_hm, hms=fmt_hms, money=money, longdate=long_date,
                                 shortdate=short_date, hours=hours)
    app.jinja_env.globals.update(TASK_STATUSES=TASK_STATUSES, CYCLES=invoicing.CYCLES,
                                 INVOICE_STATUSES=invoicing.INVOICE_STATUSES, OUTSTANDING=invoicing.OUTSTANDING, PHONE_TYPES=PHONE_TYPES,
                                 PROJECT_COLORS=PROJECT_COLORS, RECUR_KINDS=recurrence.KINDS,
                                 WEEKDAYS=recurrence.WEEKDAYS, recur_text=recurrence.describe,
                                 line_amount=invoicing.line_amount)

    # ------------------------------------------------------------------ auth
    failed = {"count": 0, "until": 0.0}

    @app.before_request
    def guard():
        if request.endpoint in ("static", "login", "setup_password", "health", "api_summary"):  # api_summary checks its own key
            return None
        if not settings().get("password_hash"):
            return redirect(url_for("setup_password"))
        if not session.get("auth"):
            return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
        # same-origin check on writes (basic CSRF protection for a single-user app)
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
                abort(403)
        _auto_invoice_tick()
        return None

    last_run = {"t": 0.0}
    auto_lock = threading.Lock()

    def make_auto_invoices():
        """Create the automatic invoices that are due; they wait for review and are never sent from here.
        The background loop and page views both call this; the lock keeps them from making one twice."""
        with auto_lock:
            try:
                return invoicing.run_auto_invoices()
            except Exception as e:
                get_db().rollback()  # drop the half-made invoice before saving the alert
                alerts.add(f"auto-failed:{today()}", "Automatic invoice failed",
                           f"An automatic invoice couldn't be created: {e or type(e).__name__}")
                raise
    app.make_auto_invoices = make_auto_invoices

    def _auto_invoice_tick():
        if time.time() - last_run["t"] < 300:
            return
        last_run["t"] = time.time()
        recurrence.run()
        made = make_auto_invoices()
        if made:
            flash(f"{len(made)} invoice(s) were created automatically and are waiting for your review.", "ok")
        _billpay_tick()

    billpay_state = {"running": False}

    def _billpay_tick():
        """Every 2 hours, look for BILL invoice and payment emails in the background (when turned on in Settings)."""
        s = settings()
        if s.get("billpay_enabled") != "1" or not mailer.configured() or billpay_state["running"]:
            return
        last = s.get("billpay_last_check") or ""
        if last and last > (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M"):
            return
        def work():
            try:
                with app.app_context():
                    billpay.fetch()
            except Exception as e:  # noqa: BLE001 - keep the app running; the next check retries
                app.logger.warning("BILL payment check failed: %s", e)
                with app.app_context():
                    ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('billpay_last_check', ?)",
                       (datetime.now().strftime("%Y-%m-%d %H:%M") + " (failed: " + billpay.friendly_error(e)[:80] + ")",))
            finally:
                billpay_state["running"] = False
        billpay_state["running"] = True
        threading.Thread(target=work, daemon=True).start()

    @app.route("/billpay/check", methods=["POST"])
    def billpay_check():
        try:
            res = billpay.fetch()
            flash("Checked your email for BILL notices: " + ("; ".join(res) if res else "nothing new") + ".", "ok")
        except Exception as e:  # noqa: BLE001
            flash("Couldn't check for BILL payments: " + billpay.friendly_error(e), "err")
        return back(url_for("settings_page"))

    @app.route("/billpay/settings", methods=["POST"])
    def billpay_settings():
        ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('billpay_enabled', ?)",
           ("1" if request.form.get("enabled") else "0",))
        flash("BILL payment checking " + ("turned on." if request.form.get("enabled") else "turned off."), "ok")
        return redirect(url_for("settings_page"))

    @app.route("/billpay/<int:nid>/confirm", methods=["POST"])
    def billpay_confirm(nid):
        n = get_or_404("SELECT * FROM payment_notices WHERE id = ?", nid)
        iid = num("invoice_id", cast=int)
        if not iid:
            flash("Pick the invoice this email is about.", "err")
            return back(url_for("dashboard"))
        status = n["kind"] or "paid"
        if form("status") in ("received", "payment initiated", "paid"):
            status = form("status")
        if status == "paid":
            invoicing.set_status(iid, "paid", paid_date=n["received_at"], paid_amount=num("amount", n["amount"]),
                                 method="BILL")
        else:
            invoicing.set_status(iid, status)
        ex("UPDATE payment_notices SET status = 'confirmed', kind = ?, invoice_id = ? WHERE id = ?", (status, iid, nid))
        inv = q("SELECT number FROM invoices WHERE id = ?", (iid,), one=True)
        flash(f"Invoice #{inv['number']} marked {status}.", "ok")
        return back(url_for("dashboard"))

    @app.route("/billpay/<int:nid>/dismiss", methods=["POST"])
    def billpay_dismiss(nid):
        ex("UPDATE payment_notices SET status = 'dismissed' WHERE id = ?", (nid,))
        flash("BILL email dismissed.", "ok")
        return back(url_for("dashboard"))

    def start_background():
        """Background jobs that must run even when nobody has the app open (nightly backup, automatic
        invoices, phone alerts).
        Called once by wsgi.py / run.py, not by tests."""
        def loop():
            while True:
                try:
                    with app.app_context():
                        invoicing.sync_current_rates()
                        if backups.due():
                            backups.run("nightly")
                        if 8 <= datetime.now().hour < 18:  # reminders go out during business hours
                            auto_reminders()
                except Exception as e:  # noqa: BLE001 - recorded in settings; shown in the app
                    app.logger.warning("Backup failed: %s", e)
                try:
                    with app.app_context():
                        make_auto_invoices()
                        _billpay_tick()
                except Exception as e:  # noqa: BLE001 - saved as an alert; the next round tries again
                    app.logger.warning("Automatic invoices failed: %s", e)
                try:
                    with app.app_context():
                        alerts.run(datetime.now())
                except Exception as e:  # noqa: BLE001 - the next round tries again
                    app.logger.warning("Phone alerts failed: %s", e)
                time.sleep(300)
        threading.Thread(target=loop, daemon=True, name="nightly-backup").start()
    app.start_background = start_background

    @app.route("/health")
    def health():
        return "ok"

    @app.route("/setup", methods=["GET", "POST"])
    def setup_password():
        if settings().get("password_hash"):
            return redirect(url_for("login"))
        if request.method == "POST":
            pw = request.form.get("password", "")
            if len(pw) < 8 or pw != request.form.get("confirm"):
                flash("Passwords must match and be at least 8 characters.", "err")
            else:
                ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('password_hash', ?)",
                   (generate_password_hash(pw),))
                session.permanent = True
                session["auth"] = True
                flash("Password set. Next, add your name and address under Settings.", "ok")
                return redirect(url_for("settings_page"))
        return render_template("login.html", setup=True)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if time.time() < failed["until"]:
                flash("Too many attempts. Wait a minute and try again.", "err")
            elif check_password_hash(settings().get("password_hash") or "", request.form.get("password", "")):
                failed["count"] = 0
                session.permanent = True
                session["auth"] = True
                nxt = request.args.get("next") or ""
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
            else:
                failed["count"] += 1
                if failed["count"] >= 5:
                    failed.update(count=0, until=time.time() + 60)
                flash("Wrong password.", "err")
        return render_template("login.html", setup=False)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # --------------------------------------------------------------- helpers
    def form(name, default=None):
        v = request.form.get(name)
        if v is None:
            return default
        v = v.strip()
        return v if v != "" else default

    def num(name, default=None, cast=float):
        v = form(name)
        try:
            return cast(v) if v is not None else default
        except ValueError:
            return default

    def back(default):
        ref = request.form.get("back") or request.args.get("back")
        return redirect(ref if ref and ref.startswith("/") and not ref.startswith("//") else default)

    def get_or_404(sql, arg):
        row = q(sql, (arg,), one=True)
        if row is None:
            abort(404)
        return row

    def project_list(open_only=False):
        sql = """SELECT p.*, c.name AS client_name, c.number AS client_number FROM projects p
                 LEFT JOIN clients c ON c.id = p.client_id"""
        sql += " WHERE 1=1" + no_test()
        if open_only:
            sql += " AND p.status != 'closed'"
        return q(sql + " ORDER BY CASE p.status WHEN 'open' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, p.is_test, p.name")

    def task_rows(project_id, hide_done=False):
        done = " AND k.status != 'completed'" if hide_done else ""
        order = "CASE k.status WHEN 'in_progress' THEN 0 WHEN 'planned' THEN 1 ELSE 2 END, k.position, k.id"
        return q(f"""SELECT k.*, COALESCE((SELECT SUM(seconds) FROM time_entries e WHERE e.task_id = k.id), 0) AS secs,
                       COALESCE((SELECT SUM(seconds) FROM time_entries e WHERE e.task_id = k.id
                                 AND e.invoice_id IS NULL AND e.imported_state IS NULL), 0) AS unbilled,
                       (SELECT COUNT(*) FROM time_entries e WHERE e.task_id = k.id) AS nentries,
                       (SELECT MAX(entry_date) FROM time_entries e WHERE e.task_id = k.id) AS last_date
                     FROM tasks k WHERE k.project_id = ?{done} ORDER BY {order}""", (project_id,))

    def board_tasks(project_id):
        """Tasks by column. Completed shows only this month's unless ?all_done=1."""
        rows = q("""SELECT k.*, COALESCE((SELECT SUM(seconds) FROM time_entries e WHERE e.task_id = k.id), 0) AS secs,
                           COALESCE((SELECT SUM(seconds) FROM time_entries e WHERE e.task_id = k.id AND e.invoice_id IS NULL AND e.imported_state IS NULL), 0) AS unbilled,
                           COALESCE(k.completed_at, (SELECT MAX(entry_date) FROM time_entries e WHERE e.task_id = k.id),
                                    substr(k.created_at, 1, 10)) AS done_date
                    FROM tasks k WHERE k.project_id = ? ORDER BY k.position, k.id""", (project_id,))
        month_start = today().replace(day=1).isoformat()
        show_all = request.args.get("all_done") == "1"
        tmap = {t["task_id"]: t for t in timers.active_timers()}
        cols = {s: [] for s, _ in TASK_STATUSES}
        hidden = 0
        for r in rows:
            d = dict(r)
            d["timer"] = tmap.get(r["id"])
            if r["status"] == "completed" and not show_all and (r["done_date"] or "") < month_start:
                hidden += 1
                continue
            cols.setdefault(r["status"], []).append(d)
        cols["_hidden_done"] = hidden
        return cols

    @app.context_processor
    def inject():
        if not session.get("auth"):
            return {}
        return {"active_timers": timers.active_timers(), "me": settings(), "show_test": show_test()}

    def show_test():
        """Global switch: test projects (and their tasks, time and invoices) are hidden unless this is on."""
        return settings().get("show_test") == "1"

    def no_test(alias="p"):
        return "" if show_test() else f" AND COALESCE({alias}.is_test, 0) = 0"

    @app.route("/prefs/show-test", methods=["POST"])
    def pref_show_test():
        ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('show_test', ?)",
           ("1" if request.form.get("show") else "0",))
        return back(url_for("dashboard"))

    def entry_check(back_url=None, **scope):
        """For screens that list time entries: what _entry_check.html needs to show missing details in red,
        and a warning about entries that overlap."""
        # a test project (or its task) opened on purpose still shows
        test = show_test() or bool(scope.get("project_id") or scope.get("task_id") or scope.get("invoice_id"))
        rows = invoicing.incomplete_entries(include_test=test, **scope)
        hold = [] if {"task_id", "client_id", "invoice_id"} & {k for k, v in scope.items() if v} else \
            invoicing.on_hold(scope.get("project_id"), include_test=test)
        clash = overlaps.find(include_test=test, **scope)
        return {"rows": rows, "missing": {r["id"]: r["missing"] for r in rows}, "hold": hold,
                "overlaps": clash, "overlap_ids": {e["id"] for o in clash for e in o["entries"]},
                "back": back_url or request.full_path}

    # ------------------------------------------------------------- dashboard
    def _month_projection(p):
        """This month's unbilled time priced the way an invoice would be (per task, rounded), plus any monthly fee."""
        start, end = month_bounds(today().year, today().month)
        groups = {}
        for e in invoicing.unbilled_entries(p["id"], start.isoformat(), end.isoformat()):
            key = (" ".join((e["task_name"] or "").split()).lower(),
                   invoicing.rate_for(p["id"], e["entry_date"], p["hourly_rate"] or 0))
            groups[key] = groups.get(key, 0) + e["seconds"]
        hrs = round(sum(invoicing.rounded_hours(s) for s in groups.values()), 2)
        rate = invoicing.rate_for(p["id"], end, p["hourly_rate"] or 0)  # for extra hours later this month
        fee = (p["fixed_fee"] or 0) if p["billing_cycle"] == "monthly" else 0
        last_inv = q("SELECT MAX(id) FROM invoices WHERE project_id = ?", (p["id"],), one=True)[0] or 0
        return {"label": start.strftime("%B"), "hours": hrs, "rate": rate, "fee": fee,
                # changes when the month changes or a new invoice is made, which clears the expected extra hours
                "reset": f"{start.strftime('%Y-%m')}-{last_inv}",
                "amount": round(sum(round(invoicing.rounded_hours(s) * k[1], 2) for k, s in groups.items()) + fee, 2)}

    def _unpaid_invoices(pid):
        """Sent invoices that aren't paid yet, oldest first, labelled by the month they cover."""
        out = []
        for i in q("""SELECT i.*, (SELECT MIN(entry_date) FROM time_entries e WHERE e.invoice_id = i.id) AS first_day,
                             (SELECT SUM(qty) FROM invoice_lines l WHERE l.invoice_id = i.id AND l.kind = 'time') AS hrs
                      FROM invoices i WHERE i.project_id = ? AND i.status IN """ + invoicing.OUTSTANDING_SQL + """
                      ORDER BY i.invoice_date, i.id""", (pid,)):
            d = parse_date(i["first_day"] or i["invoice_date"])
            out.append({"id": i["id"], "number": i["number"], "label": d.strftime("%B '%y") if d else "",
                        "hrs": i["hrs"] or 0, "total": invoicing.totals(i["id"])["total"],
                        "status": i["status"], "due": i["due_date"],
                        "overdue": bool(i["status"] != "payment initiated" and i["due_date"]
                                        and i["due_date"] < today().isoformat())})
        return out

    def _billing_rows(pid):
        """Every invoice of a project for the dashboard's Billing tab, newest first, with the totals under it.

        Cancelled invoices are listed but not added to the totals.
        """
        rows = []
        for i in q("SELECT * FROM invoices WHERE project_id = ? ORDER BY invoice_date DESC, id DESC", (pid,)):
            total, paid = invoicing.totals(i["id"])["total"], i["status"] == "paid"
            rows.append({"id": i["id"], "number": i["number"], "status": i["status"], "sent": i["sent_date"], "total": total,
                         "paid_date": i["paid_date"] if paid else None,
                         "paid": (i["paid_amount"] if i["paid_amount"] is not None else total) if paid else None})
        counted = [r for r in rows if r["status"] != "cancelled"]
        return {"rows": rows, "count": len(counted), "cancelled": len(rows) - len(counted),
                "total": round(sum(r["total"] for r in counted), 2), "paid": round(sum(r["paid"] or 0 for r in counted), 2)}

    def _month_invoice(pid):
        """This month's invoice as it would look if it were made today, for the dashboard's Invoice tab. Saves nothing."""
        p = get_or_404("SELECT * FROM projects WHERE id = ?", pid)
        start, end = month_bounds(today().year, today().month)
        out = {"month": start.strftime("%B %Y"), "sheet": None, "incomplete": 0}
        entries = [e["id"] for e in invoicing.unbilled_entries(pid, start, end)]
        expenses = [e["id"] for e in invoicing.unbilled_expenses(pid, before=end + timedelta(days=1))
                    if e["expense_date"] >= start.isoformat()]
        fee = p["fixed_fee"] if p["billing_cycle"] == "monthly" else None
        if not (entries or expenses or fee):
            return out
        out["incomplete"] = len(invoicing.incomplete_entries(entry_ids=entries))
        db = get_db()
        try:
            inv_id = invoicing.create_invoice(pid, entries, expenses, today(), fixed_fee=fee,
                                              fee_label=f"Monthly fee - {out['month']}",
                                              period=invoicing.period_label(start, end), commit=False, allow_incomplete=True)
            out["sheet"] = dict(zip(("inv", "client", "project", "t"), _invoice_bundle(inv_id)))
        finally:
            db.rollback()  # a preview never saves anything
        return out

    def _project_summary(projects):
        """What each project card on the dashboard shows: unbilled time, expenses, unpaid invoices, projection."""
        summary = []
        for p in projects:
            by_month = {}
            for e in q("""SELECT e.entry_date, e.seconds FROM time_entries e JOIN tasks k ON k.id = e.task_id
                          WHERE k.project_id = ? AND e.invoice_id IS NULL AND e.imported_state IS NULL""", (p["id"],)):
                if not e["entry_date"]:
                    continue  # no month to put it in; the missing details message points it out
                m = by_month.setdefault(e["entry_date"][:7], {"ym": e["entry_date"][:7], "secs": 0, "amount": 0.0})
                m["secs"] += e["seconds"]
                m["amount"] += e["seconds"] / 3600 * invoicing.rate_for(p["id"], e["entry_date"], p["hourly_rate"] or 0)
            months = sorted(by_month.values(), key=lambda m: m["ym"], reverse=True)
            exp = q("SELECT COALESCE(SUM(amount),0) AS a FROM expenses WHERE project_id = ? AND invoice_id IS NULL AND billable = 1",
                    (p["id"],), one=True)["a"]
            summary.append({"p": p, "months": [dict(m, label=date(int(m["ym"][:4]), int(m["ym"][5:]), 1).strftime("%B '%y"),
                                                    last=month_bounds(int(m["ym"][:4]), int(m["ym"][5:]))[1].isoformat())
                                               for m in months],
                            "total": sum(m["secs"] for m in months), "expenses": exp,
                            "unpaid": _unpaid_invoices(p["id"]), "cur": _month_projection(p)})
        return [s for s in summary if s["p"]["status"] == "open" or s["total"] or s["expenses"] or s["unpaid"]]

    @app.route("/")
    def dashboard():
        projects = project_list(open_only=True)
        summary = _project_summary(projects)
        view = request.args.get("view", "board")
        if view not in ("board", "tasks", "entries", "invoice", "billing"):
            view = "board"  # e.g. a bookmark of the old Hide tab
        pid = request.args.get("project", type=int) or (projects[0]["id"] if projects else None)
        state = "unbilled" if request.args.get("hide_billed") == "1" else request.args.get("state", "all")
        board = board_tasks(pid) if (view == "board" and pid) else None
        tasks = task_rows(pid, request.args.get("hide_done") == "1") if (view == "tasks" and pid) else None
        billing = _billing_rows(pid) if (view == "billing" and pid) else None
        month_invoice = _month_invoice(pid) if (view == "invoice" and pid) else None
        entries = None
        if view == "entries":
            sql, args = _entry_sql({"project_id": pid, "state": state})
            entries = q(sql, args)
        return render_template("dashboard.html", summary=summary, projects=projects, view=view, pid=pid,
                               state=state, board=board, entries=entries, tasks=tasks, billing=billing,
                               month_invoice=month_invoice,
                               review=[i for i in invoicing.awaiting_review() if show_test() or not i["is_test"]],
                               overdue=[i for i in invoicing.overdue() if show_test() or not i["is_test"]],
                               check=entry_check(), notices=billpay.pending(), bk=backups.status(),
                               alert_error=settings().get("pushover_last_error") if alerts.configured() else None,
                               open_invoices=q("""SELECT i.id, i.number, c.name AS client_name FROM invoices i
                                                  LEFT JOIN clients c ON c.id = i.client_id
                                                  WHERE i.status = 'created' OR i.status IN """ + invoicing.OUTSTANDING_SQL + """
                                                  ORDER BY i.invoice_date"""),
                               inv_total=lambda i: invoicing.totals(i)["total"])

    def _card_rows(s):
        """One project card as simple label / value / path rows, for showing on another dashboard."""
        def short(label):  # "December '26" -> "Dec '26"
            month, _, rest = label.partition(" ")
            return f"{month[:3]} {rest}".strip()

        def month_row(m):
            return {"label": short(m["label"]), "value": f"{fmt_hm(m['secs'])} · {money(m['amount'])}",
                    "path": f"/entries?period=month&month={m['ym']}&project_id={p['id']}&state=unbilled"}

        p, cur = s["p"], s["cur"]
        project = f"/projects/{p['id']}"
        this_month = today().strftime("%Y-%m")
        rows = [{"label": p["name"], "value": f"Unbilled {fmt_hm(s['total'])}", "path": project}]
        rows += [month_row(m) for m in s["months"] if m["ym"] == this_month]
        rows.append({"label": f"Projected {short(cur['label'])} total",
                     "value": f"{cur['hours']:.2f} h · {money(cur['amount'])}", "path": project})
        rows += [month_row(m) for m in s["months"] if m["ym"] != this_month]
        if s["expenses"]:
            rows.append({"label": "Unbilled expenses", "value": money(s["expenses"]), "path": project})
        for u in s["unpaid"]:
            state = "overdue" if u["overdue"] else u["status"] if u["status"] == "payment initiated" else f"due {short_date(u['due'])}" if u["due"] else "sent"
            rows.append({"label": f"{short(u['label'])} #{u['number']} ({state})",
                         "value": f"{u['hrs']:.2f} h · {money(u['total'])}", "path": f"/invoices/{u['id']}"})
        if len(s["unpaid"]) > 1:
            rows.append({"label": "Total owed", "value": money(sum(u["total"] for u in s["unpaid"])), "path": project})
        if p["next_billing_date"] and p["billing_cycle"] != "adhoc":
            rows.append({"label": "Next invoice", "value": short(long_date(p["next_billing_date"])), "path": project})
        return rows

    @app.route("/api/summary")
    def api_summary():
        """Read-only project cards for a home dashboard. Off unless TIMETRACKER_API_KEY is set (16+ characters)."""
        key = os.environ.get("TIMETRACKER_API_KEY", "").strip()
        if len(key) < 16:
            return jsonify(error="The API is turned off."), 404
        sent = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(sent.encode(), key.encode()):
            return jsonify(error="Wrong or missing API key."), 401
        pid = request.args.get("project", type=int)
        cards = [{"id": s["p"]["id"], "name": s["p"]["name"], "rows": _card_rows(s)}
                 for s in _project_summary([p for p in project_list(open_only=True) if pid in (None, p["id"])])]
        if pid is not None and not cards:
            return jsonify(error="No open project with that number."), 404
        return jsonify(projects=cards)

    # -------------------------------------------------------------- settings
    @app.route("/settings", methods=["GET", "POST"])
    def settings_page():
        keys = ["my_name", "my_address1", "my_address2", "my_phone", "my_email", "invoice_footer",
                "email_subject", "email_body", "email_signature", "email_bcc_me",
                "reminder_subject", "reminder_body", "reminder_auto", "reminder_after_days", "reminder_every_days",
                "reminder_max",
                "invoice_number_width", "rounding_minutes"]
        if request.method == "POST":
            for k in keys:
                ex("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (k, request.form.get(k, "").strip()))
            pw = request.form.get("new_password", "")
            if pw:
                if len(pw) < 8:
                    flash("New password must be at least 8 characters; it was not changed.", "err")
                else:
                    ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('password_hash', ?)",
                       (generate_password_hash(pw),))
            flash("Settings saved.", "ok")
            return redirect(url_for("settings_page"))
        return render_template("settings.html", s=settings(), mail=mailer.config(), mail_ok=mailer.configured(),
                               notices=billpay.recent(), bk_folders=backups.candidates(), bk_folder=str(backups.folder()),
                               bk=backups.status(), bk_files=backups.existing()[:10], nas_root=str(backups.NAS_ROOT),
                               nas_ok=backups.NAS_ROOT.is_dir(), alerts_ok=alerts.configured(),
                               alert_test=json.loads(settings().get("pushover_last_test") or "null"),
                               alerts_sent=q("SELECT * FROM alerts WHERE sent_at IS NOT NULL ORDER BY id DESC LIMIT 5"))

    @app.route("/settings/test-alert", methods=["POST"])
    def settings_test_alert():
        try:
            result = {"ok": True, "lines": ["Pushover accepted the test alert. If it doesn't arrive, the lines below say "
                                            "what Pushover answered.", *alerts.send_test()]}
        except alerts.AlertError as e:
            result = {"ok": False, "lines": [f"Test alert failed: {e}"]}
        now = datetime.now()
        result["at"] = f"{long_date(now.date())} at {now.strftime('%I:%M %p').lstrip('0')}"
        # kept, so Settings shows when the last test was run
        ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('pushover_last_test', ?)", (json.dumps(result),))
        return redirect(url_for("settings_page") + "#alerts")

    @app.route("/settings/test-email", methods=["POST"])
    def settings_test_email():
        to = mailer.split_addresses(form("to")) or [mailer.config()["user"]]
        try:
            mailer.send(to, "Time tracker test email",
                        "This is a test from your time tracker. If you can read this, invoice emails will work.")
            flash(f"Test email sent to {', '.join(to)}. It should also be in your Gmail Sent folder.", "ok")
        except Exception as e:  # noqa: BLE001 - show the reason
            flash("Test email failed: " + mailer.friendly_error(e), "err")
        return redirect(url_for("settings_page"))

    @app.route("/backup/now", methods=["POST"])
    def backup_now():
        try:
            path = backups.run("manual")
            flash(f"Backup saved: {path}", "ok")
        except Exception as e:  # noqa: BLE001
            flash(f"Backup failed: {e}", "err")
        return redirect(url_for("settings_page") + "#backup")

    @app.route("/backup/restore", methods=["POST"])
    def backup_restore():
        f = request.files.get("file")
        name = form("name")
        try:
            if f and f.filename:
                safety = backups.restore(io.BytesIO(f.read()), f.filename)
                label = f.filename
            elif name:
                path = backups.folder() / Path(name).name  # only files in the backup folder
                if not path.is_file():
                    raise RuntimeError("That backup file wasn't found.")
                safety = backups.restore(path, path.name)
                label = path.name
            else:
                raise RuntimeError("Choose a backup to restore.")
            flash(f"Restored {label}. Your data from just before the restore was saved as {safety}.", "ok")
        except Exception as e:  # noqa: BLE001
            flash(f"Restore failed, nothing was changed: {e}", "err")
        return redirect(url_for("settings_page") + "#backup")

    @app.route("/backup/settings", methods=["POST"])
    def backup_settings():
        path = (form("backup_dir_custom") or form("backup_dir") or "").strip()
        if path and not path.startswith("/"):
            flash("Use a full folder path that starts with /, as seen inside the app's container.", "err")
            return redirect(url_for("settings_page") + "#backup")
        problem = backups.check(path) if path and path != str(backups.default_folder()) else None
        if problem:
            flash("Backup folder not saved: " + problem, "err")
            return redirect(url_for("settings_page") + "#backup")
        hour = min(23, max(0, num("backup_hour", 2, int)))
        keep_n = min(365, max(1, num("backup_keep", 30, int)))
        for k, v in (("backup_dir", "" if path == str(backups.default_folder()) else path),
                     ("backup_hour", str(hour)), ("backup_keep", str(keep_n))):
            ex("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (k, v))
        flash(f"Backup settings saved. Nightly backups go to {backups.folder()} at {hour}:00.", "ok")
        return redirect(url_for("settings_page") + "#backup")

    # --------------------------------------------------------------- clients
    @app.route("/clients")
    def clients():
        rows = q("""SELECT c.*, (SELECT COUNT(*) FROM projects p WHERE p.client_id = c.id) AS nprojects,
                           (SELECT COUNT(*) FROM contacts t WHERE t.client_id = c.id) AS ncontacts
                    FROM clients c ORDER BY c.name""")
        return render_template("clients.html", clients=rows)

    def _save_client(cid=None):
        vals = (form("number"), form("name", ""), form("address"), num("invoice_day", cast=int),
                num("due_days", 14, int), form("payment_terms"), form("notes"), form("invoice_email"))
        if not vals[1]:
            flash("Client name is required.", "err")
            return None
        if cid:
            ex("""UPDATE clients SET number=?, name=?, address=?, invoice_day=?, due_days=?, payment_terms=?, notes=?,
                  invoice_email=? WHERE id=?""", (*vals, cid))
            return cid
        return ex("""INSERT INTO clients(number, name, address, invoice_day, due_days, payment_terms, notes, invoice_email)
                     VALUES (?,?,?,?,?,?,?,?)""", vals)

    @app.route("/clients/new", methods=["GET", "POST"])
    def client_new():
        if request.method == "POST":
            cid = _save_client()
            if cid:
                flash("Client added.", "ok")
                return redirect(url_for("client_view", cid=cid))
        nxt = q("SELECT COUNT(*) AS n FROM clients", one=True)["n"] + 1
        return render_template("client_form.html", c=None, suggested_number=f"C{nxt:03d}")

    @app.route("/clients/<int:cid>", methods=["GET", "POST"])
    def client_view(cid):
        c = get_or_404("SELECT * FROM clients WHERE id = ?", cid)
        if request.method == "POST":
            if _save_client(cid):
                flash("Client saved.", "ok")
            return redirect(url_for("client_view", cid=cid))
        contacts = []
        for t in q("SELECT * FROM contacts WHERE client_id = ? ORDER BY name", (cid,)):
            contacts.append({"c": t,
                             "phones": q("SELECT * FROM contact_phones WHERE contact_id = ?", (t["id"],)),
                             "emails": q("SELECT * FROM contact_emails WHERE contact_id = ? ORDER BY is_primary DESC",
                                         (t["id"],))})
        projects = q("SELECT * FROM projects p WHERE client_id = ?" + no_test() + " ORDER BY name", (cid,))
        return render_template("client_view.html", c=c, contacts=contacts, projects=projects)

    @app.route("/clients/<int:cid>/delete", methods=["POST"])
    def client_delete(cid):
        ex("DELETE FROM clients WHERE id = ?", (cid,))
        flash("Client deleted. Its projects were kept without a client.", "ok")
        return redirect(url_for("clients"))

    def _save_contact(client_id, contact_id=None):
        vals = (form("name", ""), form("title"), form("address"), 1 if request.form.get("receive_invoices") else 0,
                form("invoice_email"), form("notes"))
        if not vals[0]:
            flash("Contact name is required.", "err")
            return None
        db = get_db()
        if contact_id:
            db.execute("""UPDATE contacts SET name=?, title=?, address=?, receive_invoices=?, invoice_email=?, notes=?
                          WHERE id=?""", (*vals, contact_id))
        else:
            contact_id = db.execute("""INSERT INTO contacts(client_id, name, title, address, receive_invoices,
                                       invoice_email, notes) VALUES (?,?,?,?,?,?,?)""", (client_id, *vals)).lastrowid
        db.execute("DELETE FROM contact_phones WHERE contact_id = ?", (contact_id,))
        for number, ptype in zip(request.form.getlist("phone"), request.form.getlist("phone_type")):
            if number.strip():
                db.execute("INSERT INTO contact_phones(contact_id, number, type) VALUES (?,?,?)",
                           (contact_id, format_phone(number), ptype if ptype in PHONE_TYPES else "other"))
        db.execute("DELETE FROM contact_emails WHERE contact_id = ?", (contact_id,))
        primary = request.form.get("primary_email", "0")
        emails = request.form.getlist("email")
        kept = [(i, e.strip()) for i, e in enumerate(emails) if e.strip()]
        has_primary = any(str(i) == primary for i, _ in kept)
        for n, (i, e) in enumerate(kept):
            is_primary = (str(i) == primary) if has_primary else n == 0
            db.execute("INSERT INTO contact_emails(contact_id, email, is_primary) VALUES (?,?,?)",
                       (contact_id, e, 1 if is_primary else 0))
        if vals[3] and not vals[4] and kept:
            prim = [e for i, e in kept if str(i) == primary] or [kept[0][1]]
            db.execute("UPDATE contacts SET invoice_email = ? WHERE id = ?", (prim[0], contact_id))
        db.commit()
        return contact_id

    @app.route("/clients/<int:cid>/contacts/new", methods=["GET", "POST"])
    def contact_new(cid):
        c = get_or_404("SELECT * FROM clients WHERE id = ?", cid)
        if request.method == "POST":
            if _save_contact(cid):
                flash("Contact added.", "ok")
                return redirect(url_for("client_view", cid=cid))
        return render_template("contact_form.html", client=c, t=None, phones=[], emails=[])

    @app.route("/contacts/<int:tid>", methods=["GET", "POST"])
    def contact_edit(tid):
        t = get_or_404("SELECT * FROM contacts WHERE id = ?", tid)
        c = q("SELECT * FROM clients WHERE id = ?", (t["client_id"],), one=True)
        if request.method == "POST":
            if _save_contact(t["client_id"], tid):
                flash("Contact saved.", "ok")
                return redirect(url_for("client_view", cid=t["client_id"]))
        return render_template("contact_form.html", client=c, t=t,
                               phones=q("SELECT * FROM contact_phones WHERE contact_id = ?", (tid,)),
                               emails=q("SELECT * FROM contact_emails WHERE contact_id = ? ORDER BY is_primary DESC",
                                        (tid,)))

    @app.route("/contacts/<int:tid>/delete", methods=["POST"])
    def contact_delete(tid):
        t = get_or_404("SELECT * FROM contacts WHERE id = ?", tid)
        ex("DELETE FROM contacts WHERE id = ?", (tid,))
        flash("Contact deleted.", "ok")
        return redirect(url_for("client_view", cid=t["client_id"]))

    # -------------------------------------------------------------- projects
    @app.route("/projects")
    def projects():
        rows = q("""SELECT p.*, c.name AS client_name,
                      (SELECT COALESCE(SUM(e.seconds),0) FROM time_entries e JOIN tasks k ON k.id=e.task_id
                       WHERE k.project_id = p.id AND e.invoice_id IS NULL AND e.imported_state IS NULL) AS unbilled
                    FROM projects p LEFT JOIN clients c ON c.id = p.client_id WHERE 1=1""" + no_test() + """
                    ORDER BY CASE p.status WHEN 'open' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, p.is_test, p.name""")
        return render_template("projects.html", projects=rows)

    def _save_project(pid=None):
        cycle = form("billing_cycle", "monthly")
        if cycle not in invoicing.CYCLES:
            cycle = "monthly"
        next_bill = form("next_billing_date")
        client_id = num("client_id", cast=int)
        if not next_bill and cycle != "adhoc" and client_id:
            c = q("SELECT invoice_day FROM clients WHERE id = ?", (client_id,), one=True)
            if c and c["invoice_day"]:
                next_bill = next_day_of_month(c["invoice_day"], today() + timedelta(days=1)).isoformat()
        vals = (client_id, form("name", ""), form("start_date"), form("end_date"), cycle, next_bill,
                num("hourly_rate", 0.0), num("fixed_fee"), num("start_invoice_number", 1, int),
                (form("status", "open") if form("status", "open") in ("open", "paused", "closed") else "open"), 1 if request.form.get("is_test") else 0, form("notes"),
                form("color") if form("color") in dict(PROJECT_COLORS) else None)
        if not vals[1]:
            flash("Project name is required.", "err")
            return None
        if pid and invoicing.rate_history(pid):
            # with rate changes on file, the rate is managed by the dated list, not this field
            vals = (*vals[:6], invoicing.rate_for(pid, today()), *vals[7:])
        if pid:
            ex("""UPDATE projects SET client_id=?, name=?, start_date=?, end_date=?, billing_cycle=?, next_billing_date=?,
                  hourly_rate=?, fixed_fee=?, start_invoice_number=?, status=?, is_test=?, notes=?, color=? WHERE id=?""",
               (*vals, pid))
            return pid
        return ex("""INSERT INTO projects(client_id, name, start_date, end_date, billing_cycle, next_billing_date,
                     hourly_rate, fixed_fee, start_invoice_number, status, is_test, notes, color)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", vals)

    @app.route("/projects/new", methods=["GET", "POST"])
    def project_new():
        if request.method == "POST":
            pid = _save_project()
            if pid:
                flash("Project created.", "ok")
                return redirect(url_for("project_view", pid=pid))
        return render_template("project_form.html", p=None, clients=q("SELECT * FROM clients ORDER BY name"),
                               today=today().isoformat())

    @app.route("/projects/<int:pid>/rates", methods=["POST"])
    def project_rate_add(pid):
        get_or_404("SELECT id FROM projects WHERE id = ?", pid)
        rate, start = num("rate"), parse_date(form("start"))
        if rate is None or not start:
            flash("Enter the new rate and the date it starts.", "err")
        else:
            invoicing.add_rate_change(pid, rate, start.isoformat())
            flash(f"New rate {money(rate)}/hr for work from {long_date(start)} on. Earlier work keeps its rate.", "ok")
        return redirect(url_for("project_view", pid=pid, tab="settings"))

    @app.route("/projects/<int:pid>/rates/<int:rid>/delete", methods=["POST"])
    def project_rate_delete(pid, rid):
        ex("DELETE FROM project_rates WHERE id = ? AND project_id = ? AND effective_from != ?",
           (rid, pid, invoicing.BASE_DATE))
        if q("SELECT COUNT(*) FROM project_rates WHERE project_id = ?", (pid,), one=True)[0] <= 1:
            ex("DELETE FROM project_rates WHERE project_id = ?", (pid,))  # only the starting rate is left
        invoicing.sync_current_rates()
        flash("Rate change removed.", "ok")
        return redirect(url_for("project_view", pid=pid, tab="settings"))

    @app.route("/projects/<int:pid>")
    def project_view(pid):
        p = get_or_404("""SELECT p.*, c.name AS client_name FROM projects p LEFT JOIN clients c ON c.id = p.client_id
                          WHERE p.id = ?""", pid)
        tab = request.args.get("tab", "board")
        expenses = q("""SELECT x.*, i.number AS invoice_number, i.status AS invoice_status FROM expenses x
                        LEFT JOIN invoices i ON i.id = x.invoice_id WHERE x.project_id = ? ORDER BY expense_date DESC""",
                     (pid,))
        invoices = q("SELECT * FROM invoices WHERE project_id = ? ORDER BY invoice_date DESC, id DESC", (pid,))
        inv_totals = {i["id"]: invoicing.totals(i["id"])["total"] for i in invoices}
        state = "unbilled" if request.args.get("hide_billed") == "1" else request.args.get("state", "all")
        entries = tasks = check = None
        if tab == "entries":
            check = entry_check(project_id=pid)
            sql, args = _entry_sql({"project_id": pid, "state": state})
            entries = q(sql, args)
        if tab == "tasks":
            tasks = task_rows(pid, request.args.get("hide_done") == "1")
        files = attachments.for_("project_id", pid) if tab == "files" else []
        return render_template("project_view.html", p=p, tab=tab, board=board_tasks(pid), expenses=expenses, files=files,
                               entries=entries, tasks=tasks, state=state, check=check,
                               invoices=invoices, inv_totals=inv_totals,
                               clients=q("SELECT * FROM clients ORDER BY name"),
                               next_number=invoicing.next_invoice_number(pid), today=today().isoformat(),
                               rates=invoicing.rate_history(pid), base_date=invoicing.BASE_DATE)

    @app.route("/projects/<int:pid>/edit", methods=["POST"])
    def project_edit(pid):
        if _save_project(pid):
            flash("Project saved.", "ok")
        return redirect(url_for("project_view", pid=pid, tab=request.form.get("tab", "settings")))

    @app.route("/projects/<int:pid>/notes", methods=["POST"])
    def project_notes(pid):
        ex("UPDATE projects SET notes = ? WHERE id = ?", (form("notes"), pid))
        flash("Notes saved.", "ok")
        return redirect(url_for("project_view", pid=pid, tab="notes"))

    @app.route("/projects/<int:pid>/delete", methods=["POST"])
    def project_delete(pid):
        if q("SELECT 1 FROM invoices WHERE project_id = ? AND status != 'cancelled'", (pid,), one=True):
            flash("This project has invoices. Close it instead, or delete its invoices first.", "err")
            return redirect(url_for("project_view", pid=pid, tab="settings"))
        ex("DELETE FROM projects WHERE id = ?", (pid,))
        flash("Project deleted.", "ok")
        return redirect(url_for("projects"))

    # -------------------------------------------------------------- expenses
    RECEIPT_TYPES = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"}

    def _billable_flag(default):
        # the forms send billable_shown with the checkbox, so a missing checkbox means "not billable"
        if not form("billable_shown"):
            return default
        return 1 if form("billable") else 0

    def _save_receipt(xid):
        f = request.files.get("receipt")
        if not f or not f.filename:
            return
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in RECEIPT_TYPES:
            flash("Receipts must be a PDF or an image.", "err")
            return
        folder = data_dir() / "receipts"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"expense-{xid}-{secrets.token_hex(4)}{ext}"
        f.save(folder / name)
        old = q("SELECT receipt_file FROM expenses WHERE id = ?", (xid,), one=True)["receipt_file"]
        if old and (folder / old).exists():
            (folder / old).unlink()
        ex("UPDATE expenses SET receipt_file = ? WHERE id = ?", (name, xid))

    def _upload(**owner):
        n = 0
        for f in request.files.getlist("files"):
            if f and f.filename:
                attachments.save(f, f.filename, **owner)
                n += 1
        flash(f"{n} file{'s' if n != 1 else ''} uploaded." if n else "Choose a file to upload.", "ok" if n else "err")

    @app.route("/projects/<int:pid>/files", methods=["POST"])
    def project_files(pid):
        get_or_404("SELECT id FROM projects WHERE id = ?", pid)
        _upload(project_id=pid)
        return back(url_for("project_view", pid=pid, tab="files"))

    @app.route("/tasks/<int:tid>/files", methods=["POST"])
    def task_files(tid):
        get_or_404("SELECT id FROM tasks WHERE id = ?", tid)
        _upload(task_id=tid)
        return back(url_for("task_view", tid=tid))

    @app.route("/invoices/<int:iid>/files", methods=["POST"])
    def invoice_files(iid):
        get_or_404("SELECT id FROM invoices WHERE id = ?", iid)
        _upload(invoice_id=iid)
        return back(url_for("invoice_view", iid=iid))

    @app.route("/files/<int:fid>")
    def file_get(fid):
        from flask import send_from_directory
        a = get_or_404("SELECT * FROM attachments WHERE id = ?", fid)
        ext = os.path.splitext(a["filename"])[1].lower()
        inline = ext in attachments.INLINE_TYPES and not request.args.get("download")
        return send_from_directory(attachments.folder(), a["stored"], as_attachment=not inline,
                                   download_name=a["filename"])

    @app.route("/files/<int:fid>/delete", methods=["POST"])
    def file_delete(fid):
        a = attachments.delete(fid)
        if not a:
            abort(404)
        flash(f"Deleted {a['filename']}.", "ok")
        if a["task_id"]:
            return back(url_for("task_view", tid=a["task_id"]))
        if a["invoice_id"]:
            return back(url_for("invoice_view", iid=a["invoice_id"]))
        return back(url_for("project_view", pid=a["project_id"], tab="files"))

    @app.route("/receipts/<int:xid>")
    def receipt(xid):
        from flask import send_from_directory
        x = get_or_404("SELECT receipt_file FROM expenses WHERE id = ?", xid)
        if not x["receipt_file"]:
            abort(404)
        return send_from_directory(data_dir() / "receipts", x["receipt_file"])

    @app.route("/projects/<int:pid>/expenses", methods=["POST"])
    def expense_add(pid):
        if not form("name") or num("amount") is None:
            flash("Expense needs a name and an amount.", "err")
        else:
            xid = ex("INSERT INTO expenses(project_id, expense_date, name, description, amount, category, billable) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (pid, form("expense_date", today().isoformat()), form("name"), form("description"), num("amount"),
                      form("category") if form("category") in EXPENSE_CATEGORIES else None, _billable_flag(1)))
            _save_receipt(xid)
            flash("Expense added.", "ok")
        return redirect(url_for("project_view", pid=pid, tab="expenses"))

    @app.route("/expenses/<int:xid>", methods=["POST"])
    def expense_edit(xid):
        x = get_or_404("SELECT * FROM expenses WHERE id = ?", xid)
        if request.form.get("delete"):
            ex("DELETE FROM expenses WHERE id = ?", (xid,))
            flash("Expense deleted.", "ok")
        else:
            billable = x["billable"] if x["invoice_id"] else _billable_flag(x["billable"])  # billed ones stay billable
            ex("UPDATE expenses SET expense_date=?, name=?, description=?, amount=?, category=?, billable=? WHERE id=?",
               (form("expense_date", x["expense_date"]), form("name", x["name"]), form("description"),
                num("amount", x["amount"]), form("category") if form("category") in EXPENSE_CATEGORIES else None,
                billable, xid))
            _save_receipt(xid)
            flash("Expense saved.", "ok")
        return redirect(url_for("project_view", pid=x["project_id"], tab="expenses"))

    # ----------------------------------------------------------------- tasks
    @app.route("/projects/<int:pid>/tasks", methods=["POST"])
    def task_add(pid):
        if not form("name"):
            flash("Task name is required.", "err")
        else:
            status = form("status", "planned")
            pos = q("SELECT COALESCE(MAX(position), 0) + 1 AS n FROM tasks WHERE project_id = ?", (pid,), one=True)["n"]
            ex("""INSERT INTO tasks(project_id, name, description, start_date, end_date, status, position)
                  VALUES (?,?,?,?,?,?,?)""",
               (pid, form("name"), form("description"), form("start_date", today().isoformat()), form("end_date"),
                status, pos))
        return back(url_for("project_view", pid=pid))

    @app.route("/tasks/<int:tid>", methods=["GET", "POST"])
    def task_view(tid):
        t = get_or_404("""SELECT k.*, p.name AS project_name, p.hourly_rate FROM tasks k
                          JOIN projects p ON p.id = k.project_id WHERE k.id = ?""", tid)
        if request.method == "POST":
            status = form("status", t["status"])
            kind = form("recur_type", "")
            kind = kind if kind in recurrence.KINDS else ""
            ex("""UPDATE tasks SET name=?, description=?, start_date=?, end_date=?, status=?, notes=?, billable=?,
                  recur_type=?, recur_weekday=?, recur_monthday=?, recur_interval=?, recur_start=? WHERE id=?""",
               (form("name", t["name"]), form("description"), form("start_date"), form("end_date"),
                status if status in dict(TASK_STATUSES) else t["status"], form("notes"),
                1 if request.form.get("billable") else 0, kind or None,
                num("recur_weekday", 0, int) if kind == "weekly" else None,
                min(31, max(1, num("recur_monthday", 1, int))) if kind == "monthly" else None,
                max(1, num("recur_interval", 7, int)) if kind == "interval" else None,
                form("recur_start", today().isoformat()) if kind == "interval" else None, tid))
            recurrence.refresh(tid)
            flash("Task saved.", "ok")
            return redirect(url_for("task_view", tid=tid))
        entries = q("""SELECT e.*, i.number AS invoice_number, i.status AS invoice_status FROM time_entries e
                       LEFT JOIN invoices i ON i.id = e.invoice_id WHERE e.task_id = ?
                       ORDER BY e.entry_date DESC, e.start_time DESC""", (tid,))
        tm = next((x for x in timers.active_timers() if x["task_id"] == tid), None)
        return render_template("task_view.html", t=t, entries=entries, check=entry_check(task_id=tid), timer=tm, files=attachments.for_("task_id", tid),
                               total=sum(e["seconds"] for e in entries), today=today().isoformat())

    @app.route("/tasks/<int:tid>/delete", methods=["POST"])
    def task_delete(tid):
        t = get_or_404("SELECT * FROM tasks WHERE id = ?", tid)
        if q("SELECT 1 FROM time_entries WHERE task_id = ? AND invoice_id IS NOT NULL", (tid,), one=True):
            flash("This task has invoiced time, so it can't be deleted. Mark it completed instead.", "err")
            return redirect(url_for("task_view", tid=tid))
        ex("DELETE FROM tasks WHERE id = ?", (tid,))
        flash("Task deleted.", "ok")
        return redirect(url_for("project_view", pid=t["project_id"]))

    @app.route("/tasks/<int:tid>/note", methods=["POST"])
    def task_note(tid):
        get_or_404("SELECT id FROM tasks WHERE id = ?", tid)
        data = request.get_json(silent=True) or {}
        notes = (data.get("notes") or "").strip() or None
        ex("UPDATE tasks SET notes = ? WHERE id = ?", (notes, tid))
        return jsonify(ok=True, notes=notes or "")

    @app.route("/tasks/<int:tid>/move", methods=["POST"])
    def task_move(tid):
        data = request.get_json(silent=True) or {}
        status = data.get("status")
        order = data.get("order") or []
        if status not in dict(TASK_STATUSES):
            abort(400)
        db = get_db()
        db.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
        for i, task_id in enumerate(order):
            db.execute("UPDATE tasks SET position = ? WHERE id = ?", (i, int(task_id)))
        db.commit()
        return jsonify(ok=True)

    # ---------------------------------------------------------------- timers
    @app.route("/timer/<int:tid>/<action>", methods=["POST"])
    def timer_action(tid, action):
        get_or_404("SELECT id FROM tasks WHERE id = ?", tid)
        entry_id = None
        if action == "start":
            timers.start(tid)
        elif action == "pause":
            timers.pause(tid)
        elif action == "stop":
            entry_id = timers.stop(tid)
            if not request.is_json:
                flash("Timer stopped and time saved." if entry_id else "Timer stopped (no time recorded).", "ok")
        elif action == "discard":
            timers.discard(tid)
        elif action == "adjust":
            mins = request.values.get("minutes", type=int) or 0
            if mins in (-60, -30, -15, 15, 30, 60):
                timers.adjust(tid, mins)
        else:
            abort(400)
        if request.is_json or request.headers.get("X-Requested-With") == "fetch":
            return jsonify(timers=timers.active_timers(), entry_id=entry_id)
        return back(url_for("task_view", tid=tid))

    @app.route("/api/timers")
    def api_timers():
        return jsonify(timers=timers.active_timers())

    # --------------------------------------------------------- time entries
    def _entry_sql(f):
        sql = """SELECT e.*, k.name AS task_name, k.project_id, p.name AS project_name, p.hourly_rate, p.is_test,
                        c.name AS client_name, c.number AS client_number, c.id AS client_id,
                        i.number AS invoice_number, i.status AS invoice_status
                 FROM time_entries e JOIN tasks k ON k.id = e.task_id JOIN projects p ON p.id = k.project_id
                 LEFT JOIN clients c ON c.id = p.client_id LEFT JOIN invoices i ON i.id = e.invoice_id WHERE 1=1"""
        sql += "" if f.get("project_id") else no_test()  # a test project picked on purpose still shows
        args = []
        if f.get("date_from"):
            sql += " AND e.entry_date >= ?"
            args.append(f["date_from"])
        if f.get("date_to"):
            sql += " AND e.entry_date <= ?"
            args.append(f["date_to"])
        if f.get("client_id"):
            sql += " AND p.client_id = ?"
            args.append(f["client_id"])
        if f.get("project_id"):
            sql += " AND k.project_id = ?"
            args.append(f["project_id"])
        if f.get("task"):
            sql += " AND k.name LIKE ?"
            args.append(f"%{f['task']}%")
        state = f.get("state")
        if state == "unbilled":
            sql += " AND e.invoice_id IS NULL AND e.imported_state IS NULL"
        elif state == "billed":
            sql += " AND ((e.invoice_id IS NOT NULL AND i.status != 'paid') OR (e.invoice_id IS NULL AND e.imported_state = 'billed'))"
        elif state == "paid":
            sql += " AND (i.status = 'paid' OR (e.invoice_id IS NULL AND e.imported_state = 'paid'))"
        return sql + " ORDER BY e.entry_date DESC, e.start_time DESC", args

    def _entry_filters():
        a = request.args
        period = a.get("period", "month")
        f = {"period": period, "client_id": a.get("client_id", type=int), "project_id": a.get("project_id", type=int),
             "task": a.get("task", "").strip(), "state": a.get("state", "all"), "month": a.get("month") or today().strftime("%Y-%m")}
        if period == "month":
            y, m = map(int, f["month"].split("-"))
            first, last = month_bounds(y, m)
            f["date_from"], f["date_to"] = first.isoformat(), last.isoformat()
        elif period == "range":
            f["date_from"], f["date_to"] = a.get("date_from") or None, a.get("date_to") or None
        else:  # all
            f["date_from"] = f["date_to"] = None
        return f

    @app.route("/entries")
    def entries():
        f = _entry_filters()
        sql, args = _entry_sql(f)
        rows = q(sql, args)
        total = sum(r["seconds"] for r in rows)
        project_ids = {r["project_id"] for r in rows}
        amount = None
        if len(project_ids) == 1 or f.get("project_id"):
            rate = rows[0]["hourly_rate"] if rows else 0
            amount = round(total / 3600 * (rate or 0), 2)
        if request.args.get("format") == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Client", "Project", "Task", "Date", "Start", "End", "Hours", "Billing state", "Invoice #"])
            for r in rows:
                w.writerow([r["client_name"], r["project_name"], r["task_name"], r["entry_date"], r["start_time"],
                            r["end_time"], hours(r["seconds"]), invoicing.billing_state(r["invoice_id"], r["invoice_status"], r["imported_state"]),
                            r["invoice_number"] or ""])
            return Response(buf.getvalue(), mimetype="text/csv",
                            headers={"Content-Disposition": "attachment; filename=time-entries.csv"})
        return render_template("entries.html", rows=rows, f=f,
                               check=entry_check(project_id=f["project_id"], client_id=f["client_id"]), total=total, amount=amount,
                               clients=q("SELECT * FROM clients ORDER BY name"), projects=project_list(),
                               tasks=q("SELECT DISTINCT k.name FROM tasks k JOIN projects p ON p.id = k.project_id WHERE 1=1"
                                       + no_test() + " ORDER BY k.name"),
                               billing_state=invoicing.billing_state)

    @app.route("/entries/overlap-ok", methods=["POST"])
    def overlap_ok():
        if form("key"):
            overlaps.accept(form("key"))
            flash("Kept both. You'll be warned again only if one of those entries changes.", "ok")
        return back(url_for("entries"))

    @app.route("/entries/bulk", methods=["POST"])
    def entries_bulk():
        ids = [int(x) for x in request.form.getlist("entry_id") if x.isdigit()]
        st = form("imported_state")
        st = st if st in ("billed", "paid") else None
        if ids:
            marks = ",".join("?" * len(ids))
            ex(f"UPDATE time_entries SET imported_state = ? WHERE id IN ({marks}) AND invoice_id IS NULL", [st, *ids])
            flash(f"Updated {len(ids)} entries.", "ok")
        else:
            flash("Tick at least one entry first.", "err")
        return back(url_for("entries"))

    @app.route("/entries/new", methods=["GET", "POST"])
    def entry_new():
        if request.method == "GET":
            return _entry_new_form(request.args.get("project_id", type=int))
        tid = num("task_id", cast=int)
        task = get_or_404("SELECT id, project_id FROM tasks WHERE id = ?", tid)
        end = form("end_time")
        if request.form.get("all_times"):  # sent by both forms that add time by hand
            try:
                end, secs = _all_times(form("start_time"), end, form("total"))
            except ValueError as err:
                flash(str(err), "err")
                return _entry_new_form(task["project_id"], request.form)
        else:
            secs = _entry_seconds()
        st = form("imported_state")
        ex("""INSERT INTO time_entries(task_id, entry_date, start_time, end_time, seconds, notes, imported_state)
              VALUES (?,?,?,?,?,?,?)""",
           (tid, form("entry_date", today().isoformat()), form("start_time"), end, secs, form("notes"),
            st if st in ("billed", "paid") else None))
        flash("Time entry added.", "ok")
        if request.form.get("popup"):  # added from its own window: refresh the list behind it and close
            return render_template("entry_saved.html")
        return back(url_for("task_view", tid=tid))

    def _all_times(start, end, total):
        """Start plus an end or a total -> (end, seconds), with the missing one worked out. ValueError says what's wrong."""
        def minutes(text):
            t = datetime.strptime(text[:5], "%H:%M")
            return t.hour * 60 + t.minute

        if not start:
            raise ValueError("Enter a start time.")
        if not end and not total:
            raise ValueError("Enter an end time or a total time.")
        try:
            first, last = minutes(start), minutes(end) if end else None
        except ValueError:
            raise ValueError("Couldn't read the start or end time.") from None
        span = (last - first) % 1440 if end else None  # an end before the start is the next day
        if total:
            try:
                mins = int(parse_hm(total) / 60 + 0.5)  # half a minute rounds up, as in app.js
            except ValueError:
                raise ValueError("Couldn't read the total time; use h:mm like 1:30.") from None
            if span is not None and span != mins:
                raise ValueError("The total time doesn't match the start and end times.")
            span = mins
        if not 0 < span < 1440:
            raise ValueError("The total time must be more than 0:00 and less than 24 hours.")
        last = (first + span) % 1440
        return f"{last // 60:02d}:{last % 60:02d}", span * 60

    def _entry_new_form(project_id, values=None):
        """Form to add time by hand. Lists tasks of open projects, plus project_id even if it's closed or a test."""
        projects = project_list(open_only=True)
        if project_id and project_id not in [p["id"] for p in projects]:
            projects = q("""SELECT p.*, c.name AS client_name FROM projects p LEFT JOIN clients c ON c.id = p.client_id
                            WHERE p.id = ?""", (project_id,)) + projects
        groups = [(p, task_rows(p["id"])) for p in projects]
        values = values or {}
        # start on the task worked on most recently
        listed = [t for p, tasks in groups for t in tasks if t["last_date"] and project_id in (None, p["id"])]
        task_id = max(listed, key=lambda t: t["last_date"])["id"] if listed else None
        if values.get("task_id"):
            task_id = int(values["task_id"])
        return render_template("entry_new.html", groups=[g for g in groups if g[1]], task_id=task_id, v=values,
                               popup=request.values.get("popup") == "1",
                               today=today().isoformat(), backurl=request.values.get("back") or url_for("entries"))

    def _entry_seconds(current=0):
        total = form("total")
        if total:
            try:
                return max(0, parse_hm(total))
            except ValueError:
                flash("Couldn't read the total time; use h:mm like 1:30.", "err")
                return current
        st, en = form("start_time"), form("end_time")
        if st and en:
            sh, sm = map(int, st.split(":")[:2])
            eh, em = map(int, en.split(":")[:2])
            d = (eh * 60 + em) - (sh * 60 + sm)
            return (d if d >= 0 else d + 24 * 60) * 60
        return current

    @app.route("/entries/<int:eid>", methods=["GET", "POST"])
    def entry_edit(eid):
        e = get_or_404("""SELECT e.*, k.name AS task_name, k.project_id, p.name AS project_name,
                                 i.number AS invoice_number, i.status AS invoice_status
                          FROM time_entries e JOIN tasks k ON k.id = e.task_id JOIN projects p ON p.id = k.project_id
                          LEFT JOIN invoices i ON i.id = e.invoice_id WHERE e.id = ?""", eid)
        if request.method == "POST":
            if request.form.get("delete"):
                ex("DELETE FROM time_entries WHERE id = ?", (eid,))
                flash("Time entry deleted.", "ok")
                return back(url_for("task_view", tid=e["task_id"]))
            if e["invoice_status"] in invoicing.OUTSTANDING + ("paid",) and not request.form.get("confirm_locked"):
                flash("This entry is on a sent or paid invoice. Tick the box to confirm you want to change it.", "err")
                return redirect(url_for("entry_edit", eid=eid, back=request.form.get("back")))
            adj = request.form.get("adjust", type=int)
            if adj in (-60, -30, -15, 15, 30, 60):
                ex("UPDATE time_entries SET seconds = MAX(0, seconds + ?) WHERE id = ?", (adj * 60, eid))
                return redirect(url_for("entry_edit", eid=eid, back=request.form.get("back")))
            task_id = num("task_id", e["task_id"], int)
            ex("""UPDATE time_entries SET task_id=?, entry_date=?, start_time=?, end_time=?, seconds=?, notes=? WHERE id=?""",
               (task_id, form("entry_date", e["entry_date"]), form("start_time"), form("end_time"),
                _entry_seconds(e["seconds"]), form("notes"), eid))
            if not e["invoice_id"] and "imported_state" in request.form:
                st = form("imported_state")
                ex("UPDATE time_entries SET imported_state = ? WHERE id = ?", (st if st in ("billed", "paid") else None, eid))
            flash("Time entry saved.", "ok")
            return back(url_for("task_view", tid=task_id))
        tasks = q("SELECT id, name FROM tasks WHERE project_id = ? ORDER BY name", (e["project_id"],))
        check = entry_check(task_id=e["task_id"])
        return render_template("entry_form.html", e=e, tasks=tasks, missing=check["missing"].get(eid),
                               overlaps=[o for o in check["overlaps"] if eid in {x["id"] for x in o["entries"]}],
                               state=invoicing.billing_state(e["invoice_id"], e["invoice_status"], e["imported_state"]))

    # -------------------------------------------------------------- invoices
    @app.route("/invoices")
    def invoices():
        a = request.args
        sql = """SELECT i.*, c.name AS client_name, c.number AS client_number, p.name AS project_name, p.is_test
                 FROM invoices i LEFT JOIN clients c ON c.id = i.client_id LEFT JOIN projects p ON p.id = i.project_id
                 WHERE 1=1""" + no_test()
        args = []
        for key, col in (("client_number", "c.number"), ("client_name", "c.name"), ("project", "p.name")):
            if a.get(key):
                sql += f" AND {col} LIKE ?"
                args.append(f"%{a[key].strip()}%")
        if a.get("status"):
            sql += " AND i.status = ?"
            args.append(a["status"])
        rows = q(sql + " ORDER BY i.invoice_date DESC, i.id DESC", args)
        tot = {r["id"]: invoicing.totals(r["id"])["total"] for r in rows}
        return render_template("invoices.html", rows=rows, tot=tot, a=a)

    @app.route("/invoices/new", methods=["GET", "POST"])
    def invoice_new():
        projects = project_list()
        pid = request.values.get("project_id", type=int) or (projects[0]["id"] if projects else None)
        if request.method == "POST" and request.form.get("preview"):
            entry_ids = [int(x) for x in request.form.getlist("entry_id")]
            expense_ids = [int(x) for x in request.form.getlist("expense_id")]
            fee = num("fixed_fee") if request.form.get("include_fee") else None
            if not entry_ids and not expense_ids and not fee:
                return Response("Pick at least one time entry, expense or fee to preview.", mimetype="text/plain")
            db = get_db()
            try:
                inv_id = invoicing.create_invoice(pid, entry_ids, expense_ids, form("invoice_date"), form("due_date"),
                                                  fixed_fee=fee, fee_label=form("fee_label") or "Fee",
                                                  number=form("number"), commit=False)
                inv, client, project, t = _invoice_bundle(inv_id)
                data = to_pdf(inv, client, project, settings(), t)
            except invoicing.IncompleteEntries as err:
                return Response(_incomplete_text(err), mimetype="text/plain")
            finally:
                db.rollback()  # a preview never saves anything
            return Response(data, mimetype="application/pdf",
                            headers={"Content-Disposition": 'inline; filename="invoice-preview.pdf"'})
        if request.method == "POST" and request.form.get("create"):
            entry_ids = [int(x) for x in request.form.getlist("entry_id")]
            expense_ids = [int(x) for x in request.form.getlist("expense_id")]
            p = q("SELECT * FROM projects WHERE id = ?", (pid,), one=True)
            fee = num("fixed_fee") if request.form.get("include_fee") else None
            if not entry_ids and not expense_ids and not fee:
                flash("Pick at least one time entry, expense or fee to invoice.", "err")
            else:
                try:
                    inv_id = invoicing.create_invoice(pid, entry_ids, expense_ids, form("invoice_date"),
                                                      form("due_date"), fixed_fee=fee,
                                                      fee_label=form("fee_label") or "Fee", number=form("number"))
                except invoicing.IncompleteEntries as err:
                    flash(f"{err} Fix the entries below or untick them, then create the invoice again.", "err")
                else:
                    flash("Invoice created. Time and expenses on it are now marked billed.", "ok")
                    return redirect(url_for("invoice_view", iid=inv_id))
        f = {"date_from": request.values.get("date_from") or None, "date_to": request.values.get("date_to") or None,
             "task_ids": [int(x) for x in request.values.getlist("task_id") if x]}

        p = q("""SELECT p.*, c.due_days, c.name AS client_name FROM projects p LEFT JOIN clients c ON c.id = p.client_id
                 WHERE p.id = ?""", (pid,), one=True) if pid else None
        tasks = q("SELECT id, name FROM tasks WHERE project_id = ? ORDER BY name", (pid,)) if pid else []
        # ignore ticked tasks that belong to another project (left over from switching project);
        # all of this project's tasks ticked means no task filter
        own = {k["id"] for k in tasks}
        f["task_ids"] = [x for x in f["task_ids"] if x in own]
        if set(f["task_ids"]) == own:
            f["task_ids"] = []
        entries = invoicing.unbilled_entries(pid, f["date_from"], f["date_to"], f["task_ids"]) if pid else []
        expenses = invoicing.unbilled_expenses(pid) if pid else []
        due = (today() + timedelta(days=(p["due_days"] if p and p["due_days"] is not None else 14))).isoformat()
        here = url_for("invoice_new", project_id=pid, date_from=f["date_from"], date_to=f["date_to"], task_id=f["task_ids"])
        # when the form comes back with a message, keep what was ticked and typed
        posted = request.form if request.method == "POST" else None
        return render_template("invoice_new.html", projects=projects, pid=pid, p=p, entries=entries, expenses=expenses,
                               check=entry_check(here, project_id=pid) if pid else None, posted=posted,
                               tasks=tasks, f=f, today=today().isoformat(), due=due,
                               rounding=settings().get("rounding_minutes") or "0", quick=_quick_ranges(),
                               rate_of=lambda d: invoicing.rate_for(pid, d, (p["hourly_rate"] if p else 0) or 0),
                               number=invoicing.next_invoice_number(pid) if pid else "")

    def _incomplete_text(err):
        return "\n".join([str(err), "", *(invoicing.entry_line(e) for e in err.entries)])

    def _quick_ranges():
        t = today()
        this_start, this_end = month_bounds(t.year, t.month)
        prev = this_start - timedelta(days=1)
        last_start, last_end = month_bounds(prev.year, prev.month)
        return [("Last month", last_start.isoformat(), last_end.isoformat(), last_start.strftime("%B")),
                ("This month", this_start.isoformat(), this_end.isoformat(), this_start.strftime("%B"))]

    def _invoice_bundle(iid):
        inv = get_or_404("SELECT * FROM invoices WHERE id = ?", iid)
        client = q("SELECT * FROM clients WHERE id = ?", (inv["client_id"],), one=True) if inv["client_id"] else None
        project = q("SELECT * FROM projects WHERE id = ?", (inv["project_id"],), one=True) if inv["project_id"] else None
        return inv, client, project, invoicing.totals(iid)

    @app.route("/invoices/<int:iid>")
    def invoice_view(iid):
        inv, client, project, t = _invoice_bundle(iid)
        entries = q("""SELECT e.*, k.name AS task_name FROM time_entries e JOIN tasks k ON k.id = e.task_id
                       WHERE e.invoice_id = ? ORDER BY e.entry_date, e.start_time""", (iid,))
        recipients = q("""SELECT * FROM contacts WHERE client_id = ? AND receive_invoices = 1""",
                       (inv["client_id"],)) if inv["client_id"] else []
        addresses = _invoice_recipients(inv, client)
        # once an invoice has gone out its entries are history, so only an unsent one is checked
        check = entry_check(invoice_id=iid) if inv["status"] == "created" else None
        return render_template("invoice_view.html", check=check, inv=inv, client=client, project=project, t=t, entries=entries,
                               recipients=recipients, addresses=addresses, my_address=mailer.config()["user"], edit=request.args.get("edit") == "1",
                               files=attachments.for_("invoice_id", iid), mail_ok=mailer.configured(),
                               emails=q("SELECT * FROM email_log WHERE invoice_id = ? ORDER BY id DESC", (iid,)),
                               today=today().isoformat())

    def _invoice_recipients(inv, client):
        rows = q("SELECT invoice_email FROM contacts WHERE client_id = ? AND receive_invoices = 1",
                 (inv["client_id"],)) if inv["client_id"] else []
        addrs = [r["invoice_email"] for r in rows if r["invoice_email"]]
        if client and client["invoice_email"]:
            addrs.insert(0, client["invoice_email"])
        return list(dict.fromkeys(addrs))

    def _fill(template, inv, client, project, t):
        me = settings()
        period = inv["period_label"] or ""
        values = {"number": inv["number"], "total": money(t["total"]), "due_date": long_date(inv["due_date"]),
                  "invoice_date": long_date(inv["invoice_date"]), "client": client["name"] if client else "",
                  "project": project["name"] if project else "", "my_name": me.get("my_name") or "",
                  "period": f" ({period})" if period else "", "period_text": period,
                  "days_overdue": str(max(0, (today() - (parse_date(inv["due_date"]) or today())).days))}
        out = template or ""
        for k, v in values.items():
            out = out.replace("{" + k + "}", str(v))
        return out

    def _attachments_for(inv, client, project, t, v):
        s = settings()
        files = []
        if v.get("attach_pdf"):
            files.append((_filename(inv, client, "pdf"), to_pdf(inv, client, project, s, t), "application/pdf"))
        if v.get("attach_xlsx"):
            files.append((_filename(inv, client, "xlsx"), to_xlsx(inv, client, project, s, t),
                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
        return files

    def _deliver(iid, v, kind):
        """Send an invoice or reminder email and log it. Raises with a friendly message on failure."""
        inv, client, project, t = _invoice_bundle(iid)
        to, cc = mailer.split_addresses(v.get("to")), mailer.split_addresses(v.get("cc"))
        bcc = [mailer.config()["user"]] if v.get("bcc_me") else []
        files = _attachments_for(inv, client, project, t, v)
        subject, body = v.get("subject") or "", v.get("body") or ""
        try:
            mailer.send(to, subject, body, cc=cc, bcc=bcc, attachments=files)
        except Exception as e:
            ex("""INSERT INTO email_log(invoice_id, to_addrs, cc_addrs, subject, body, files, ok, error, kind)
                  VALUES (?,?,?,?,?,?,0,?,?)""", (iid, ", ".join(to), ", ".join(cc), subject, body,
                                                  ", ".join(f[0] for f in files), mailer.friendly_error(e), kind))
            raise RuntimeError(mailer.friendly_error(e)) from e
        ex("""INSERT INTO email_log(invoice_id, to_addrs, cc_addrs, subject, body, files, ok, kind)
              VALUES (?,?,?,?,?,?,1,?)""", (iid, ", ".join(to), ", ".join(cc), subject, body,
                                            ", ".join(f[0] for f in files), kind))
        if kind == "invoice" and inv["status"] == "created":
            invoicing.set_status(iid, "sent")
        return to + cc

    @app.route("/invoices/<int:iid>/send", methods=["GET", "POST"])
    def invoice_send(iid):
        inv, client, project, t = _invoice_bundle(iid)
        kind = "reminder" if (request.values.get("kind") or request.values.get("reminder")) in ("reminder", "1") else "invoice"
        if request.method == "POST":
            try:
                sent_to = _deliver(iid, request.form, kind)
            except RuntimeError as e:
                flash("Not sent: " + str(e), "err")
                return render_template("invoice_send.html", inv=inv, client=client, t=t, mail_ok=mailer.configured(),
                                       sender=mailer.sender(), v=request.form, kind=kind)
            what = "Reminder for invoice" if kind == "reminder" else "Invoice"
            flash(f"{what} {inv['number']} sent to {', '.join(sent_to)}.", "ok")
            return redirect(url_for("invoice_view", iid=iid))
        return render_template("invoice_send.html", inv=inv, client=client, t=t, mail_ok=mailer.configured(),
                               sender=mailer.sender(), v=_default_email(inv, client, project, t, kind), kind=kind)

    def _default_email(inv, client, project, t, kind="invoice"):
        from .db import DEFAULT_SETTINGS
        s = settings()
        pre = "reminder" if kind == "reminder" else "email"
        body = _fill(s.get(pre + "_body") or DEFAULT_SETTINGS[pre + "_body"], inv, client, project, t)
        if (s.get("email_signature") or "").strip():
            body = body.rstrip() + "\n\n" + s["email_signature"].strip()
        return {"to": ", ".join(_invoice_recipients(inv, client)), "cc": "",
                "subject": _fill(s.get(pre + "_subject") or DEFAULT_SETTINGS[pre + "_subject"], inv, client, project, t),
                "body": body, "attach_pdf": "1", "bcc_me": "1" if s.get("email_bcc_me") == "1" else ""}

    def auto_reminders():
        """Email overdue invoices automatically when turned on in Settings. Returns the invoice numbers reminded."""
        s = settings()
        if s.get("reminder_auto") != "1" or not mailer.configured():
            return []
        try:
            after, every, most = (int(s.get("reminder_after_days") or 3), int(s.get("reminder_every_days") or 7),
                                  int(s.get("reminder_max") or 3))
        except ValueError:
            return []
        done = []
        for inv in q("""SELECT i.* FROM invoices i LEFT JOIN projects p ON p.id = i.project_id
                        WHERE i.status IN """ + invoicing.CHASE_SQL + """ AND i.due_date IS NOT NULL AND COALESCE(p.is_test, 0) = 0"""):
            due = parse_date(inv["due_date"])
            if not due or (today() - due).days < after:
                continue
            sent = q("""SELECT COUNT(*) AS n, MAX(sent_at) AS last FROM email_log
                        WHERE invoice_id = ? AND ok = 1 AND kind IN ('reminder', 'reminder-auto')""", (inv["id"],), one=True)
            if sent["n"] >= most:
                continue
            if sent["last"] and (today() - parse_date(sent["last"][:10])).days < every:
                continue
            _, client, project, t = _invoice_bundle(inv["id"])
            v = _default_email(inv, client, project, t, "reminder")
            if not v["to"]:
                alerts.add(f"reminder-no-address:{inv['id']}", f"Invoice {inv['number']}: reminder not sent",
                           f"Invoice {inv['number']} is overdue, but its client has no email address to send the "
                           "payment reminder to.")
                continue
            try:
                _deliver(inv["id"], v, "reminder-auto")
                done.append(inv["number"])
            except RuntimeError as e:
                app.logger.warning("Automatic reminder for %s failed: %s", inv["number"], e)
                alerts.add(f"reminder-failed:{inv['id']}:{today()}", f"Invoice {inv['number']}: reminder not sent",
                           f"The payment reminder for invoice {inv['number']} couldn't be emailed. {e}")
        return done
    app.auto_reminders = auto_reminders

    @app.route("/invoices/<int:iid>/send-test", methods=["POST"])
    def invoice_send_test(iid):
        """Email the invoice to yourself exactly as the client would get it. Changes nothing on the invoice."""
        inv, client, project, t = _invoice_bundle(iid)
        s = settings()
        from_screen = "subject" in request.form
        v = request.form if from_screen else _default_email(inv, client, project, t)
        me = mailer.config()["user"]
        would = mailer.split_addresses(v.get("to")) + mailer.split_addresses(v.get("cc"))
        files = []
        if v.get("attach_pdf"):
            files.append((_filename(inv, client, "pdf"), to_pdf(inv, client, project, s, t), "application/pdf"))
        if v.get("attach_xlsx"):
            files.append((_filename(inv, client, "xlsx"), to_xlsx(inv, client, project, s, t),
                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
        subject = "[Test] " + (v.get("subject") or "")
        note = ("TEST COPY, sent only to you. The real email would go to: "
                + (", ".join(would) if would else "(no addresses set for this client)") + "\n" + "-" * 40 + "\n\n")
        try:
            mailer.send([me], subject, note + (v.get("body") or ""), attachments=files)
            ex("""INSERT INTO email_log(invoice_id, to_addrs, subject, body, files, ok) VALUES (?,?,?,?,?,1)""",
               (iid, me, subject, v.get("body"), ", ".join(f[0] for f in files)))
            flash(f"Test copy sent to {me}. The invoice wasn't changed or sent to the client.", "ok")
        except Exception as e:  # noqa: BLE001 - show the reason
            flash("Test copy not sent: " + mailer.friendly_error(e), "err")
        if from_screen:
            return render_template("invoice_send.html", inv=inv, client=client, t=t, mail_ok=mailer.configured(),
                                   sender=mailer.sender(), v=request.form)
        return redirect(url_for("invoice_view", iid=iid))

    @app.route("/invoices/<int:iid>/print")
    def invoice_print(iid):
        inv, client, project, t = _invoice_bundle(iid)
        return render_template("invoice_print.html", inv=inv, client=client, project=project, t=t)

    @app.route("/invoices/<int:iid>/edit", methods=["POST"])
    def invoice_edit(iid):
        inv = get_or_404("SELECT * FROM invoices WHERE id = ?", iid)
        db = get_db()
        db.execute("UPDATE invoices SET number=?, invoice_date=?, due_date=?, period_label=?, terms=?, notes=? WHERE id=?",
                   (form("number", inv["number"]), form("invoice_date", inv["invoice_date"]), form("due_date"),
                    form("period_label"), form("terms"), form("notes"), iid))
        if "sent_date" in request.form:
            db.execute("UPDATE invoices SET sent_date = ? WHERE id = ?", (form("sent_date") or None, iid))
        ids = request.form.getlist("line_id")
        descs = request.form.getlist("line_desc")
        qtys = request.form.getlist("line_qty")
        prices = request.form.getlist("line_price")
        kinds = request.form.getlist("line_kind")
        removes = set(request.form.getlist("line_remove"))
        for i, lid in enumerate(ids):
            def fnum(v):
                v = (v or "").strip().replace("$", "").replace(",", "")
                return float(v) if v else None
            if lid and lid in removes:
                line = db.execute("SELECT * FROM invoice_lines WHERE id = ?", (lid,)).fetchone()
                if line and line["kind"] == "time":
                    db.execute("""UPDATE time_entries SET invoice_id = NULL, invoice_line_id = NULL
                                  WHERE invoice_id = ? AND invoice_line_id = ?""", (iid, lid))
                if line and line["expense_id"]:
                    db.execute("UPDATE expenses SET invoice_id = NULL WHERE id = ?", (line["expense_id"],))
                db.execute("DELETE FROM invoice_lines WHERE id = ?", (lid,))
            elif lid:
                db.execute("UPDATE invoice_lines SET description=?, qty=?, unit_price=?, position=? WHERE id=? AND invoice_id=?",
                           (descs[i], fnum(qtys[i]), fnum(prices[i]) or 0, i, lid, iid))
            elif descs[i].strip():
                db.execute("""INSERT INTO invoice_lines(invoice_id, kind, description, qty, unit_price, position)
                              VALUES (?,?,?,?,?,?)""",
                           (iid, kinds[i] if kinds[i] in ("other", "expense") else "other", descs[i].strip(),
                            fnum(qtys[i]), fnum(prices[i]) or 0, i))
        db.commit()
        flash("Invoice saved.", "ok")
        return redirect(url_for("invoice_view", iid=iid))

    @app.route("/invoices/<int:iid>/status", methods=["POST"])
    def invoice_status(iid):
        status = form("status")
        if status == "cancelled":
            flash("Invoice cancelled. Its time and expenses are unbilled again.", "ok")
        invoicing.set_status(iid, status, paid_date=form("paid_date"), paid_amount=num("paid_amount"),
                             method=form("payment_method"))
        return back(url_for("invoice_view", iid=iid))

    @app.route("/invoices/<int:iid>/delete", methods=["POST"])
    def invoice_delete(iid):
        invoicing.delete_invoice(iid)
        flash("Invoice deleted. Its time and expenses are unbilled again.", "ok")
        return redirect(url_for("invoices"))

    def _filename(inv, client, ext):
        name = (client["name"] if client else "Invoice").replace("/", "-")
        return f"Invoice {inv['number']} - {name}.{ext}"

    @app.route("/invoices/<int:iid>/xlsx")
    def invoice_xlsx(iid):
        inv, client, project, t = _invoice_bundle(iid)
        data = to_xlsx(inv, client, project, settings(), t)
        return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{_filename(inv, client, "xlsx")}"'})

    @app.route("/invoices/<int:iid>/time-detail")
    def invoice_time_detail(iid):
        """The time entries behind an invoice, to hand over if the client asks. Never attached to invoice emails."""
        inv, client, project, _ = _invoice_bundle(iid)
        groups = invoicing.time_detail(iid)
        if not groups:
            flash("There are no time entries on this invoice to list.", "err")
            return redirect(url_for("invoice_view", iid=iid))
        notes = request.args.get("notes") == "1"
        if request.args.get("format") == "xlsx":
            ext, mime = "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            data = detail_xlsx(inv, client, project, settings(), groups, notes)
        else:
            ext, mime = "pdf", "application/pdf"
            data = detail_pdf(inv, client, project, settings(), groups, notes)
        name = _filename(inv, client, ext).replace("Invoice", "Time detail", 1)
        return Response(data, mimetype=mime, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.route("/invoices/<int:iid>/pdf")
    def invoice_pdf(iid):
        inv, client, project, t = _invoice_bundle(iid)
        data = to_pdf(inv, client, project, settings(), t)
        disp = "inline" if request.args.get("inline") else "attachment"
        return Response(data, mimetype="application/pdf",
                        headers={"Content-Disposition": f'{disp}; filename="{_filename(inv, client, "pdf")}"'})

    @app.route("/reports")
    def reports():
        year = request.args.get("year", type=int) or today().year
        y = str(year)
        hours_rows = q("""SELECT c.name AS client, strftime('%m', e.entry_date) AS m, SUM(e.seconds) AS secs
                          FROM time_entries e JOIN tasks k ON k.id = e.task_id JOIN projects p ON p.id = k.project_id
                          LEFT JOIN clients c ON c.id = p.client_id
                          WHERE strftime('%Y', e.entry_date) = ? AND k.billable = 1""" + no_test() + """
                          GROUP BY client, m""", (y,))
        invs = q("""SELECT i.*, c.name AS client FROM invoices i LEFT JOIN clients c ON c.id = i.client_id
                    LEFT JOIN projects p ON p.id = i.project_id
                    WHERE i.status != 'cancelled'""" + no_test() + """
                      AND (strftime('%Y', i.invoice_date) = ? OR strftime('%Y', i.paid_date) = ?)""", (y, y))
        exps = q("""SELECT c.name AS client, strftime('%m', x.expense_date) AS m, SUM(x.amount) AS amt
                    FROM expenses x JOIN projects p ON p.id = x.project_id LEFT JOIN clients c ON c.id = p.client_id
                    WHERE strftime('%Y', x.expense_date) = ?""" + no_test() + """ GROUP BY client, m""", (y,))
        months = [date(year, m, 1).strftime("%b") for m in range(1, 13)]
        table = {}

        def row(client):
            return table.setdefault(client or "No client", {k: [0.0] * 12 for k in ("hours", "invoiced", "paid", "expenses")})
        for r in hours_rows:
            row(r["client"])["hours"][int(r["m"]) - 1] += r["secs"] / 3600
        for i in invs:
            tot = invoicing.totals(i["id"])["total"]
            if i["invoice_date"][:4] == y:
                row(i["client"])["invoiced"][int(i["invoice_date"][5:7]) - 1] += tot
            if i["status"] == "paid" and (i["paid_date"] or "")[:4] == y:
                row(i["client"])["paid"][int(i["paid_date"][5:7]) - 1] += i["paid_amount"] if i["paid_amount"] is not None else tot
        for r in exps:
            row(r["client"])["expenses"][int(r["m"]) - 1] += r["amt"]
        # time billed in a previous app counts as invoiced and paid in the month it was worked, at the project rate
        prev = q("""SELECT c.name AS client, strftime('%m', e.entry_date) AS m, SUM(e.seconds / 3600.0 * p.hourly_rate) AS amt
                    FROM time_entries e JOIN tasks k ON k.id = e.task_id JOIN projects p ON p.id = k.project_id
                    LEFT JOIN clients c ON c.id = p.client_id
                    WHERE e.invoice_id IS NULL AND e.imported_state IS NOT NULL""" + no_test() + """
                      AND strftime('%Y', e.entry_date) = ? GROUP BY client, m""", (y,))
        for r in prev:
            amt = round(r["amt"] or 0, 2)
            row(r["client"])["invoiced"][int(r["m"]) - 1] += amt
            row(r["client"])["paid"][int(r["m"]) - 1] += amt
        grand = {k: [round(sum(d[k][m] for d in table.values()), 2) for m in range(12)]
                 for k in ("hours", "invoiced", "paid", "expenses")}
        if request.args.get("format") == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Client", "Measure", *months, "Total"])
            for client, d in sorted(table.items()):
                for k, vals in d.items():
                    w.writerow([client, k, *[round(v, 2) for v in vals], round(sum(vals), 2)])
            if table:
                for k, vals in grand.items():
                    w.writerow(["All clients", k, *vals, round(sum(vals), 2)])
            return Response(buf.getvalue(), mimetype="text/csv",
                            headers={"Content-Disposition": f"attachment; filename=summary-{year}.csv"})
        client_ids = {r["name"]: r["id"] for r in q("SELECT id, name FROM clients")}
        return render_template("reports.html", year=year, months=months, table=sorted(table.items()),
                               client_ids=client_ids, grand=grand)

    # ---------------------------------------------------------------- business expenses and tax summary
    def _save_biz_receipt(bid):
        f = request.files.get("receipt")
        if not f or not f.filename:
            return
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in RECEIPT_TYPES:
            flash("Receipts must be a PDF or an image.", "err")
            return
        folder = data_dir() / "receipts"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"business-{bid}-{secrets.token_hex(4)}{ext}"
        f.save(folder / name)
        old = q("SELECT receipt_file FROM business_expenses WHERE id = ?", (bid,), one=True)["receipt_file"]
        if old and (folder / old).exists():
            (folder / old).unlink()
        ex("UPDATE business_expenses SET receipt_file = ? WHERE id = ?", (name, bid))

    def _category():
        return form("category") if form("category") in EXPENSE_CATEGORIES else None

    @app.route("/expenses", methods=["GET", "POST"])
    def business_expenses():
        year = request.args.get("year", type=int) or today().year
        if request.method == "POST":
            if not form("name") or num("amount") is None:
                flash("Expense needs a name and an amount.", "err")
            else:
                bid = ex("INSERT INTO business_expenses(expense_date, name, category, amount, notes) VALUES (?,?,?,?,?)",
                         (form("expense_date", today().isoformat()), form("name"), _category(), num("amount"), form("notes")))
                _save_biz_receipt(bid)
                flash("Expense added.", "ok")
            return redirect(url_for("business_expenses", year=year))
        rows = q("SELECT * FROM business_expenses WHERE strftime('%Y', expense_date) = ? ORDER BY expense_date DESC, id DESC",
                 (str(year),))
        return render_template("business_expenses.html", rows=rows, year=year, today=today().isoformat())

    @app.route("/expenses/business/<int:bid>", methods=["POST"])
    def business_expense_edit(bid):
        x = get_or_404("SELECT * FROM business_expenses WHERE id = ?", bid)
        if form("delete"):
            if x["receipt_file"]:
                (data_dir() / "receipts" / x["receipt_file"]).unlink(missing_ok=True)
            ex("DELETE FROM business_expenses WHERE id = ?", (bid,))
            flash("Expense deleted.", "ok")
        else:
            ex("UPDATE business_expenses SET expense_date=?, name=?, category=?, amount=?, notes=? WHERE id=?",
               (form("expense_date", x["expense_date"]), form("name", x["name"]), _category(),
                num("amount", x["amount"]), form("notes"), bid))
            _save_biz_receipt(bid)
            flash("Expense saved.", "ok")
        return redirect(url_for("business_expenses", year=x["expense_date"][:4]))

    @app.route("/expenses/business/<int:bid>/receipt")
    def business_receipt(bid):
        from flask import send_from_directory
        x = get_or_404("SELECT receipt_file FROM business_expenses WHERE id = ?", bid)
        if not x["receipt_file"]:
            abort(404)
        return send_from_directory(data_dir() / "receipts", x["receipt_file"])

    @app.route("/reports/tax")
    def tax_summary():
        year = request.args.get("year", type=int) or today().year
        y = str(year)
        # income actually received this year, by client (cash basis, by paid date)
        income = {}
        details = []
        for i in q("""SELECT i.*, c.name AS client FROM invoices i LEFT JOIN clients c ON c.id = i.client_id
                      LEFT JOIN projects p ON p.id = i.project_id
                      WHERE i.status = 'paid' AND strftime('%Y', i.paid_date) = ?""" + no_test() + """
                      ORDER BY i.paid_date""", (y,)):
            t = invoicing.totals(i["id"])
            amt = i["paid_amount"] if i["paid_amount"] is not None else t["total"]
            reimb = t.get("expense_subtotal", 0) or 0
            c = income.setdefault(i["client"] or "No client", {"amount": 0.0, "reimbursed": 0.0, "count": 0, "estimated": 0.0})
            c["amount"] += amt
            c["reimbursed"] += reimb
            c["count"] += 1
            details.append({"date": i["paid_date"], "client": i["client"] or "No client", "what": f"Invoice {i['number']}",
                            "amount": amt, "id": i["id"]})
        prev = q("""SELECT c.name AS client, SUM(e.seconds / 3600.0 * p.hourly_rate) AS amt
                    FROM time_entries e JOIN tasks k ON k.id = e.task_id JOIN projects p ON p.id = k.project_id
                    LEFT JOIN clients c ON c.id = p.client_id
                    WHERE e.invoice_id IS NULL AND e.imported_state = 'paid'""" + no_test() + """
                      AND strftime('%Y', e.entry_date) = ? GROUP BY client""", (y,))
        for r in prev:
            if r["amt"]:
                c = income.setdefault(r["client"] or "No client", {"amount": 0.0, "reimbursed": 0.0, "count": 0, "estimated": 0.0})
                c["estimated"] += round(r["amt"], 2)
                c["amount"] += round(r["amt"], 2)
        # expenses by category: business expenses plus expenses on projects (billed to clients at cost)
        cats = {}
        for r in q("SELECT COALESCE(category, '') AS cat, SUM(amount) AS amt, COUNT(*) AS n FROM business_expenses "
                   "WHERE strftime('%Y', expense_date) = ? GROUP BY cat", (y,)):
            cats.setdefault(r["cat"] or "Uncategorized", {"business": 0.0, "project": 0.0, "n": 0})
            cats[r["cat"] or "Uncategorized"]["business"] += r["amt"]
            cats[r["cat"] or "Uncategorized"]["n"] += r["n"]
        for r in q("""SELECT COALESCE(x.category, '') AS cat, x.billable, SUM(x.amount) AS amt, COUNT(*) AS n FROM expenses x
                      JOIN projects p ON p.id = x.project_id WHERE strftime('%Y', x.expense_date) = ?""" + no_test() + """
                      GROUP BY cat, x.billable""", (y,)):
            cats.setdefault(r["cat"] or "Uncategorized", {"business": 0.0, "project": 0.0, "n": 0})
            cats[r["cat"] or "Uncategorized"]["project" if r["billable"] else "business"] += r["amt"]
            cats[r["cat"] or "Uncategorized"]["n"] += r["n"]
        order = {c: n for n, c in enumerate(EXPENSE_CATEGORIES + ["Uncategorized"])}
        cats = sorted(cats.items(), key=lambda kv: order.get(kv[0], 99))
        tot_income = round(sum(c["amount"] for c in income.values()), 2)
        tot_exp = round(sum(v["business"] + v["project"] for _, v in cats), 2)
        if request.args.get("format") == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow([f"Tax summary {year}"])
            w.writerow([])
            w.writerow(["Income received (by paid date)", "Client", "Amount", "Of which previous-app estimate", "Of which reimbursed expenses"])
            for client, c in sorted(income.items()):
                w.writerow(["", client, round(c["amount"], 2), round(c["estimated"], 2), round(c["reimbursed"], 2)])
            w.writerow(["", "Total income", tot_income])
            w.writerow([])
            w.writerow(["Expenses", "Category", "Business expenses", "Billed to clients", "Total"])
            for cat, v in cats:
                w.writerow(["", cat, round(v["business"], 2), round(v["project"], 2), round(v["business"] + v["project"], 2)])
            w.writerow(["", "Total expenses", "", "", tot_exp])
            w.writerow([])
            w.writerow(["Net (income minus expenses)", "", round(tot_income - tot_exp, 2)])
            w.writerow([])
            w.writerow(["Payments", "Date", "Client", "Invoice", "Amount"])
            for d in details:
                w.writerow(["", d["date"], d["client"], d["what"], round(d["amount"], 2)])
            w.writerow([])
            w.writerow(["Expense detail", "Date", "Name", "Category", "Amount", "Where"])
            for r in q("SELECT expense_date, name, category, amount FROM business_expenses WHERE strftime('%Y', expense_date) = ? "
                       "ORDER BY expense_date", (y,)):
                w.writerow(["", r["expense_date"], r["name"], r["category"] or "Uncategorized", r["amount"], "Business"])
            for r in q("""SELECT x.expense_date, x.name, x.category, x.amount, x.billable, p.name AS project FROM expenses x
                          JOIN projects p ON p.id = x.project_id WHERE strftime('%Y', x.expense_date) = ?""" + no_test() + """
                          ORDER BY x.expense_date""", (y,)):
                w.writerow(["", r["expense_date"], r["name"], r["category"] or "Uncategorized", r["amount"],
                            r["project"] + ("" if r["billable"] else " (not billable)")])
            return Response(buf.getvalue(), mimetype="text/csv",
                            headers={"Content-Disposition": f"attachment; filename=tax-summary-{year}.csv"})
        return render_template("tax_summary.html", year=year, income=sorted(income.items()), cats=cats,
                               tot_income=tot_income, tot_exp=tot_exp, details=details)

    # ---------------------------------------------------------------- import
    def _csv_text():
        f = request.files.get("file")
        if f and f.filename:
            raw = f.read()
            for enc in ("utf-8-sig", "cp1252", "latin-1"):
                try:
                    return raw.decode(enc), f.filename
                except UnicodeDecodeError:
                    continue
        return request.form.get("csv_text", ""), request.form.get("filename", "")

    @app.route("/import", methods=["GET"])
    def import_page():
        return render_template("import.html", projects=project_list(), step=None)

    @app.route("/import/entries", methods=["POST"])
    def import_entries():
        text, filename = _csv_text()
        if not text.strip():
            flash("Choose a CSV file first.", "err")
            return redirect(url_for("import_page"))
        opts = {"fallback": num("project_id", cast=int), "use_rounded": request.form.get("duration", "rounded") == "rounded",
                "unpaid_as": request.form.get("unpaid_as", "unbilled")}
        try:
            rows = importer.read_csv(text)
        except Exception:  # noqa: BLE001 - bad file, tell the user
            flash("That file couldn't be read as CSV.", "err")
            return redirect(url_for("import_page"))
        items, summary = importer.plan_entries(rows, opts["fallback"], opts["use_rounded"], opts["unpaid_as"])
        if request.form.get("action") == "import":
            created = importer.import_entries(items)
            msg = f"Imported {summary['new']} time entries ({fmt_hm(summary['seconds'])} hours)."
            if summary["duplicate"]:
                msg += f" Skipped {summary['duplicate']} already imported."
            if created:
                msg += f" Created {len(created)} missing task(s): {', '.join(created)}."
            flash(msg, "ok")
            return redirect(url_for("entries", period="all"))
        names = {p["id"]: p["name"] for p in project_list()}
        return render_template("import.html", projects=project_list(), step="entries", text=text, filename=filename,
                               items=items[:15], summary=summary, opts=opts, names=names)

    @app.route("/import/tasks", methods=["POST"])
    def import_tasks():
        text, filename = _csv_text()
        pid = num("project_id", cast=int)
        if not text.strip() or not pid:
            flash("Choose a CSV file and the project to import into.", "err")
            return redirect(url_for("import_page"))
        items, problems = importer.plan_tasks(importer.read_csv(text), pid)
        if request.form.get("action") == "import":
            added, updated = importer.import_tasks(items, pid)
            flash(f"Tasks imported: {added} added, {updated} already there and updated.", "ok")
            return redirect(url_for("project_view", pid=pid))
        return render_template("import.html", projects=project_list(), step="tasks", text=text, filename=filename,
                               items=items, problems=problems, pid=pid)

    def _period_entries(pid, period_iso):
        """Time entries of a project in the month an old invoice covers that aren't on an invoice here yet."""
        first = parse_date(period_iso)
        last = month_bounds(first.year, first.month)[1]
        return q("""SELECT e.* FROM time_entries e JOIN tasks k ON k.id = e.task_id
                    WHERE k.project_id = ? AND e.invoice_id IS NULL AND e.entry_date BETWEEN ? AND ?""",
                 (pid, first.isoformat(), last.isoformat()))

    @app.route("/import/invoices", methods=["POST"])
    def import_invoices():
        import json
        from .invoice_import import parse_invoice
        pid = num("project_id", cast=int)
        p = q("SELECT * FROM projects WHERE id = ?", (pid,), one=True) if pid else None
        if not p:
            flash("Choose the project the invoices belong to.", "err")
            return redirect(url_for("import_page"))
        status = form("status", "paid") if form("status") in ("paid", "sent") else "paid"
        link = bool(request.form.get("link_entries"))
        if request.form.get("action") == "import":
            invs = json.loads(request.form.get("payload") or "[]")
        else:
            invs, errors = [], []
            for f in request.files.getlist("files"):
                if not f.filename:
                    continue
                try:
                    raw = f.read()
                    parsed = parse_invoice(raw, f.filename)
                    parsed["file_b64"] = base64.b64encode(raw).decode()
                    invs.append(parsed)
                except Exception as e:  # noqa: BLE001 - report the bad file and carry on
                    errors.append(f"{f.filename}: {e}")
            for e in errors:
                flash(f"Skipped {e}", "err")
            if not invs:
                return redirect(url_for("import_page"))
            invs.sort(key=lambda i: i["number"])
        existing = {r["number"] for r in q("SELECT number FROM invoices WHERE client_id IS ? OR project_id = ?",
                                            (p["client_id"], pid))}
        for inv in invs:
            inv["duplicate"] = inv["number"] in existing
            ents = _period_entries(pid, inv["period"]) if inv["period"] else []
            inv["entry_count"] = len(ents)
            inv["entry_hours"] = round(sum(e["seconds"] for e in ents) / 3600, 2)
        if request.form.get("action") != "import":
            return render_template("import.html", projects=project_list(), step="invoices", invs=invs, pid=pid,
                                   status=status, link=link, payload=json.dumps(invs), p=p)
        db = get_db()
        made = linked = 0
        for inv in invs:
            if inv["duplicate"] or not inv["invoice_date"]:
                continue
            first = parse_date(inv["period"]) if inv["period"] else None
            iid = db.execute(
                """INSERT INTO invoices(project_id, client_id, number, invoice_date, due_date, status, period_label,
                                        paid_date, paid_amount, notes)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (pid, p["client_id"], inv["number"], inv["invoice_date"], inv["due_date"], status,
                 f"Services for {first.strftime('%B %Y')}" if first else None,
                 (inv["due_date"] or inv["invoice_date"]) if status == "paid" else None,
                 inv["total"] if status == "paid" else None,
                 f"Imported from {inv['filename']}")).lastrowid
            if inv.get("file_b64"):
                attachments.save(base64.b64decode(inv["file_b64"]), inv["filename"] or f"invoice-{inv['number']}.xlsx",
                                 invoice_id=iid)
            for n, l in enumerate(inv["lines"]):
                db.execute("""INSERT INTO invoice_lines(invoice_id, kind, description, qty, unit_price, position)
                              VALUES (?, 'time', ?, ?, ?, ?)""", (iid, l["description"], l["qty"], l["unit_price"], n))
            if link and first:
                ids = [e["id"] for e in _period_entries(pid, inv["period"])]
                if ids:
                    marks = ",".join("?" * len(ids))
                    db.execute(f"UPDATE time_entries SET invoice_id = ?, imported_state = NULL WHERE id IN ({marks})",
                               [iid, *ids])
                    linked += len(ids)
            made += 1
        db.commit()
        flash(f"Imported {made} invoice(s)" + (f" and attached {linked} time entries to them." if link else "."), "ok")
        return redirect(url_for("invoices"))

    @app.route("/export/all.xlsx")
    def export_all():
        """Every table in one Excel workbook, one sheet per table."""
        from openpyxl import Workbook
        wb = Workbook()
        wb.remove(wb.active)
        for tbl in ["clients", "contacts", "contact_phones", "contact_emails", "projects", "tasks", "time_entries",
                    "expenses", "invoices", "invoice_lines"]:
            ws = wb.create_sheet(tbl)
            cur = get_db().execute(f"SELECT * FROM {tbl}")
            ws.append([d[0] for d in cur.description])
            for r in cur.fetchall():
                ws.append(list(r))
        buf = io.BytesIO()
        wb.save(buf)
        return Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"attachment; filename=timetracker-export-{today().isoformat()}.xlsx"})

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("message.html", title="Not found", text="That page or record doesn't exist."), 404

    return app
