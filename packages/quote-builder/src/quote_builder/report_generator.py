"""Create a customer-facing PDF quote report from a Quote's frozen Quote Lines.

Uses company branding, a salesperson letterhead and a letter-style customer address.
"""

from __future__ import annotations

from pathlib import Path
from random import choice

from employee_registry.persistence import EmployeeStore
from qms_common import desktop_api, document_records
from .quote_model import Quote
from .persistence import QuoteSettingsStore
from qms_common.company_profile import CompanyProfile, load_company_profile, logo_flowable, markup
from qms_common.document_store import sanitize_component

REPORT_BLACK = "#111111"


def generate_report(
    quote: Quote,
    output_path: str | Path,
    company: CompanyProfile | None = None,
    *,
    closing_messages: tuple[str, ...] | None = None,
) -> Path:
    """Build a PDF quote report from ``quote``'s frozen Quote Lines and return its path."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.pdfgen import canvas as pdf_canvas
        from reportlab.platypus import (
            Flowable,
            HRFlowable,
            LayoutError,
            PageBreakIfNotEmpty,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
    except ImportError as exc:
        raise RuntimeError("PDF report generation requires the reportlab package.") from exc

    if not quote.line_items:
        raise RuntimeError("Add at least one Quote Line before generating a report.")
    if type(quote.lead_time_weeks) is not int or quote.lead_time_weeks <= 0:
        raise ValueError("Lead time must be a whole number of weeks greater than zero.")
    company = company if company is not None else load_company_profile()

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
    right_style = ParagraphStyle("Right", parent=body_style, alignment=TA_RIGHT)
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
        bottomMargin=1.05 * inch,
        title=f"Quote {quote.quote_number}".strip(),
        author=company.author,
    )

    story = []
    client = desktop_api.current()
    load_employee = client.employee if client is not None else EmployeeStore.load
    employee = load_employee(quote.salesperson_id) if quote.salesperson_id else None
    if quote.salesperson_id and employee is None:
        raise ValueError("The quote's salesperson is missing. Select an employee before generating the PDF.")
    contact_lines = [
        employee.name if employee else "",
        *company.address_lines,
        company.phone,
        employee.work_cell_phone if employee else "",
        employee.work_email if employee else "",
    ]
    letterhead = [
        Paragraph(markup(text.strip()), centered_style)
        for text in contact_lines if text.strip()
    ]
    logo = logo_flowable(company, 1.9 * inch, 1.0 * inch)
    header = Table(
        [[
            logo,
            letterhead,
            [
                Paragraph("QUOTE", title_style),
                Paragraph(markup(_display(quote.quote_number)), body_style),
                Paragraph(f"Date requested: {markup(quote.date_requested)}", body_style)
                if quote.date_requested.strip() else "",
            ],
        ]],
        colWidths=[2.0 * inch, 3.3 * inch, 2.0 * inch],
    )
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.extend([header, Spacer(1, 0.08 * inch)])
    story.append(HRFlowable(width="100%", thickness=3, color=colors.HexColor(company.report_color)))
    story.append(Spacer(1, 0.18 * inch))

    customer = document_records.customers().for_record("quotes", quote.entity_id, quote.customer)
    address_lines = [quote.customer, quote.requested_by]
    if customer:
        locality = ", ".join(value.strip() for value in (customer.city, customer.state) if value.strip())
        locality = " ".join(value for value in (locality, customer.zip_code.strip()) if value)
        address_lines.extend([*customer.street_address.splitlines(), locality])
    story.append(Paragraph("<b>To:</b>", body_style))
    for text in address_lines:
        if text.strip():
            story.append(Paragraph(markup(text.strip()), body_style))
    story.append(Spacer(1, 0.3 * inch))

    rows = [[
        Paragraph("Part # - Rev", header_cell_style),
        Paragraph("Qty", header_cell_style),
        Paragraph("Price Each", header_cell_style),
        Paragraph("Ext Price", header_cell_style),
    ]]
    previous_part = None
    column_widths = [3.1 * inch, 1.0 * inch, 1.6 * inch, 1.6 * inch]
    no_quote_lines = []
    for number, line_item in enumerate(quote.line_items, 1):
        identity = (line_item.part_number.strip(), line_item.revision.strip())
        label = " - ".join(value for value in identity if value)
        part_cell = Paragraph(markup(_display(label)), left_style) if identity != previous_part else ""
        if line_item.is_no_quote:
            no_quote_lines.append((number, label, line_item.no_quote_reason))
            rows.append([
                part_cell,
                Paragraph(str(line_item.quantity), centered_style),
                Paragraph(f"No Quote - see reason ({number})", centered_style),
                "",
            ])
        else:
            rows.append([
                part_cell,
                Paragraph(str(line_item.quantity), centered_style),
                Paragraph(f"${line_item.price_each:,.2f}", right_style),
                Paragraph(f"${line_item.extended_price:,.2f}", right_style),
            ])
        previous_part = identity

    def table_style(extra=()):
        return TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(company.report_color)),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            *extra,
        ])

    table = Table(rows, colWidths=column_widths, repeatRows=1)
    # A No Quote line shows one message across the Price Each and Ext Price columns.
    table.setStyle(table_style(
        ("SPAN", (2, number), (3, number)) for number, *_ in no_quote_lines
    ))
    story.append(table)

    reasons = None
    if no_quote_lines:
        reason_rows = [[Paragraph("Part # - Rev", header_cell_style), Paragraph("No Quote Reason", header_cell_style)]]
        for number, label, reason in no_quote_lines:
            reason_rows.append([
                Paragraph(markup(f"{_display(label)} (line {number})"), left_style),
                Paragraph(markup(_display(reason)), left_style),
            ])
        # Same total width as the quote table, with the first column matching its first column.
        reasons = Table(
            reason_rows, colWidths=[column_widths[0], sum(column_widths[1:])], repeatRows=1,
        )
        reasons.setStyle(table_style())

    class ClosingMessage(Flowable):
        def __init__(self, text):
            super().__init__()
            self.tagline = Paragraph(markup(text), ParagraphStyle(
                "Tagline", parent=centered_style, fontName="Helvetica-Oblique", fontSize=11, leading=15,
            ))

        def wrap(self, available_width, available_height):
            self.width = available_width
            self._text_width, self._text_height = self.tagline.wrap(available_width, available_height)
            self.height = max(self._text_height + 24, available_height)
            return self.width, self.height

        def draw(self):
            self.tagline.drawOn(self.canv, 0, (self.height - self._text_height) / 2)

    messages = closing_messages
    if messages is None:
        messages = (client.quote_settings()["closing_messages"] if client is not None
                    else QuoteSettingsStore.get_closing_messages())
    if messages:
        story.append(ClosingMessage(choice(messages)))
    if reasons is not None:
        # The reasons always start on their own page, after the quote and its closing message.
        story.extend([PageBreakIfNotEmpty(), reasons])

    page_label = quote.quote_number.strip() or "Quote"

    class NumberedCanvas(pdf_canvas.Canvas):
        """Holds each page until the total is known, then prints "<quote #> pg n/N" at the top."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_pages = []

        def showPage(self):
            self._saved_pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved_pages)
            for state in self._saved_pages:
                self.__dict__.update(state)
                self.saveState()
                self.setFillColor(colors.HexColor(REPORT_BLACK))
                self.setFont("Helvetica", 8)
                self.drawRightString(
                    letter[0] - document.rightMargin, letter[1] - 0.28 * inch,
                    f"{page_label} pg {self._pageNumber}/{total}",
                )
                self.restoreState()
                super().showPage()
            super().save()

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(REPORT_BLACK))
        canvas.setFont("Helvetica", 9)
        unit = "week" if quote.lead_time_weeks == 1 else "weeks"
        canvas.drawString(doc.leftMargin, 0.65 * inch, f"Lead time: {quote.lead_time_weeks} {unit}")
        canvas.drawString(doc.leftMargin, 0.45 * inch, "Call or email for expedited delivery")
        canvas.restoreState()

    try:
        document.build(story, onFirstPage=footer, onLaterPages=footer, canvasmaker=NumberedCanvas)
    except LayoutError as error:
        raise ValueError("The quote could not fit on the page. Check for unusually long entries.") from error
    return destination


def default_report_filename(quote: Quote) -> str:
    """A sensible default PDF file name for ``quote`` (no directory)."""
    label = quote.quote_number.strip() or quote.entity_id[:8]
    return f"QUOTE {sanitize_component(label, limit=110)}.pdf"


def _display(value: object) -> str:
    text = str(value).strip() if value is not None else ""
    return text if text else "-"
