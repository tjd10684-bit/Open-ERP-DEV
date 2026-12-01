"""Packet policy over the shared read-only inspection-document projection."""

from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from qms_common.document_gathering import AddDocument, is_working_file
from qms_common.document_store import to_absolute
from qms_common.inspection_documents import (
    certificate_link, default_asset_report_path, default_report_path, gauge_uses, gauged_measurements,
    is_full_report, linked_pdf_paths, load_batch_if_present, recorded_measurements,
)


def collect_workbook_documents(
    path: Path, root: Path, wanted: set[tuple[str, str]], order_reference: str | None = None,
    *, add: AddDocument, warnings: list[str],
) -> None:
    try:
        inspection = load_batch_if_present(path)
    except (OSError, RuntimeError, ValueError, BadZipFile, ParseError) as error:
        inspection = None
        read_error = error
    else:
        read_error = None

    if (inspection is not None and order_reference is not None
            and inspection.batch.po_number.strip()
            and inspection.batch.po_number.strip().casefold() != order_reference.strip().casefold()):
        return

    for linked in linked_pdf_paths(path):
        relative = linked.relative_to(root) if linked.is_relative_to(root) else Path(linked.name)
        if is_working_file(relative):
            continue
        if linked.is_file():
            add(linked)
        else:
            warnings.append(f"Missing PDF linked from {path.name}:\n{linked}")
    if read_error is not None:
        raise read_error
    if inspection is None:
        return
    identity = (
        (inspection.batch.part_number or inspection.plan.part_number).strip().casefold(),
        (inspection.batch.revision or inspection.plan.revision).strip().casefold(),
    )
    if identity not in wanted:
        return
    recorded = recorded_measurements(inspection)
    if not recorded:
        return
    gauged = gauged_measurements(inspection)
    report = default_report_path(path, inspection)
    combined = report.is_file() and is_full_report(report)
    if combined and report.stat().st_mtime_ns < path.stat().st_mtime_ns:
        warnings.append(
            f"Inspection report may be out of date for {path.name}. "
            "Regenerate it from Quality Builder > Results."
        )
    asset_list = default_asset_report_path(path, inspection)
    if asset_list.is_file():
        add(asset_list, "Calibration Records")
        if asset_list.stat().st_mtime_ns < path.stat().st_mtime_ns:
            warnings.append(
                f"Asset list may be out of date for {path.name}. Regenerate it from Quality Builder > Results."
            )
    elif not combined and gauged:
        warnings.append(
            f"No saved asset list for {path.name}. Generate it from Quality Builder > Results > Asset List."
        )
    links = set()
    for measurement in gauge_uses(inspection):
        link = certificate_link(measurement)
        if link:
            links.add(link)
        else:
            warning = (
                f"No calibration certificate PDF recorded for asset "
                f"{measurement.gauge_equipment or '(missing tag)'} when the measurements were saved in "
                f"{path.name}. Check its calibration record in Metrology Library."
            )
            if warning not in warnings:
                warnings.append(warning)
    for link in sorted(links):
        certificate = to_absolute(root, link)
        if certificate.is_file():
            add(certificate, "Calibration Records")
        else:
            warnings.append(f"Missing calibration certificate for {path.name}:\n{certificate}")
