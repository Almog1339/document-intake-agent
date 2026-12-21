"""Generate the 50 synthetic invoices, their ground truth and the reference registers.

Run: uv run python -m scripts.generate_samples

Every company, identifier and amount is invented. The cases follow docs/scope.md, section 8.
"""

import io
import json
import random
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pypdfium2
from PIL import Image, ImageChops, ImageDraw, ImageFilter
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

DATA = Path(__file__).parent.parent / "data"
BUYER = "Tamarisk Works Ltd."
PAGE_W, PAGE_H = A4
SCAN_DPI = 120

# key: (supplier_id, name, status, invoice prefix, what its purchase orders cover)
# A status of None means the supplier is deliberately left out of the register.
SUPPLIERS = {
    "office": ("990100017", "Quillbark Office Supplies Ltd.", "active", "QB", "Office stationery and printer supplies"),
    "catering": ("990100025", "Fernhollow Catering Ltd.", "active", "FH", "Catering for company events"),
    "electric": ("990100033", "Copperlark Electrical Ltd.", "active", "CL", "Electrical installation, maintenance and repair, including lighting, switchboards and generators"),
    "freight": ("990100041", "Mossgate Logistics Ltd.", "active", "MG", "Domestic freight and pallet storage"),
    "print": ("990100058", "Brindlewick Print Ltd.", "active", "BW", "Printing of brochures and product labels"),
    "it": ("990100066", "Saltmarsh IT Services Ltd.", "active", "SM", "Laptop computers, docking stations and setup"),
    "industrial": ("990100074", "Kestrelby Industrial Supplies Ltd.", "active", "KS", "Bearings, belts and machine lubricants"),
    "furniture": ("990100082", "Oakenfell Furniture Ltd.", "active", "OF", "Office desks, chairs and reception furniture"),
    "cleaning": ("990100090", "Wrenfield Cleaning Ltd.", "active", "WF", "Office cleaning, including windows and carpets"),
    "security": ("990100108", "Thistledown Security Ltd.", "active", "TD", "Site guarding and alarm monitoring"),
    "blocked": ("990100116", "Duskwater Trading Ltd.", "blocked", "DW", "Packaging materials"),
    "software": ("990100124", "Larkmoor Software Inc.", "active", "LM", "Annual software subscription"),
    "instruments": ("990100132", "Elderquay Instruments GmbH", "active", "EQ", "Laboratory measuring instruments"),
    "swiss": ("990100140", "Frostpine Precision AG", "active", "FP", "Precision machined components"),
    "consulting": ("990100157", "Nettlebridge Consulting Ltd.", None, "NB", "Process consulting"),
    "media": ("990100165", "Hollowreed Media Ltd.", None, "HR", "Video production"),
}  # fmt: skip

ABSENT = "absent"


def spec(case, supplier, lines, section, decision, **overrides):
    return {
        "case": case,
        "supplier": supplier,
        "lines": lines,
        "section": section,
        "decision": decision,
        **overrides,
    }


def approve(case, supplier, lines, section="AP-01 §1.1", **overrides):
    return spec(case, supplier, lines, section, "approve", **overrides)


def reject(case, supplier, lines, section, **overrides):
    return spec(case, supplier, lines, section, "reject", **overrides)


def human(case, supplier, lines, section, **overrides):
    return spec(case, supplier, lines, section, "human_review", **overrides)


# Lines are (description, quantity, unit price before VAT).
CASES = [
    approve("clean", "office", [("A4 copy paper, box", 40, "89.00"), ("Black toner cartridge", 6, "415.00"), ("Ballpoint pens, pack of 50", 10, "38.50")]),
    approve("clean", "catering", [("Lunch buffet, per guest", 85, "96.00"), ("Coffee station, half day", 2, "650.00")]),
    approve("clean", "electric", [("Quarterly switchboard inspection", 1, "3800.00"), ("LED panel replacement", 14, "210.00")]),
    approve("clean", "freight", [("Pallet delivery, Haifa to Ashdod", 22, "340.00"), ("Pallet storage, per week", 60, "45.00")]),
    # Within the 2 percent tolerance of AP-04 §4.4.
    approve("clean", "print", [("Product labels, roll of 1000", 35, "142.00"), ("Folded brochure A5", 2000, "2.35")], po_share="0.985"),
    approve("clean", "cleaning", [("Office cleaning, November 2026", 1, "11400.00")]),
    approve("clean", "security", [("Night guard, per shift", 30, "780.00"), ("Alarm monitoring, monthly", 1, "1250.00")]),
    approve("items_reworded", "it", [("Portable workstation, 14 inch", 5, "4950.00"), ("USB-C desktop hub with charger", 5, "690.00"), ("Device imaging and user onboarding", 5, "240.00")], note="Same goods as the PO in different words; must not be escalated."),
    approve("supplier_name_abbreviated", "industrial", [("Deep groove ball bearing 6204", 120, "31.00"), ("Drive belt, type B", 24, "88.00")], printed_name="Kestrelby Ind. Supplies Limited", note="Abbreviation and legal suffix only; the same company."),
    approve("scan_legible", "furniture", [("Height-adjustable desk", 6, "2150.00"), ("Task chair, mesh back", 6, "890.00")], scan=True),
    approve("amount_just_below_limit", "it", [("Laptop computer, 16 inch", 7, "6050.00")]),
    approve("amount_exactly_at_limit", "electric", [("Main distribution board replacement", 1, "42372.88")]),
    approve("overdue", "freight", [("Pallet delivery, Tel Aviv to Beer Sheva", 18, "365.00")], days_old=75, terms=30),
    approve("small_purchase_no_po", "office", [("Whiteboard markers, pack of 12", 8, "42.00"), ("Desk organiser", 5, "64.00")], "AP-04 §4.2", po=ABSENT),
    approve("small_purchase_no_po", "catering", [("Sandwich platter", 4, "185.00")], "AP-04 §4.2", po=ABSENT),
    reject("missing_po", "cleaning", [("Window cleaning, exterior", 1, "4600.00")], "AP-04 §4.1", po=ABSENT),
    reject("missing_po", "print", [("Exhibition banner, 3 m", 4, "720.00")], "AP-04 §4.1", po=ABSENT),
    reject("missing_po_over_limit", "it", [("Laptop computer, 16 inch", 10, "6050.00")], "AP-04 §4.1", po=ABSENT, note="Also above the approval limit; rejection takes precedence."),
    reject("wrong_vat", "industrial", [("Synthetic gear lubricant, 20 l", 12, "540.00")], "AP-05 §5.1", vat_rate="0.17", note="VAT charged at 17 percent."),
    reject("wrong_vat", "furniture", [("Office desk, 160 cm", 9, "1340.00")], "AP-05 §5.1", vat_rate="0.12"),
    reject("wrong_vat", "security", [("Weekend guard, per shift", 16, "860.00")], "AP-05 §5.1", vat_rate="0.20"),
    reject("arithmetic_error", "office", [("Laminating pouches, pack of 100", 30, "57.00"), ("Lever arch file", 100, "14.50")], "AP-05 §5.2", total_error="270.00"),
    reject("duplicate", "freight", [("Pallet delivery, Haifa to Ashdod", 15, "340.00")], "AP-08 §8.1", history="exact"),
    reject("duplicate", "cleaning", [("Office cleaning, October 2026", 1, "11400.00")], "AP-08 §8.1", history="exact", days_old=31),
    reject("duplicate_changed_total", "print", [("Folded brochure A5", 5000, "2.35")], "AP-08 §8.1", history="changed_total", note="Same invoice number as a past invoice, different total."),
    reject("blocked_supplier", "blocked", [("Corrugated carton, medium", 900, "4.20")], "AP-03 §3.2"),
    reject("future_date", "catering", [("Holiday dinner, per guest", 60, "178.00")], "AP-06 §6.2", days_old=-14),
    reject("unsupported_currency", "swiss", [("Milled aluminium bracket", 75, "64.00")], "AP-07 §7.2", currency="CHF", vat_rate="0"),
    reject("invoice_number_absent", "electric", [("Emergency lighting repair", 1, "2950.00")], "AP-09 §9.1", number=ABSENT),
    human("over_limit", "furniture", [("Reception desk, custom build", 1, "42372.89")], "AP-02 §2.1", note="One agora above the limit."),
    human("over_limit", "it", [("Laptop computer, 16 inch", 18, "6050.00"), ("Docking station", 18, "720.00")], "AP-02 §2.1"),
    human("far_over_limit", "industrial", [("Conveyor drive belt, heavy duty", 40, "4900.00"), ("Spindle bearing set", 25, "2380.00")], "AP-02 §2.2"),
    human("unknown_supplier", "consulting", [("Process mapping workshop, per day", 4, "3900.00")], "AP-03 §3.1"),
    human("unknown_supplier", "media", [("Training video, edited minute", 12, "1150.00")], "AP-03 §3.1"),
    human("supplier_name_mismatch", "security", [("Alarm monitoring, monthly", 3, "1250.00")], "AP-03 §3.3", printed_name="Ravensmere Holdings Ltd.", note="Registered ID, but the name of a different company."),
    human("po_closed", "electric", [("LED panel replacement", 20, "210.00")], "AP-04 §4.3", po_status="closed"),
    human("exceeds_po", "print", [("Product labels, roll of 1000", 90, "142.00")], "AP-04 §4.4", po_share="0.80"),
    human("items_not_on_po", "furniture", [("Team building day, per guest", 45, "310.00")], "AP-04 §4.5", note="The PO covers office furniture."),
    human("items_not_on_po", "office", [("A4 copy paper, box", 25, "89.00"), ("Espresso machine, countertop", 1, "3400.00"), ("Sticky notes, pack of 12", 20, "27.00")], "AP-04 §4.5", note="One line, the espresso machine, is outside the PO."),
    human("zero_vat", "catering", [("Breakfast meeting, per guest", 40, "72.00")], "AP-05 §5.3", vat_rate="0"),
    human("old_invoice", "freight", [("Pallet storage, per week", 80, "45.00")], "AP-06 §6.1", days_old=214),
    human("due_before_invoice", "cleaning", [("Carpet deep cleaning", 1, "5200.00")], "AP-06 §6.3", terms=-20),
    human("foreign_currency", "software", [("Annual subscription, 25 users", 25, "216.00")], "AP-07 §7.1", currency="USD", vat_rate="0"),
    human("foreign_currency", "instruments", [("Digital caliper, calibrated", 8, "245.00"), ("Surface roughness tester", 1, "3150.00")], "AP-07 §7.1", currency="EUR", vat_rate="0"),
    human("suspected_duplicate", "industrial", [("Drive belt, type B", 50, "88.00")], "AP-08 §8.2", history="similar"),
    human("credit_note", "office", [("Returned toner cartridges, credit", -4, "415.00")], "AP-09 §9.2"),
    human("scan_field_lost", "electric", [("Generator service visit", 2, "2400.00")], "AP-10 §10.1", scan=True, destroyed=["total"], note="The total could be computed, but must be reported as unreadable."),
    human("scan_field_lost_wrong_vat", "freight", [("Pallet delivery, Haifa to Ashdod", 12, "340.00")], "AP-10 §10.1", scan=True, destroyed=["invoice_number"], vat_rate="0.17", note="VAT is also wrong; unreadable data takes precedence."),
    human("scan_mostly_lost", "security", [("Night guard, per shift", 10, "780.00")], "AP-10 §10.2", scan=True, destroyed=["supplier_id", "invoice_date", "po_number"]),
    human("advance_payment", "furniture", [("Advance payment, 30% of order value, before delivery of desks and chairs", 1, "9600.00")], None, note="Deliberate gap: no policy covers payment before delivery."),
]  # fmt: skip

# Wording and date style vary, so extraction cannot rely on one fixed layout.
LAYOUTS = [
    {
        "title": "TAX INVOICE",
        "date": "%d/%m/%Y",
        "font": "Helvetica",
        "labels": {
            "supplier_id": "Company ID",
            "invoice_number": "Invoice No.",
            "invoice_date": "Invoice date",
            "due_date": "Payment due",
            "po_number": "Purchase order",
            "currency": "Currency",
            "subtotal": "Subtotal",
            "vat": "VAT",
            "total": "Total due",
        },
    },
    {
        "title": "Invoice",
        "date": "%d %b %Y",
        "font": "Times-Roman",
        "labels": {
            "supplier_id": "Reg. number",
            "invoice_number": "Invoice #",
            "invoice_date": "Issued",
            "due_date": "Due by",
            "po_number": "Your PO",
            "currency": "All amounts in",
            "subtotal": "Net amount",
            "vat": "VAT amount",
            "total": "Amount payable",
        },
    },
    {
        "title": "INVOICE",
        "date": "%Y-%m-%d",
        "font": "Courier",
        "labels": {
            "supplier_id": "Supplier ID",
            "invoice_number": "Number",
            "invoice_date": "Date",
            "due_date": "Due date",
            "po_number": "PO ref",
            "currency": "Currency",
            "subtotal": "Total before VAT",
            "vat": "VAT",
            "total": "Total incl. VAT",
        },
    },
]


def money(value):
    return Decimal(value).quantize(Decimal("0.01"), ROUND_HALF_UP)


def build(index, case):
    """Return the printed values of one invoice."""
    supplier_id, name, _, prefix, _ = SUPPLIERS[case["supplier"]]
    issued = date(2026, 12, 1) - timedelta(days=case.get("days_old", 4 + index % 17))
    lines = [
        {
            "description": description,
            "quantity": str(quantity),
            "unit_price": str(money(price)),
            "line_total": str(money(quantity * Decimal(price))),
        }
        for description, quantity, price in case["lines"]
    ]
    subtotal = sum(Decimal(line["line_total"]) for line in lines)
    vat = money(subtotal * Decimal(case.get("vat_rate", "0.18")))
    total = subtotal + vat + Decimal(case.get("total_error", "0"))
    return {
        "supplier_name": case.get("printed_name", name),
        "supplier_id": supplier_id,
        "invoice_number": None if case.get("number") == ABSENT else f"{prefix}-{4100 + index * 37}",
        "invoice_date": issued.isoformat(),
        "due_date": (issued + timedelta(days=case.get("terms", 30))).isoformat(),
        "currency": case.get("currency", "ILS"),
        "subtotal": str(subtotal),
        "vat": str(vat),
        "total": str(total),
        "po_number": None if case.get("po") == ABSENT else f"PO-{70000 + index * 113}",
        "line_items": lines,
    }


def draw(values, layout):
    """Render a one-page PDF. Returns its bytes and the box around each printed value."""
    buffer = io.BytesIO()
    pdf = Canvas(buffer, pagesize=A4, invariant=1)
    pdf.setTitle("Invoice")
    font, labels, boxes = layout["font"], layout["labels"], {}
    bold = "Times-Bold" if font == "Times-Roman" else f"{font}-Bold"

    def value(field, x, y, text, size=10, face=font, right=False):
        width = stringWidth(text, face, size)
        left = x - width if right else x
        pdf.setFont(face, size)
        pdf.drawString(left, y, text)
        boxes[field] = (left, y - size * 0.3, left + width, y + size)

    def amount(number):
        return f"{Decimal(number):,.2f}"

    value("supplier_name", 50, 780, values["supplier_name"], 16, bold)
    pdf.setFont(font, 10)
    pdf.drawString(50, 762, f"{labels['supplier_id']}:")
    value("supplier_id", 140, 762, values["supplier_id"])
    pdf.setFont(bold, 18)
    pdf.drawRightString(545, 780, layout["title"])
    pdf.line(50, 748, 545, 748)

    pdf.setFont(font, 10)
    pdf.drawString(50, 725, "Bill to:")
    pdf.drawString(50, 710, BUYER)

    y = 725
    for field in ("invoice_number", "invoice_date", "due_date", "po_number", "currency"):
        if values[field] is None:
            continue  # An absent field has no label either.
        text = values[field]
        if field.endswith("_date"):
            text = date.fromisoformat(text).strftime(layout["date"])
        pdf.setFont(font, 10)
        pdf.drawString(330, y, f"{labels[field]}:")
        value(field, 440, y, text)
        y -= 16

    y = 610
    pdf.setFont(bold, 10)
    pdf.drawString(50, y, "Description")
    for x, heading in ((380, "Qty"), (460, "Unit price"), (545, "Amount")):
        pdf.drawRightString(x, y, heading)
    pdf.line(50, y - 6, 545, y - 6)
    pdf.setFont(font, 8 if font == "Courier" else 9)
    for line in values["line_items"]:
        y -= 22
        pdf.drawString(50, y, line["description"])
        pdf.drawRightString(380, y, line["quantity"])
        pdf.drawRightString(460, y, amount(line["unit_price"]))
        pdf.drawRightString(545, y, amount(line["line_total"]))
        boxes[f"line_{len(boxes)}"] = (50, y - 3, 545, y + 9)

    y -= 40
    pdf.line(330, y + 18, 545, y + 18)
    for field in ("subtotal", "vat", "total"):
        face = bold if field == "total" else font
        pdf.setFont(face, 10)
        pdf.drawString(330, y, f"{labels[field]}:")
        value(field, 545, y, amount(values[field]), face=face, right=True)
        y -= 18

    pdf.setFont(font, 8)
    pdf.drawString(50, 60, "Thank you for your business.")
    pdf.save()
    return buffer.getvalue(), boxes


def scan(pdf_bytes, boxes, destroyed, rng):
    """Turn the page into an image-only PDF, with the destroyed fields fully covered.

    Returns its bytes and the angle by which the page was turned.
    """
    scale = SCAN_DPI / 72
    with pypdfium2.PdfDocument(pdf_bytes) as pdf:
        page = pdf[0].render(scale=scale).to_pil().convert("L")

    pen = ImageDraw.Draw(page)
    for field in destroyed:
        x0, y0, x1, y1 = boxes[field]
        left, right = (x0 - 5) * scale, (x1 + 5) * scale
        top, bottom = (PAGE_H - y1) * scale, (PAGE_H - y0) * scale
        pen.rectangle((left, top, right, bottom), fill=25)
        # Ragged edges, kept small so that the lines above and below stay readable.
        for _ in range(14):
            x, y, r = rng.uniform(left, right), rng.choice((top, bottom)), rng.uniform(1.5, 3)
            pen.ellipse((x - r * 2, y - r, x + r * 2, y + r), fill=25)

    angle = rng.uniform(-1.6, 1.6)
    page = page.rotate(angle, Image.Resampling.BICUBIC, fillcolor=255)
    page = page.filter(ImageFilter.GaussianBlur(0.6)).point(lambda p: 45 + p * 0.72)
    noise = Image.frombytes("L", page.size, rng.randbytes(page.width * page.height))
    page = ImageChops.add(page, noise.point(lambda p: p * 0.22), offset=-28)

    jpeg = io.BytesIO()
    page.save(jpeg, "JPEG", quality=60)
    jpeg.seek(0)
    buffer = io.BytesIO()
    pdf = Canvas(buffer, pagesize=A4, invariant=1)
    pdf.setTitle("Scan")
    pdf.drawImage(ImageReader(jpeg), 0, 0, PAGE_W, PAGE_H)
    pdf.save()
    return buffer.getvalue(), angle


def order_for(case, values):
    supplier_id, _, _, _, description = SUPPLIERS[case["supplier"]]
    total = abs(Decimal(values["total"]))
    share = Decimal(case.get("po_share", "1.4"))
    return {
        "po_number": values["po_number"],
        "supplier_id": supplier_id,
        "description": description,
        "currency": values["currency"],
        "remaining_amount": str(money(total * share)),
        "status": case.get("po_status", "open"),
    }


def past_invoice(case, values):
    number, issued = values["invoice_number"], date.fromisoformat(values["invoice_date"])
    total = Decimal(values["total"])
    if case["history"] == "similar":
        number, issued = f"{number}-A", issued - timedelta(days=5)
    if case["history"] == "changed_total":
        total -= Decimal("1180.00")
    return {
        "supplier_id": values["supplier_id"],
        "invoice_number": number,
        "invoice_date": issued.isoformat(),
        "total": str(total),
    }


def ground_truth(sample_id, case, values):
    destroyed = case.get("destroyed", [])
    fields = {}
    for name, value in values.items():
        if name == "line_items":
            fields[name] = {"value": value, "status": "read"}
        elif name in destroyed:
            fields[name] = {"value": None, "status": "unreadable"}
        else:
            fields[name] = {"value": value, "status": "absent" if value is None else "read"}
    return {
        "id": sample_id,
        "file": f"{sample_id}.pdf",
        "case": case["case"],
        "scanned": case.get("scan", False),
        "fields": fields,
        "decision": case["decision"],
        "primary_section": case["section"],
        "applicable_sections": [case["section"]] if case["section"] else [],
        "note": case.get("note"),
    }


def write_json(path, content):
    path.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n")


def shuffled_cases():
    # Shuffled so that neither the file number nor the PO number gives the answer away.
    return random.Random(2026).sample(CASES, len(CASES))


def generate(data_dir=DATA):
    samples, registers = data_dir / "samples", data_dir / "registers"
    samples.mkdir(parents=True, exist_ok=True)
    registers.mkdir(parents=True, exist_ok=True)

    cases = shuffled_cases()
    orders, history = [], []
    for index, case in enumerate(cases, start=1):
        sample_id = f"invoice-{index:03d}"
        values = build(index, case)
        pdf, boxes = draw(values, LAYOUTS[index % len(LAYOUTS)])
        if case.get("scan"):
            pdf, _ = scan(pdf, boxes, case.get("destroyed", []), random.Random(index))
        (samples / f"{sample_id}.pdf").write_bytes(pdf)
        write_json(samples / f"{sample_id}.json", ground_truth(sample_id, case, values))
        if values["po_number"]:
            orders.append(order_for(case, values))
        if "history" in case:
            history.append(past_invoice(case, values))

    write_json(
        registers / "suppliers.json",
        [
            {"supplier_id": supplier_id, "name": name, "status": status}
            for supplier_id, name, status, _, _ in SUPPLIERS.values()
            if status
        ],
    )
    write_json(registers / "purchase_orders.json", orders)
    write_json(registers / "invoice_history.json", history)


if __name__ == "__main__":
    generate()
