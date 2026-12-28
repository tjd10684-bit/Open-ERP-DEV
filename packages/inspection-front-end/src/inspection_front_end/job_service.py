"""Inspection jobs on the API host: find, make, read and save the job workbooks in the document folder.

The API calls these with its own records (``QualityStores()``; never ``stores.active()``, which a
desktop swaps for API-backed stores) and with paths inside its document folder, so clients send and
receive a job as JSON without reaching the folder. A job is changed one request at a time
(``WRITE_LOCK``), and no read overlaps a change. Saving the whole job is refused when it was changed
since the version the person read, unless they send no version: routine inspection saves keep the
last one, as before.
"""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from job_traveler import po_review
from job_traveler.job_model import Job, JobTraveler
from job_traveler.scanning import traveler_id_from_scan
from material_certificates.inspection_links import CERTIFICATE_DOCUMENT, InspectionCertificateLink
from material_certificates.persistence import Certificate
from qms_common.document_store import file_sha256
from qms_common.inspection_documents import (
    PLAN_NEEDED, SHEET_BATCH, SHEET_PLAN, ExcelStorageError, ProductionCounts, inspection_ready,
)
from qms_common.workbook_reader import open_workbook, text

from .document_folders import existing_part_folder, find_inspection_job, inspection_line_id, link_from_job
from .modules.excel_storage import (
    Document, InspectionWorkbook, _stored_plan, file_signature, load_workbook_data, save_workbook_data,
)
from .stores import QualityStores
from .traveler_jobs import (
    InspectionSource, _staged_job, adopt_waiting_plan, inspection_source, sync_traveler_inspection,
    update_production_counts,
)

WRITE_LOCK = threading.RLock()
CHANGED = (
    "This inspection job was changed after you opened it, so your change was not saved. "
    "Reopen the job to see the latest version."
)
CUSTOMER_MISMATCH = "The linked build's customer differs from the PO. Correct the build link first."
_READ_TRIES = 3


class JobChanged(ValueError):
    """The job is no longer the version the person read."""


@dataclass(frozen=True)
class VersionedJob:
    """A job as read, with its plan links written from the job's folder as stored, and its version."""

    workbook: InspectionWorkbook
    sha256: str
    line_id: str


@dataclass(frozen=True)
class Synced:
    part_number: str
    path: Path | None
    note: str

    @property
    def ready(self) -> bool:
        return inspection_ready(self.path, self.note)


def _nothing() -> None:
    pass


def _batch_id(path: Path) -> str | None:
    """The job's Batch ID; None when ``path`` is not a job workbook, such as a saved plan or another file."""
    if path.suffix.casefold() != ".xlsx" or path.name.startswith("~$") or not path.is_file():
        return None
    try:
        with open_workbook(path) as workbook:
            if SHEET_BATCH not in workbook.sheetnames or SHEET_PLAN not in workbook.sheetnames:
                return None
            return text(workbook[SHEET_BATCH].cell(2, 1).value)
    except Exception:  # noqa: BLE001 - a file that cannot be read as a workbook is not a job.
        return None


def is_job_workbook(path: Path) -> bool:
    return _batch_id(path) is not None


def read_job(path: Path) -> InspectionWorkbook:
    try:
        return load_workbook_data(path)
    except (BadZipFile, ParseError) as error:
        raise ExcelStorageError(f"Cannot read inspection workbook {path}:\n{error}") from error


def read_versioned(path: Path) -> VersionedJob:
    """The job and the version (sha256) it was read at; a read overlapping a change elsewhere is tried again."""
    with WRITE_LOCK:
        for _attempt in range(_READ_TRIES):
            sha256 = file_sha256(path)
            workbook = read_job(path)
            line_id = inspection_line_id(path)
            if file_sha256(path) == sha256:
                return VersionedJob(replace(workbook, plan=_stored_plan(workbook.plan, path)), sha256, line_id)
    raise ExcelStorageError("The inspection job kept changing while it was read. Try again.")


def adopt_saved_plan(path: Path) -> bool:
    """Give a job made before QC saved its plan that plan; False when there is none to add."""
    with WRITE_LOCK:
        return adopt_waiting_plan(path)


# -- finding a job ---------------------------------------------------------------------------


def job_for_line(stores: QualityStores, po_id: str, line_id: str) -> Path | None:
    """The saved job of a PO line, or None while an open line has none."""
    order, line = stores.production.load_line(po_id, line_id)
    build = po_review.build_for_line(line, store=stores.part_builds)
    if build.customer.strip().casefold() != order.customer.strip().casefold():
        raise ValueError(CUSTOMER_MISMATCH)
    folder = existing_part_folder(build)
    existing = (
        find_inspection_job(folder, line.part_number, line.revision, order.display_number, line.entity_id)
        if folder is not None else None
    )
    if existing is None:
        if line.entity_id in stores.purchase_orders.closed_line_ids():
            raise ValueError("No saved inspection was found for this closed PO line.")
        return None
    identity = (line.part_number.strip().casefold(), line.revision.strip().casefold())
    matching = [
        item for item in order.line_items
        if (item.part_number.strip().casefold(), item.revision.strip().casefold()) == identity
    ]
    if len(matching) > 1 and not inspection_line_id(existing):
        raise ValueError(
            f"Several PO lines share this part and revision, and the inspection has no "
            f"PO-line link:\n{existing}\nUse Load Job to review the file before choosing a line."
        )
    return existing


def job_for_traveler(stores: QualityStores, scan: str) -> Path | None:
    """The saved job behind a scanned traveler, or None while its job has none."""
    production = stores.production
    traveler_id = traveler_id_from_scan(scan)
    job, _traveler = production.require_current(traveler_id)
    top = production.top_level_job(job.entity_id)
    if top is None or not top.purchase_order_line_item_id:
        raise ValueError("This traveler is not linked to an assembly PO line.")
    version = production.source_version(top.purchase_order_id, top.purchase_order_line_item_id)
    order, line = production.load_line(top.purchase_order_id, top.purchase_order_line_item_id)
    if line.entity_id in stores.purchase_orders.closed_line_ids():
        raise ValueError("This PO line is closed. Reopen it before starting a new inspection job.")
    build = (
        stores.part_builds.load(job.part_build_id) if job.parent_job_id
        else po_review.build_for_line(line, store=stores.part_builds)
    )
    if build is None:
        raise ValueError("The part build for this traveler is no longer available.")
    if build.customer.strip() and build.customer.strip().casefold() != order.customer.strip().casefold():
        raise ValueError(CUSTOMER_MISMATCH)
    folder = existing_part_folder(build)
    existing = (
        find_inspection_job(
            folder, job.part_number, job.revision, order.display_number,
            job.purchase_order_line_item_id or job.entity_id, allow_legacy=not job.parent_job_id,
        )
        if folder is not None else None
    )
    if existing is None:
        return None
    production.require_current(traveler_id)
    if production.source_version(order.entity_id, line.entity_id) != version:
        raise ValueError("The PO or traveler changed. Scan again to review the latest data.")
    return existing


def linked_job(
    stores: QualityStores, *, part_build_id: str, part_number: str, revision: str, po_number: str, line_id: str,
) -> Path | None:
    """The existing job explicitly linked to a PO line or component job, for a Shop Board hand count."""
    if not line_id or not part_build_id:
        return None
    build = stores.part_builds.load(part_build_id)
    if build is None:
        return None
    folder = existing_part_folder(build)
    if folder is None:
        return None
    path = find_inspection_job(folder, part_number, revision, po_number, line_id)
    if path is None or inspection_line_id(path) != line_id:
        return None
    return path


# -- making jobs from saved travelers --------------------------------------------------------


def prepare_source(stores: QualityStores, po_id: str, line_id: str, scan: str = "") -> tuple[Job, JobTraveler]:
    """The saved job and traveler a PO line's or a scanned traveler's inspection job is made for."""
    production = stores.production
    if scan:
        job, traveler = production.require_current(traveler_id_from_scan(scan))
        top = production.top_level_job(job.entity_id)
        if not top:
            raise ValueError("This traveler has no top-level job.")
        line_id = top.purchase_order_line_item_id
    else:
        review = po_review.review_line(po_id, line_id)
        if not review.tree or review.changes:
            raise ValueError("Review the build and traveler in Job Builder before preparing an inspection.")
        job, traveler = review.job or review.tree.job, review.traveler or review.tree.traveler
    if line_id in stores.purchase_orders.closed_line_ids():
        raise ValueError("Reopen the closed PO line before creating an inspection.")
    return job, traveler


def job_tree(stores: QualityStores, job: Job, traveler: JobTraveler) -> list[tuple[Job, JobTraveler]]:
    """The job, then its component jobs, each with its one saved traveler."""
    production = stores.production
    pending, tree, visited = [(job, traveler)], [], set()
    while pending:
        current_job, current_traveler = pending.pop()
        if current_job.entity_id in visited:
            raise ValueError("The saved job hierarchy contains a cycle. Review it before updating inspections.")
        visited.add(current_job.entity_id)
        tree.append((current_job, current_traveler))
        for child in production.child_jobs(current_job.entity_id):
            travelers = production.travelers_for_job(child.entity_id)
            if len(travelers) != 1:
                raise ValueError(f"{child.part_number} needs exactly one saved component traveler.")
            pending.append((child, travelers[0]))
    return tree


def sources(stores: QualityStores, tree: Sequence[tuple[Job, JobTraveler]]) -> list[InspectionSource]:
    """Read each job's records and make its part folder before a change starts: inside the change, reading
    a store can need the database's write lock that the change already holds."""
    return [inspection_source(job, stores) for job, _traveler in tree]


def sync_tree(tree: Sequence[tuple[Job, JobTraveler]], read: Sequence[InspectionSource]) -> list[Synced]:
    """Bring each job's inspection job up to date with its saved traveler, making any that are missing."""
    with WRITE_LOCK:
        return [
            Synced(job.part_number, *sync_traveler_inspection(job, traveler, source))
            for (job, traveler), source in zip(tree, read, strict=True)
        ]


def sync_summary(results: Sequence[Synced]) -> str:
    note = results[0].note
    if len(results) > 1:
        waiting = [item.part_number for item in results[1:] if not item.ready]
        note += f"\nComponent inspections ready: {len(results) - 1 - len(waiting)} of {len(results) - 1}."
        if waiting:
            note += f" {PLAN_NEEDED}: " + ", ".join(waiting) + "."
    return note


# -- saving ----------------------------------------------------------------------------------


def _current(path: Path, expected_sha256: str | None) -> tuple[str, str]:
    """The job's version and Batch ID, refused when it changed since ``expected_sha256``."""
    batch_id = _batch_id(path)
    if batch_id is None:
        raise FileNotFoundError(f"{path} is no longer an inspection job.")
    current = file_sha256(path)
    if expected_sha256 is not None and current != expected_sha256:
        raise JobChanged(CHANGED)
    return current, batch_id


def save_job(
    path: Path, workbook: InspectionWorkbook, expected_sha256: str | None = None,
    before_change: Callable[[], None] = _nothing,
) -> str:
    """Save the whole job the person sent, with plan links written from the job's folder, keeping the
    workbook's other sheets; answers its new sha256. ``before_change`` runs once the checks pass."""
    with WRITE_LOCK:
        current, batch_id = _current(path, expected_sha256)
        if batch_id != workbook.batch.batch_id:
            raise ValueError("This inspection job belongs to a different batch, so it was not saved over it.")
        before_change()
        with _staged_job(path) as temporary:
            shutil.copyfile(path, temporary)
            save_workbook_data(temporary, workbook)
            read_job(temporary)
            if file_sha256(path) != current:
                raise JobChanged(CHANGED)
            os.replace(temporary, path)
        return file_sha256(path)


def save_counts(
    path: Path, counts: ProductionCounts, expected_sha256: str, line_id: str = "",
    before_change: Callable[[], None] = _nothing,
) -> str:
    """Save hand counts on the version the person read, without rewriting results; answers the new sha256."""
    with WRITE_LOCK:
        _current(path, expected_sha256)
        before_change()
        update_production_counts(path, counts, expected_signature=file_signature(path), line_id=line_id)
        return file_sha256(path)


# -- material --------------------------------------------------------------------------------


def attach_certificate(workbook: InspectionWorkbook, path: Path, record: Certificate, pdf: Path) -> None:
    """Name a Material Library certificate, its PDF at ``pdf``, as the material of the job at ``path``,
    replacing the certificate the job named."""
    batch = workbook.batch
    batch.material_certificate = record.cert_number
    workbook.documents = [d for d in workbook.documents if d.document_type != CERTIFICATE_DOCUMENT]
    workbook.documents.append(Document(
        record.entity_id, batch.batch_id, CERTIFICATE_DOCUMENT, pdf.name, link_from_job(path.parent, pdf),
        "Registered material certificate", supplier=record.supplier, material_class=record.material_class,
        material_subclass=record.material_subclass, material=record.material, heat_number=record.heat_number,
        material_tag=record.material_tag,
    ))


def certificate_link(key: str, workbook: InspectionWorkbook, line_id: str) -> InspectionCertificateLink | None:
    """Material Recall's record of the Material Library certificate the saved job ``key`` names, or that it
    names none. None for an older job naming a PDF copied beside it: Rebuild Index matches those by the
    PDF's contents."""
    ids = [d.document_id for d in workbook.documents if d.document_type == CERTIFICATE_DOCUMENT]
    try:
        if len(ids) > 1 or (ids and str(UUID(ids[0])) != ids[0].lower()):
            return None
    except ValueError:
        return None
    batch, plan = workbook.batch, workbook.plan
    return InspectionCertificateLink(
        key, ids[0] if ids else "", record_id=line_id, po_number=batch.po_number, customer=plan.customer,
        part_number=batch.part_number or plan.part_number, revision=batch.revision or plan.revision,
        quantity=batch.expected_quantity, inspection_date=batch.inspection_date,
    )
