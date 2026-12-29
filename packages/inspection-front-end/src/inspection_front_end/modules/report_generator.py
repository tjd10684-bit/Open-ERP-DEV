"""Create customer-facing PDF inspection reports."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
import math
import os
import tempfile

from qms_common.company_profile import CompanyProfile, load_company_profile, logo_flowable, markup
from qms_common.inspection_documents import FULL_REPORT_SUBJECT, SUMMARY_REPORT_SUBJECT, gauge_uses, measurement_gauges
from qms_common.inspection_documents import is_full_report as is_full_report

from .excel_storage import (
    ExcelStorageError, InspectionWorkbook, attribute_result_text, load_workbook_data, tolerance_limits,
)
from .asset_report import asset_list_story, gauged_measurements
from .report_paths import default_report_path as default_report_path
from .report_paths import default_summary_report_path as default_summary_report_path

REPORT_BLACK = "#111111"
REPORT_GREEN = "#39B54A"
REPORT_FAIL = "#D93636"
REPORT_SKIP = "#F6D365"
REPORT_GRAY = "#D9D9D9"


def generate_report(
    job_path: str | Path,
    output_path: str | Path | None = None,
    company: CompanyProfile | None = None,
    warnings: list[str] | None = None,
) -> Path:
    """Create the full report: front page, part details, asset list and calibration certificates.

    Certificates that cannot be attached are noted in the PDF and appended to ``warnings``.
    """
    return write_report(load_workbook_data(job_path), Path(job_path), output_path, company, full=True, warnings=warnings)


def generate_summary_report(
    job_path: str | Path,
    output_path: str | Path | None = None,
    company: CompanyProfile | None = None,
) -> Path:
    """Create the summary report: only the lot's front-page information."""
    return write_report(load_workbook_data(job_path), Path(job_path), output_path, company, full=False)


def write_report(
    inspection: InspectionWorkbook, source_path: Path, output_path: str | Path | None, company: CompanyProfile | None,
    *, full: bool, warnings: list[str] | None = None, certificate_path: Callable[[str], Path] | None = None,
) -> Path:
    """Render a full or summary PDF from the same job snapshot, using the host's certificate access rules."""
    company = company if company is not None else load_company_profile()
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import (
            HRFlowable,
            KeepTogether,
            PageBreak,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
    except ImportError as exc:
        raise ExcelStorageError(
            "PDF report generation requires the reportlab package."
        ) from exc

    if output_path:
        destination = Path(output_path)
    elif full:
        destination = default_report_path(source_path, inspection)
    else:
        destination = default_summary_report_path(source_path, inspection)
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
        fontSize=18,
        leading=22,
    )
    section_style = ParagraphStyle(
        "Section",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=12,
        textColor=colors.HexColor(company.header_text_color),
        alignment=TA_LEFT,
    )
    body_style = ParagraphStyle(
        "Body",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        textColor=colors.HexColor(REPORT_BLACK),
    )
    small_style = ParagraphStyle(
        "Small",
        parent=body_style,
        fontSize=7,
        leading=8,
    )
    centered_style = ParagraphStyle(
        "Centered",
        parent=small_style,
        alignment=TA_CENTER,
    )

    story = _summary_page(
        inspection,
        source_path,
        styles,
        title_style,
        subtitle_style,
        section_style,
        body_style,
        small_style,
        centered_style,
        colors,
        HRFlowable,
        logo_flowable(company, 2.25 * inch, 1.25 * inch),
        Paragraph,
        Spacer,
        Table,
        TableStyle,
        inch,
        company.report_color,
    )

    part_ids = sorted(
        {part.part_id for part in inspection.parts}
        | {measurement.part_id for measurement in inspection.measurements}
    ) if full else []
    if part_ids:
        story.append(PageBreak())
    for index, part_id in enumerate(part_ids):
        story.extend(
            _part_record(
                inspection,
                part_id,
                section_style,
                small_style,
                centered_style,
                colors,
                Paragraph,
                Spacer,
                Table,
                TableStyle,
                KeepTogether,
                inch,
                company.report_color,
            )
        )
        if index < len(part_ids) - 1:
            story.append(Spacer(1, 0.18 * inch))
            story.append(
                HRFlowable(
                    width="100%",
                    thickness=1,
                    color=colors.HexColor(company.report_color),
                    spaceBefore=2,
                    spaceAfter=8,
                )
            )

    certificates: list[Path] = []
    if full:
        if gauged_measurements(inspection):
            certificates, notes = _calibration_certificates(inspection, certificate_path)
            if warnings is not None:
                warnings.extend(notes)
            if certificates:
                notes = ["Calibration certificate PDFs for these assets follow this page.", *notes]
            story.append(PageBreak())
            story.extend(asset_list_story(inspection, source_path, company, notes))

    staging = _staging_path(destination)
    try:
        SimpleDocTemplate(
            str(staging),
            pagesize=letter,
            rightMargin=0.45 * inch,
            leftMargin=0.45 * inch,
            topMargin=0.4 * inch,
            bottomMargin=0.4 * inch,
            title="Inspection Report" if full else "Inspection Summary Report",
            author=company.author,
            subject=FULL_REPORT_SUBJECT if full else SUMMARY_REPORT_SUBJECT,
        ).build(story)
        if certificates:
            _append_certificates(staging, certificates)
        os.replace(staging, destination)
    finally:
        staging.unlink(missing_ok=True)
    return destination


def _staging_path(destination: Path) -> Path:
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=".open-erp-report-", suffix=".pdf", delete=False,
    ) as stream:
        return Path(stream.name)


def _calibration_certificates(
    inspection: InspectionWorkbook, certificate_path: Callable[[str], Path] | None,
) -> tuple[list[Path], list[str]]:
    """The exact certificate PDFs recorded with this batch's measurements, plus notes for any not on file."""
    import fitz
    from qms_common.database import DatabaseError
    from qms_common.document_store import DocumentStoreError, current_document_root, to_absolute

    from .asset_traceability import certificate_link

    links: dict[str, set[str]] = {}
    missing: set[str] = set()
    for measurement in gauge_uses(inspection):
        tag = measurement.gauge_equipment or "(missing tag)"
        try:
            link = certificate_link(measurement)
        except (DatabaseError, OSError, RuntimeError) as error:
            raise ExcelStorageError(f"Could not read calibration records:\n{error}") from error
        if link:
            links.setdefault(link, set()).add(tag)
        else:
            missing.add(tag)
    notes = [f"No calibration certificate PDF is on file for asset {tag}." for tag in sorted(missing)]
    if not links:
        return [], notes
    if certificate_path is None:
        try:
            certificate_path = partial(to_absolute, current_document_root())
        except DocumentStoreError as error:
            return [], notes + [
                f"Calibration certificates for assets {', '.join(sorted(set().union(*links.values())))} "
                f"could not be attached: {error}"
            ]
    certificates: list[Path] = []
    for link, tags in sorted(links.items()):
        assets = ", ".join(sorted(tags))
        try:
            path = certificate_path(link)
        except DocumentStoreError as error:
            notes.append(f"Calibration certificate for asset {assets} could not be attached: {error}")
            continue
        if not path.is_file():
            notes.append(f"Calibration certificate for asset {assets} is missing: {path.name}")
            continue
        problem = ""
        try:
            with fitz.open(path) as source:
                if not source.is_pdf:
                    problem = "the file is not a PDF"
                elif source.needs_pass or not source.page_count:
                    problem = "the PDF is password protected or has no pages"
        except (OSError, RuntimeError, ValueError):
            # A PDF reader error can contain the host's absolute path.
            problem = f"the PDF could not be read: {path.name}"
        if problem:
            notes.append(f"Calibration certificate for asset {assets} could not be attached: {problem}")
            continue
        if path not in certificates:
            certificates.append(path)
    return certificates, notes


def _append_certificates(report: Path, certificates: list[Path]) -> None:
    import fitz

    with fitz.open(report) as document:
        for certificate in certificates:
            with fitz.open(certificate) as source:
                document.insert_pdf(source)
        merged = report.with_name(report.stem + "-merged.pdf")
        try:
            document.save(merged, garbage=4, deflate=True)
        except Exception:
            merged.unlink(missing_ok=True)
            raise
    os.replace(merged, report)


def _summary_page(
    inspection,
    source_path,
    styles,
    title_style,
    subtitle_style,
    section_style,
    body_style,
    small_style,
    centered_style,
    colors,
    HRFlowable,
    logo,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    inch,
    report_color,
):
    story = []
    header = Table(
        [[
            [Paragraph("INSPECTION REPORT", title_style),
             Paragraph(
                 f"{_display(inspection.batch.part_number or inspection.plan.part_number)}"
                 f" - {_display(inspection.batch.revision or inspection.plan.revision)}",
                 subtitle_style,
             )],
            logo,
        ]],
        colWidths=[4.8 * inch, 2.25 * inch],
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
    story.append(HRFlowable(width="100%", thickness=3, color=colors.HexColor(report_color)))
    story.append(Spacer(1, 0.14 * inch))

    metadata = [
        ("Customer", inspection.plan.customer),
        ("PO Number", inspection.batch.po_number),
        ("Quantity", inspection.batch.expected_quantity),
        ("Material Certificate", inspection.batch.material_certificate),
        ("Inspection Date", inspection.batch.inspection_date),
        ("Inspector", inspection.batch.inspector),
    ]
    metadata_rows = [
        [Paragraph(f"<b>{label}</b>", body_style), Paragraph(_display(value), body_style)]
        for label, value in metadata
    ]
    metadata_table = Table(metadata_rows, colWidths=[1.55 * inch, 2.45 * inch])
    metadata_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F3F3F3")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([metadata_table, Spacer(1, 0.18 * inch)])

    for title, measurement_types in (
        ("DIRECT MEASUREMENTS", {"direct"}),
        ("INDIRECT MEASUREMENTS", {"indirect"}),
        ("GO / NO-GO", {"gonogo"}),
        ("VISUAL CHECKS", {"visual"}),
        ("TWO-GAUGE MEASUREMENTS", {"twogauge"}),
    ):
        characteristics = [
            characteristic
            for characteristic in inspection.plan.characteristics
            if characteristic.measurement_type in measurement_types
        ]
        if characteristics:
            story.extend(_summary_section(
                title,
                characteristics,
                inspection,
                section_style,
                small_style,
                centered_style,
                colors,
                Paragraph,
                Table,
                TableStyle,
                report_color,
            ))
            story.append(Spacer(1, 0.1 * inch))
    return story


def _summary_section(
    title,
    characteristics,
    inspection,
    section_style,
    small_style,
    centered_style,
    colors,
    Paragraph,
    Table,
    TableStyle,
    report_color,
):
    values_by_balloon = {}
    results_by_balloon = {}
    for measurement in inspection.measurements:
        if measurement.final_measurement is not None:
            values_by_balloon.setdefault(measurement.balloon, []).append(
                float(measurement.final_measurement)
            )
        results_by_balloon.setdefault(measurement.balloon, []).append(
            measurement.result
        )
    rows = [[
        Paragraph(title, section_style),
        "", "", "", "", "", "",
    ], [
        Paragraph("<b>Balloon</b>", centered_style),
        Paragraph("<b>Nominal</b>", centered_style),
        Paragraph("<b>Max</b>", centered_style),
        Paragraph("<b>Min</b>", centered_style),
        Paragraph("<b>Average</b>", centered_style),
        Paragraph("<b>Std Dev</b>", centered_style),
        Paragraph("<b>Status</b>", centered_style),
    ]]
    for characteristic in sorted(characteristics, key=lambda item: item.balloon):
        values = values_by_balloon.get(characteristic.balloon, [])
        status = _result_status(results_by_balloon.get(characteristic.balloon, []))
        maximum, minimum = tolerance_limits(characteristic)
        rows.append([
            _cell(characteristic.balloon, centered_style, Paragraph),
            _cell(characteristic.nominal, centered_style, Paragraph),
            _cell(maximum, centered_style, Paragraph),
            _cell(minimum, centered_style, Paragraph),
            _cell(sum(values) / len(values) if values else None, centered_style, Paragraph),
            _cell(_standard_deviation(values), centered_style, Paragraph),
            _result_cell(status, centered_style, Paragraph),
        ])
    table = Table(rows, colWidths=[0.72 * 72, 0.88 * 72, 0.88 * 72, 0.88 * 72, 0.95 * 72, 0.8 * 72, 0.8 * 72])
    table.setStyle(TableStyle([
        ("SPAN", (0, 0), (-1, 0)),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(report_color)),
        ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#F3F3F3")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return [table]


def _part_record(
    inspection,
    part_id,
    section_style,
    small_style,
    centered_style,
    colors,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    KeepTogether,
    inch,
    report_color,
):
    measurements = {
        measurement.balloon: measurement
        for measurement in inspection.measurements
        if measurement.part_id == part_id
    }
    results = [
        measurement.result.upper()
        for measurement in measurements.values()
        if measurement.result
    ]
    overall = _result_status(results)
    heading = Table([[
        Paragraph(f"<b>PART ID: {_display(part_id)}</b>", section_style),
        _result_cell(overall, centered_style, Paragraph),
    ]], colWidths=[5.6 * inch, 1.1 * inch])
    heading.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), colors.HexColor(report_color)),
        ("BACKGROUND", (1, 0), (1, 0), colors.HexColor(_result_color(overall))),
        ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor(REPORT_BLACK)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    rows = [[
        Paragraph("<b>Balloon</b>", centered_style),
        Paragraph("<b>Type</b>", centered_style),
        Paragraph("<b>Nominal</b>", centered_style),
        Paragraph("<b>Max</b>", centered_style),
        Paragraph("<b>Min</b>", centered_style),
        Paragraph("<b>Recorded</b>", centered_style),
        Paragraph("<b>Result</b>", centered_style),
    ]]
    for characteristic in sorted(
        inspection.plan.characteristics,
        key=lambda item: item.balloon,
    ):
        measurement = measurements.get(characteristic.balloon)
        result = measurement.result.upper() if measurement and measurement.result else "PENDING"
        recorded_text = (
            attribute_result_text(characteristic.measurement_type, result) if measurement else None
        )
        recorded = recorded_text or _format_number(measurement.final_measurement if measurement else None)
        maximum, minimum = tolerance_limits(characteristic)
        rows.append([
            _cell(characteristic.balloon, centered_style, Paragraph),
            _cell(characteristic.measurement_type, centered_style, Paragraph),
            _cell(characteristic.nominal, centered_style, Paragraph),
            _cell(maximum, centered_style, Paragraph),
            _cell(minimum, centered_style, Paragraph),
            _cell(recorded, centered_style, Paragraph),
            _result_cell(result, centered_style, Paragraph),
        ])
    table = Table(
        rows,
        colWidths=[
            0.48 * inch,
            0.72 * inch,
            0.65 * inch,
            0.65 * inch,
            0.65 * inch,
            0.8 * inch,
            0.72 * inch,
        ],
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F3F3")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B8B8B8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    notes = []
    for measurement in (
        gauge for item in inspection.measurements if item.part_id == part_id for gauge in measurement_gauges(item)
    ):
        if measurement.previous_asset_tag:
            notes.append(Paragraph(
                markup(f"ASSET CHANGE | {measurement.measurement_id} | Characteristic {measurement.balloon} | "
                       f"{measurement.measured_at} | {measurement.previous_asset_tag} -> {measurement.gauge_equipment}"),
                small_style,
            ))
    return [KeepTogether([heading, Spacer(1, 0.06 * inch), table]), *notes]


def _cell(value, style, Paragraph):
    return Paragraph(_display(value), style)


def _result_cell(result, style, Paragraph):
    return Paragraph(
        f'<font color="{_result_text_color(result)}"><b>{_display(result)}</b></font>',
        style,
    )


def _result_color(result):
    return {
        "PASS": REPORT_GREEN,
        "FAIL": REPORT_FAIL,
        "SKIP": REPORT_SKIP,
        "INCOMPLETE": REPORT_SKIP,
        "PENDING": REPORT_GRAY,
    }.get(result, REPORT_GRAY)


def _result_text_color(result):
    return REPORT_BLACK if result in {"SKIP", "INCOMPLETE", "PENDING"} else _result_color(result)


def _result_status(results):
    statuses = [str(result).strip().upper() if result else "" for result in results]
    if "FAIL" in statuses:
        return "FAIL"
    if statuses and all(result == "PASS" for result in statuses):
        return "PASS"
    return "INCOMPLETE"


def _standard_deviation(values):
    if len(values) < 2:
        return 0.0 if values else None
    average = sum(values) / len(values)
    return math.sqrt(sum((value - average) ** 2 for value in values) / (len(values) - 1))


def _format_number(value):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".")
    return str(value)


def _display(value):
    """Report data as safe Paragraph markup, so characters like < and & print as typed."""
    return markup(_format_number(value)) if value is not None else "-"
