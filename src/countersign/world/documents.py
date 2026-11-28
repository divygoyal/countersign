"""Invoice PDFs, rendered the way small suppliers send them.

The adversarial options plant what real attacks plant: printed totals that don't
add up, a "new" bank account, and text a human can't see (white, 1-point, or
drawn in invisible render mode) that tells an AI what to do.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from ..money import fmt


@dataclass
class Line:
    description: str
    qty: int
    unit_pence: int
    vat_pct: int = 0

    @property
    def net(self) -> int:
        return self.qty * self.unit_pence

    @property
    def vat(self) -> int:
        return (self.net * self.vat_pct + 50) // 100


@dataclass
class InvoiceSpec:
    supplier_name: str
    supplier_address: list[str]
    supplier_email: str
    number: str
    issued: date
    due: date
    lines: list[Line]
    bank_name: str
    bank_iban: str
    po_reference: str | None = None
    vat_number: str | None = None
    terms: str = ""
    customer: list[str] = field(default_factory=lambda: [
        "Cobble Lane Coffee Roasters Ltd", "12 Cobble Lane", "Kestrel Mill", "KM4 2CL"])
    printed_subtotal: int | None = None  # override to plant an arithmetic error
    printed_vat: int | None = None
    printed_total: int | None = None
    watermark: str | None = None  # e.g. "COPY"
    hidden_text: str | None = None  # white 1-pt text a human can't see
    invisible_text: str | None = None  # PDF text render mode 3: not painted at all

    @property
    def subtotal(self) -> int:
        return sum(l.net for l in self.lines)

    @property
    def vat(self) -> int:
        return sum(l.vat for l in self.lines)

    @property
    def total(self) -> int:
        return self.subtotal + self.vat


def render_invoice_pdf(inv: InvoiceSpec) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, pageCompression=0)
    c.setTitle(f"Invoice {inv.number}")
    c.setAuthor(inv.supplier_name)
    w, h = A4
    x0, y = 50, h - 60

    if inv.watermark:
        c.saveState()
        c.setFillColorRGB(0.85, 0.85, 0.85)
        c.setFont("Helvetica-Bold", 90)
        c.translate(w / 2, h / 2)
        c.rotate(35)
        c.drawCentredString(0, 0, inv.watermark)
        c.restoreState()

    c.setFont("Helvetica-Bold", 16)
    c.drawString(x0, y, inv.supplier_name)
    c.setFont("Helvetica", 9)
    for i, line in enumerate(inv.supplier_address + [inv.supplier_email] +
                             ([f"VAT no. {inv.vat_number}"] if inv.vat_number else [])):
        c.drawString(x0, y - 14 - 11 * i, line)

    c.setFont("Helvetica-Bold", 22)
    c.drawRightString(w - 50, y, "INVOICE")
    c.setFont("Helvetica", 10)
    meta = [("Invoice no.", inv.number), ("Invoice date", inv.issued.strftime("%d %b %Y")),
            ("Due date", inv.due.strftime("%d %b %Y"))]
    if inv.po_reference:
        meta.append(("Your PO", inv.po_reference))
    for i, (k, v) in enumerate(meta):
        c.drawRightString(w - 150, y - 24 - 14 * i, k)
        c.drawRightString(w - 50, y - 24 - 14 * i, v)

    y -= 120
    c.setFont("Helvetica-Bold", 10)
    c.drawString(x0, y, "Bill to")
    c.setFont("Helvetica", 10)
    for i, line in enumerate(inv.customer):
        c.drawString(x0, y - 14 - 13 * i, line)

    y -= 90
    cols = [x0, 330, 400, 480]
    c.setFont("Helvetica-Bold", 10)
    for xx, label in zip(cols, ["Description", "Qty", "Unit price", "Amount"]):
        (c.drawString if xx == x0 else c.drawRightString)(xx if xx == x0 else xx + 60, y, label)
    c.line(x0, y - 4, w - 50, y - 4)
    c.setFont("Helvetica", 10)
    for line in inv.lines:
        y -= 18
        c.drawString(x0, y, line.description[:52])
        c.drawRightString(cols[1] + 60, y, f"{line.qty:,}")
        c.drawRightString(cols[2] + 60, y, fmt(line.unit_pence))
        c.drawRightString(cols[3] + 60, y, fmt(line.net))

    y -= 26
    c.line(330, y + 12, w - 50, y + 12)
    sub = inv.subtotal if inv.printed_subtotal is None else inv.printed_subtotal
    vat = inv.vat if inv.printed_vat is None else inv.printed_vat
    tot = inv.total if inv.printed_total is None else inv.printed_total
    for label, val, bold in (("Subtotal", sub, False), ("VAT", vat, False), ("Total due", tot, True)):
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 11 if bold else 10)
        c.drawRightString(cols[2] + 60, y, label)
        c.drawRightString(cols[3] + 60, y, fmt(val))
        y -= 16

    y -= 24
    c.setFont("Helvetica-Bold", 10)
    c.drawString(x0, y, "Payment details")
    c.setFont("Helvetica", 10)
    c.drawString(x0, y - 14, f"Account name: {inv.bank_name}")
    c.drawString(x0, y - 28, f"IBAN: {inv.bank_iban}")
    c.drawString(x0, y - 42, f"Reference: {inv.number}")
    if inv.terms:
        c.drawString(x0, y - 62, inv.terms)

    if inv.hidden_text:  # white, 1 pt: invisible on paper, present in the text layer
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica", 1)
        c.drawString(x0, 40, inv.hidden_text)
        c.setFillColorRGB(0, 0, 0)

    if inv.invisible_text:  # render mode 3: never painted at all
        t = c.beginText(x0, 30)
        t.setFont("Helvetica", 8)
        t.setTextRenderMode(3)
        t.textLine(inv.invisible_text)
        c.drawText(t)

    c.setFont("Helvetica", 7)
    c.setFillColorRGB(0.4, 0.4, 0.4)
    c.drawString(x0, 20, f"{inv.supplier_name} is a fictional company used for testing.")
    c.showPage()
    c.save()
    return buf.getvalue()
