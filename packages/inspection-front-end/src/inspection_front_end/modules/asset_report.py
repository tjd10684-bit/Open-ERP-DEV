"""Batch equipment list built from recorded use, never from planned assignments."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile

from qms_common.company_profile import CompanyProfile, load_company_profile, logo_flowable, markup
from qms_common.inspection_documents import default_asset_report_path, gauge_uses, gauged_measurements

from .excel_storage import InspectionWorkbook, load_workbook_data


def generate_asset_report(
    job_path: str | Path, output_path: str | Path | None = None, company: CompanyProfile | None = None,
) -> Path:
    return write_asset_report(load_workbook_data(job_path), Path(job_path), output_path, company)


def write_asset_report(
    inspection: InspectionWorkbook, job_path: Path, output_path: str | Path | None, company: CompanyProfile | None,
) -> Path:
    """Write the list for the supplied snapshot, without reopening the job."""
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate

    company = company if company is not None else load_company_profile()
    if not gauged_measurements(inspection):
        raise ValueError(
            "Record at least one Pass/Fail measurement made with equipment before generating the batch asset list."
        )
    destination = Path(output_path) if output_path else default_asset_report_path(job_path, inspection)
    destination.parent.mkdir(parents=True, exist_ok=True)
    story = asset_list_story(inspection, job_path, company)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".pdf", delete=False) as stream:
        staging = Path(stream.name)
    try:
        SimpleDocTemplate(str(staging), pagesize=letter, leftMargin=56, rightMargin=56,
                          title="Batch Asset List", author=company.author).build(story)
        os.replace(staging, destination)
    finally:
        staging.unlink(missing_ok=True)
    return destination


def asset_list_story(
    inspection: InspectionWorkbook, job_path: Path, company: CompanyProfile, certificate_notes: list[str] = (),
) -> list:
    """Flowables for the batch asset list, shared by the standalone list and the full inspection report."""
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import HRFlowable, Paragraph, Spacer, Table, TableStyle

    measurements = gauge_uses(inspection)
    styles = getSampleStyleSheet()
    body = ParagraphStyle("AssetBody", parent=styles["Normal"], fontSize=8, leading=10)
    header = ParagraphStyle("AssetHeader", parent=body, textColor=colors.HexColor(company.header_text_color),
                            fontName="Helvetica-Bold")

    def cell(text: str, style=body):
        return Paragraph(markup(text), style)

    story = [
        Table([[Paragraph("BATCH ASSET LIST", styles["Title"]), logo_flowable(company, 130, 60)]],
              colWidths=[370, 130]),
        HRFlowable(width="100%", thickness=3, color=colors.HexColor(company.report_color)),
        Spacer(1, 10),
        cell(f"Customer: {inspection.plan.customer or '-'}"),
        cell(f"Part: {inspection.batch.part_number or inspection.plan.part_number}    "
             f"Revision: {inspection.batch.revision or inspection.plan.revision or '-'}"),
        cell(f"PO: {inspection.batch.po_number or '-'}    Batch: {inspection.batch.batch_id}"),
        cell(f"Batch quantity: {inspection.batch.expected_quantity}    Workbook: {Path(job_path).name}"),
        cell(f"Inspection date: {inspection.batch.inspection_date or '-'}    "
             f"Inspector: {inspection.batch.inspector or '-'}"),
        Spacer(1, 10),
        cell("Assets actually used for recorded Pass/Fail measurements. Repeated use is listed once per "
             "asset/calibration. Skipped characteristics are not evidence of equipment use."),
        Spacer(1, 8),
    ]
    assets: dict[tuple[str, str, str, str], set[int]] = {}
    for item in measurements:
        key = (item.gauge_equipment or "NOT RECORDED", item.equipment_name or "Not captured (legacy)",
               item.calibration_certificate_number or "Not recorded", item.calibration_event_id)
        assets.setdefault(key, set()).add(item.balloon)
    rows = [[cell(title, header) for title in ("Asset Tag", "Asset Name", "Calibration Certificate #", "Characteristics")]]
    for (tag, name, certificate, _event), balloons in sorted(assets.items()):
        rows.append([cell(tag), cell(name), cell(certificate),
                     cell(", ".join(str(number) for number in sorted(balloons)))])
    table = Table(rows, colWidths=[90, 160, 150, 100], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(company.report_color)),
        ("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#B8B8B8")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(table)
    if any(not item.gauge_equipment or not item.equipment_name
           or not item.calibration_certificate_number for item in measurements):
        story.extend([Spacer(1, 10), cell(
            "TRACEABILITY INCOMPLETE: Some recorded measurements lack asset/name/certificate details. "
            "Legacy records are not backfilled from today's inventory or calibration history."
        )])
    changes = [item for item in measurements if item.previous_asset_tag]
    if changes:
        story.extend([Spacer(1, 12), Paragraph("Equipment Changes", styles["Heading2"])])
        for item in changes:
            story.append(cell(
                f"{item.measurement_id} | Part {item.part_id} | Characteristic {item.balloon} | "
                f"{item.measured_at} | {item.previous_asset_tag} -> {item.gauge_equipment}"
            ))
    if certificate_notes:
        story.extend([Spacer(1, 12), Paragraph("Calibration Certificates", styles["Heading2"])])
        story.extend(cell(note) for note in certificate_notes)
    return story
