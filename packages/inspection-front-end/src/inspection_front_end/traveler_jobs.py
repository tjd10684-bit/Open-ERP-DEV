"""Create inspection workbooks once; traveler updates only change batch identity/quantity."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from zipfile import BadZipFile

from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import PartBuild
from po_builder.po_model import PurchaseOrder
from qms_common.document_store import current_document_root, INSPECTION_PLAN_FOLDER, rename_no_overwrite
from qms_common.inspection_documents import PLAN_NEEDED, ExcelStorageError, ProductionCounts
from qms_common.part_stock import part_key
from job_traveler.job_model import Job, JobTraveler

from .document_folders import find_inspection_job, inspection_filename, inspection_line_id
from .stores import ProductionLookups, QualityStores, active
from .modules.excel_storage import (
    Batch, InspectionPlan, InspectionWorkbook, create_workbook, file_signature, load_plan_workbook,
    load_workbook_data, wait_for_background_save, write_erp_link, write_plan_sheets, write_production_counts,
)
from .modules.general_inspection import get_inspection_filename

MEASURE_AFTER_PLAN = "QC must save an inspection plan before parts can be measured."


def ordered_quantity(production: ProductionLookups, line_id: str, customer: str, batch: Batch) -> int | None:
    """Resolve the exact order or component, never the editable inspection sample quantity."""
    if not line_id:
        return None
    key = part_key(customer, batch.part_number, batch.revision)
    for line in production.line_summaries():
        if line["line_id"] == line_id:
            if part_key(line["customer"], line["part_number"], line["revision"]) != key:
                raise ValueError("The linked PO line no longer matches this inspection.")
            return line["quantity"]
    job = production.job(line_id)
    if not job or not job.parent_job_id or part_key(job.customer, job.part_number, job.revision) != key:
        raise ValueError("No matching PO line or component job was found for this inspection.")
    return job.quantity


@contextmanager
def _staged_job(path: Path) -> Iterator[Path]:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="~$", suffix=".xlsx", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def _replace_job(path: Path, workbook, signature: tuple[int, int] | None) -> None:
    with _staged_job(path) as temporary:
        workbook.save(temporary)
        wait_for_background_save(path)
        if signature is None or file_signature(path) != signature:
            raise ValueError("The inspection workbook changed. Reload it before saving.")
        os.replace(temporary, path)


def update_production_counts(
    path: Path, counts: ProductionCounts, *, expected_signature: tuple[int, int], line_id: str = "",
) -> None:
    """Save hand counts without rewriting inspection results or changing a traveler's link."""
    from openpyxl import load_workbook

    wait_for_background_save(path)
    if file_signature(path) != expected_signature:
        raise ValueError("The inspection workbook changed. Reload it before saving counts.")
    workbook = load_workbook(path)
    try:
        if line_id and ("ERP Link" not in workbook.sheetnames or workbook["ERP Link"]["B1"].value != line_id):
            raise ValueError("The inspection workbook is not linked to this job. No counts were saved.")
        write_production_counts(workbook["Batch"], counts)
        _replace_job(path, workbook, expected_signature)
    finally:
        workbook.close()


def update_job_header(path: Path, *, line_id: str = "", po_number: str,
                      quantity: int, part: str, revision: str) -> None:
    """Atomically change only the Batch header and stable ERP link, keeping every other sheet."""
    from openpyxl import load_workbook

    wait_for_background_save(path)
    signature = file_signature(path)
    inspection = load_workbook_data(path)
    if (inspection.batch.part_number, inspection.batch.revision) != (part, revision):
        raise ValueError("Inspection part/revision changed. Review the existing inspection; it was not overwritten.")
    if quantity < len(inspection.parts):
        raise ValueError(f"Quantity {quantity} is below the {len(inspection.parts)} recorded inspection parts. "
                         "Review the quantity; no inspection data was changed.")
    workbook = load_workbook(path)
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
            write_erp_link(workbook, line_id)
        sheet.cell(2, 4, po_number)
        sheet.cell(2, 5, quantity)
        _replace_job(path, workbook, signature)
    finally:
        workbook.close()


class InspectionSource(NamedTuple):
    """The records and part folder a job's inspection job is made from."""

    order: PurchaseOrder
    build: PartBuild
    root: Path
    folder: Path


def inspection_source(job: Job, stores: QualityStores | None = None) -> InspectionSource:
    """Read a job's PO and part build and make its part folder, which can link the folder in the database."""
    stores = stores or active()
    order = stores.purchase_orders.load(job.purchase_order_id)
    build = stores.part_builds.load(job.part_build_id)
    if order is None or build is None:
        raise ValueError("The saved traveler's PO or part build is unavailable.")
    root = current_document_root()
    return InspectionSource(order, build, root, ensure_part_build_folder(root, build))


def sync_traveler_inspection(
    job: Job, traveler: JobTraveler, source: InspectionSource | None = None,
) -> tuple[Path | None, str]:
    """Called after a traveler save. Missing plans do not prevent production paperwork.

    Without a saved plan the job is still created, so material and counts can be recorded; the note starts
    with `PLAN_NEEDED` until QC saves the plan and it is added to the job. The API reads the records first
    (`inspection_source`) and passes them as `source`, so the workbooks change without reaching the database.
    """
    order, build, root, folder = source or inspection_source(job)
    record_id = job.entity_id if job.parent_job_id else job.purchase_order_line_item_id
    # Choose the name before checking for existing jobs, not after the potentially long search.
    target = folder / inspection_filename(job.part_number, order.display_number)
    if target.exists():
        kind = "JOB" if job.parent_job_id else "LINE"
        target = target.with_stem(f"{target.stem} - {kind} {record_id}")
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
        if load_workbook_data(existing).plan.characteristics:
            return existing, "Inspection job updated; recorded measurements and plan preserved."
        plan = saved_plan(folder, build.part_number, build.revision, build.customer)
        if plan is not None and adopt_plan(existing, plan):
            return existing, "Inspection job updated; the saved inspection plan was added."
        return existing, f"{PLAN_NEEDED}: inspection job updated. {MEASURE_AFTER_PLAN}"
    plan = saved_plan(folder, build.part_number, build.revision, build.customer)
    # A revision/build correction must not silently abandon an inspection in the old folder.
    for candidate in root.rglob("*.xlsx"):
        if not candidate.name.startswith("~$") and inspection_line_id(candidate) == record_id:
            raise ValueError(f"This PO line already has an inspection under a different part/revision:\n"
                             f"{candidate}\nReview it before creating a replacement.")
    # Publish only the complete, linked job. A synced folder may retimestamp a new file.
    with _staged_job(target) as temporary:
        create_workbook(temporary, InspectionWorkbook(
            plan=plan or InspectionPlan(part_number=build.part_number, revision=build.revision,
                                        customer=build.customer),
            batch=Batch(batch_id=f"PO-{order.display_number}", part_number=job.part_number,
                        revision=job.revision, po_number=order.display_number,
                        expected_quantity=job.quantity),
        ), line_id=record_id)
        try:
            rename_no_overwrite(temporary, target)
        except FileExistsError as error:
            raise FileExistsError(
                f"An inspection workbook already exists. Review it before trying again:\n{target}"
            ) from error
    if plan is None:
        return target, (f"{PLAN_NEEDED}: inspection job created without a plan so material and counts can be "
                        f"recorded. {MEASURE_AFTER_PLAN}")
    return target, "Inspection job created from the saved plan."


def plan_path(folder: Path, revision: str) -> Path:
    """Prefer the revision folder, but keep an existing plan in its older subfolder."""
    name = get_inspection_filename(revision)
    if Path(name).name != name or "\\" in name:
        raise ValueError("The revision cannot contain a folder separator.")
    current, older = folder / name, folder / INSPECTION_PLAN_FOLDER / name
    return older if not current.exists() and older.is_file() else current


def saved_plan(folder: Path, part_number: str, revision: str, customer: str) -> InspectionPlan | None:
    """The part's saved inspection plan, or None while QC has not saved one with characteristics."""
    path = plan_path(folder, revision)
    if not path.is_file():
        return None
    plan = load_plan_workbook(path, reusable_only=True)
    if part_key(plan.customer, plan.part_number, plan.revision) != part_key(customer, part_number, revision):
        raise ValueError(f"Inspection plan does not match the traveler part/customer/revision:\n{path}")
    return plan if plan.characteristics else None


def _same(first: str, second: str) -> bool:
    return first.strip().casefold() == second.strip().casefold()


def adopt_plan(path: Path, plan: InspectionPlan) -> bool:
    """Give a job created before QC saved its plan that plan. Jobs that already have one are never changed."""
    from openpyxl import load_workbook

    wait_for_background_save(path)
    signature = file_signature(path)
    inspection = load_workbook_data(path)
    batch = inspection.batch
    if inspection.plan.characteristics or inspection.measurements or not plan.characteristics or not (
        _same(batch.part_number, plan.part_number) and _same(batch.revision, plan.revision)
        and _same(inspection.plan.customer, plan.customer)
    ):
        return False
    workbook = load_workbook(path)
    try:
        write_plan_sheets(workbook, path, plan)
        _replace_job(path, workbook, signature)
    finally:
        workbook.close()
    return True


def adopt_waiting_plan(path: Path, inspection: InspectionWorkbook | None = None) -> bool:
    """When a job still waiting for its plan is opened, add the plan QC has saved in its folder since.

    Pass the job's `inspection` when it has just been read, to skip reading it again.
    """
    inspection = inspection or load_workbook_data(path)
    if inspection.plan.characteristics:
        return False
    try:
        plan = saved_plan(path.parent, inspection.batch.part_number, inspection.batch.revision,
                          inspection.plan.customer)
    except (OSError, ValueError):
        return False  # A wrong plan file is reported when the traveler is updated; opening still works.
    return plan is not None and adopt_plan(path, plan)


def fill_waiting_jobs(
    folder: Path, plan: InspectionPlan, *, adopt: Callable[[Path, InspectionPlan], bool] = adopt_plan,
) -> tuple[list[Path], list[str]]:
    """After QC saves a plan, add it to the part folder's jobs still waiting for one: (filled, problems)."""
    if folder.name.casefold() == INSPECTION_PLAN_FOLDER.casefold():
        folder = folder.parent
    filled: list[Path] = []
    problems: list[str] = []
    if not plan.characteristics:
        return filled, problems
    for path in sorted(folder.glob("*INSPECTION PO*.xlsx")):
        if path.name.startswith("~$"):
            continue
        try:
            if adopt(path, plan):
                filled.append(path)
        except (BadZipFile, ExcelStorageError, KeyError, OSError, SyntaxError, ValueError) as error:
            # Missing archive entries raise KeyError; both ElementTree and lxml parse errors are SyntaxErrors.
            problems.append(f"{path.name}: {error}")
    return filled, problems
