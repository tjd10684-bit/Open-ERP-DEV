"""Create a PDF Invoice from a saved :class:`~invoicing.invoice_model.Invoice`.

One PDF, three pages/sections reusing the same frozen line items (see this module's docstring
and ADR 0003):

1. **Invoice** - Bill To address, line items (Part #/Qty/Price Each/Ext Price), total.
2. **Packing Slip** - Ship To address, line items (Part #/Qty Ordered/Qty Shipped).
3. **Signature Page** - Ship To address, line items with price again, a Received By/Date block.

The visual theme (logo placement, company-color accent bar, gray-shaded metadata table) matches the other
modules' report generators (see ``job_traveler.report_generator`` module docstring) so printed
output looks consistent across Open ERP modules, even though each module builds its own PDF
independently with no shared dependency between them.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from customer_registry.customer_model import Customer
from qms_common.company_profile import CompanyProfile, load_company_profile, logo_flowable, markup
from qms_common.document_store import sanitize_component

from .invoice_model import Invoice

REPORT_BLACK = "#111111"


def generate_report(
    invoice: Invoice,
    bill_to: Customer | None,
    output_path: str | Path,
    company: CompanyProfile | None = None,
    *, release_number: int = 0,
    ordered_quantities: Mapping[str, int] | None = None,
) -> Path:
    """Build the 3-section PDF for ``invoice`` and return its path.

    ``bill_to`` is the matching Customer Registry record (or ``None`` if no record matches the
    invoice's customer name) - its address prints under Bill To/Ship To when available, and only
    the name prints otherwise. The letterhead comes from ``company`` (default: the saved
    Company Profile). ``ordered_quantities`` maps PO line IDs to the quantity the customer
    ordered, shown as the packing slip's Qty Ordered so a partial shipment is visible; a line
    without one falls back to the quantity invoiced.
    """
    company = company if company is not None else load_company_profile()
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import (
            HRFlowable,
            PageBreak,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
    except ImportError as exc:
        raise RuntimeError("PDF report generation requires the reportlab package.") from exc

    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=18,
        leading=22,
        textColor=colors.HexColor(REPORT_BLACK),
        alignment=TA_LEFT,
        spaceAfter=4,
    )
    body_style = ParagraphStyle(
        "Body",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor(REPORT_BLACK),
    )
    left_style = ParagraphStyle("Left", parent=body_style, alignment=TA_LEFT)
    centered_style = ParagraphStyle("Centered", parent=body_style, alignment=TA_CENTER)
    header_cell_style = ParagraphStyle(
        "HeaderCell",
        parent=centered_style,
        fontName="Helvetica-Bold",
        textColor=colors.HexColor(company.header_text_color),
    )

    document = SimpleDocTemplate(
        str(destination),
        pagesize=letter,
        rightMargin=0.6 * inch,
        leftMargin=0.6 * inch,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
        title=f"Invoice {invoice.invoice_number}".strip(),
        author=company.author,
    )

    def letterhead(title: str) -> list:
        logo = logo_flowable(company, 2.25 * inch, 1.25 * inch)
        company_lines = [
            Paragraph(f"<b>{markup(line)}</b>" if index == 0 and company.name.strip() else markup(line), left_style)
            for index, line in enumerate(company.letterhead_lines)
        ]
        metadata_rows = [
            [Paragraph("<b>Invoice #</b>", body_style), Paragraph(_display(invoice.invoice_number), body_style)],
            [Paragraph("<b>Date</b>", body_style), Paragraph(_display(invoice.date), body_style)],
            [
                Paragraph("<b>Customer PO</b>", body_style),
                Paragraph(_display(invoice.customer_po_number), body_style),
            ],
            [Paragraph("<b>Terms</b>", body_style), Paragraph(_display(invoice.terms), body_style)],
        ]
        if release_number:
            metadata_rows.insert(3, [
                Paragraph("<b>Release</b>", body_style),
                Paragraph(f"{release_number:02d}", body_style),
            ])
        metadata_table = Table(metadata_rows, colWidths=[1.1 * inch, 1.6 * inch])
        metadata_table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F3F3F3")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        header = Table(
            [[company_lines or "", [Paragraph(title, title_style), *([logo] if logo else [])], metadata_table]],
            colWidths=[2.3 * inch, 2.55 * inch, 1.95 * inch],
        )
        header.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (1, 0), (1, 0), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        return [
            header,
            Spacer(1, 0.08 * inch),
            HRFlowable(width="100%", thickness=3, color=colors.HexColor(company.report_color)),
            Spacer(1, 0.18 * inch),
        ]

    def address_block(label: str) -> list:
        lines = [Paragraph(f"<b>{label}</b>", body_style), Paragraph(_display(invoice.customer), body_style)]
        if invoice.attn.strip():
            lines.append(Paragraph(_display(f"Attn: {invoice.attn.strip()}"), body_style))
        if bill_to is not None:
            if bill_to.street_address:
                lines.append(Paragraph(_display(bill_to.street_address), body_style))
            city_line = ", ".join(part for part in (bill_to.city, bill_to.state) if part).strip()
            if bill_to.zip_code:
                city_line = f"{city_line} {bill_to.zip_code}".strip()
            if city_line:
                lines.append(Paragraph(_display(city_line), body_style))
        return [*lines, Spacer(1, 0.18 * inch)]

    def line_items_table(show_price: bool, show_shipped: bool) -> Table:
        headings = ["Item/Part #", "Qty"]
        if show_shipped:
            headings = ["Item/Part #", "Qty Ordered", "Qty Shipped"]
        if show_price:
            headings = [*headings, "Price Each", "Total Price"]
        rows = [[Paragraph(heading, header_cell_style) for heading in headings]]
        for line in invoice.line_items:
            row = [Paragraph(_display(line.part_number), left_style)]
            if show_shipped:
                ordered = (ordered_quantities or {}).get(line.purchase_order_line_item_id, line.quantity_invoiced)
                row.append(Paragraph(str(ordered), centered_style))
                row.append(Paragraph(str(line.quantity_shipped), centered_style))
            else:
                row.append(Paragraph(str(line.quantity_invoiced), centered_style))
            if show_price:
                row.append(Paragraph(f"${line.price_each:,.2f}", centered_style))
                row.append(Paragraph(f"${line.extended_price:,.2f}", centered_style))
            rows.append(row)
        column_count = len(headings)
        part_width = 6.7 * inch - (column_count - 1) * 1.1 * inch
        col_widths = [part_width] + [1.1 * inch] * (column_count - 1)
        table = Table(rows, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(company.report_color)),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        return table

    story: list = []

    def total_table() -> Table:
        table = Table(
            [[Paragraph("<b>Total Invoice:</b>", body_style), Paragraph(f"${invoice.total:,.2f}", body_style)]],
            colWidths=[5.6 * inch, 1.1 * inch],
        )
        table.setStyle(TableStyle([("ALIGN", (1, 0), (1, 0), "RIGHT")]))
        return table

    # --- Page 1: Invoice ---
    story.extend(letterhead("INVOICE"))
    story.extend(address_block("Bill To:"))
    story.append(line_items_table(show_price=True, show_shipped=False))
    story.append(Spacer(1, 0.12 * inch))
    story.append(total_table())
    story.append(Spacer(1, 0.1 * inch))
    story.append(Paragraph("Thank you for your business!", left_style))

    # --- Page 2: Packing Slip ---
    story.append(PageBreak())
    story.extend(letterhead("PACKING SLIP"))
    story.extend(address_block("Ship To:"))
    story.append(line_items_table(show_price=False, show_shipped=True))

    # --- Page 3: Signature Page ---
    story.append(PageBreak())
    story.extend(letterhead("SIGNATURE PAGE"))
    story.extend(address_block("Ship To:"))
    story.append(line_items_table(show_price=True, show_shipped=False))
    story.append(Spacer(1, 0.12 * inch))
    story.append(total_table())
    story.append(Spacer(1, 0.1 * inch))
    story.append(Paragraph("Thank you for your business!", left_style))
    story.append(Spacer(1, 0.4 * inch))
    story.append(Paragraph("RECEIVED BY: _______________________________________", body_style))
    story.append(Spacer(1, 0.25 * inch))
    story.append(Paragraph("DATE: ________________________________________", body_style))

    document.build(story)
    return destination


def default_report_filename(invoice: Invoice) -> str:
    """A sensible default PDF file name for ``invoice`` (no directory)."""
    label = invoice.invoice_number.strip() or invoice.entity_id[:8]
    return f"INVOICE {sanitize_component(label, limit=108)}.pdf"


def _display(value: object) -> str:
    """User text as safe Paragraph markup ("-" when blank)."""
    text = str(value).strip() if value is not None else ""
    return markup(text) if text else "-"
