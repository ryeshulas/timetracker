"""End-to-end tests through the web routes. Run: python -m pytest -q"""
import io
import os
from datetime import date, datetime, timedelta

import openpyxl
import pytest

from timetracker import invoicing, timers, util


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TIMETRACKER_DB", str(tmp_path / "t.db"))
    from timetracker.app import create_app
    app = create_app()
    c = app.test_client()
    c.post("/setup", data={"password": "secret123", "confirm": "secret123"})
    c.post("/settings", data={"my_name": "Test Person", "my_address1": "1 Main St", "my_address2": "Town, CA 90000",
                              "my_phone": "555-1234", "invoice_footer": "Thank you for your business!",
                              "invoice_number_width": "3", "rounding_minutes": "0"})
    c.app = app
    return c


def make_project(c, **kw):
    c.post("/clients/new", data={"number": "C001", "name": "Acme LLC", "address": "9 Road\nCity, ST", "invoice_day": "4",
                                 "due_days": "14"})
    data = {"name": "Website", "client_id": "1", "billing_cycle": "monthly", "hourly_rate": "150",
            "start_invoice_number": "10", "status": "open", "start_date": "2026-11-01"}
    data.update(kw)
    c.post("/projects/new", data=data)
    c.post("/projects/1/tasks", data={"name": "New Price Matrix"})
    c.post("/projects/1/tasks", data={"name": "Weekly Meetings"})


def test_login_required(client):
    with client.application.test_client() as anon:
        r = anon.get("/projects")
        assert r.status_code == 302 and "/login" in r.location
        assert anon.post("/login", data={"password": "wrong"}).status_code == 200
        r = anon.post("/login", data={"password": "secret123"})
        assert r.status_code == 302


def test_client_contact_phones_emails(client):
    make_project(client)
    client.post("/clients/1/contacts/new", data={
        "name": "Jane", "title": "CFO", "phone": ["555-1", "555-2"], "phone_type": ["business", "mobile"],
        "email": ["a@x.com", "b@x.com"], "primary_email": "1", "receive_invoices": "on"})
    with client.app.app_context():
        from timetracker.db import q
        assert [p["type"] for p in q("SELECT * FROM contact_phones")] == ["business", "mobile"]
        em = {e["email"]: e["is_primary"] for e in q("SELECT * FROM contact_emails")}
        assert em == {"a@x.com": 0, "b@x.com": 1}
        assert q("SELECT invoice_email FROM contacts", one=True)[0] == "b@x.com"
    assert b"Jane" in client.get("/clients/1").data


def test_timer_flow(client, monkeypatch):
    make_project(client)
    clock = {"t": datetime(2026, 12, 1, 9, 0, 0)}
    monkeypatch.setattr(timers, "now", lambda: clock["t"])
    client.post("/timer/1/start", headers={"X-Requested-With": "fetch"})
    clock["t"] += timedelta(minutes=50)
    client.post("/timer/1/pause", headers={"X-Requested-With": "fetch"})
    clock["t"] += timedelta(minutes=30)  # paused time doesn't count
    client.post("/timer/1/start", headers={"X-Requested-With": "fetch"})
    clock["t"] += timedelta(minutes=10)
    client.post("/timer/1/adjust?minutes=15", headers={"X-Requested-With": "fetch"})
    client.post("/timer/1/adjust?minutes=-30", headers={"X-Requested-With": "fetch"})
    # starting another task pauses this one
    client.post("/timer/2/start", headers={"X-Requested-With": "fetch"})
    r = client.get("/api/timers").get_json()["timers"]
    assert {t["task_id"]: t["running"] for t in r} == {1: False, 2: True}
    client.post("/timer/1/stop", headers={"X-Requested-With": "fetch"})
    with client.app.app_context():
        from timetracker.db import q
        e = q("SELECT * FROM time_entries", one=True)
        assert e["seconds"] == (50 + 10 + 15 - 30) * 60
        assert e["entry_date"] == "2026-12-01" and e["start_time"] == "09:00" and e["end_time"] == "10:30"
        assert q("SELECT status FROM tasks WHERE id = 1", one=True)[0] == "in_progress"


def test_entry_edit_and_listing(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:30"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-05", "total": "1:30"})
    client.post("/entries/1", data={"adjust": "30"})
    client.post("/entries/2", data={"task_id": "2", "entry_date": "2026-11-06", "total": "1:45"})
    r = client.get("/entries?period=month&month=2026-11&project_id=1")
    html = r.data.decode()
    assert "4:45" in html  # 3:00 + 1:45
    assert "$712.50" in html  # 4.75h * 150
    assert client.get("/entries?period=month&month=2026-11&format=csv").data.count(b"\n") == 3
    assert "Weekly" not in client.get("/entries?period=all&task=Price").data.decode().split("<tbody>")[1]


def test_new_entry_from_time_entries_page(client):
    assert b"no tasks in your open projects" in client.get("/entries/new").data
    make_project(client)
    client.post("/projects/new", data={"name": "Old job", "client_id": "1", "hourly_rate": "100", "status": "closed"})
    client.post("/projects/2/tasks", data={"name": "Wrap up"})
    assert b'data-popup="time-entry" href="/entries/new?back=' in client.get("/entries").data
    assert b'href="/entries/new?project_id=1&amp;back=' in client.get("/entries?project_id=1").data
    page = client.get("/entries/new").data
    assert b"New Price Matrix" in page and b"Weekly Meetings" in page and b"Wrap up" not in page
    assert b"Wrap up" in client.get("/entries/new?project_id=2").data

    assert b'data-popup="time-entry" href="/entries/new?project_id=1&amp;back=/%3Fproject%3D1%26view%3Dentries"' in client.get("/?project=1&view=entries").data
    assert b"/entries/new" not in client.get("/?project=1&view=board").data

    listing = "/entries?period=month&month=2026-11"
    data = {"task_id": "2", "entry_date": "2026-11-05", "start_time": "09:00", "end_time": "10:30", "notes": "Kickoff",
            "back": listing}
    r = client.post("/entries/new", data=data)
    assert r.status_code == 302 and r.location == listing
    page = client.get(listing).data
    assert b"Time entry added." in page and b"1:30" in page
    assert b'<option value="2" selected>' in client.get("/entries/new").data  # last task used is preselected

    # in its own window: no menu, and saving closes the window instead of loading the list in it
    page = client.get("/entries/new?popup=1").data
    assert b'<header class="top">' not in page and b'name="popup" value="1"' in page
    assert b'<header class="top">' in client.get("/entries/new").data
    r = client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-04", "total": "0:15", "popup": "1"})
    assert r.status_code == 200 and b"window.close()" in r.data
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-06"})  # no time yet: saved as 0:00
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-07", "total": "2:00", "imported_state": "paid"})
    with client.app.app_context():
        from timetracker.db import q
        rows = [tuple(r) for r in q("""SELECT task_id, entry_date, start_time, end_time, seconds, notes, imported_state
                                       FROM time_entries ORDER BY entry_date""")]
    assert rows == [(1, "2026-11-04", None, None, 900, None, None), (2, "2026-11-05", "09:00", "10:30", 5400, "Kickoff", None), (1, "2026-11-06", None, None, 0, None, None),
                    (1, "2026-11-07", None, None, 7200, None, "paid")]


def test_new_entry_form_needs_start_end_and_total(client):
    make_project(client)
    form = {"task_id": "2", "entry_date": "2026-11-05", "notes": "Kickoff", "all_times": "1", "popup": "1"}

    def saved():
        with client.app.app_context():
            from timetracker.db import q
            return [tuple(r) for r in q("SELECT start_time, end_time, seconds FROM time_entries ORDER BY id")]

    for times, msg in (({}, b"Enter a start time"), ({"total": "1:00"}, b"Enter a start time"),
                       ({"end_time": "10:00"}, b"Enter a start time"),
                       ({"start_time": "09:00"}, b"Enter an end time or a total time"),
                       ({"start_time": "09:00", "total": "abc"}, b"read the total time"),
                       ({"start_time": "09:00", "total": "0:00"}, b"more than 0:00"),
                       ({"start_time": "09:00", "end_time": "09:00"}, b"more than 0:00"),
                       ({"start_time": "09:00", "total": "24:00"}, b"less than 24 hours"),
                       ({"start_time": "09:00", "end_time": "10:00", "total": "2:00"}, b"match")):
        page = client.post("/entries/new", data={**form, **times}).data
        assert msg in page and b'value="Kickoff"' in page and b'name="popup" value="1"' in page, times
        assert b'<option value="2" selected>' in page
    assert saved() == []

    # the task page's "Add time manually" follows the same rules
    assert b'data-all-times' in client.get("/tasks/2").data and b'name="all_times" value="1"' in client.get("/tasks/2").data
    page = client.post("/entries/new", data={"task_id": "2", "all_times": "1", "total": "1:00", "back": "/tasks/2"}).data
    assert b"Enter a start time" in page and b'name="back" value="/tasks/2"' in page
    assert saved() == []

    for times in ({"start_time": "09:00", "total": "1:30"}, {"start_time": "09:00", "end_time": "10:30"},
                  {"start_time": "09:00", "end_time": "10:30", "total": "1:30"}, {"start_time": "23:30", "total": "1.5"},
                  {"start_time": "09:00", "end_time": "09:05", "total": "0.075"}):
        assert b"window.close()" in client.post("/entries/new", data={**form, **times}).data
    assert saved() == [("09:00", "10:30", 5400)] * 3 + [("23:30", "01:00", 5400), ("09:00", "09:05", 300)]


def test_invoice_on_demand_matches_sample_math(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "14:30", "total": "5:30"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-04", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-11", "start_time": "09:00", "end_time": "09:30", "total": "0:30"})
    client.post("/projects/1/expenses", data={"expense_date": "2026-11-10", "name": "Software", "amount": "49.99"})
    r = client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1", "2", "3"],
                                           "expense_id": ["1"], "invoice_date": "2026-12-04", "due_date": "",
                                           "number": ""})
    assert r.status_code == 302
    with client.app.app_context():
        from timetracker.db import q
        inv = q("SELECT * FROM invoices", one=True)
        assert inv["number"] == "010" and inv["due_date"] == "2026-12-18"
        t = invoicing.totals(inv["id"])
        assert [(l["description"], l["qty"]) for l in t["work"]] == [("New Price Matrix", 5.5), ("Weekly Meetings", 1.5)]
        assert t["subtotal"] == 1050.0 and t["expense_subtotal"] == 49.99 and t["total"] == 1099.99
        assert q("SELECT COUNT(*) FROM time_entries WHERE invoice_id IS NULL", one=True)[0] == 0
    # billing state shows billed, then paid
    assert "billed" in client.get("/entries?period=all").data.decode()
    client.post("/invoices/1/status", data={"status": "paid"})
    assert 'badge paid' in client.get("/entries?period=all").data.decode()
    # exports
    x = client.get("/invoices/1/xlsx")
    wb = openpyxl.load_workbook(io.BytesIO(x.data))
    ws = wb.active
    assert ws["F7"].value == "010" and ws["B16"].value == "New Price Matrix" and ws["D16"].value == 5.5
    assert ws["B8"].value == "Acme LLC"
    p = client.get("/invoices/1/pdf")
    assert p.data.startswith(b"%PDF")
    assert client.get("/invoices/1").status_code == 200
    assert client.get("/invoices/1/print").status_code == 200
    # next invoice number continues
    with client.app.app_context():
        assert invoicing.next_invoice_number(1) == "011"


def test_invoice_edit_cancel_delete(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1", "2"]})
    # edit: change qty on line 1, remove line 2, add a custom line
    client.post("/invoices/1/edit", data={"number": "010", "invoice_date": "2026-12-04", "due_date": "2026-12-18",
                                          "line_id": ["1", "2", ""], "line_kind": ["time", "time", "other"],
                                          "line_desc": ["Matrix", "Meetings", "Setup fee"], "line_qty": ["2.25", "1", ""],
                                          "line_price": ["150", "150", "100"], "line_remove": ["2"]})
    with client.app.app_context():
        from timetracker.db import q
        t = invoicing.totals(1)
        assert t["total"] == round(2.25 * 150 + 100, 2)
        assert q("SELECT invoice_id FROM time_entries WHERE id = 2", one=True)[0] is None
    client.post("/invoices/1/status", data={"status": "cancelled"})
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT COUNT(*) FROM time_entries WHERE invoice_id IS NULL", one=True)[0] == 2
    client.post("/invoices/1/delete")
    assert b"No invoices" in client.get("/invoices").data


def test_auto_invoice(client, monkeypatch):
    make_project(client, next_billing_date="2026-12-04", fixed_fee="")
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-20", "start_time": "09:00", "end_time": "12:00", "total": "3:00"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-12-05", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})  # after billing date
    monkeypatch.setattr(invoicing, "today", lambda: date(2026, 12, 21))
    with client.app.app_context():
        made = invoicing.run_auto_invoices()
        assert len(made) == 1
        from timetracker.db import q
        inv = q("SELECT * FROM invoices", one=True)
        assert inv["invoice_date"] == "2026-12-04" and inv["auto_generated"] == 1
        assert invoicing.totals(inv["id"])["total"] == 450.0
        assert q("SELECT next_billing_date FROM projects", one=True)[0] == "2027-01-04"
        assert invoicing.run_auto_invoices() == []


def test_dashboard_and_pages(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "2:00"})
    for url in ["/", "/?view=entries&state=unbilled", "/projects/1", "/projects/1?tab=expenses",
                "/projects/1?tab=invoices", "/projects/1?tab=notes", "/projects/1?tab=settings", "/tasks/1",
                "/entries/1", "/clients/1", "/settings", "/invoices/new?project_id=1"]:
        assert client.get(url).status_code == 200, url
    assert "November &#39;26" in client.get("/").data.decode()
    r = client.post("/tasks/1/move", json={"status": "completed", "order": [1]})
    assert r.get_json()["ok"]


def test_parse_hm():
    assert util.parse_hm("1:30") == 5400 and util.parse_hm("1.5") == 5400 and util.parse_hm("90m") == 5400


def test_rounding_merging_and_client_numbering(client):
    make_project(client)
    client.post("/settings", data={"my_name": "T", "invoice_number_width": "3", "rounding_minutes": "15"})
    client.post("/projects/1/tasks", data={"name": "new price matrix "})  # same name, different case/space
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "14:05", "total": "5:05"})
    client.post("/entries/new", data={"task_id": "3", "entry_date": "2026-11-09", "start_time": "09:00", "end_time": "09:20", "total": "0:20"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1", "2"]})
    with client.app.app_context():
        from timetracker.db import q
        t = invoicing.totals(1)
        assert [(l["description"], l["qty"]) for l in t["work"]] == [("New Price Matrix", 5.5)]  # 5:25 -> 5.5
        assert q("SELECT period_label FROM invoices", one=True)[0] == "Services for November 2026"
    # second project for the same client continues the client's sequence
    client.post("/projects/new", data={"name": "Second", "client_id": "1", "billing_cycle": "adhoc",
                                       "hourly_rate": "100", "start_invoice_number": "1"})
    with client.app.app_context():
        assert invoicing.next_invoice_number(2) == "011"


def test_payment_terms_payment_and_overdue(client):
    make_project(client)
    client.post("/clients/1", data={"number": "C001", "name": "Acme LLC", "due_days": "30",
                                    "payment_terms": "Net 30. Pay by Zelle."})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"],
                                       "invoice_date": "2026-11-01"})
    with client.app.app_context():
        from timetracker.db import q
        inv = q("SELECT * FROM invoices", one=True)
        assert inv["terms"] == "Net 30. Pay by Zelle." and inv["due_date"] == "2026-12-01"
    assert b"waiting for your review" in client.get("/").data
    client.post("/invoices/1/status", data={"status": "sent"})
    assert b"Overdue invoices" in client.get("/").data
    client.post("/invoices/1/status", data={"status": "paid", "paid_date": "2026-12-10", "paid_amount": "150",
                                            "payment_method": "Zelle"})
    with client.app.app_context():
        from timetracker.db import q
        inv = q("SELECT * FROM invoices", one=True)
        assert (inv["paid_date"], inv["paid_amount"], inv["payment_method"]) == ("2026-12-10", 150, "Zelle")
    ws = openpyxl.load_workbook(io.BytesIO(client.get("/invoices/1/xlsx").data)).active
    assert any(c.value == "Net 30. Pay by Zelle." for row in ws.iter_rows() for c in row)
    # locked entry needs confirmation
    client.post("/entries/1", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "12:00", "total": "3:00"})
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT seconds FROM time_entries", one=True)[0] == 3600
    client.post("/entries/1", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "12:00", "total": "3:00", "confirm_locked": "1"})
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT seconds FROM time_entries", one=True)[0] == 3 * 3600
    r = client.get("/reports?year=2026").data.decode()
    assert "Acme LLC" in r and "$150.00" in r


def test_non_billable_and_receipts_and_exports(client, tmp_path):
    make_project(client)
    client.post("/tasks/2", data={"name": "Weekly Meetings", "status": "planned"})  # billable unticked
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-03", "total": "1:00"})
    assert b"No unbilled time" in client.get("/invoices/new?project_id=1").data
    client.post("/projects/1/expenses", data={"expense_date": "2026-11-10", "name": "Parking", "amount": "12",
                                              "receipt": (io.BytesIO(b"%PDF-1.4 test"), "r.pdf")},
                content_type="multipart/form-data")
    assert client.get("/receipts/1").data.startswith(b"%PDF")
    assert client.get("/export/all.xlsx").status_code == 200


def test_forgotten_timer_flag(client, monkeypatch):
    make_project(client)
    clock = {"t": datetime(2026, 12, 1, 9, 0, 0)}
    monkeypatch.setattr(timers, "now", lambda: clock["t"])
    client.post("/timer/1/start", headers={"X-Requested-With": "fetch"})
    clock["t"] += timedelta(hours=9)
    assert client.get("/api/timers").get_json()["timers"][0]["long"] is True


ENTRIES_CSV = """ID,User,Project,Client,Task,Start Time,End Time,Duration (hours),Duration (formatted),Notes,Tags,Source,Billable,Paid,Created At,Updated At
3,ron,Website,"Acme LLC",New Price Matrix,2026-12-10T12:13:08.369157,2026-12-10T12:58:14.520891,1.0,01:00:00,,,auto,Yes,No,x,x
2,ron,Website,"Acme LLC",Brand New Task,2026-11-24T12:00:00,2026-11-24T12:40:00,0.75,00:45:00,a note,,auto,Yes,Yes,x,x
1,ron,Other Project,"Acme LLC",Weekly Meetings,2026-11-03T09:00:00,2026-11-03T10:00:00,1.0,01:00:00,,,manual,Yes,Yes,x,x
"""

TASKS_CSV = """ID,Name,Description,Project,Status,Priority,Tags,Assigned To,Created By,Due Date,Estimated Hours,Created At,Updated At
6,Weekly Meetings,"Multi
line",Website,done,medium,,ron,ron,,,2026-03-12 11:20:44,2026-09-01 19:43:43
7,Rebranding,,Website,todo,medium,,,ron,,,2026-03-12 13:48:28,2026-08-14 11:41:24
"""


def test_import_tasks_and_entries(client):
    make_project(client)
    up = lambda text: (io.BytesIO(text.encode()), "x.csv")
    r = client.post("/import/tasks", data={"project_id": "1", "file": up(TASKS_CSV)}, content_type="multipart/form-data")
    assert b"Rebranding" in r.data and b"already there" in r.data
    client.post("/import/tasks", data={"project_id": "1", "csv_text": TASKS_CSV, "action": "import"})
    r = client.post("/import/entries", data={"project_id": "1", "file": up(ENTRIES_CSV)}, content_type="multipart/form-data")
    assert b"Import 3 entries" in r.data and b"Other Project" in r.data
    client.post("/import/entries", data={"project_id": "1", "csv_text": ENTRIES_CSV, "action": "import",
                                         "duration": "rounded", "unpaid_as": "unbilled"})
    with client.app.app_context():
        from timetracker.db import q
        tasks = {t["name"]: t["status"] for t in q("SELECT * FROM tasks")}
        assert tasks["Weekly Meetings"] == "completed" and tasks["Rebranding"] == "planned" and "Brand New Task" in tasks
        rows = q("SELECT e.*, k.name FROM time_entries e JOIN tasks k ON k.id = e.task_id ORDER BY e.entry_date")
        assert [(r["name"], r["seconds"], r["imported_state"]) for r in rows] == [
            ("Weekly Meetings", 3600, "paid"), ("Brand New Task", 2700, "paid"), ("New Price Matrix", 3600, None)]
        assert rows[2]["start_time"] == "12:13" and rows[2]["end_time"] == "12:58"
        # only the unpaid one can be invoiced
        assert [e["id"] for e in invoicing.unbilled_entries(1)] == [rows[2]["id"]]
    # re-import skips duplicates
    r = client.post("/import/entries", data={"project_id": "1", "csv_text": ENTRIES_CSV})
    assert b"Import 0 entries" in r.data
    assert "paid" in client.get("/entries?period=all&state=paid").data.decode()
    # mark the remaining one billed elsewhere from the edit page
    client.post(f"/entries/{rows[2]['id']}", data={"task_id": str(rows[2]["task_id"]), "entry_date": "2026-12-10",
                                                   "total": "1:00", "imported_state": "billed"})
    with client.app.app_context():
        assert invoicing.unbilled_entries(1) == []


def test_migrates_old_database(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("CREATE TABLE clients (id INTEGER PRIMARY KEY, name TEXT NOT NULL);"
                       "CREATE TABLE time_entries (id INTEGER PRIMARY KEY, task_id INTEGER, entry_date TEXT, seconds INTEGER, invoice_id INTEGER);")
    conn.commit()
    conn.close()
    from timetracker.db import init_db
    init_db(db)
    conn = sqlite3.connect(db)
    assert "invoice_email" in {r[1] for r in conn.execute("PRAGMA table_info(clients)")}
    assert "imported_state" in {r[1] for r in conn.execute("PRAGMA table_info(time_entries)")}


def test_ui_changes(client):
    make_project(client)
    client.post("/clients/1", data={"number": "C001", "name": "Acme LLC", "invoice_email": "ap@acme.test"})
    client.post("/clients/1/contacts/new", data={"name": "Jo", "phone": ["555 218 4377 x 12"], "phone_type": ["business"],
                                                 "email": ["jo@acme.test"], "receive_invoices": "on"})
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT number FROM contact_phones", one=True)[0] == "(555) 218-4377 x 12"
    client.post("/projects/1/edit", data={"name": "Website", "client_id": "1", "status": "paused", "billing_cycle": "monthly"})
    assert b"badge paused" in client.get("/projects/1").data
    r = client.post("/tasks/1/note", json={"notes": "call back Tuesday"})
    assert r.get_json()["notes"] == "call back Tuesday"
    for url in ["/?view=tasks", "/?view=entries", "/?view=board", "/projects/1?tab=tasks", "/projects/1?tab=entries",
                "/import"]:
        assert client.get(url).status_code == 200, url
    assert b"call back Tuesday" in client.get("/?view=board").data
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"]})
    assert b"ap@acme.test, jo@acme.test" in client.get("/invoices/1").data


def test_bulk_mark_billed_elsewhere(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "1:00"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-04", "total": "1:00"})
    assert b'form="bulkform"' in client.get("/entries?period=all").data
    client.post("/entries/bulk", data={"entry_id": ["1"], "imported_state": "paid"})
    with client.app.app_context():
        assert [e["id"] for e in invoicing.unbilled_entries(1)] == [2]


def test_round2_invoice_screen_dashboard_reports(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "2:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-10-03", "total": "3:00"})
    client.post("/entries/bulk", data={"entry_id": ["2"], "imported_state": "billed"})
    page = client.get("/invoices/new?project_id=1").data.decode()
    assert 'href="/invoices">Cancel' in page and "checkdrop" in page and "data-month-end" in page
    dash = client.get("/").data.decode()
    assert "/invoices/new?project_id=1&date_from=2026-11-01&date_to=2026-11-30" in dash
    assert "period=month&month=2026-11&project_id=1&state=unbilled" in dash
    rep = client.get("/reports?year=2026&format=csv").data.decode()
    paid = [l for l in rep.splitlines() if ",paid," in l][0].split(",")
    assert float(paid[1 + 10]) == 450.0  # October: 3h x $150 from the previous app


def test_show_test_toggle_and_color(client):
    make_project(client, color="#16a34a")
    client.post("/projects/new", data={"name": "Practice", "billing_cycle": "adhoc", "is_test": "on", "status": "open"})
    client.post("/projects/2/tasks", data={"name": "Practice task"})
    client.post("/entries/new", data={"task_id": "3", "entry_date": "2026-11-03", "total": "1:00"})
    assert b"Practice" not in client.get("/projects").data
    assert b"Practice task" not in client.get("/entries?period=all").data
    assert b"border-color:#16a34a" in client.get("/").data
    assert b'/projects/1?tab=settings">Edit' in client.get("/projects").data
    client.post("/prefs/show-test", data={"show": "1"})
    assert b"Practice" in client.get("/projects").data
    assert b"Practice task" in client.get("/entries?period=all").data
    client.post("/prefs/show-test", data={})
    assert b"Practice" not in client.get("/").data


def test_import_old_excel_invoices(client):
    from timetracker.exports import to_xlsx
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-09-03", "total": "4:45"})
    client.post("/entries/bulk", data={"entry_id": ["1"], "imported_state": "paid"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-09-10", "total": "1:00"})
    inv = {"number": "007", "invoice_date": "2026-10-02", "due_date": "2026-10-16", "notes": None, "terms": None,
           "period_label": None}
    lines = [{"description": "Pricing Matrix", "qty": 4.75, "unit_price": 150, "kind": "time"},
             {"description": "Weekly Call", "qty": 1.0, "unit_price": 150, "kind": "time"}]
    data = to_xlsx(inv, {"name": "Acme LLC", "address": ""}, None, {"my_name": "X"},
                   {"work": lines, "expenses": [], "subtotal": 862.5, "expense_subtotal": 0, "total": 862.5})
    r = client.post("/import/invoices", data={"project_id": "1", "status": "paid", "link_entries": "1",
                                              "files": [(io.BytesIO(data), "Invoice - September.xlsx")]},
                    content_type="multipart/form-data")
    page = r.data.decode()
    assert "007" in page and "$862.50" in page and "2 entries, 5.75 h" in page
    import re as _re
    payload = _re.search(r'<textarea name="payload" hidden>(.*?)</textarea>', page, _re.S).group(1)
    import html as _html
    client.post("/import/invoices", data={"project_id": "1", "status": "paid", "link_entries": "1",
                                          "action": "import", "payload": _html.unescape(payload)})
    with client.app.app_context():
        from timetracker.db import q
        i = q("SELECT * FROM invoices", one=True)
        assert (i["number"], i["status"], i["period_label"]) == ("007", "paid", "Services for September 2026")
        assert invoicing.totals(i["id"])["total"] == 862.5
        assert q("SELECT COUNT(*) FROM time_entries WHERE invoice_id = ?", (i["id"],), one=True)[0] == 2
        assert invoicing.next_invoice_number(1) == "010"  # project starts at 10
        att = q("SELECT * FROM attachments WHERE invoice_id = ?", (i["id"],), one=True)
        assert att and att["filename"] == "Invoice - September.xlsx"
    assert client.get(f"/files/{att['id']}").data == data  # original Excel kept with the invoice
    # report counts the invoice once, not again for the previous-app entry
    rep = client.get("/reports?year=2026&format=csv").data.decode()
    paid = [l for l in rep.splitlines() if ",paid," in l][0].split(",")
    assert float(paid[-1]) == 862.5


def test_recurring_tasks_and_board(client, monkeypatch):
    from datetime import date as _d
    from timetracker import recurrence
    make_project(client)
    client.post("/tasks/2", data={"name": "Weekly Meetings", "status": "planned", "billable": "on",
                                  "recur_type": "weekly", "recur_weekday": "1"})  # Tuesdays
    with client.app.app_context():
        from timetracker.db import q
        t = q("SELECT * FROM tasks WHERE id = 2", one=True)
        nd = _d.fromisoformat(t["next_due"])
        assert nd.weekday() == 1 and t["recur_type"] == "weekly"
    assert "↻" in client.get("/projects/1").data.decode()
    # complete it, then pretend the next Tuesday arrived
    client.post("/tasks/2/move", json={"status": "completed", "order": [2]})
    monkeypatch.setattr(recurrence, "today", lambda: nd)
    with client.app.app_context():
        assert recurrence.run() == 1
        from timetracker.db import q
        t = q("SELECT * FROM tasks WHERE id = 2", one=True)
        assert t["status"] == "planned" and _d.fromisoformat(t["next_due"]) > nd
    # monthly and interval
    t = {"recur_type": "monthly", "recur_monthday": 31, "recur_weekday": None, "recur_interval": None, "recur_start": None}
    assert recurrence.next_occurrence(t, _d(2027, 2, 10)) == _d(2027, 2, 28)
    t = {"recur_type": "interval", "recur_interval": 10, "recur_start": "2026-12-01", "recur_monthday": None, "recur_weekday": None}
    assert recurrence.next_occurrence(t, _d(2026, 12, 15)) == _d(2026, 12, 21)


def test_board_hides_old_completed(client):
    make_project(client)
    client.post("/tasks/1/move", json={"status": "completed", "order": [1]})
    with client.app.app_context():
        from timetracker.db import get_db
        get_db().execute("UPDATE tasks SET completed_at = '2026-01-15' WHERE id = 1")
        get_db().commit()
    page = client.get("/projects/1").data.decode()
    assert "New Price Matrix" not in page and "1 older hidden" in page
    assert "New Price Matrix" in client.get("/projects/1?all_done=1").data.decode()
    assert b'class="btn sm edit" href="/clients/1"' in client.get("/clients").data


def test_files_filters_totals_and_preview(client):
    make_project(client)
    # files on a project and a task
    r = client.post("/projects/1/files", data={"files": [(io.BytesIO(b"%PDF-1.4 hi"), "Contract.pdf"),
                                                           (io.BytesIO(b"a,b"), "notes.csv")]},
                    content_type="multipart/form-data")
    assert r.status_code == 302
    assert b"Contract.pdf" in client.get("/projects/1?tab=files").data
    client.post("/tasks/1/files", data={"files": [(io.BytesIO(b"img"), "shot.png")]}, content_type="multipart/form-data")
    page = client.get("/tasks/1").data.decode()
    assert "shot.png" in page
    r = client.get("/files/1")
    assert r.data == b"%PDF-1.4 hi" and "inline" in r.headers.get("Content-Disposition", "inline")
    assert "attachment" in client.get("/files/2").headers["Content-Disposition"]
    client.post("/files/1/delete")
    assert b">Contract.pdf</a>" not in client.get("/projects/1?tab=files").data
    assert client.get("/files/1").status_code == 404
    # hide completed tasks / hide billed entries
    client.post("/tasks/2/move", json={"status": "completed", "order": [2]})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-04", "start_time": "09:00", "end_time": "10:00", "total": "1:00", "notes": "billedone"})
    client.post("/entries/bulk", data={"entry_id": ["2"], "imported_state": "paid"})
    page = client.get("/?project=1&view=tasks&hide_done=1").data.decode()
    assert "New Price Matrix" in page and "Weekly Meetings" not in page.split("ftabs sub")[1]
    assert "Weekly Meetings" in client.get("/?project=1&view=tasks").data.decode().split("ftabs sub")[1]
    assert 'href="/entries/2?' not in client.get("/?project=1&view=entries&hide_billed=1").data.decode()
    assert 'href="/entries/2?' in client.get("/?project=1&view=entries").data.decode()
    # the dashboard has no Hide tab, and an old bookmark of it opens the board
    old = client.get("/?project=1&view=none").data.decode()
    assert ">Hide</a>" not in old
    assert '<a class="on" href="?project=1&amp;view=board">Kanban board</a>' in old
    # monthly totals on the report
    assert "Monthly totals, all clients" in client.get("/reports?year=2026").data.decode()
    rep = client.get("/reports?year=2026&format=csv").data.decode()
    hrs = [l for l in rep.splitlines() if l.startswith("All clients,hours,")][0].split(",")
    assert float(hrs[-1]) == 3.0
    # preview a new invoice as PDF: nothing is saved
    r = client.post("/invoices/new", data={"project_id": "1", "create": "1", "preview": "1", "entry_id": ["1"],
                                           "invoice_date": "2026-12-04", "due_date": "", "number": ""})
    assert r.mimetype == "application/pdf" and r.data[:4] == b"%PDF"
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT COUNT(*) FROM invoices", one=True)[0] == 0
        assert q("SELECT COUNT(*) FROM invoice_lines", one=True)[0] == 0
        assert q("SELECT invoice_id FROM time_entries WHERE id = 1", one=True)[0] is None
    assert b"Preview PDF" in client.get("/invoices/new?project_id=1").data


class FakeSMTP:
    sent = []
    fail_login = False

    def __init__(self, host, port, timeout=None, **kw):
        self.host, self.port = host, port

    def starttls(self, context=None):
        pass

    def login(self, user, pw):
        import smtplib
        if FakeSMTP.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b"bad")
        self.user, self.pw = user, pw

    def send_message(self, msg, to_addrs=None):
        FakeSMTP.sent.append((msg, to_addrs, self.user, self.pw, self.host, self.port))

    def quit(self):
        pass


def test_send_invoice_email(client, monkeypatch):
    from timetracker import mailer
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail_login = [], False
    make_project(client)
    client.post("/clients/1", data={"number": "C001", "name": "Acme LLC", "invoice_email": "ap@acme.com",
                                         "due_days": "14", "invoice_day": "4"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"],
                                       "invoice_date": "2026-12-04", "due_date": "", "number": ""})
    # not set up: the page explains, and nothing is sent
    monkeypatch.delenv("SMTP_USER", raising=False)
    assert b"isn't set up yet" in client.get("/invoices/1/send").data
    assert b"Not set up yet" in client.get("/settings").data
    monkeypatch.setenv("SMTP_USER", "me@mycompany.com")
    monkeypatch.setenv("SMTP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setenv("SMTP_FROM_NAME", "Test Person")
    page = client.get("/invoices/1/send").data.decode()
    assert "ap@acme.com" in page and "Invoice 010 from Test Person" in page and "$300.00" in page
    r = client.post("/invoices/1/send", data={"to": "ap@acme.com; Bob <bob@acme.com>", "cc": "", "subject": "Inv 010",
                                              "body": "Hi", "attach_pdf": "1", "bcc_me": "1"})
    assert r.status_code == 302
    msg, to_addrs, user, pw, host, port = FakeSMTP.sent[-1]
    assert (user, pw, host, port) == ("me@mycompany.com", "abcdefghijklmnop", "smtp.gmail.com", 587)
    assert msg["From"] == "Test Person <me@mycompany.com>" and msg["To"] == "ap@acme.com, bob@acme.com"
    assert to_addrs == ["ap@acme.com", "bob@acme.com", "me@mycompany.com"]
    att = [p for p in msg.iter_attachments()]
    assert att[0].get_filename() == "Invoice 010 - Acme LLC.pdf" and att[0].get_content()[:4] == b"%PDF"
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT status FROM invoices WHERE id = 1", one=True)[0] == "sent"
        assert q("SELECT ok FROM email_log", one=True)[0] == 1
    assert "To ap@acme.com, bob@acme.com" in client.get("/invoices/1").data.decode()
    # a refused sign-in is shown and logged, not raised
    FakeSMTP.fail_login = True
    r = client.post("/invoices/1/send", data={"to": "ap@acme.com", "subject": "x", "body": "y", "attach_pdf": "1"})
    assert r.status_code == 200 and "app password" in r.data.decode()
    r = client.post("/settings/test-email", data={"to": ""}, follow_redirects=True)
    assert "Test email failed" in r.data.decode()
    FakeSMTP.fail_login = False
    r = client.post("/settings/test-email", data={"to": ""}, follow_redirects=True)
    assert "Test email sent to me@mycompany.com" in r.data.decode()


def test_new_invoice_ignores_tasks_from_previous_project(client):
    make_project(client)
    client.post("/projects/new", data={"name": "Sandbox", "client_id": "1", "billing_cycle": "monthly",
                                       "hourly_rate": "150", "status": "open"})
    client.post("/projects/2/tasks", data={"name": "Website Updates"})
    client.post("/entries/new", data={"task_id": "3", "entry_date": "2026-11-05", "total": "1:10"})
    # switching project re-submits the old project's ticked tasks (1 and 2)
    page = client.get("/invoices/new?project_id=2&date_from=2026-11-01&date_to=2026-11-30&task_id=1&task_id=2").data.decode()
    assert "No unbilled time matches" not in page and "Website Updates" in page
    page = client.get("/invoices/new?project_id=2&date_from=2026-12-01&date_to=2026-12-31").data.decode()
    assert "No unbilled time matches" in page


def test_send_test_copy_to_me(client, monkeypatch):
    from timetracker import mailer
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail_login = [], False
    monkeypatch.setenv("SMTP_USER", "me@mycompany.com")
    monkeypatch.setenv("SMTP_PASSWORD", "x")
    make_project(client)
    client.post("/clients/1", data={"number": "C001", "name": "Acme LLC", "invoice_email": "ap@acme.com", "due_days": "14"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-04"})
    page = client.get("/invoices/1").data.decode()
    assert "Send test to me" in page and "Email draft" not in page and "ap@acme.com" in page
    r = client.post("/invoices/1/send-test")
    assert r.status_code == 302
    msg, to_addrs = FakeSMTP.sent[-1][:2]
    assert to_addrs == ["me@mycompany.com"] and msg["Subject"].startswith("[Test] Invoice 010")
    assert "would go to: ap@acme.com" in msg.get_body(("plain",)).get_content()
    assert next(msg.iter_attachments()).get_filename().endswith(".pdf")
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT status FROM invoices WHERE id = 1", one=True)[0] == "created"
    # from the send screen, the edited text is used and the screen stays open
    r = client.post("/invoices/1/send-test", data={"to": "x@acme.com", "cc": "", "subject": "Edited", "body": "Custom",
                                                   "attach_pdf": "1"})
    assert r.status_code == 200 and "Test copy sent" in r.data.decode()
    msg = FakeSMTP.sent[-1][0]
    assert msg["Subject"] == "[Test] Edited" and "Custom" in msg.get_body(("plain",)).get_content()


def test_dashboard_shows_sent_unpaid_invoices(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-04",
                                       "due_date": "2026-12-18"})
    page = client.get("/").data.decode()
    assert "Invoiced, not paid yet" not in page  # still only created, not sent
    client.post("/invoices/1/status", data={"status": "sent"})
    page = client.get("/").data.decode()
    assert "Invoiced, not paid yet" in page and "November &#39;26" in page and "#010" in page and "$300.00" in page
    client.post("/invoices/1/status", data={"status": "paid"})
    assert "Invoiced, not paid yet" not in client.get("/").data.decode()


def _bill_email(number, amount, mid, subject=None, date="Tue, 15 Dec 2026 09:30:00 -0800", sender="Bill.com Operations <hq@bill.com>"):
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["To"], m["Date"], m["Message-ID"] = sender, "me@mycompany.com", date, mid
    m["Subject"] = subject or "Your payment from Acme LLC will be deposited today"
    m.set_content("Dear Test Person, Acme LLC has paid the invoices below.")
    m.add_alternative(f"""<html><body><p>Dear Test Person,</p><p>Acme LLC has paid the following invoices by ePayment on 12/15/2026.
      Expected delivery: 12/18/2026.</p><table><tr><th>Invoice#</th><th>Due Date</th><th>Amount Due</th><th>Amount Paid</th></tr>
      <tr><td>{number}</td><td>12/09/2026</td><td>${amount}</td><td>${amount}</td></tr></table>
      <p>Total Payment Amount: ${amount}</p></body></html>""", subtype="html")
    return m.as_bytes()


def test_billpay_matches_payment_emails(client, monkeypatch):
    from timetracker import billpay
    make_project(client)  # invoice numbers start at 010
    for d in ("2026-11-03", "2026-11-04"):
        client.post("/entries/new", data={"task_id": "1", "entry_date": d, "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-04"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["2"], "invoice_date": "2026-12-05"})
    with client.app.app_context():
        from timetracker.db import q
        # exact: number 010 and $300.00 -> paid on the email date by BILL
        assert billpay.handle_message(_bill_email("010", "300.00", "<a@bill>")) == "#010 paid"
        i = q("SELECT * FROM invoices WHERE number = '010'", one=True)
        assert (i["status"], i["paid_date"], i["paid_amount"], i["payment_method"]) == ("paid", "2026-12-15", 300.0, "BILL")
        assert billpay.handle_message(_bill_email("010", "300.00", "<a@bill>")) is None  # same email only once
        # number right, amount different (short payment) -> waits for review
        assert billpay.handle_message(_bill_email("011", "250.00", "<b@bill>")) == "needs review"
        assert q("SELECT status FROM invoices WHERE number = '011'", one=True)[0] == "sent" or \
            q("SELECT status FROM invoices WHERE number = '011'", one=True)[0] == "created"
        # '9' inside dates and amounts must not count as invoice #009
        assert not billpay._number_in("009", "Due 12/09/2026 amount $1,009.00 ref 90091")
        assert billpay._number_in("009", "Invoice# 009 paid") and billpay._number_in("009", "invoice #9.")
        # not from BILL, or not a payment -> ignored
        assert billpay.handle_message(_bill_email("011", "300.00", "<c@x>", sender="someone@else.com")) is None
        assert billpay.handle_message(_bill_email("011", "300.00", "<d@bill>", subject="Update your BILL profile")) is None
    page = client.get("/").data.decode()
    assert "BILL emails to confirm" in page and "#011" in page
    with client.app.app_context():
        from timetracker.db import q
        nid = q("SELECT id FROM payment_notices WHERE status = 'review'", one=True)[0]
        inv = q("SELECT id FROM invoices WHERE number = '011'", one=True)[0]
    client.post(f"/billpay/{nid}/confirm", data={"invoice_id": str(inv), "amount": "250"})
    with client.app.app_context():
        from timetracker.db import q
        i = q("SELECT * FROM invoices WHERE number = '011'", one=True)
        assert (i["status"], i["paid_amount"], i["payment_method"]) == ("paid", 250.0, "BILL")
    assert "BILL emails to confirm" not in client.get("/").data.decode()


def _bill_real(kind, number="010", mid=None):
    """BILL's three emails about an invoice, worded and laid out like the real ones (December 2026)."""
    from email.message import EmailMessage
    subject, plain, htm = {
        "received": (f"Acme on Security -  VyFi, LLC received your invoice #{number}",
                     "Acme on Security - VyFi, LLC received your invoice for $300.00\nWe'll let you know when payment is on the "
                     f"way.\nAmount Invoice Due date *$300.00* {number} ( https://1m7c.app.link/dFq?url=x ) *Jan 4, 2027*",
                     f"<td>$300.00</td><td><a href='https://x'>{number}</a></td><td>Jan 4, 2027</td>"),
        "initiated": ("Acme on Security -  VyFi, LLC sent you a payment arriving Dec 30",
                      "", "<p>Acme on Security - VyFi, LLC initiated a payment of</p><h1>$300.00</h1><b>Payment initiated</b>"
                      "<p>Funds verified</p><p>Payment deposited</p><p>By Wednesday, Dec 30, 2026 via Standard ACH</p>"
                      f"<p>Invoice</p><p>{number}</p><p>Memo</p><p>Inv {number}</p>"),
        "deposited": ("Your payment from Acme on Security -  VyFi, LLC will be deposited today",
                      f"You'll have money in your account today!\nMemo: Inv {number}\nDeposit date: 12/30/26\nAmount: USD 300.00",
                      f"<div>Memo: Inv {number}</div><div>Deposit date: 12/30/26</div><div>Amount:\n   USD\n   300.00</div>"),
    }[kind]
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = "BILL <account-services@inform.bill.com>", subject, mid or f"<{kind}{number}@b>"
    m["Date"] = {"received": "Tue, 22 Dec 2026", "initiated": "Mon, 28 Dec 2026", "deposited": "Wed, 30 Dec 2026"}[kind] + " 12:00:00 +0000"
    m.set_content(plain)
    m.add_alternative(f"<html><body>{htm}</body></html>", subtype="html")
    return m.as_bytes()


def test_bill_emails_move_invoice_through_received_and_payment_initiated(client):
    from timetracker import billpay
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-04",
                                       "due_date": "2026-12-05"})
    client.post("/invoices/1/status", data={"status": "sent"})

    def handle(*a, **k):
        from timetracker.db import q
        with client.app.app_context():
            r = billpay.handle_message(_bill_real(*a, **k))
            return r, dict(q("SELECT * FROM invoices WHERE id = 1", one=True))
    r, i = handle("received")
    assert r == "#010 received" and i["status"] == "received" and i["sent_date"]
    page = client.get("/").data.decode()
    assert "Overdue invoices" in page and "Invoiced, not paid yet" in page  # received is still unpaid and can be late
    r, i = handle("initiated")
    assert r == "#010 payment initiated" and i["status"] == "payment initiated" and i["paid_date"] is None
    page = client.get("/").data.decode()
    assert "Overdue invoices" not in page and "Invoiced, not paid yet" in page and "payment initiated" in page
    # an older kind of email arriving late changes nothing
    r, i = handle("received", mid="<late@b>")
    assert r is None and i["status"] == "payment initiated"
    r, i = handle("deposited")
    assert r == "#010 paid" and (i["status"], i["paid_date"], i["paid_amount"]) == ("paid", "2026-12-30", 300.0)
    assert "BILL emails to confirm" not in client.get("/").data.decode()


def test_new_statuses_by_hand_and_when_confirming(client):
    from timetracker import billpay
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-04"})
    for s, label in (("received", "Received"), ("payment initiated", "Payment Initiated")):
        client.post("/invoices/1/status", data={"status": s})
        assert f'value="{s}" class="sm primary">{label}<' in client.get("/invoices/1").data.decode()
        page = client.get("/invoices", query_string={"status": s}).data.decode()
        assert 'href="/invoices/1"' in page and f'<option value="{s}" selected>{label}</option>' in page
        assert client.get("/?view=billing").status_code == 200
    assert 'href="/invoices/1"' not in client.get("/invoices?status=received").data.decode()
    client.post("/invoices/1/status", data={"status": "sent"})
    with client.app.app_context():
        from timetracker.db import q
        assert billpay.handle_message(_bill_real("initiated", number="999")) == "needs review"
        nid = q("SELECT id FROM payment_notices", one=True)[0]
    assert '<option value="payment initiated" selected>' in client.get("/").data.decode()
    client.post(f"/billpay/{nid}/confirm", data={"invoice_id": "1", "status": "payment initiated", "amount": "300"})
    with client.app.app_context():
        from timetracker.db import q
        i = q("SELECT * FROM invoices", one=True)
        assert i["status"] == "payment initiated" and i["paid_date"] is None


def test_billpay_amounts():
    from timetracker.billpay import amounts_in
    assert amounts_in("$1425.00, $1,425.00, USD\n 1425.00 and $5") == [1425.0, 1425.0, 1425.0, 5.0]


def test_billpay_fetch_reads_mailbox_without_changing_it(client, monkeypatch):
    from timetracker import billpay
    monkeypatch.setenv("SMTP_USER", "me@mycompany.com")
    monkeypatch.setenv("SMTP_PASSWORD", "abcd efgh")
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-04"})
    msgs = {b"1": _bill_email("010", "300.00", "<z@bill>")}
    calls = []

    class FakeIMAP:
        def __init__(self, host, port, timeout=None):
            calls.append(("connect", host, port))

        def login(self, u, p):
            calls.append(("login", u, p))

        def select(self, box, readonly=False):
            calls.append(("select", box, readonly))

        def search(self, charset, *crit):
            calls.append(("search",) + crit)
            return "OK", [b" ".join(msgs)]

        def fetch(self, num, what):
            calls.append(("fetch", what))
            return "OK", [(b"1 (BODY[] {n})", msgs[num]), b")"]

        def logout(self):
            pass
    monkeypatch.setattr(billpay.imaplib, "IMAP4_SSL", FakeIMAP)
    r = client.post("/billpay/check", data={"back": "/settings"}, follow_redirects=True).data.decode()
    assert "#010 paid" in r
    assert ("connect", "imap.gmail.com", 993) in calls and ("login", "me@mycompany.com", "abcdefgh") in calls
    assert ("select", "INBOX", True) in calls and ("fetch", "(BODY.PEEK[])") in calls
    assert any(c[0] == "search" and '"bill.com"' in c for c in calls)
    assert "Last checked: 20" in client.get("/settings").data.decode()


def test_backups_to_chosen_folder(client, tmp_path, monkeypatch):
    import zipfile
    from datetime import datetime
    from timetracker import backups
    nas = tmp_path / "nas"
    (nas / "timetracker").mkdir(parents=True)
    monkeypatch.setattr(backups, "NAS_ROOT", nas)
    make_project(client)
    client.post("/projects/1/files", data={"files": [(io.BytesIO(b"hello"), "contract.pdf")]}, content_type="multipart/form-data")
    page = client.get("/settings").data.decode()
    assert str(nas / "timetracker") in page and "No backup made yet" in page
    # a folder that doesn't exist is refused
    r = client.post("/backup/settings", data={"backup_dir_custom": str(nas / "missing"), "backup_hour": "3", "backup_keep": "2"},
                    follow_redirects=True)
    assert "not saved" in r.data.decode()
    client.post("/backup/settings", data={"backup_dir": str(nas / "timetracker"), "backup_hour": "3", "backup_keep": "2"})
    with client.app.app_context():
        from timetracker.db import settings
        assert settings()["backup_dir"] == str(nas / "timetracker") and settings()["backup_hour"] == "3"
        assert backups.due(datetime(2026, 12, 22, 2, 59)) is False   # before the chosen hour
        assert backups.due(datetime(2026, 12, 22, 3, 5)) is True
    r = client.post("/backup/now", follow_redirects=True)
    assert "Backup saved" in r.data.decode()
    files = sorted((nas / "timetracker").glob("timetracker-backup-*.zip"))
    assert len(files) == 1
    names = zipfile.ZipFile(files[0]).namelist()
    assert "timetracker.db" in names and any(n.startswith("attachments/") and n.endswith("contract.pdf") for n in names)
    with client.app.app_context():
        assert backups.due(datetime.now().replace(hour=23)) is False  # already done today
        # keeps only the newest 2
        for stamp in ("2026-01-01-0200", "2026-01-02-0200", "2026-01-03-0200"):
            (nas / "timetracker" / f"timetracker-backup-{stamp}.zip").write_bytes(b"x")
        backups.prune(nas / "timetracker")
    assert len(list((nas / "timetracker").glob("timetracker-backup-*.zip"))) == 2
    # a failure (e.g. the NAS share is unmounted) is recorded and shown on the dashboard
    import shutil
    shutil.rmtree(nas / "timetracker")
    r = client.post("/backup/now", follow_redirects=True)
    assert "Backup failed" in r.data.decode()
    assert "Backups need attention" in client.get("/").data.decode()


def test_dashboard_month_projection(client, monkeypatch):
    from datetime import date as _d
    import timetracker.app as appmod
    monkeypatch.setattr(appmod, "today", lambda: _d(2026, 12, 21))
    make_project(client, fixed_fee="100")
    client.post("/settings", data={"my_name": "T", "rounding_minutes": "15", "invoice_number_width": "3"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-12-03", "total": "1:10"})  # -> 1.25 h
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-12-04", "total": "0:30"})  # -> 0.50 h
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-28", "total": "5:00"})  # other month
    page = client.get("/").data.decode()
    assert "Projected December total" in page
    assert 'data-hours="1.75"' in page and 'data-rate="150.0"' in page and 'data-amount="362.5"' in page  # 262.50 + 100 fee


def test_rate_change_with_start_date(client):
    make_project(client)  # $150/hr
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-12-28", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2027-01-04", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2027-01-05", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})
    client.post("/projects/1/rates", data={"rate": "175", "start": "2027-01-01"})
    with client.app.app_context():
        from timetracker.db import q
        assert invoicing.rate_for(1, "2026-12-31") == 150 and invoicing.rate_for(1, "2027-01-01") == 175
    page = client.get("/projects/1?tab=settings").data.decode()
    assert "Rate changes" in page and "$175.00/hr" in page and "From the start" in page
    # the plain rate field no longer overrides the dated list
    client.post("/projects/1/edit", data={"name": "Website", "client_id": "1", "billing_cycle": "monthly",
                                          "hourly_rate": "999", "status": "open", "start_invoice_number": "10"})
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT hourly_rate FROM projects WHERE id = 1", one=True)[0] != 999
    # expected amounts on New invoice carry each entry's rate
    page = client.get("/invoices/new?project_id=1").data.decode()
    assert 'data-rate="150' in page and 'data-rate="175' in page
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1", "2", "3"],
                                       "invoice_date": "2027-01-10"})
    with client.app.app_context():
        t = invoicing.totals(1)
        lines = sorted((l["description"], l["qty"], l["unit_price"]) for l in t["work"])
        assert lines == [("New Price Matrix (at $150.00/hr)", 2.0, 150.0), ("New Price Matrix (at $175.00/hr)", 1.0, 175.0),
                         ("Weekly Meetings", 1.0, 175.0)]
        assert t["total"] == 300 + 175 + 175


def test_payment_reminders_manual_and_automatic(client, monkeypatch):
    from datetime import date as _d
    from timetracker import mailer
    import timetracker.app as appmod
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail_login = [], False
    monkeypatch.setenv("SMTP_USER", "me@mycompany.com")
    monkeypatch.setenv("SMTP_PASSWORD", "x")
    make_project(client)
    client.post("/clients/1", data={"number": "C001", "name": "Acme LLC", "invoice_email": "ap@acme.com", "due_days": "14"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-01",
                                       "due_date": "2026-12-10"})
    client.post("/invoices/1/status", data={"status": "sent"})
    monkeypatch.setattr(appmod, "today", lambda: _d(2026, 12, 21))
    page = client.get("/invoices/1").data.decode()
    assert "Send reminder" in page
    page = client.get("/invoices/1/send?kind=reminder").data.decode()
    assert "Send reminder for invoice 010" in page and "Reminder: invoice 010 is past due" in page and "11 days ago" in page
    r = client.post("/invoices/1/send", data={"kind": "reminder", "to": "ap@acme.com", "subject": "Reminder", "body": "Pay",
                                              "attach_pdf": "1"})
    assert r.status_code == 302 and FakeSMTP.sent[-1][1] == ["ap@acme.com"]
    with client.app.app_context():
        from timetracker.db import q, ex
        assert q("SELECT status FROM invoices WHERE id = 1", one=True)[0] == "sent"  # unchanged
        assert q("SELECT kind FROM email_log ORDER BY id DESC", one=True)[0] == "reminder"
        # automatic: off by default
        assert client.app.auto_reminders() == []
        ex("UPDATE settings SET value = '1' WHERE key = 'reminder_auto'")
        # a reminder went out today, so the next waits 7 days
        assert client.app.auto_reminders() == []
        ex("UPDATE email_log SET sent_at = '2026-12-10 09:00:00'")
        assert client.app.auto_reminders() == ["010"]
        assert q("SELECT kind FROM email_log ORDER BY id DESC", one=True)[0] == "reminder-auto"
        assert "past due" in FakeSMTP.sent[-1][0]["Subject"]
        ex("UPDATE email_log SET sent_at = '2026-12-01 09:00:00'")
        ex("INSERT INTO email_log(invoice_id, ok, kind, sent_at) VALUES (1, 1, 'reminder-auto', '2026-12-01')")
        assert client.app.auto_reminders() == []  # 3 reminders already: stop


def test_restore_from_backup(client, tmp_path, monkeypatch):
    from timetracker import backups
    nas = tmp_path / "nas"
    nas.mkdir()
    monkeypatch.setattr(backups, "NAS_ROOT", nas)
    make_project(client)
    client.post("/projects/1/files", data={"files": [(io.BytesIO(b"v1"), "notes.txt")]}, content_type="multipart/form-data")
    client.post("/backup/settings", data={"backup_dir": str(nas), "backup_hour": "2", "backup_keep": "10"})
    client.post("/backup/now")
    good = sorted(nas.glob("timetracker-backup-*.zip"))[-1]
    # change things after the backup
    client.post("/projects/1/tasks", data={"name": "Added later"})
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT COUNT(*) FROM tasks", one=True)[0] == 3
    assert "Restore" in client.get("/settings").data.decode()
    r = client.post("/backup/restore", data={"name": good.name}, follow_redirects=True).data.decode()
    assert "Restored " + good.name in r
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT COUNT(*) FROM tasks", one=True)[0] == 2  # back to the backup
    # a safety copy of the pre-restore data was made and contains the later task
    import sqlite3, zipfile
    safety = [p for p in nas.glob("timetracker-backup-*.zip") if p != good]
    assert safety
    # a junk upload is refused and changes nothing
    r = client.post("/backup/restore", data={"file": (io.BytesIO(b"not a zip"), "x.zip")},
                    content_type="multipart/form-data", follow_redirects=True).data.decode()
    assert "Restore failed, nothing was changed" in r
    # upload restore works too
    r = client.post("/backup/restore", data={"file": (io.BytesIO(good.read_bytes()), good.name)},
                    content_type="multipart/form-data", follow_redirects=True).data.decode()
    assert "Restored" in r
    assert client.get("/projects/1").status_code == 200


def test_tax_summary_and_business_expenses(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "2:00"})
    client.post("/projects/1/expenses", data={"expense_date": "2026-11-05", "name": "Parking", "amount": "20",
                                              "category": "Travel"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "expense_id": ["1"],
                                       "invoice_date": "2026-12-01"})
    client.post("/invoices/1/status", data={"status": "paid", "paid_date": "2026-12-15"})
    r = client.post("/expenses", data={"expense_date": "2026-03-01", "name": "Laptop", "category": "Equipment",
                                       "amount": "1200", "receipt": (io.BytesIO(b"%PDF-1.4"), "r.pdf")},
                    content_type="multipart/form-data", follow_redirects=True)
    assert "Laptop" in r.data.decode()
    client.post("/expenses", data={"expense_date": "2026-04-01", "name": "Mystery", "category": "Bogus", "amount": "5"})
    assert client.get("/expenses/business/1/receipt").status_code == 200
    page = client.get("/reports/tax?year=2026").data.decode()
    assert "Tax summary 2026" in page and "Equipment" in page and "Travel" in page and "Uncategorized" in page
    csvt = client.get("/reports/tax?year=2026&format=csv").data.decode()
    assert "Total expenses,,,1225.0" in csvt
    with client.app.app_context():
        from timetracker import invoicing
        total = invoicing.totals(1)["total"]
    assert f"Total income,{total}" in csvt
    client.post("/expenses/business/2", data={"delete": "1"})
    assert "Mystery" not in client.get("/expenses?year=2026").data.decode()


def test_non_billable_expense_never_invoiced(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "10:00", "total": "1:00"})
    client.post("/projects/1/expenses", data={"expense_date": "2026-11-05", "name": "Parking", "amount": "20",
                                              "billable_shown": "1", "billable": "1"})
    client.post("/projects/1/expenses", data={"expense_date": "2026-11-06", "name": "My lunch", "amount": "15",
                                              "category": "Meals", "billable_shown": "1"})
    page = client.get("/invoices/new?project_id=1").data.decode()
    assert "Parking" in page and "My lunch" not in page
    # even if posted directly it is not billed
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "expense_id": ["1", "2"],
                                       "invoice_date": "2026-12-01"})
    with client.app.app_context():
        from timetracker import invoicing
        from timetracker.db import q
        assert [l["description"] for l in invoicing.totals(1)["expenses"]] == ["Parking"]
        assert q("SELECT invoice_id FROM expenses WHERE id = 2", one=True)[0] is None
    assert "be invoiced" in client.get("/projects/1?tab=expenses").data.decode()
    # switch it to billable, and it becomes available
    client.post("/expenses/2", data={"name": "My lunch", "amount": "15", "expense_date": "2026-11-06",
                                     "billable_shown": "1", "billable": "1"})
    assert "My lunch" in client.get("/invoices/new?project_id=1").data.decode()
    # the tax summary counts a non-billable one as a business cost
    client.post("/expenses/2", data={"name": "My lunch", "amount": "15", "expense_date": "2026-11-06",
                                     "category": "Meals", "billable_shown": "1"})
    csvt = client.get("/reports/tax?year=2026&format=csv").data.decode()
    assert ",Meals,15.0,0.0,15.0" in csvt


def test_api_summary(client, monkeypatch):
    make_project(client)
    day = util.today().replace(day=1).isoformat()
    client.post("/entries/new", data={"task_id": "1", "entry_date": day, "total": "2:30"})
    key = "k" * 32
    auth = {"Authorization": f"Bearer {key}"}
    with client.application.test_client() as anon:
        monkeypatch.delenv("TIMETRACKER_API_KEY", raising=False)
        assert anon.get("/api/summary", headers=auth).status_code == 404  # off by default
        monkeypatch.setenv("TIMETRACKER_API_KEY", "short")
        assert anon.get("/api/summary", headers={"Authorization": "Bearer short"}).status_code == 404
        monkeypatch.setenv("TIMETRACKER_API_KEY", key)
        assert anon.get("/api/summary").status_code == 401
        assert anon.get("/api/summary", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert anon.get("/api/summary?project=99", headers=auth).status_code == 404
        card = anon.get("/api/summary?project=1", headers=auth).get_json()["projects"][0]
        assert card["name"] == "Website"
        rows = {r["label"]: r["value"] for r in card["rows"]}
        month = util.today()
        assert [r["label"] for r in card["rows"]][:3] == [
            "Website", month.strftime("%b '%y"), month.strftime("Projected %b total")]
        assert rows["Website"] == "Unbilled 2:30" and rows[month.strftime("%b '%y")] == "2:30 · $375.00"
        assert not any("/hr" in v for v in rows.values())
        assert "Next invoice" in rows
        assert anon.post("/api/summary", headers=auth).status_code in (302, 405)  # read-only
        assert anon.get("/projects", headers=auth).status_code == 302  # the key opens nothing else


def test_api_summary_unpaid_invoices(client, monkeypatch):
    make_project(client)
    monkeypatch.setenv("TIMETRACKER_API_KEY", "k" * 32)
    with client.app.app_context():
        from timetracker.db import ex
        for n, due in (("010", "2020-01-15"), ("011", "2999-01-15")):
            iid = ex("INSERT INTO invoices(project_id, client_id, number, invoice_date, due_date, status) "
                     "VALUES (1, 1, ?, '2020-01-01', ?, 'sent')", (n, due))
            ex("INSERT INTO invoice_lines(invoice_id, kind, description, qty, unit_price) VALUES (?, 'time', 'Work', 2, 150)", (iid,))
    r = client.get("/api/summary?project=1", headers={"Authorization": "Bearer " + "k" * 32}).get_json()
    rows = {x["label"]: x["value"] for x in r["projects"][0]["rows"]}
    assert rows["Jan '20 #010 (overdue)"] == "2.00 h · $300.00"
    assert rows["Jan '20 #011 (due 01/15/2999)"] == "2.00 h · $300.00"
    assert rows["Total owed"] == "$600.00"


def _count(client, table="invoices"):
    with client.app.app_context():
        from timetracker.db import q
        return q(f"SELECT COUNT(*) FROM {table}", one=True)[0]


def test_incomplete_entries_block_invoice(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-04", "total": "1:00"})
    data = {"project_id": "1", "create": "1", "entry_id": ["1", "2"], "number": "077"}
    page = client.post("/invoices/new", data=data).data.decode()
    assert "Invoice not created: 1 time entry on it is missing details." in page
    assert "missing start time, end time" in page and 'value="077"' in page
    preview = client.post("/invoices/new", data={**data, "create": "", "preview": "1"})
    assert preview.mimetype == "text/plain" and b"missing start time, end time" in preview.data
    assert _count(client) == 0
    # a failed try keeps what was ticked
    page = client.post("/invoices/new", data={**data, "entry_id": ["2"]}).data.decode()
    assert 'name="entry_id" value="1"  data' in page and 'name="entry_id" value="2" checked' in page
    # only the entries on the invoice are checked
    assert client.post("/invoices/new", data={**data, "entry_id": ["1"]}).status_code == 302
    # once fixed, the rest can be invoiced
    client.post("/entries/2", data={"task_id": "2", "entry_date": "2026-11-04", "start_time": "09:00", "end_time": "10:00"})
    assert client.post("/invoices/new", data={**data, "entry_id": ["2"]}).status_code == 302
    assert _count(client) == 2


@pytest.mark.parametrize("sql, missing", [
    ("UPDATE projects SET client_id = NULL", "client"), ("UPDATE projects SET name = ' '", "project"),
    ("UPDATE tasks SET name = ''", "task"), ("UPDATE time_entries SET entry_date = ''", "date"),
    ("UPDATE time_entries SET start_time = NULL", "start time"), ("UPDATE time_entries SET end_time = ''", "end time"),
    ("UPDATE time_entries SET seconds = 0", "total time")])
def test_each_missing_detail_is_shown_on_every_entry_screen(client, sql, missing):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00"})
    screens = ["/", "/?view=entries", "/entries?period=all", "/projects/1?tab=entries", "/tasks/1", "/invoices/new?project_id=1",
               "/entries/1"]
    for url in screens:
        assert "entrycheck" not in client.get(url).data.decode(), url
    with client.app.app_context():
        from timetracker.db import ex
        ex(sql)
        with pytest.raises(invoicing.IncompleteEntries):
            invoicing.create_invoice(1, [1], [])
    for url in screens:
        r = client.get(url)
        page = r.data.decode()
        assert r.status_code == 200 and "entrycheck" in page, url
        assert f"missing {missing}" in page or f"Missing: {missing}" in page, url
    # a month that doesn't hold the entry still shows the message
    assert "entrycheck" in client.get("/entries?period=month&month=2025-01").data.decode()


def test_billed_and_non_billable_time_is_not_flagged(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "1:00", "imported_state": "paid"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-03", "total": "1:00"})
    client.post("/tasks/2", data={"name": "Weekly Meetings", "status": "planned"})  # not billable
    assert "entrycheck" not in client.get("/entries?period=all").data.decode()


def test_auto_invoice_waits_for_incomplete_entries(client, monkeypatch):
    make_project(client, next_billing_date="2026-12-04", fixed_fee="100")
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-20", "total": "3:00"})
    client.post("/projects/new", data={"name": "Other", "client_id": "1", "billing_cycle": "monthly", "hourly_rate": "100",
                                       "status": "open", "next_billing_date": "2026-12-04", "fixed_fee": "50"})
    monkeypatch.setattr(invoicing, "today", lambda: date(2026, 12, 21))
    with client.app.app_context():
        from timetracker.db import q
        assert len(invoicing.run_auto_invoices()) == 1  # the other project isn't held up
        assert q("SELECT next_billing_date FROM projects WHERE id = 1", one=True)[0] == "2026-12-04"
    assert "automatic invoice for Website, due December 4, 2026, is on hold" in client.get("/").data.decode()
    client.post("/entries/1", data={"task_id": "1", "entry_date": "2026-11-20", "start_time": "09:00", "end_time": "12:00"})
    with client.app.app_context():
        made = invoicing.run_auto_invoices()
        assert len(made) == 1 and invoicing.totals(made[0])["total"] == 550.0
        assert q("SELECT invoice_date FROM invoices WHERE id = ?", made, one=True)[0] == "2026-12-04"
    assert "on hold" not in client.get("/").data.decode()


def test_unsent_invoice_shows_missing_details(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"]})
    assert "entrycheck" not in client.get("/invoices/1").data.decode()
    client.post("/entries/1", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "", "end_time": "11:00", "total": "2:00"})
    page = client.get("/invoices/1").data.decode()
    assert "missing start time" in page and "before you send this invoice" in page
    client.post("/invoices/1/status", data={"status": "paid"})
    assert "entrycheck" not in client.get("/invoices/1").data.decode()


@pytest.fixture()
def pushover(monkeypatch):
    """A stand-in Pushover server. `reply` is the (status, body) it answers with; `got` is what it received."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs

    from timetracker import alerts

    class Server(HTTPServer):
        reply, got = (200, {"status": 1}), []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            self.server.got.append({k: v[0] for k, v in parse_qs(body).items()})
            self.send_response(self.server.reply[0])
            self.end_headers()
            self.wfile.write(json.dumps(self.server.reply[1]).encode())

        def log_message(self, *a):
            pass
    srv = Server(("127.0.0.1", 0), Handler)
    srv.got = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(alerts, "API_URL", f"http://127.0.0.1:{srv.server_port}/1/messages.json")
    monkeypatch.setattr(alerts, "VALIDATE_URL", f"http://127.0.0.1:{srv.server_port}/1/users/validate.json")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("PUSHOVER_USER_KEY", "userkey")
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "apptoken")
    monkeypatch.setitem(alerts._pause, "until", 0.0)
    yield srv
    srv.shutdown()
    srv.server_close()


def _alert_run(client, monkeypatch, day):
    """What the background loop does on this day."""
    from timetracker import alerts
    monkeypatch.setattr(alerts, "today", lambda: day)
    monkeypatch.setattr(invoicing, "today", lambda: day)
    with client.app.app_context():
        alerts.check_invoices()
        return alerts.flush()


def test_alert_two_days_before_monthly_invoice(client, monkeypatch, pushover):
    make_project(client, next_billing_date="2026-12-04")
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-12-01", "total": "1:00"})  # on the next invoice
    assert _alert_run(client, monkeypatch, date(2026, 12, 1)) == 0
    assert _alert_run(client, monkeypatch, date(2026, 12, 2)) == 1
    a = pushover.got[0]
    assert (a["user"], a["token"], a["title"]) == ("userkey", "apptoken", "Invoice for Website on December 4, 2026")
    assert "(Acme LLC)" in a["message"] and "No time entries would stop it" in a["message"]
    assert _alert_run(client, monkeypatch, date(2026, 12, 2)) == 0  # once per invoice
    assert _alert_run(client, monkeypatch, date(2026, 12, 3)) == 0


def test_reminder_lists_entries_that_would_stop_the_invoice(client, monkeypatch, pushover):
    make_project(client, next_billing_date="2026-12-04", billing_cycle="hourly")
    for _ in range(40):
        client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-20", "total": "1:00"})
    assert _alert_run(client, monkeypatch, date(2026, 12, 3)) == 1  # late start: still sent the day before
    text = pushover.got[0]["message"]
    assert "40 time entries are missing details and would stop it:" in text
    assert "- 11/20/2026, Weekly Meetings: missing start time, end time" in text
    assert text.endswith(" more.") and len(text) <= 1024


@pytest.mark.parametrize("kw", [{"is_test": "1"}, {"billing_cycle": "adhoc"}, {"billing_cycle": "yearly"}, {"status": "closed"}])
def test_no_reminder_for_other_projects(client, monkeypatch, pushover, kw):
    make_project(client, next_billing_date="2026-12-04", **kw)
    assert _alert_run(client, monkeypatch, date(2026, 12, 2)) == 0


def test_alert_when_automatic_invoice_is_on_hold(client, monkeypatch, pushover):
    make_project(client, next_billing_date="2026-12-04")
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-20", "total": "3:00"})
    assert _alert_run(client, monkeypatch, date(2026, 12, 4)) == 1
    assert pushover.got[0]["title"] == "Invoice for Website is on hold"
    assert "1 time entry is missing details:\n- 11/20/2026, New Price Matrix" in pushover.got[0]["message"]
    assert _alert_run(client, monkeypatch, date(2026, 12, 5)) == 0


def test_alert_when_automatic_invoice_fails(client, monkeypatch, pushover):
    from timetracker import alerts
    from timetracker.db import get_db, q
    make_project(client)

    def broken():
        get_db().execute("INSERT INTO invoices(number, invoice_date) VALUES ('X', '2026-12-04')")
        raise RuntimeError("disk trouble")
    monkeypatch.setattr(invoicing, "run_auto_invoices", broken)
    client.app.config["PROPAGATE_EXCEPTIONS"] = False
    import time
    later = time.time() + 400
    monkeypatch.setattr("timetracker.app.time.time", lambda: later)  # the 5-minute check is due
    assert client.get("/").status_code == 500
    with client.app.app_context():
        assert q("SELECT COUNT(*) FROM invoices", one=True)[0] == 0  # nothing half-made is kept
        assert alerts.flush() == 1
    assert "disk trouble" in pushover.got[0]["message"]


def test_alert_when_payment_reminder_cant_go_out(client, monkeypatch, pushover):
    from timetracker import alerts, mailer
    from timetracker.db import ex
    make_project(client)
    monkeypatch.setenv("SMTP_USER", "me@mycompany.com")
    monkeypatch.setenv("SMTP_PASSWORD", "x")
    with client.app.test_request_context():
        ex("UPDATE settings SET value = '1' WHERE key = 'reminder_auto'")
        ex("""INSERT INTO invoices(project_id, client_id, number, invoice_date, due_date, status)
              VALUES (1, 1, '010', '2020-01-01', '2020-01-15', 'sent')""")
        client.app.auto_reminders()
        client.app.auto_reminders()
        assert alerts.flush() == 1
        ex("UPDATE clients SET invoice_email = 'ap@acme.com'")

        def refuse(*a, **k):
            raise OSError("no route")
        monkeypatch.setattr(mailer, "send", refuse)
        client.app.auto_reminders()
        client.app.auto_reminders()
        assert alerts.flush() == 1
    assert "no email address" in pushover.got[0]["message"] and "no route" in pushover.got[1]["message"]


def test_failed_alert_is_kept_and_refused_keys_are_not_retried(client, monkeypatch, pushover):
    from timetracker import alerts
    make_project(client, next_billing_date="2026-12-04")
    day = date(2026, 12, 2)
    pushover.reply = (500, {})
    assert _alert_run(client, monkeypatch, day) == 0
    monkeypatch.setitem(alerts._pause, "until", 0.0)  # a few minutes later
    pushover.reply = (400, {"status": 0, "errors": ["application token is invalid"]})
    assert _alert_run(client, monkeypatch, day) == 0
    assert _alert_run(client, monkeypatch, day) == 0
    assert len(pushover.got) == 2
    for url in ("/", "/settings"):
        assert "application token is invalid" in client.get(url).data.decode()
    pushover.reply = (200, {"status": 1})
    assert "Pushover accepted the test alert" in client.post("/settings/test-alert", follow_redirects=True).data.decode()
    assert _alert_run(client, monkeypatch, day) == 1
    assert "application token is invalid" not in client.get("/").data.decode()
    assert "Invoice for Website on December 4, 2026" in client.get("/settings").data.decode()


def test_alerts_are_off_without_keys(client, monkeypatch, pushover):
    make_project(client, next_billing_date="2026-12-04")
    monkeypatch.delenv("PUSHOVER_API_TOKEN")
    assert _alert_run(client, monkeypatch, date(2026, 12, 2)) == 0
    assert "Test alert failed" in client.post("/settings/test-alert", follow_redirects=True).data.decode()
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "apptoken")
    assert _alert_run(client, monkeypatch, date(2026, 12, 6)) == 0  # nothing old goes out once it's turned on
    assert pushover.got == []


def test_test_alert_shows_what_pushover_answered(client, monkeypatch, pushover):
    monkeypatch.setenv("PUSHOVER_USER_KEY", "uSecretUserKey1234")
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "aSecretToken5678")
    pushover.reply = (200, {"status": 1, "request": "req-42", "info": "no active devices", "devices": ["rons-phone"],
                            "echo": "uSecretUserKey1234"})
    page = client.post("/settings/test-alert", follow_redirects=True).data.decode()
    assert "Pushover accepted the test alert" in page and "rons-phone" in page
    assert "req-42" in page and "no active devices" in page
    assert "ending in 1234" in page and "ending in 5678" in page and "Secret" not in page
    assert page.index("Send test alert") < page.index("Pushover accepted the test alert")  # shown by the button
    assert f"Last test: {util.long_date(date.today())} at " in page
    # still there later, until the next test replaces it
    assert "Last test: " in client.get("/settings").data.decode()
    pushover.reply = (400, {"status": 0, "errors": ["application token is invalid"]})
    page = client.post("/settings/test-alert", follow_redirects=True).data.decode()
    assert page.count("Last test: ") == 1 and "Test alert failed" in page and "Pushover accepted" not in page


def test_alert_when_automatic_invoice_is_ready(client, monkeypatch, pushover):
    make_project(client, next_billing_date="2026-12-04", fixed_fee="100")
    client.post("/projects/new", data={"name": "Practice", "client_id": "1", "billing_cycle": "monthly", "is_test": "1",
                                       "status": "open", "next_billing_date": "2026-12-04", "fixed_fee": "50"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-20", "start_time": "09:00", "end_time": "11:00"})
    monkeypatch.setattr(invoicing, "today", lambda: date(2026, 12, 4))
    with client.app.app_context():
        from timetracker.db import q
        assert len(client.app.make_auto_invoices()) == 2
        assert client.app.make_auto_invoices() == []
        assert [r["status"] for r in q("SELECT status FROM invoices")] == ["created", "created"]
        assert q("SELECT COUNT(*) FROM email_log", one=True)[0] == 0
    assert _alert_run(client, monkeypatch, date(2026, 12, 4)) == 1  # not for the test project
    a = pushover.got[0]
    assert a["title"] == "Invoice 010 is ready to review"
    assert "Website (Acme LLC) has been created: $400.00, due December 18, 2026" in a["message"]
    assert _alert_run(client, monkeypatch, date(2026, 12, 5)) == 0


def test_background_and_page_view_dont_make_the_same_invoice_twice(client, monkeypatch):
    import threading
    import time as t
    make_project(client, next_billing_date="2026-12-04", fixed_fee="100")
    monkeypatch.setattr(invoicing, "today", lambda: date(2026, 12, 4))
    real = invoicing.create_invoice

    def slow(*a, **k):
        t.sleep(0.2)
        return real(*a, **k)
    monkeypatch.setattr(invoicing, "create_invoice", slow)
    made = []

    def work():
        with client.app.app_context():
            made.extend(client.app.make_auto_invoices())
    threads = [threading.Thread(target=work) for _ in range(3)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(made) == 1


def _invoice(c, n, day):
    c.post("/entries/new", data={"task_id": "1", "entry_date": day, "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    c.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": [str(n)], "invoice_date": day})


def test_dashboard_billing_tab(client, monkeypatch):
    make_project(client)
    assert "No invoices yet." in client.get("/?project=1&view=billing").data.decode()
    monkeypatch.setattr(invoicing, "today", lambda: date(2026, 12, 7))
    for n in range(1, 5):
        _invoice(client, n, f"2026-12-0{n}")  # $300 each
    client.post("/invoices/1/status", data={"status": "sent"})
    client.post("/invoices/1/status", data={"status": "paid", "paid_date": "2026-12-20", "paid_amount": "250"})
    client.post("/invoices/2/status", data={"status": "sent"})
    client.post("/invoices/3/status", data={"status": "cancelled"})
    page = client.get("/?project=1&view=billing").data.decode()
    assert ">Billing</a>" in page
    table = page[page.index("<th>Date sent</th>"):]
    row = {i: table[table.index(f'href="/invoices/{i}"'):].split("</tr>")[0] for i in range(1, 5)}
    assert all(x in row[1] for x in ("12/07/2026", "$300.00", ">paid<", "12/20/2026", "$250.00"))
    assert "12/07/2026" in row[2] and ">sent<" in row[2]
    assert ">cancelled<" in row[3] and "not recorded" in row[3]
    assert "not sent yet" in row[4]
    foot = table.split("<tfoot>")[1].split("</tfoot>")[0]
    assert "Total (3)" in foot and "$900.00" in foot and "$250.00" in foot  # the cancelled one isn't counted


def test_sent_date_is_kept_cleared_and_editable(client, monkeypatch):
    make_project(client)
    _invoice(client, 1, "2026-12-01")

    def sent():
        with client.app.app_context():
            from timetracker.db import q
            return q("SELECT sent_date FROM invoices WHERE id = 1", one=True)[0]

    def mark(status, day):
        monkeypatch.setattr(invoicing, "today", lambda: date(2026, 12, day))
        client.post("/invoices/1/status", data={"status": status})

    mark("sent", 5)
    mark("sent", 6)
    mark("paid", 8)
    mark("sent", 9)  # payment undone: the original send date stays
    assert sent() == "2026-12-05"
    mark("created", 9)
    assert sent() is None
    mark("sent", 10)
    assert sent() == "2026-12-10"
    assert 'name="sent_date"' in client.get("/invoices/1?edit=1").data.decode()
    client.post("/invoices/1/edit", data={"number": "010", "sent_date": "2026-12-03"})
    assert sent() == "2026-12-03"
    client.post("/invoices/1/edit", data={"number": "010"})  # a form without the field leaves it alone
    assert sent() == "2026-12-03"


def test_sent_date_filled_from_email_log_on_upgrade(tmp_path):
    import sqlite3
    from timetracker.db import init_db
    db = tmp_path / "old.db"
    init_db(db)
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE invoices DROP COLUMN sent_date")
    conn.executemany("INSERT INTO invoices(id, number, invoice_date, status) VALUES (?, ?, '2026-12-01', ?)",
                     [(1, "001", "paid"), (2, "002", "sent"), (3, "003", "created")])
    conn.executemany("INSERT INTO email_log(invoice_id, sent_at, subject, ok, kind) VALUES (?, ?, ?, ?, ?)", [
        (1, "2026-12-02 12:00:00", "[Test] Invoice 001", 1, None),
        (1, "2026-12-03 12:00:00", "Invoice 001", 0, "invoice"),
        (1, "2026-12-04 12:00:00", "Invoice 001", 1, "invoice"),
        (1, "2026-12-20 12:00:00", "Reminder", 1, "reminder"),
        (3, "2026-12-04 12:00:00", "Invoice 003", 1, "invoice")])
    conn.commit()
    init_db(db)
    init_db(db)
    assert [r[0] for r in conn.execute("SELECT sent_date FROM invoices ORDER BY id")] == ["2026-12-04", None, None]


def test_dashboard_invoice_tab_previews_this_month(client, monkeypatch):
    from timetracker import app as app_module
    for mod in (app_module, invoicing):
        monkeypatch.setattr(mod, "today", lambda: date(2026, 12, 20))
    make_project(client)

    def rows(sql):
        with client.app.app_context():
            from timetracker.db import q
            return [tuple(r) for r in q(sql)]

    def tab():
        page = client.get("/?project=1&view=invoice").data.decode()
        return page.split("ftabs sub")[1]

    page = tab()
    assert page.index(">Time entries</a>") < page.index(">Invoice</a>") < page.index(">Billing</a>")
    assert "No unbilled time or expenses for December 2026." in page and "inv-sheet" not in page

    for task, day in (("1", "2026-12-01"), ("1", "2026-12-15"), ("2", "2026-11-30")):  # November stays off
        client.post("/entries/new", data={"task_id": task, "entry_date": day, "start_time": "09:00", "end_time": "11:00", "total": "2:00"})
    for name, day in (("Hosting", "2026-12-02"), ("Old expense", "2026-11-02")):
        client.post("/projects/1/expenses", data={"name": name, "expense_date": day, "amount": "40", "billable": "on"})
    assert len(rows("SELECT id FROM expenses WHERE billable = 1")) == 2
    page = tab()
    assert all(x in page for x in ("Acme LLC", "Services for December 2026", "<b>010</b>", "December 20, 2026",
                                   "January 3, 2027", "New Price Matrix", "4.00", "$600.00", "Hosting", "$640.00"))
    assert "Weekly Meetings" not in page and "Old expense" not in page and "missing details" not in page

    # an entry with missing details still shows, with a warning
    with client.app.app_context():
        from timetracker.db import ex
        ex("UPDATE time_entries SET start_time = NULL WHERE id = 1")
    page = tab()
    assert "1 time entry on this preview is missing details" in page and "$640.00" in page

    # looking at it saves nothing
    assert rows("SELECT id FROM invoices") == [] and rows("SELECT id FROM invoice_lines") == []
    assert rows("SELECT id FROM time_entries WHERE invoice_id IS NOT NULL") == []
    assert rows("SELECT id FROM expenses WHERE invoice_id IS NOT NULL") == []

    client.post("/projects/1/edit", data={"name": "Website", "client_id": "1", "billing_cycle": "monthly", "hourly_rate": "150",
                                          "fixed_fee": "500", "status": "open"})
    assert "Monthly fee - December 2026" in tab()
    assert client.get("/?project=99&view=invoice").status_code == 404


# ------------------------------------------- forgotten timers, failed backups and unmatched BILL emails on the phone

def _run_alerts(client, when):
    from timetracker import alerts
    with client.app.app_context():
        return alerts.run(when)


def _start_timer(client, monkeypatch, when, task=1):
    monkeypatch.setattr(timers, "now", lambda: when)
    client.post(f"/timer/{task}/start", headers={"X-Requested-With": "fetch"})


def test_alert_for_forgotten_timer(client, monkeypatch, pushover):
    make_project(client)
    _start_timer(client, monkeypatch, datetime(2026, 12, 1, 13, 0))
    assert _run_alerts(client, datetime(2026, 12, 1, 20, 59)) == 0
    assert _run_alerts(client, datetime(2026, 12, 1, 21, 5)) == 1  # evening, over 8 hours
    assert "New Price Matrix" in pushover.got[0]["title"] and "8:05" in pushover.got[0]["message"]
    assert _run_alerts(client, datetime(2026, 12, 2, 8, 5)) == 0  # once per run


def test_forgotten_overnight_timer_waits_for_morning(client, monkeypatch, pushover):
    make_project(client)
    _start_timer(client, monkeypatch, datetime(2026, 12, 1, 17, 0))
    assert _run_alerts(client, datetime(2026, 12, 2, 3, 0)) == 0
    assert _run_alerts(client, datetime(2026, 12, 2, 8, 0)) == 1


def test_no_timer_alert_when_paused_just_resumed_or_test(client, monkeypatch, pushover):
    make_project(client)
    _start_timer(client, monkeypatch, datetime(2026, 12, 1, 8, 0))
    monkeypatch.setattr(timers, "now", lambda: datetime(2026, 12, 1, 15, 30))
    client.post("/timer/1/pause", headers={"X-Requested-With": "fetch"})
    assert _run_alerts(client, datetime(2026, 12, 2, 9, 0)) == 0
    _start_timer(client, monkeypatch, datetime(2026, 12, 2, 9, 0))
    assert _run_alerts(client, datetime(2026, 12, 2, 9, 45)) == 0
    assert _run_alerts(client, datetime(2026, 12, 2, 10, 5)) == 1
    with client.app.app_context():
        from timetracker.db import ex
        ex("UPDATE projects SET is_test = 1")
        ex("DELETE FROM alerts")
    assert _run_alerts(client, datetime(2026, 12, 3, 10, 5)) == 0


def test_alert_when_nightly_backup_fails(client, tmp_path, monkeypatch, pushover):
    from timetracker import backups
    from timetracker.db import ex
    make_project(client)
    day = datetime.now().replace(hour=9)
    with client.app.app_context():
        ex("INSERT OR REPLACE INTO settings(key, value) VALUES ('backup_dir', ?)", (str(tmp_path / "gone"),))
        with pytest.raises(RuntimeError):
            backups.run("manual")
    assert _run_alerts(client, day) == 0  # its result was on the screen
    with client.app.app_context():
        with pytest.raises(RuntimeError):
            backups.run("nightly")
    assert _run_alerts(client, day.replace(hour=3)) == 0
    assert _run_alerts(client, day.replace(hour=19)) == 0
    assert _run_alerts(client, day) == 1
    assert _run_alerts(client, day) == 0
    assert "doesn't exist" in pushover.got[0]["message"] and "Last good backup: none yet" in pushover.got[0]["message"]
    with client.app.app_context():  # a retry that works before morning needs no alert
        ex("DELETE FROM alerts")
        (tmp_path / "gone").mkdir()
        backups.run("nightly")
    assert _run_alerts(client, day) == 0


def test_alert_only_for_bill_email_that_needs_confirming(client, pushover):
    from timetracker import billpay
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1"], "invoice_date": "2026-12-04"})
    day = datetime(2026, 12, 15, 9)
    with client.app.app_context():
        assert billpay.handle_message(_bill_email("010", "250.00", "<short@bill>")) == "needs review"
    assert _run_alerts(client, day) == 1 and _run_alerts(client, day) == 0
    assert "$250.00" in pushover.got[0]["message"] and "dashboard" in pushover.got[0]["message"]
    with client.app.app_context():
        assert billpay.handle_message(_bill_email("010", "300.00", "<ok@bill>")) == "#010 paid"
    assert _run_alerts(client, day) == 0


def test_background_loop_checks_bill_without_a_page_open(client, monkeypatch):
    import threading
    from timetracker import billpay, mailer
    from timetracker.db import ex
    with client.app.app_context():
        ex("UPDATE settings SET value = '1' WHERE key = 'billpay_enabled'")
    monkeypatch.setattr(mailer, "configured", lambda: True)
    checked = threading.Event()
    monkeypatch.setattr(billpay, "fetch", checked.set)
    monkeypatch.setattr("timetracker.app.backups.due", lambda: False)
    monkeypatch.setattr("timetracker.app.time.sleep", lambda s: threading.Event().wait())  # one round only
    client.app.start_background()
    assert checked.wait(10)


# -------------------------------------------------------------------------------- overlapping time entries

def _entry(client, start, end, total="", task=1, day="2026-11-03"):
    client.post("/entries/new", data={"task_id": str(task), "entry_date": day, "start_time": start, "end_time": end,
                                      "total": total})


def _overlaps(client, **scope):
    from timetracker import overlaps
    with client.app.app_context():
        return [[e["id"] for e in o["entries"]] for o in overlaps.find(**scope)]


@pytest.mark.parametrize("entries, expected", [
    ([("09:00", "11:00"), ("10:00", "12:00")], [[1, 2]]),
    ([("09:00", "11:00"), ("11:00", "12:00")], []),                                  # back to back
    ([("09:00", "12:00", "2:00"), ("10:00", "11:00")], []),                          # paused for the other task
    ([("09:00", "12:00", "2:30"), ("10:00", "11:00")], [[1, 2]]),                    # not paused for long enough
    ([("09:00", "12:00", "2:00"), ("10:00", "11:00"), ("11:00", "12:00")], [[1, 2, 3]]),  # each pair fits, all three don't
    ([("09:00", "10:00", "2:00"), ("10:00", "11:00")], []),                          # time added by hand, no overlap
    ([("09:00", "11:00"), ("09:00", "11:00"), ("11:00", "12:00")], [[1, 2]]),        # the third has no part in it
    ([("", "", "1:00"), ("09:00", "10:00")], []),
])
def test_overlap_rules(client, entries, expected):
    make_project(client)
    for e in entries:
        _entry(client, *e)
    assert [sorted(o) for o in _overlaps(client)] == expected


def test_overlap_past_midnight(client):
    make_project(client)
    _entry(client, "23:00", "01:00")
    _entry(client, "00:30", "01:30", day="2026-11-04")
    assert _overlaps(client) == [[1, 2]]


def test_overlap_is_shown_never_blocks_and_can_be_kept(client):
    import re
    make_project(client)
    _entry(client, "09:00", "11:00")
    _entry(client, "10:00", "12:00", task=2)
    pages = ("/", "/entries?period=all", "/tasks/1", "/projects/1?tab=entries", "/invoices/new?project_id=1", "/entries/1")
    for url in pages:
        assert "Time entries overlap." in client.get(url).data.decode(), url
    key = re.search(r'name="key" value="(\w+)"', client.get("/entries/1").data.decode()).group(1)
    client.post("/entries/overlap-ok", data={"key": key})
    for url in pages:
        assert "Time entries overlap." not in client.get(url).data.decode(), url
    client.post("/entries/2", data={"start_time": "10:30", "end_time": "12:00", "total": "1:30"})
    assert _overlaps(client) == [[1, 2]]  # changed, so it is asked again
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1", "2"], "invoice_date": "2026-12-04"})
    assert "Time entries overlap." in client.get("/invoices/1").data.decode()
    client.post("/invoices/1/status", data={"status": "sent"})
    assert _overlaps(client) == []  # history now
    _entry(client, "09:15", "09:45")  # new time on top of time already billed
    assert _overlaps(client) == [[1, 3]]


def test_overlap_ignores_test_projects_and_non_billable_time(client):
    from timetracker.db import ex
    make_project(client)
    client.post("/projects/new", data={"name": "Practice", "client_id": "1", "billing_cycle": "adhoc", "is_test": "on", "status": "open"})
    client.post("/projects/2/tasks", data={"name": "Play"})
    _entry(client, "09:00", "11:00")
    _entry(client, "09:00", "11:00", task=3)
    assert _overlaps(client) == []
    _entry(client, "09:00", "11:00", task=2)
    assert _overlaps(client) == [[1, 3]]
    with client.app.app_context():
        ex("UPDATE tasks SET billable = 0 WHERE id = 2")
    assert _overlaps(client) == []


# --------------------------------------------------------------------------------------- time detail report

def test_time_detail_report(client, monkeypatch):
    from timetracker import invoicing as inv_mod, mailer
    make_project(client)
    client.post("/settings", data={"my_name": "Test Person", "rounding_minutes": "15"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "start_time": "09:00", "end_time": "11:00",
                                      "total": "1:50", "notes": "=1+1 <b>private & odd"})
    _entry(client, "13:00", "14:00", day="2026-11-04")
    _entry(client, "15:00", "16:00", task=2)
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "entry_id": ["1", "2", "3"], "invoice_date": "2026-12-04"})
    page = client.get("/invoices/1").data.decode()
    assert "Time detail report" in page and "private &amp; odd" in page
    assert "Time detail" not in client.get("/invoices/1/print").data.decode()
    with client.app.app_context():
        groups = inv_mod.time_detail(1)
        assert [(g["title"], g["seconds"], g["line"]["qty"]) for g in groups] == \
            [("New Price Matrix", 170 * 60, 3.0), ("Weekly Meetings", 3600, 1.0)]
    for notes in ("", "&notes=1"):
        r = client.get("/invoices/1/time-detail?format=pdf" + notes)
        assert r.data.startswith(b"%PDF") and "Time detail 010 - Acme LLC.pdf" in r.headers["Content-Disposition"]
        ws = openpyxl.load_workbook(io.BytesIO(client.get("/invoices/1/time-detail?format=xlsx" + notes).data)).active
        cells = [c for row in ws.iter_rows() for c in row if c.value is not None]
        assert any("Billed on the invoice: 3.00 hours at $150.00" in str(c.value) for c in cells)
        note = [c for c in cells if "private" in str(c.value)]
        assert [c.data_type for c in note] == (["s"] if notes else [])  # text, not a formula
    # never goes out with the invoice
    sent = {}
    monkeypatch.setenv("SMTP_USER", "me@mycompany.com")
    monkeypatch.setenv("SMTP_PASSWORD", "x")
    monkeypatch.setattr(mailer, "send", lambda *a, **k: sent.update(k))
    client.post("/invoices/1/send", data={"to": "ap@acme.com", "subject": "s", "body": "b", "attach_pdf": "1", "attach_xlsx": "1"})
    assert [a[0] for a in sent["attachments"]] == ["Invoice 010 - Acme LLC.pdf", "Invoice 010 - Acme LLC.xlsx"]


def test_time_detail_without_entries(client):
    make_project(client)
    client.post("/projects/1/expenses", data={"name": "Hosting", "amount": "10", "expense_date": "2026-11-03"})
    client.post("/invoices/new", data={"project_id": "1", "create": "1", "expense_id": ["1"], "invoice_date": "2026-12-04"})
    assert "no time entries on this invoice" in client.get("/invoices/1/time-detail", follow_redirects=True).data.decode()
