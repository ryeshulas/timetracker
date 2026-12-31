"""Invoice export to Excel (.xlsx) and PDF, laid out like Ron's existing invoice."""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.page import PageMargins

from .util import fmt_hm, hours, long_date, money, parse_date, short_date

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


def _detail_intro(inv, client, project):
    return [t for t in (client["name"] if client else "", "Project: " + project["name"] if project else "",
                        inv["period_label"] or "", "Invoice date: " + long_date(inv["invoice_date"])) if t]


def _detail_billed(g):
    """How a task's recorded time became the hours on its invoice line."""
    line = g["line"]
    if not line or line["qty"] is None:
        return ""
    return f"Billed on the invoice: {line['qty']:.2f} hours at {money(line['unit_price'])}"


def _paused(groups):
    """Does any entry have less time than its start and end times span?"""
    for g in groups:
        for e in g["entries"]:
            try:
                (h1, m1), (h2, m2) = (map(int, t.split(":")[:2]) for t in (e["start_time"], e["end_time"]))
            except (AttributeError, ValueError):
                continue
            if ((h2 * 60 + m2 - h1 * 60 - m1) % 1440) * 60 - e["seconds"] >= 120:
                return True
    return False


PAUSED_NOTE = "Total time is less than start to end where the timer was paused or time was taken off."


def detail_pdf(inv, client, project, me, groups, notes=False):
    """Every time entry behind an invoice, under the invoice line that bills it."""
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    dark = colors.HexColor("#" + ACCENT_DARK)
    base = ParagraphStyle("base", fontName="Helvetica", fontSize=9, leading=12)
    bold = ParagraphStyle("bold", parent=base, fontName="Helvetica-Bold")
    task = ParagraphStyle("task", parent=bold, fontSize=11, leading=14, spaceBefore=12, spaceAfter=4, keepWithNext=1)
    title = ParagraphStyle("title", parent=bold, fontSize=18, leading=24, textColor=colors.HexColor("#" + ACCENT))

    def p(text, style=base):
        return Paragraph(escape(text or ""), style)

    story = [p(f"Time detail for invoice {inv['number']}", title), p(me.get("my_name"), bold)]
    story += [p(t) for t in _detail_intro(inv, client, project)]
    head = ["Date", "Start", "End", "Total (h:mm)"] + (["Notes"] if notes else [])
    widths = [w * inch for w in ([0.95, 0.65, 0.65, 0.95, 4.1] if notes else [1.8, 1.8, 1.8, 1.9])]
    for g in groups:
        rows = [head] + [[short_date(e["entry_date"]), e["start_time"] or "", e["end_time"] or "", fmt_hm(e["seconds"])]
                         + ([p(e["notes"])] if notes else []) for e in g["entries"]]
        rows.append(["Recorded", "", "", fmt_hm(g["seconds"])] + ([""] if notes else []))
        table = Table(rows, colWidths=widths, repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("FONT", (0, 0), (-1, -1), "Helvetica", 9), ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
            ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 9), ("BACKGROUND", (0, 0), (-1, 0), dark),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("ALIGN", (3, 0), (3, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#999999"))]))
        story += [p(g["title"], task), table]
        if _detail_billed(g):
            story += [Spacer(1, 3), p(_detail_billed(g))]
    story += [Spacer(1, 14), p(f"Total recorded: {fmt_hm(sum(g['seconds'] for g in groups))} (h:mm)", bold)]
    if _paused(groups):
        story.append(p(PAUSED_NOTE))

    def footer(c, doc):
        c.setFont("Helvetica", 8)
        c.drawRightString(letter[0] - 0.6 * inch, 0.4 * inch, f"Page {doc.page}")
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.6 * inch, rightMargin=0.6 * inch, topMargin=0.6 * inch,
                      bottomMargin=0.7 * inch, title=f"Time detail for invoice {inv['number']}",
                      ).build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def detail_xlsx(inv, client, project, me, groups, notes=False):
    """The same list as detail_pdf, one row per time entry so it can be sorted and filtered."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Time detail"

    def text(row, col, value, **font):
        c = ws.cell(row, col, value or "")
        c.data_type = "s"  # a task or note starting with = is text, not a formula
        c.font = Font(**font)
        c.alignment = Alignment(wrap_text=col == 7, vertical="top")
        return c

    text(1, 1, f"Time detail for invoice {inv['number']}", bold=True, size=14)
    row = 2
    for t in [me.get("my_name")] + _detail_intro(inv, client, project):
        text(row, 1, t)
        row += 1
    row += 1
    head = ["Task", "Date", "Start", "End", "Total (h:mm)", "Hours"] + (["Notes"] if notes else [])
    for col, label in enumerate(head, 1):
        text(row, col, label, bold=True, color="FFFFFF").fill = PatternFill("solid", fgColor=ACCENT_DARK)
    ws.freeze_panes = ws.cell(row + 1, 1)
    first = row + 1
    for g in groups:
        for e in g["entries"]:
            row += 1
            text(row, 1, g["title"])
            ws.cell(row, 2, parse_date(e["entry_date"])).number_format = "mm/dd/yyyy"
            text(row, 3, e["start_time"])
            text(row, 4, e["end_time"])
            ws.cell(row, 5, e["seconds"] / 86400).number_format = "[h]:mm"
            ws.cell(row, 6, hours(e["seconds"])).number_format = "0.00"
            if notes:
                text(row, 7, e["notes"])
    last = row
    row += 1
    text(row, 1, "Total recorded", bold=True)
    ws.cell(row, 5, f"=SUM(E{first}:E{last})").number_format = "[h]:mm"
    ws.cell(row, 6, f"=E{row}*24").number_format = "0.00"
    row += 1
    for g in groups:
        if _detail_billed(g):
            row += 1
            text(row, 1, f"{g['title']}. {_detail_billed(g)}")
    if _paused(groups):
        text(row + 2, 1, PAUSED_NOTE)
    for col, w in zip("ABCDEFG", (34, 12, 9, 9, 13, 9, 60)):
        ws.column_dimensions[col].width = w
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
