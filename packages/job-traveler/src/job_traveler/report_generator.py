"""Create a shop-floor PDF traveler report from a JobTraveler's frozen operation steps.

The visual theme (logo placement, company-color accent bar, gray-shaded metadata table) matches the
Inspection module's report generator and Quote Builder's quote report (see
``quote_builder.report_generator`` module docstring) so printed output looks consistent across
Open ERP modules, even though each module builds its own PDF independently with no shared
dependency between them.
"""

from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape

from .job_model import Job, JobTraveler
from .scanning import scan_payload
from qms_common.company_profile import CompanyProfile, load_company_profile, logo_flowable
from qms_common.document_store import sanitize_component

REPORT_BLACK = "#111111"


def report_component_context(
    job: Job, production=None,
) -> tuple[str, list[tuple[str, str, str, str, str]]]:
    """Read the saved parent and immediate requirements, not the current build preview."""
    if production is None:
        from .persistence import JobStore

    reference = ""
    if job.parent_job_id:
        parent = production.job(job.parent_job_id) if production is not None else JobStore.load(job.parent_job_id)
        if parent is None:
            raise ValueError("The parent assembly job no longer exists.")
        reference = f"{parent.part_number} Rev {parent.revision} | PO {job.po_number}"
    if production is not None:
        children = production.child_jobs(job.entity_id)
        requirements = production.purchased_requirements(job.entity_id)
    else:
        children = JobStore.children(job.entity_id)
        requirements = JobStore.purchased_requirements(job.entity_id)
    rows = [
        ("Manufactured", child.part_number, child.revision, str(child.quantity), f"Job {child.entity_id[:8]}")
        for child in children
    ]
    rows.extend(
        ("Purchased", item.name, "", f"{item.required_quantity:g}", "Received" if item.received else "Needed")
        for item in requirements
    )
    return reference, rows


def generate_report(
    traveler: JobTraveler, output_path: str | Path, company: CompanyProfile | None = None,
    *, order_reference: str = "", assembly_reference: str = "",
    component_requirements: list[tuple[str, str, str, str, str]] | None = None,
) -> Path:
    """Build a PDF traveler report from ``traveler``'s frozen operation steps and return its path."""
    company = company if company is not None else load_company_profile()
    try:
        from reportlab.lib import colors
        from reportlab.graphics.barcode.qr import QrCodeWidget
        from reportlab.graphics.shapes import Drawing
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import (
            HRFlowable,
            LayoutError,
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
    subtitle_style = ParagraphStyle(
        "ReportSubtitle",
        parent=title_style,
        fontName="Helvetica-Oblique",
        fontSize=12,
        leading=16,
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
        title=f"Job Traveler {traveler.part_number}".strip(),
        author=company.author,
    )

    story = []
    logo = logo_flowable(company, 2.25 * inch, 1.25 * inch)
    header = Table(
        [[
            [
                Paragraph("JOB TRAVELER", title_style),
                Paragraph(_display(traveler.part_number), subtitle_style),
            ],
            logo,
        ]],
        colWidths=[4.55 * inch, 2.25 * inch],
    )
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.extend([header, Spacer(1, 0.08 * inch)])
    story.append(HRFlowable(width="100%", thickness=3, color=colors.HexColor(company.report_color)))
    story.append(Spacer(1, 0.18 * inch))

    metadata = [
        ("Customer", traveler.customer),
        ("Revision", traveler.revision),
        ("Quantity", str(traveler.quantity)),
        ("Due Date", traveler.due_date),
        ("PO #", order_reference or traveler.po_number),
    ]
    metadata_rows = [
        [Paragraph(f"<b>{label}</b>", body_style), Paragraph(_display(value), body_style)]
        for label, value in metadata
    ]
    metadata_table = Table(metadata_rows, colWidths=[1.6 * inch, 3.0 * inch])
    metadata_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F3F3F3")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    qr = QrCodeWidget(scan_payload(traveler.entity_id))
    x, y, right, top = qr.getBounds()
    size = 1.25 * inch
    drawing = Drawing(size, size, transform=[size / (right - x), 0, 0, size / (top - y), -x, -y])
    drawing.add(qr)
    scan_panel = [
        drawing,
        Paragraph("Scan in Quality Builder Job Info", centered_style),
        Paragraph(escape(traveler.entity_id[:8]), centered_style),
    ]
    details = Table([[metadata_table, scan_panel]], colWidths=[4.8 * inch, 2.3 * inch])
    details.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.extend([details, Spacer(1, 0.22 * inch)])
    if assembly_reference:
        story.append(Paragraph(f"<b>Assembly:</b> {_display(assembly_reference)}", body_style))
        story.append(Spacer(1, 0.12 * inch))
    if component_requirements:
        component_rows = [[
            Paragraph("Type", header_cell_style),
            Paragraph("Part / Requirement", header_cell_style),
            Paragraph("Rev", header_cell_style),
            Paragraph("Required Qty", header_cell_style),
            Paragraph("Status", header_cell_style),
        ]]
        component_rows.extend([
            Paragraph(_display(kind), left_style),
            Paragraph(_display(name), left_style),
            Paragraph(_display(revision), centered_style),
            Paragraph(_display(quantity), centered_style),
            Paragraph(_display(status), left_style),
        ] for kind, name, revision, quantity, status in component_requirements)
        component_table = Table(
            component_rows,
            colWidths=[0.8 * inch, 2.8 * inch, 0.6 * inch, 1.0 * inch, 1.9 * inch],
            repeatRows=1,
        )
        component_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(company.report_color)),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([Paragraph("<b>Components</b>", body_style), component_table, Spacer(1, 0.18 * inch)])

    rows = [[
        Paragraph("Step", header_cell_style),
        Paragraph("Op Type", header_cell_style),
        Paragraph("Description / Work Instruction", header_cell_style),
    ]]
    for position, step in enumerate(traveler.operation_steps, start=1):
        rows.append([
            Paragraph(str(position), centered_style),
            Paragraph(_display(step.op_type) if step.step_kind == "operation" else "Note", left_style),
            Paragraph(_display(step.description), left_style),
        ])
    if len(rows) == 1:
        rows.append([
            "",
            Paragraph("No operations recorded on the source part build.", left_style),
            "",
        ])

    table = Table(
        rows,
        colWidths=[0.6 * inch, 1.6 * inch, 4.9 * inch],
        repeatRows=1,
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(company.report_color)),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(table)

    try:
        document.build(story)
    except LayoutError as error:
        raise ValueError("The traveler could not fit on the page. Check for unusually long entries.") from error
    return destination


def default_report_filename(traveler: JobTraveler, order_reference: str = "") -> str:
    """Stable job identity, not a sequence number, distinguishes travelers."""
    label = sanitize_component(
        f"{traveler.part_number.strip() or 'PART'} REV {traveler.revision.strip() or 'NONE'} "
        f"PO {order_reference or traveler.po_number.strip() or 'NONE'}", limit=45,
    )
    job_id = traveler.job_id or traveler.entity_id
    return f"TRAVELER {label} JOB {job_id}.pdf"


def _display(value: object) -> str:
    text = str(value).strip() if value is not None else ""
    return escape(text) if text else "-"
