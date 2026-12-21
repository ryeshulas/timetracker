"""Invoice export to Excel (.xlsx) and PDF, laid out like Ron's existing invoice."""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.page import PageMargins

from .util import long_date, parse_date

ACCENT = "156082"       # Office "Accent 1" used for the title
ACCENT_DARK = "104862"  # Accent 1, 25% darker, used for header bars
MONEY = '_("$"* #,##0.00_);_("$"* \\(#,##0.00\\);_("$"* "-"??_);_(@_)'
DATEFMT = '[$-409]mmmm\\ d\\,\\ yyyy;@'
MIN_LINES = 15


def _addr_lines(text):
    return [l.strip() for l in (text or "").splitlines() if l.strip()]


def to_xlsx(inv, client, project, me, totals):
    wb = Workbook()
    ws = wb.active
    ws.title = "Invoice"
    for col, w in {"A": 3.75, "B": 40.75, "C": 10.75, "D": 11.5, "E": 18.75, "F": 16, "G": 3.75}.items():
        ws.column_dimensions[col].width = w
    ws.sheet_view.showGridLines = False
    f = lambda **k: Font(name="Aptos", size=k.pop("size", 10), **k)
    bar = PatternFill("solid", fgColor=ACCENT_DARK)
    white_b = f(bold=True, color="FFFFFF")
    hair = Side(style="hair")
    box = Border(left=hair, right=hair, top=hair, bottom=hair)

    ws.row_dimensions[2].height = 46.5
    ws["B2"] = me.get("my_name") or ""
    ws["B2"].font = f(size=18, bold=True, color=ACCENT)
    ws.merge_cells("E2:F2")
    ws["E2"] = "INVOICE"
    ws["E2"].font = f(size=36, color=ACCENT)
    ws["E2"].alignment = Alignment(horizontal="right")
    r = 3
    for line in [me.get("my_address1"), me.get("my_address2"),
                 ("Phone: " + me["my_phone"]) if me.get("my_phone") else None,
                 me.get("my_email")]:
        if line:
            ws.cell(r, 2, line).font = f(bold=True)
            r += 1

    ws.merge_cells("B7:C7")
    ws["B7"] = "BILL TO"
    ws["B7"].font = white_b
    ws["B7"].fill = bar
    ws["C7"].fill = bar
    bill = [client["name"]] + _addr_lines(client["address"]) if client else [""]
    for i, line in enumerate(bill):
        ws.cell(8 + i, 2, line).font = f()

    meta = [("INVOICE #", inv["number"], "@"), ("DATE", parse_date(inv["invoice_date"]), DATEFMT),
            ("Due Date", parse_date(inv["due_date"]), DATEFMT), ("Amount Due", None, MONEY)]
    for i, (label, val, fmt) in enumerate(meta):
        ws.cell(7 + i, 5, label).font = f(bold=True)
        c = ws.cell(7 + i, 6, val)
        c.number_format = fmt
        c.font = f(size=11, bold=True)
        c.alignment = Alignment(horizontal="right")
    if project:
        ws.cell(12, 2, "Project: " + project["name"]).font = f(italic=True)
    if inv["period_label"]:
        ws.cell(13, 2, inv["period_label"]).font = f(italic=True)

    def header(row, labels):
        ws.row_dimensions[row].height = 19.9
        for col, text in zip("BCDEF", labels):
            c = ws[f"{col}{row}"]
            c.value = text
            c.font = white_b
            c.fill = bar
            c.alignment = Alignment(horizontal="left" if col == "B" else "center")
        ws.merge_cells(f"B{row}:C{row}")

    def item_rows(start, lines, minimum):
        n = max(minimum, len(lines))
        for i in range(n):
            row = start + i
            ws.row_dimensions[row].height = 19.9
            ws.merge_cells(f"B{row}:C{row}")
            line = lines[i] if i < len(lines) else None
            for col in "BCDEF":
                ws[f"{col}{row}"].border = box
            if line:
                ws[f"B{row}"] = line["description"]
                ws[f"B{row}"].font = Font(name="Arial", size=11)
                if line["qty"] is not None:
                    ws[f"D{row}"] = line["qty"]
                ws[f"D{row}"].number_format = "0.00"
                ws[f"D{row}"].font = Font(name="Arial", size=11)
                ws[f"E{row}"] = line["unit_price"]
            ws[f"E{row}"].number_format = MONEY
            ws[f"F{row}"] = f'=IF(D{row}="",IF(E{row}="","",ROUND(1*E{row},2)),ROUND(D{row}*E{row},2))'
            ws[f"F{row}"].number_format = MONEY
        return start + n

    header(15, ["DESCRIPTION", "", "QTY", "UNIT PRICE", "AMOUNT"])
    end = item_rows(16, totals["work"], MIN_LINES)
    sub_row = end
    ws[f"E{sub_row}"] = "SUBTOTAL"
    ws[f"E{sub_row}"].alignment = Alignment(horizontal="right")
    ws[f"F{sub_row}"] = f"=SUM(F16:F{end - 1})"
    ws[f"F{sub_row}"].number_format = MONEY
    total_formula = f"=F{sub_row}"
    row = sub_row + 2

    if totals["expenses"]:
        header(row, ["EXPENSES", "", "", "", "AMOUNT"])
        start = row + 1
        end = item_rows(start, totals["expenses"], 0)
        ws[f"E{end}"] = "EXPENSE SUBTOTAL"
        ws[f"E{end}"].alignment = Alignment(horizontal="right")
        ws[f"F{end}"] = f"=SUM(F{start}:F{end - 1})"
        ws[f"F{end}"].number_format = MONEY
        total_formula += f"+F{end}"
        row = end + 2

    ws.row_dimensions[row].height = 30
    for col in "DEF":
        ws[f"{col}{row}"].fill = bar
    ws[f"D{row}"] = "TOTAL"
    ws[f"D{row}"].font = f(size=18, bold=True, color="FFFFFF")
    ws[f"F{row}"] = total_formula
    ws[f"F{row}"].font = f(size=18, bold=True, color="FFFFFF")
    ws[f"F{row}"].number_format = MONEY
    ws["F10"] = f"=F{row}"
    footer = me.get("invoice_footer") or ""
    if footer:
        ws.merge_cells(f"B{row}:C{row}")
        ws[f"B{row}"] = footer
        ws[f"B{row}"].font = f(bold=True, color=ACCENT)
        ws[f"B{row}"].alignment = Alignment(horizontal="center", vertical="center")
    extra = row + 2
    for text in (inv["terms"], inv["notes"]):
        if text:
            ws[f"B{extra}"] = text
            ws[f"B{extra}"].font = f()
            ws[f"B{extra}"].alignment = Alignment(wrap_text=True, vertical="top")
            ws.merge_cells(f"B{extra}:F{extra + 1}")
            ws.row_dimensions[extra].height = 19.9
            extra += 2

    ws.print_area = f"B2:F{max(extra, row + 1)}"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins = PageMargins(left=0.5, right=0.5, top=0.5, bottom=0.5)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_pdf(inv, client, project, me, totals):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.units import inch
    from reportlab.pdfgen import canvas

    from .invoicing import line_amount
    from .util import money

    accent = colors.HexColor("#" + ACCENT)
    dark = colors.HexColor("#" + ACCENT_DARK)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    c.setTitle(f"Invoice {inv['number']}")
    W, H = letter
    L, R = 0.6 * inch, W - 0.6 * inch
    y = H - 0.75 * inch

    c.setFillColor(accent)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(L, y, me.get("my_name") or "")
    c.setFont("Helvetica", 34)
    c.drawRightString(R, y - 6, "INVOICE")
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 9)
    yy = y - 18
    for line in [me.get("my_address1"), me.get("my_address2"),
                 ("Phone: " + me["my_phone"]) if me.get("my_phone") else None, me.get("my_email")]:
        if line:
            c.drawString(L, yy, line)
            yy -= 12

    top = y - 90
    c.setFillColor(dark)
    c.rect(L, top - 4, 3.3 * inch, 15, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.drawString(L + 4, top, "BILL TO")
    c.setFillColor(colors.black)
    c.setFont("Helvetica", 9)
    yy = top - 16
    for line in ([client["name"]] + _addr_lines(client["address"])) if client else []:
        c.drawString(L + 4, yy, line)
        yy -= 12
    c.setFont("Helvetica-Oblique", 9)
    if project:
        yy -= 6
        c.drawString(L + 4, yy, "Project: " + project["name"])
        yy -= 12
    if inv["period_label"]:
        c.drawString(L + 4, yy, inv["period_label"])

    mx = R - 3.0 * inch
    meta = [("INVOICE #", inv["number"]), ("DATE", long_date(inv["invoice_date"])),
            ("Due Date", long_date(inv["due_date"])), ("Amount Due", money(totals["total"]))]
    yy = top
    for label, val in meta:
        c.setFont("Helvetica-Bold", 9)
        c.drawString(mx, yy, label)
        c.setFont("Helvetica-Bold", 10)
        c.drawRightString(R, yy, val)
        yy -= 15

    cols = [L, L + 3.9 * inch, L + 4.8 * inch, L + 6.0 * inch, R]  # desc | qty | price | amount

    def table(y, title, lines, show_qty, minimum):
        c.setFillColor(dark)
        c.rect(L, y - 5, R - L, 17, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(L + 4, y, title)
        if show_qty:
            c.drawCentredString((cols[1] + cols[2]) / 2, y, "QTY")
            c.drawCentredString((cols[2] + cols[3]) / 2, y, "UNIT PRICE")
        c.drawCentredString((cols[3] + cols[4]) / 2, y, "AMOUNT")
        c.setFillColor(colors.black)
        y -= 5
        rows = max(minimum, len(lines))
        c.setStrokeColor(colors.HexColor("#999999"))
        c.setLineWidth(0.3)
        for i in range(rows):
            line = lines[i] if i < len(lines) else None
            c.line(L, y - 19, R, y - 19)
            for x in (cols[1:4] if show_qty else cols[3:4]):
                c.line(x, y, x, y - 19)
            if line:
                c.setFont("Helvetica", 10)
                desc = line["description"] or ""
                while c.stringWidth(desc, "Helvetica", 10) > (cols[1] - L - 8) and len(desc) > 3:
                    desc = desc[:-2]
                c.drawString(L + 4, y - 13, desc)
                if show_qty and line["qty"] is not None:
                    c.drawRightString(cols[2] - 6, y - 13, f"{line['qty']:.2f}")
                if show_qty:
                    c.drawRightString(cols[3] - 6, y - 13, money(line["unit_price"]))
                c.drawRightString(R - 6, y - 13, money(line_amount(line)))
            y -= 19
        return y

    y = top - 120
    y = table(y, "DESCRIPTION", totals["work"], True, 10)
    c.setFont("Helvetica", 9)
    c.drawRightString(cols[3] - 6, y - 14, "SUBTOTAL")
    c.drawRightString(R - 6, y - 14, money(totals["subtotal"]))
    y -= 36
    if totals["expenses"]:
        if y < 2.5 * inch:
            c.showPage()
            y = H - inch
        y = table(y, "EXPENSES", totals["expenses"], False, 0)
        c.setFont("Helvetica", 9)
        c.drawRightString(cols[3] - 6, y - 14, "EXPENSE SUBTOTAL")
        c.drawRightString(R - 6, y - 14, money(totals["expense_subtotal"]))
        y -= 36
    if y < 1.5 * inch:
        c.showPage()
        y = H - inch
    c.setFillColor(dark)
    c.rect(cols[1], y - 10, R - cols[1], 28, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(cols[1] + 6, y - 1, "TOTAL")
    c.drawRightString(R - 6, y - 1, money(totals["total"]))
    c.setFillColor(accent)
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString((L + cols[1]) / 2, y - 1, me.get("invoice_footer") or "")
    c.setFillColor(colors.black)
    c.setFont("Helvetica", 9)
    ty = y - 36
    for text in (inv["terms"], inv["notes"]):
        for line in (text or "").splitlines():
            c.drawString(L, ty, line)
            ty -= 12
        if text:
            ty -= 6
    c.showPage()
    c.save()
    return buf.getvalue()
