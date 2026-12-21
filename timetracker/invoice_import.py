"""Read invoices made in the old Excel template so they can be kept as history.

Cells are found by their labels ("INVOICE #", "DATE", "Due Date", "DESCRIPTION",
"QTY", "UNIT PRICE", "SUBTOTAL"), so small layout differences between months are fine.
"""
import io
import re
from datetime import date, datetime, timedelta

import openpyxl
from openpyxl.utils.datetime import to_excel

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]


def _label(v):
    return re.sub(r"[^a-z#]", "", str(v or "").lower())


def _num(v):
    """Numbers, including a quantity Excel turned into a date (4.75 shown as 1900-01-04 18:00)."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return round(float(to_excel(v)), 4)
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace("$", "").replace(",", ""))
    except ValueError:
        return None


def _date(ws, v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        m = re.fullmatch(r"=\s*([A-Z]+\d+)\s*([+-])\s*(\d+)", v.strip())  # e.g. =F8+14
        if m:
            base = _date(ws, ws[m.group(1)].value)
            if base:
                n = int(m.group(3))
                return base + timedelta(days=n if m.group(2) == "+" else -n)
        try:
            return datetime.strptime(v.strip()[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _right_of(ws, cell):
    for col in range(cell.column + 1, ws.max_column + 1):
        v = ws.cell(cell.row, col).value
        if v not in (None, ""):
            return v
    return None


def parse_invoice(data, filename=""):
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb.active
    found = {}
    for row in ws.iter_rows():
        for c in row:
            lab = _label(c.value)
            if lab in ("invoice#", "date", "duedate", "billto", "description", "subtotal", "total") and lab not in found:
                found[lab] = c
    if "invoice#" not in found or "description" not in found:
        raise ValueError("doesn't look like an invoice (no INVOICE # or DESCRIPTION heading)")
    number = str(_right_of(ws, found["invoice#"]) or "").strip()
    inv_date = _date(ws, _right_of(ws, found["date"])) if "date" in found else None
    due = _date(ws, _right_of(ws, found["duedate"])) if "duedate" in found else None
    bill_to = ws.cell(found["billto"].row + 1, found["billto"].column).value if "billto" in found else None

    head = found["description"].row
    cols = {}
    for c in ws[head]:
        lab = _label(c.value)
        if lab in ("description", "qty", "unitprice", "amount"):
            cols[lab] = c.column
    stop = found["subtotal"].row if "subtotal" in found else ws.max_row + 1
    lines = []
    for r in range(head + 1, stop):
        desc = ws.cell(r, cols["description"]).value
        if desc in (None, "") or _label(desc) in ("subtotal", "total"):
            continue
        qty = _num(ws.cell(r, cols["qty"]).value) if "qty" in cols else None
        price = _num(ws.cell(r, cols["unitprice"]).value) if "unitprice" in cols else None
        if price is None and "amount" in cols:
            price = _num(ws.cell(r, cols["amount"]).value)
        lines.append({"description": str(desc).strip(), "qty": qty, "unit_price": price or 0})
    total = round(sum(round((1 if l["qty"] is None else l["qty"]) * l["unit_price"], 2) for l in lines), 2)

    # The month the invoice covers: from the file name ("Invoice - May.xlsx"), else the month before its date
    period = None
    name = filename.lower()
    for i, m in enumerate(MONTHS):
        if re.search(rf"\b{m}\b", name):
            year = inv_date.year if inv_date else date.today().year
            if inv_date and i + 1 > inv_date.month:  # e.g. a December invoice dated in January
                year -= 1
            period = date(year, i + 1, 1)
            break
    if not period and inv_date:
        first = inv_date.replace(day=1)
        period = (first - timedelta(days=1)).replace(day=1)
    return {"number": number, "invoice_date": inv_date.isoformat() if inv_date else None,
            "due_date": due.isoformat() if due else None, "bill_to": bill_to, "lines": lines, "total": total,
            "hours": round(sum(l["qty"] or 0 for l in lines), 2),
            "period": period.isoformat() if period else None, "filename": filename}
