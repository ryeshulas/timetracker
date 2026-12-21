"""End-to-end tests through the web routes. Run: python -m pytest -q"""
import io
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


def test_invoice_on_demand_matches_sample_math(client):
    make_project(client)
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "5:30"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-04", "total": "1:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-11", "total": "0:30"})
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
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "2:00"})
    client.post("/entries/new", data={"task_id": "2", "entry_date": "2026-11-03", "total": "1:00"})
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
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-20", "total": "3:00"})
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-12-05", "total": "1:00"})  # after billing date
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
                "/entries/1", "/clients/1", "/settings", "/backup", "/invoices/new?project_id=1"]:
        assert client.get(url).status_code == 200, url
    assert "November 2026" in client.get("/").data.decode()
    r = client.post("/tasks/1/move", json={"status": "completed", "order": [1]})
    assert r.get_json()["ok"]


def test_parse_hm():
    assert util.parse_hm("1:30") == 5400 and util.parse_hm("1.5") == 5400 and util.parse_hm("90m") == 5400


def test_rounding_merging_and_client_numbering(client):
    make_project(client)
    client.post("/settings", data={"my_name": "T", "invoice_number_width": "3", "rounding_minutes": "15"})
    client.post("/projects/1/tasks", data={"name": "new price matrix "})  # same name, different case/space
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "5:05"})
    client.post("/entries/new", data={"task_id": "3", "entry_date": "2026-11-09", "total": "0:20"})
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
    client.post("/entries/new", data={"task_id": "1", "entry_date": "2026-11-03", "total": "1:00"})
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
    client.post("/entries/1", data={"task_id": "1", "entry_date": "2026-11-03", "total": "3:00"})
    with client.app.app_context():
        from timetracker.db import q
        assert q("SELECT seconds FROM time_entries", one=True)[0] == 3600
    client.post("/entries/1", data={"task_id": "1", "entry_date": "2026-11-03", "total": "3:00", "confirm_locked": "1"})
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
    assert (tmp_path / "backups").exists()


def test_forgotten_timer_flag(client, monkeypatch):
    make_project(client)
    clock = {"t": datetime(2026, 12, 1, 9, 0, 0)}
    monkeypatch.setattr(timers, "now", lambda: clock["t"])
    client.post("/timer/1/start", headers={"X-Requested-With": "fetch"})
    clock["t"] += timedelta(hours=9)
    assert client.get("/api/timers").get_json()["timers"][0]["long"] is True
