"""Create inspection workbooks once; traveler updates only change batch identity/quantity."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from part_builder.folders import ensure_part_build_folder
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from qms_common.document_store import current_document_root, INSPECTION_PLAN_FOLDER
from job_traveler.job_model import Job, JobTraveler

from .document_folders import find_inspection_job, inspection_filename, inspection_line_id
from .modules.excel_storage import (
    Batch, InspectionWorkbook, create_workbook, load_plan_workbook, load_workbook_data,
    wait_for_background_save,
)
from .modules.general_inspection import get_inspection_filename


def update_job_header(path: Path, *, line_id: str = "", po_number: str,
                      quantity: int, part: str, revision: str) -> None:
    """Atomically change only the Batch header and stable ERP link, keeping every other sheet."""
    from openpyxl import load_workbook

    wait_for_background_save(path)
    inspection = load_workbook_data(path)
    if (inspection.batch.part_number, inspection.batch.revision) != (part, revision):
        raise ValueError("Inspection part/revision changed. Review the existing inspection; it was not overwritten.")
    if quantity < len(inspection.parts):
        raise ValueError(f"Quantity {quantity} is below the {len(inspection.parts)} recorded inspection parts. "
                         "Review the quantity; no inspection data was changed.")
    workbook = load_workbook(path)
    temporary = None
    try:
        stored = ""
        if "ERP Link" in workbook.sheetnames:
            stored = str(workbook["ERP Link"]["B1"].value or "")
            if stored and line_id and stored != line_id:
                raise ValueError("This inspection belongs to another PO line.")
        sheet = workbook["Batch"]
        if (sheet.cell(2, 4).value or "") == po_number and sheet.cell(2, 5).value == quantity and (
            not line_id or stored == line_id
        ):
            return
        if line_id:
            link = workbook["ERP Link"] if "ERP Link" in workbook.sheetnames else workbook.create_sheet("ERP Link")
            link["A1"], link["B1"] = "PO Line ID", line_id
            link.sheet_state = "hidden"
        sheet.cell(2, 4, po_number)
        sheet.cell(2, 5, quantity)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".xlsx", delete=False) as stream:
            temporary = Path(stream.name)
        workbook.save(temporary)
        os.replace(temporary, path)
    finally:
        workbook.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def sync_traveler_inspection(job: Job, traveler: JobTraveler) -> tuple[Path | None, str]:
    """Called after a traveler save. Missing plans do not prevent production paperwork."""
    order = PurchaseOrderStore.load(job.purchase_order_id)
    build = PartBuildStore.load(job.part_build_id)
    if order is None or build is None:
        raise ValueError("The saved traveler's PO or part build is unavailable.")
    record_id = job.entity_id if job.parent_job_id else job.purchase_order_line_item_id
    folder = ensure_part_build_folder(current_document_root(), build)
    existing = find_inspection_job(folder, job.part_number, job.revision, order.display_number,
                                   record_id, allow_legacy=not job.parent_job_id)
    if existing:
        if not inspection_line_id(existing) and len([
            line for line in order.line_items
            if (line.part_number, line.revision) == (job.part_number, job.revision)
        ]) > 1:
            raise ValueError(f"Several PO lines share this part/revision. The legacy inspection needs an "
                             f"explicit PO-line association before it can be reused:\n{existing}")
        update_job_header(existing, line_id=record_id, po_number=order.display_number,
                          quantity=job.quantity, part=job.part_number, revision=job.revision)
        return existing, "Inspection job updated; recorded measurements and plan preserved."
    plan_name = get_inspection_filename(job.revision)
    plan_path = next((path for path in (folder / plan_name, folder / INSPECTION_PLAN_FOLDER / plan_name)
                      if path.is_file()), None)
    if plan_path is None:
        return None, "Inspection setup needed: save an inspection plan, then Update Traveler to create the QC job."
    plan = load_plan_workbook(plan_path)
    if (plan.part_number, plan.revision, plan.customer) != (build.part_number, build.revision, build.customer):
        raise ValueError(f"Inspection plan does not match the traveler part/customer/revision:\n{plan_path}")
    if not plan.characteristics:
        return None, "Inspection setup needed: the saved inspection plan has no characteristics."
    # A revision/build correction must not silently abandon an inspection in the old folder.
    for candidate in current_document_root().rglob("*.xlsx"):
        if not candidate.name.startswith("~$") and inspection_line_id(candidate) == record_id:
            raise ValueError(f"This PO line already has an inspection under a different part/revision:\n"
                             f"{candidate}\nReview it before creating a replacement.")
    target = folder / inspection_filename(job.part_number, order.display_number)
    if target.exists():
        kind = "JOB" if job.parent_job_id else "LINE"
        target = target.with_stem(f"{target.stem} - {kind} {record_id}")
    # Exclusive reservation ensures an existing workbook is never overwritten.
    with target.open("xb"):
        pass
    try:
        create_workbook(target, InspectionWorkbook(
            plan=plan, batch=Batch(batch_id=f"PO-{order.display_number}", part_number=job.part_number,
                                  revision=job.revision, po_number=order.display_number,
                                  expected_quantity=job.quantity),
        ))
        update_job_header(target, line_id=record_id, po_number=order.display_number,
                          quantity=job.quantity, part=job.part_number, revision=job.revision)
    except (OSError, RuntimeError, ValueError):
        target.unlink(missing_ok=True)
        raise
    return target, "Inspection job created from the saved plan."
