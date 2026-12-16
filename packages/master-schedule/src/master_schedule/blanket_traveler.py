"""Temporary blanket travelers: a printable work packet for running blanket parts to stock.

Nothing here touches the database: no Job, traveler, board card or stock change is created.
The PDF is a convenience copy in the user's Downloads folder. It has no QR code, because there is
no saved traveler for Inspection to load.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from crystal_ball.persistence import CrystalBallStore
from job_traveler.job_model import TravelerOperationStep
from job_traveler.po_review import build_for_line
from job_traveler.report_generator import REPORT_BLACK, _display
from po_builder.persistence import PurchaseOrderStore
from qms_common.company_profile import CompanyProfile, load_company_profile, logo_flowable
from qms_common.database import DatabaseError
from qms_common.document_store import copy_into_folder, sanitize_component
from qms_common.part_stock import StockStore
from qms_common.documents import downloads_folder

from .persistence import ScheduleStore
from .schedule_model import BlanketLine, apply_stock, blanket_lines

DOWNLOADS_SUBFOLDER = "Open ERP - Blanket Travelers"
TEMPORARY_NOTICE = (
    "TEMPORARY - NOT AN APPROVED JOB. Quantities are a snapshot and may change. "
    "Run to stock only; ship against a customer release and a real Job Traveler."
)
CERT_ROWS = 3


@dataclass(frozen=True)
class BlanketSnapshot:
    """The blanket numbers at the moment the traveler is requested."""

    customer: str
    po_number: str
    part_number: str
    revision: str
    end_date: str
    blanket_quantity: int
    released: int
    invoiced: int
    open_releases: int
    remaining: int
    needed: int
    stock: int | None
    stock_checked: str
    to_make: int
    stock_unavailable: bool = False

    @classmethod
    def from_blanket(cls, blanket: BlanketLine, *, stock_unavailable: bool = False) -> BlanketSnapshot:
        return cls(
            customer=blanket.customer,
            po_number=blanket.display_number,
            part_number=blanket.part_number,
            revision=blanket.revision,
            end_date=blanket.end_date,
            blanket_quantity=blanket.blanket_quantity,
            released=blanket.released,
            invoiced=blanket.delivered,
            open_releases=blanket.open_releases,
            remaining=blanket.remaining,
            needed=blanket.needed,
            stock=blanket.stock,
            stock_checked=blanket.stock_checked,
            to_make=blanket.to_make,
            stock_unavailable=stock_unavailable,
        )

    @property
    def stock_text(self) -> str:
        if self.stock_unavailable:
            return "Unavailable (Crystal Ball could not be read)"
        if self.stock is None:
            return "Not counted"
        return f"{self.stock:,}" + (f" (counted {self.stock_checked})" if self.stock_checked else "")

    def overrun(self, run_quantity: int) -> int:
        return max(run_quantity - self.needed, 0)


@dataclass
class BlanketTravelerPlan:
    snapshot: BlanketSnapshot
    steps: list[TravelerOperationStep] = field(default_factory=list)


def load_fresh_blanket(
    key: str, *, stock_store: StockStore | None = None,
) -> tuple[BlanketLine, bool]:
    """Reload the schedule and stock so the traveler never prints stale numbers.

    Returns the blanket and whether the Crystal Ball counts could not be read.
    """
    blankets = blanket_lines(ScheduleStore.load_rows(include_closed=True))
    stock_unavailable = False
    try:
        counts = stock_store.stock_counts() if stock_store is not None else CrystalBallStore.stock_counts()
        apply_stock(blankets, counts)
    except (RuntimeError, OSError, DatabaseError):
        stock_unavailable = True
    blanket = next((item for item in blankets if item.key == key), None)
    if blanket is None:
        raise ValueError("This blanket no longer exists. Refresh the Blankets tab.")
    return blanket, stock_unavailable


def plan_blanket_traveler(blanket: BlanketLine, stock_unavailable: bool = False) -> BlanketTravelerPlan:
    """Snapshot the blanket and copy the operations from its linked Part Build."""
    if not blanket.is_open:
        raise ValueError("This blanket is used up: nothing is left to run against it.")
    order = PurchaseOrderStore.load(blanket.purchase_order_id)
    if order is None:
        raise ValueError("The blanket PO no longer exists. Refresh the Blankets tab.")
    line_ids = [row.line_id for row in blanket.balance_lines if not row.closed]
    line = next((line for line in order.line_items if line.entity_id in line_ids), None)
    if line is None:
        raise ValueError("The blanket's open balance line was removed. Refresh the Blankets tab.")
    build = build_for_line(line)
    steps = [
        TravelerOperationStep(op_type=item.op_type, description=item.description, step_kind=item.step_kind)
        for item in build.operation_lines if item.step_kind != "charge"
    ]
    return BlanketTravelerPlan(BlanketSnapshot.from_blanket(blanket, stock_unavailable=stock_unavailable), steps)


def validate_run_quantity(text: str) -> int:
    try:
        quantity = int(str(text).strip().replace(",", ""))
    except ValueError as error:
        raise ValueError("Qty to run must be a whole number.") from error
    if quantity <= 0:
        raise ValueError("Qty to run must be at least 1.")
    return quantity


def default_filename(snapshot: BlanketSnapshot, generated: datetime) -> str:
    label = sanitize_component(
        f"{snapshot.part_number or 'PART'} REV {snapshot.revision or 'NONE'} PO {snapshot.po_number or 'NONE'}",
        limit=60,
    )
    return f"TEMP BLANKET TRAVELER {label} {generated:%Y-%m-%d %H%M%S}.pdf"


def save_to_downloads(
    plan: BlanketTravelerPlan, run_quantity: int, *, generated: datetime | None = None,
    company: CompanyProfile | None = None,
) -> Path:
    """Write the PDF into ``Downloads\\Open ERP - Blanket Travelers`` and return its path."""
    generated = generated or datetime.now()
    folder = downloads_folder() / DOWNLOADS_SUBFOLDER
    folder.mkdir(parents=True, exist_ok=True)
    name = default_filename(plan.snapshot, generated)
    with tempfile.TemporaryDirectory(prefix="open-erp-blanket-traveler-") as temporary:
        pdf = generate_pdf(plan, run_quantity, Path(temporary) / name, generated=generated, company=company)
        return copy_into_folder(pdf, folder).path


def generate_pdf(
    plan: BlanketTravelerPlan, run_quantity: int, output_path: str | Path, *,
    generated: datetime, company: CompanyProfile | None = None,
) -> Path:
    """Traveler-styled PDF: warning banner, blanket numbers, cert write-in and the operations."""
    company = company if company is not None else load_company_profile()
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError as exc:
        raise RuntimeError("PDF generation requires the reportlab package.") from exc

    snapshot = plan.snapshot
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    black = colors.HexColor(REPORT_BLACK)
    grid = colors.HexColor("#B8B8B8")
    shade = colors.HexColor("#F3F3F3")
    warning = colors.HexColor("#B00020")

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("Title", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=18,
                                 leading=22, textColor=black, alignment=TA_LEFT, spaceAfter=4)
    subtitle_style = ParagraphStyle("Subtitle", parent=title_style, fontName="Helvetica-Oblique",
                                    fontSize=12, leading=16)
    body = ParagraphStyle("Body", parent=styles["BodyText"], fontName="Helvetica", fontSize=9, leading=12,
                          textColor=black)
    centered = ParagraphStyle("Centered", parent=body, alignment=TA_CENTER)
    header_cell = ParagraphStyle("HeaderCell", parent=centered, fontName="Helvetica-Bold",
                                 textColor=colors.HexColor(company.header_text_color))
    banner_style = ParagraphStyle("Banner", parent=centered, fontName="Helvetica-Bold", fontSize=10, leading=13,
                                  textColor=colors.white)
    section_style = ParagraphStyle("Section", parent=body, fontName="Helvetica-Bold", fontSize=11, leading=14)
    run_label = ParagraphStyle("RunLabel", parent=centered, fontName="Helvetica-Bold")
    run_value = ParagraphStyle("RunValue", parent=centered, fontName="Helvetica-Bold", fontSize=26, leading=30)

    def boxed(rows, widths, *, header=False):
        table = Table(rows, colWidths=widths, repeatRows=1 if header else 0)
        style = [
            ("GRID", (0, 0), (-1, -1), 0.35, grid),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(company.report_color)) if header
                     else ("BACKGROUND", (0, 0), (0, -1), shade))
        table.setStyle(TableStyle(style))
        return table

    def label_rows(pairs):
        return [[Paragraph(f"<b>{label}</b>", body), Paragraph(_display(value), body)] for label, value in pairs]

    document = SimpleDocTemplate(
        str(destination), pagesize=letter, rightMargin=0.6 * inch, leftMargin=0.6 * inch,
        topMargin=0.5 * inch, bottomMargin=0.5 * inch,
        title=f"Temporary Blanket Traveler {snapshot.part_number}".strip(), author=company.author,
    )
    story = []
    header = Table(
        [[[Paragraph("TEMPORARY BLANKET TRAVELER", title_style), Paragraph(_display(snapshot.part_number),
                                                                           subtitle_style)],
          logo_flowable(company, 2.25 * inch, 1.25 * inch)]],
        colWidths=[4.85 * inch, 2.25 * inch],
    )
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.extend([header, Spacer(1, 0.08 * inch),
                  HRFlowable(width="100%", thickness=3, color=colors.HexColor(company.report_color)),
                  Spacer(1, 0.12 * inch)])
    banner = Table([[Paragraph(TEMPORARY_NOTICE, banner_style)]], colWidths=[7.1 * inch])
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), warning),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([banner, Spacer(1, 0.16 * inch)])

    identity = boxed(label_rows([
        ("Customer", snapshot.customer),
        ("Revision", snapshot.revision),
        ("Blanket PO #", snapshot.po_number),
        ("Blanket Ends", snapshot.end_date),
        ("Generated", f"{generated:%Y-%m-%d %H:%M}"),
    ]), [1.4 * inch, 3.2 * inch])
    overrun = snapshot.overrun(run_quantity)
    run_panel = Table([
        [Paragraph("QTY TO RUN", run_label)],
        [Paragraph(f"{run_quantity:,}", run_value)],
        [Paragraph(f"Suggested: {snapshot.to_make:,}", centered)],
        [Paragraph(f"<b>{overrun:,} over blanket need</b>" if overrun else "&nbsp;", centered)],
    ], colWidths=[2.3 * inch])
    run_panel.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 1.2, black),
        ("BACKGROUND", (0, 0), (-1, 0), shade),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    details = Table([[identity, run_panel]], colWidths=[4.8 * inch, 2.3 * inch])
    details.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.extend([details, Spacer(1, 0.18 * inch)])

    story.extend([Paragraph("Blanket Snapshot", section_style), Spacer(1, 0.05 * inch)])
    numbers = [
        ("Blanket Total", f"{snapshot.blanket_quantity:,}"),
        ("Released", f"{snapshot.released:,}"),
        ("Invoiced", f"{snapshot.invoiced:,}"),
        ("Open Releases", f"{snapshot.open_releases:,}"),
        ("Unreleased Remaining", f"{snapshot.remaining:,}"),
        ("Total Needed", f"{snapshot.needed:,}"),
        ("Stock on Hand", snapshot.stock_text),
        ("Parts to Make", f"{snapshot.to_make:,}"),
    ]
    half = (len(numbers) + 1) // 2
    left, right = label_rows(numbers[:half]), label_rows(numbers[half:])
    summary = Table([[a[0], a[1], b[0], b[1]] for a, b in zip(left, right)],
                    colWidths=[1.65 * inch, 1.9 * inch, 1.65 * inch, 1.9 * inch])
    summary.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.35, grid),
        ("BACKGROUND", (0, 0), (0, -1), shade),
        ("BACKGROUND", (2, 0), (2, -1), shade),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([summary, Spacer(1, 0.18 * inch)])

    story.extend([
        Paragraph("Material Traceability", section_style),
        Paragraph("Write the material cert # for every material lot used so the stocked parts can be traced "
                  "back to their material at inspection.", body),
        Spacer(1, 0.05 * inch),
    ])
    cert_rows = [[Paragraph(text, header_cell) for text in ("Material Cert #", "Qty Made", "Initials / Date")]]
    cert_rows.extend([["", "", ""] for _ in range(CERT_ROWS)])
    certs = Table(cert_rows, colWidths=[3.5 * inch, 1.4 * inch, 2.2 * inch],
                  rowHeights=[None] + [0.36 * inch] * CERT_ROWS)
    certs.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(company.report_color)),
        ("GRID", (0, 0), (-1, -1), 0.6, black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.extend([certs, Spacer(1, 0.18 * inch)])

    story.extend([Paragraph("Operations", section_style), Spacer(1, 0.05 * inch)])
    rows = [[Paragraph(text, header_cell) for text in ("Step", "Op Type", "Description / Work Instruction")]]
    for position, step in enumerate(plan.steps, start=1):
        rows.append([
            Paragraph(str(position), centered),
            Paragraph(_display(step.op_type) if step.step_kind == "operation" else "Note", body),
            Paragraph(_display(step.description), body),
        ])
    if len(rows) == 1:
        rows.append(["", Paragraph("No operations recorded on the source part build.", body), ""])
    story.append(boxed(rows, [0.6 * inch, 1.6 * inch, 4.9 * inch], header=True))

    document.build(story)
    return destination
