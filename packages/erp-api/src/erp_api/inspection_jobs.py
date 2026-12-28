"""Inspection jobs through the API: Quality Builder, Job Builder and the Shop Board find, make, read and
save the job workbooks in the shop's document folder without reaching the folder themselves.

A job is named by its path in the document folder, such as
``100 CUSTOMERS/EX - Example/PARTS/P-1/REV A/P-1 INSPECTION PO 1001.xlsx``, and travels as JSON: its
plan, batch, parts, measurements and documents, with plan links written from the job's folder as
stored. Each answer carries the job's version (sha256). Saving the whole job with the version the
person read, and saving hand counts, are refused (409 ``changed``) when the job changed since; a
routine inspection save sends no version, so the last save wins, as with the shared workbook before.
Job workbooks are changed only here: ``PUT /v1/files/content`` refuses them, so a copy edited in
Excel cannot be sent back.

On a server, opening, finding, making and saving jobs needs Quality Builder; hand counts need Quality
Builder or the Shop Board; bringing a saved job's inspections up to date with its traveler needs Job
Builder, the Shop Board or Quality Builder. Each also needs the part folder's file access
(``files.area_for``), and every change is audited as the signed-in person. The desktop's local API
answers the same routes for its one person.

A save can name a Material Library certificate as the job's material by its ID; the server checks the
certificate and its PDF and writes the job's link to it. After each save Material Recall records the
certificate the job names, so no client has to.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from inspection_front_end import job_service
from inspection_front_end.document_folders import inspection_line_id
from inspection_front_end.modules.excel_storage import InspectionWorkbook, workbook_from_dict, workbook_to_dict
from inspection_front_end.stores import QualityStores
from inspection_front_end.traveler_jobs import InspectionSource
from job_traveler.job_model import Job, JobTraveler
from material_certificates.inspection_links import InspectionLinkStore
from qms_common.database import DatabaseError
from qms_common.document_store import (
    DocumentRootNotConfigured, DocumentRootUnavailable, DocumentStoreError, current_document_root,
)
from qms_common.inspection_documents import ExcelStorageError, ProductionCounts, inspection_ready
from qms_common.part_stock import part_key

from . import accounts, auth, files
from .server_routes import JOBS, QUALITY, SCHEDULE

logger = logging.getLogger(__name__)

IN_USE = "The inspection job is open or locked in another program, such as Excel. Close it there and try again."
_SHA256 = Field(default=None, min_length=64, max_length=64)


class InspectionJobOut(BaseModel):
    path: str
    sha256: str
    # The PO line or component job the job is linked to; "" for an older job without a link.
    line_id: str
    workbook: dict[str, Any]
    note: str = ""


class JobPathIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)


class FindJobIn(BaseModel):
    """A PO line (``po_id`` and ``line_id``) or a scanned traveler (``scan``)."""

    po_id: str = Field(default="", max_length=200)
    line_id: str = Field(default="", max_length=200)
    scan: str = Field(default="", max_length=1000)


class FoundJobOut(BaseModel):
    job: InspectionJobOut | None


class SyncJobsIn(BaseModel):
    job_id: str = Field(min_length=1, max_length=200)


class SyncedJobOut(BaseModel):
    part_number: str
    path: str | None
    note: str
    ready: bool


class SyncedJobsOut(BaseModel):
    """The saved job first, then its component jobs; ``note`` sums them up."""

    jobs: list[SyncedJobOut]
    note: str
    ready: bool


class SaveJobIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    workbook: dict[str, Any]
    # Without it the job is saved over whatever version is there (routine inspection saves).
    expected_sha256: str | None = _SHA256
    # A Material Library certificate to name as the job's material, replacing the one it names, at the
    # version the person chose (its ``updated_at``): refused when it changed since.
    certificate_id: str = Field(default="", max_length=128)
    certificate_version: str = Field(default="", max_length=64)


class SavedJobOut(BaseModel):
    path: str
    sha256: str
    # Set when the job was saved but Material Recall could not record its material.
    note: str = ""


class CountsModel(BaseModel):
    parts_cut: int | None = Field(default=None, ge=0)
    finished_pieces: int | None = Field(default=None, ge=0)


class SaveCountsIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    counts: CountsModel
    expected_sha256: str = Field(min_length=64, max_length=64)
    # When given, the job must be linked to this PO line or component job.
    line_id: str = Field(default="", max_length=200)


class LinkedCountsIn(BaseModel):
    """A Shop Board row: its part build, part, PO and the PO line or component job its job must link to."""

    part_build_id: str = Field(min_length=1, max_length=200)
    part_number: str = Field(max_length=200)
    revision: str = Field(default="", max_length=200)
    po_number: str = Field(default="", max_length=200)
    line_id: str = Field(min_length=1, max_length=200)
    customer: str = Field(default="", max_length=200)


class LinkedCountsOut(BaseModel):
    path: str
    line_id: str
    sha256: str
    counts: CountsModel


def _check_screen(role: accounts.AccessRole | None, *screens: str) -> None:
    if role is not None and not any(role.allows(screen) for screen in screens):
        raise HTTPException(403, files._detail(
            "forbidden", "Your business role cannot do this with inspection jobs on this server.",
        ))


def _erp_text(text: str) -> str:
    """``text`` with paths in the document folder written from the folder, not from the host's disk."""
    try:
        roots = {current_document_root(), files._root()}
    except (DocumentStoreError, DatabaseError, sqlite3.Error, OSError):
        return text
    for root in sorted(roots, key=lambda item: len(str(item)), reverse=True):
        text = text.replace(f"{root}{os.sep}", "")
    return text


@contextmanager
def _job_errors() -> Iterator[None]:
    """Why a job could not be found, read or changed, naming paths from the document folder. Other
    document folder problems are left to ``files._file_errors``."""
    try:
        yield
    except HTTPException:
        raise
    except job_service.JobChanged as error:
        raise HTTPException(409, files._detail("changed", str(error))) from error
    except PermissionError as error:
        raise HTTPException(409, files._detail("in_use", IN_USE)) from error
    except FileExistsError as error:
        raise HTTPException(409, files._detail("exists", _erp_text(str(error)))) from error
    except DocumentRootUnavailable:
        raise
    except (DocumentStoreError, ExcelStorageError, BadZipFile, ParseError) as error:
        raise HTTPException(409, files._detail("document", _erp_text(str(error)))) from error
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Could not read the records for an inspection job")
        raise HTTPException(503, files._detail(
            "records", "The server could not read the records this inspection job needs. Try again.",
        )) from error
    except (KeyError, TypeError, ValueError) as error:
        raise files._invalid(_erp_text(str(error))) from error


@contextmanager
def _errors() -> Iterator[None]:
    with files._file_errors(), _job_errors():
        yield


def _named(role: accounts.AccessRole | None, root: Path, path: str, level: str) -> tuple[str, Path]:
    """The job a person names by its path, which they may use at ``level``: its path and real location."""
    parts, target = files._locate(root, path)
    files._require(role, root, target, parts, level)
    if not parts or not target.is_file():
        raise files._not_found(path)
    if not job_service.is_job_workbook(target):
        raise HTTPException(404, files._detail("not_found", f"{path} is not an inspection job."))
    return "/".join(parts), target


def _found(role: accounts.AccessRole | None, root: Path, path: Path, level: str = files.READ) -> tuple[str, Path]:
    """A job the API found, which the person may use at ``level``: its path and real location."""
    target = path.resolve()
    if target == root or not files._within(target, root):
        raise DocumentStoreError(f"The inspection job is outside the document folder:\n{path}")
    parts = target.relative_to(root).parts
    files._require(role, root, target, parts, level)
    return "/".join(parts), target


def _out(key: str, target: Path, note: str = "") -> InspectionJobOut:
    job = job_service.read_versioned(target)
    return InspectionJobOut(
        path=key, sha256=job.sha256, line_id=job.line_id, workbook=workbook_to_dict(job.workbook),
        note=_erp_text(note),
    )


def _open(request: Request, role: accounts.AccessRole | None, key: str, target: Path) -> InspectionJobOut:
    """Read a job, first adding the plan QC saved since it was made without one."""
    out = _out(key, target)
    if out.workbook["plan"]["characteristics"]:
        return out
    if role is not None and not files.area_for(key.split("/")).allows(role, files.WRITE):
        return out

    def change(record: Callable[[list[str]], None]) -> bool:
        record([key])
        try:
            adopted = job_service.adopt_saved_plan(target)
        except (BadZipFile, ParseError, ExcelStorageError, OSError, ValueError):
            logger.warning("Could not add the saved inspection plan to %s", key, exc_info=True)
            adopted = False
        if not adopted:
            raise files._Unchanged(False)
        return True

    try:
        adopted = files._apply(request, role, "inspection_job.plan", change)
    except HTTPException:
        logger.warning("Opened %s without adding its saved inspection plan", key, exc_info=True)
        return out
    return _out(key, target) if adopted else out


def _sync(
    request: Request, role: accounts.AccessRole | None, action: str,
    tree: Sequence[tuple[Job, JobTraveler]], read: Sequence[InspectionSource],
) -> list[job_service.Synced]:
    """Bring the jobs' inspections up to date as one audited change. Workbooks are not changed together,
    so when one fails, the record of the attempt is kept for those changed before it."""
    def change(record: Callable[[list[str]], None]) -> tuple[list[job_service.Synced] | None, Exception | None]:
        record([job.entity_id for job, _traveler in tree])
        try:
            return job_service.sync_tree(tree, read), None
        except Exception as error:  # noqa: BLE001 - raised again once the record is kept
            return None, error

    results, error = files._apply(request, role, action, change)
    if error is not None:
        raise error
    return results or []


def _sources(
    role: accounts.AccessRole | None, stores: QualityStores, tree: Sequence[tuple[Job, JobTraveler]],
) -> list[InspectionSource]:
    """Read the jobs' records and make their part folders, where the person must be able to add files."""
    if role is not None and not files.PART_FILES.allows(role, files.WRITE):
        raise HTTPException(403, files._detail(
            "forbidden", f"Your business role cannot {files._VERBS[files.WRITE]} {files.PART_FILES.name} on this server.",
        ))
    return job_service.sources(stores, tree)


def _attach(workbook: InspectionWorkbook, target: Path, certificate_id: str, version: str) -> None:
    """Name the chosen certificate as the job's material, once its record and PDF are checked."""
    store = QualityStores().certificates
    record = store.load(certificate_id)
    store.require_available(record)
    if version and record.updated_at != version:
        raise ValueError("The certificate changed. Select it again.")
    job_service.attach_certificate(workbook, target, record, store.pdf(record))


def _record_material(key: str, target: Path, workbook: InspectionWorkbook) -> str:
    """Tell Material Recall which certificate the saved job names; a warning when it could not."""
    try:
        link = job_service.certificate_link(key, workbook, inspection_line_id(target))
        if link is not None:
            InspectionLinkStore.record(link)
    except (DatabaseError, sqlite3.Error, DocumentStoreError, OSError, ValueError) as error:
        logger.warning("Material Recall could not record %s", key, exc_info=True)
        return (f"Job saved, but Material Recall could not record its material ({_erp_text(str(error))}). "
                "Use Rebuild Index there.")
    return ""


def register(app: FastAPI, *, server: bool) -> None:
    """Add the inspection job routes. On a server they are registered before the shared routes, as they
    check screens, areas and audit themselves (see server_routes)."""

    def role_of(request: Request) -> accounts.AccessRole | None:
        return auth.require_role(request) if server else None

    def source(body: FindJobIn) -> None:
        if not body.scan and not (body.po_id and body.line_id):
            raise files._invalid("Choose a PO line or scan a traveler.")

    @app.get("/v1/inspection-jobs")
    def read_job(request: Request, path: Annotated[str, Query(min_length=1, max_length=1024)]) -> InspectionJobOut:
        """A job as saved, with its version."""
        role = role_of(request)
        with _errors():
            root = files._root()
            return _out(*_named(role, root, path, files.READ))

    @app.post("/v1/inspection-jobs/open")
    def open_job(body: JobPathIn, request: Request) -> InspectionJobOut:
        """Open a job, such as one chosen in the document folder, adding the plan QC has saved since it was made."""
        role = role_of(request)
        _check_screen(role, QUALITY)
        with _errors():
            root = files._root()
            return _open(request, role, *_named(role, root, body.path, files.READ))

    @app.post("/v1/inspection-jobs/find")
    def find_job(body: FindJobIn, request: Request) -> FoundJobOut:
        """Open the saved job of a PO line or a scanned traveler; ``job`` is null while it has none."""
        role = role_of(request)
        _check_screen(role, QUALITY)
        source(body)
        stores = QualityStores()
        with _errors():
            root = files._root()
            found = (
                job_service.job_for_traveler(stores, body.scan) if body.scan
                else job_service.job_for_line(stores, body.po_id, body.line_id)
            )
            if found is None:
                return FoundJobOut(job=None)
            return FoundJobOut(job=_open(request, role, *_found(role, root, found)))

    @app.post("/v1/inspection-jobs/prepare", status_code=201)
    def prepare_job(body: FindJobIn, request: Request) -> InspectionJobOut:
        """Make, or bring up to date, the job of a PO line's or a scanned traveler's saved traveler. Without a
        saved inspection plan the job waits for one (``note`` starts with "Inspection plan needed")."""
        role = role_of(request)
        _check_screen(role, QUALITY)
        source(body)
        stores = QualityStores()
        with _errors():
            root = files._root()
            tree = [job_service.prepare_source(stores, body.po_id, body.line_id, body.scan)]
            synced = _sync(request, role, "inspection_job.prepare", tree, _sources(role, stores, tree))[0]
            if synced.path is None:
                raise ValueError(synced.note)
            return _out(*_found(role, root, synced.path), note=synced.note)

    @app.post("/v1/inspection-jobs/sync")
    def sync_jobs(body: SyncJobsIn, request: Request) -> SyncedJobsOut:
        """After a traveler is saved: make or update the inspection job of the job and of each of its
        component jobs. A job is still made while its part has no saved plan, so material and counts can be
        recorded; it waits for the plan (not ``ready``)."""
        role = role_of(request)
        _check_screen(role, JOBS, SCHEDULE, QUALITY)
        stores = QualityStores()
        with _errors():
            root = files._root()
            job = stores.production.job(body.job_id)
            if job is None:
                raise HTTPException(404, files._detail("not_found", "This job is not saved."))
            travelers = stores.production.travelers_for_job(job.entity_id)
            if len(travelers) != 1:
                raise ValueError("This job needs exactly one saved traveler.")
            tree = job_service.job_tree(stores, job, travelers[0])
            results = _sync(request, role, "inspection_job.sync", tree, _sources(role, stores, tree))
            note = job_service.sync_summary(results)
            return SyncedJobsOut(
                jobs=[
                    SyncedJobOut(
                        part_number=item.part_number, note=_erp_text(item.note), ready=item.ready,
                        path=_found(role, root, item.path)[0] if item.path is not None else None,
                    )
                    for item in results
                ],
                note=_erp_text(note), ready=inspection_ready(results[0].path, note),
            )

    @app.put("/v1/inspection-jobs")
    def save_job(body: SaveJobIn, request: Request) -> SavedJobOut:
        """Save the whole job: its plan, batch, parts, measurements and documents. Its other sheets are kept.
        Material Recall then records the Material Library certificate the job names."""
        role = role_of(request)
        _check_screen(role, QUALITY)
        try:
            workbook = workbook_from_dict(body.workbook)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise files._invalid(f"The inspection job could not be read: {error!r}") from error
        expected = body.expected_sha256.lower() if body.expected_sha256 else None
        with _errors():
            root = files._root()
            key, target = _named(role, root, body.path, files.WRITE)
            if body.certificate_id:
                _attach(workbook, target, body.certificate_id, body.certificate_version)
            sha256 = files._apply(
                request, role, "inspection_job.save",
                lambda record: job_service.save_job(target, workbook, expected, lambda: record([key])),
            )
        return SavedJobOut(path=key, sha256=sha256, note=_record_material(key, target, workbook))

    @app.put("/v1/inspection-jobs/counts")
    def save_counts(body: SaveCountsIn, request: Request) -> SavedJobOut:
        """Save a job's hand counts (parts cut, finished pieces) without changing its inspection results."""
        role = role_of(request)
        _check_screen(role, QUALITY, SCHEDULE)
        counts = ProductionCounts(body.counts.parts_cut, body.counts.finished_pieces)
        with _errors():
            root = files._root()
            key, target = _named(role, root, body.path, files.WRITE)
            sha256 = files._apply(
                request, role, "inspection_job.counts",
                lambda record: job_service.save_counts(
                    target, counts, body.expected_sha256.lower(), body.line_id, lambda: record([key]),
                ),
            )
        return SavedJobOut(path=key, sha256=sha256)

    @app.post("/v1/inspection-jobs/linked-counts")
    def linked_counts(body: LinkedCountsIn, request: Request) -> LinkedCountsOut | None:
        """The hand counts of the job explicitly linked to a Shop Board row; null when it has none."""
        role = role_of(request)
        _check_screen(role, SCHEDULE, QUALITY)
        stores = QualityStores()
        with _errors():
            try:
                root = files._root()
            except DocumentRootNotConfigured:
                return None
            found = job_service.linked_job(
                stores, part_build_id=body.part_build_id, part_number=body.part_number, revision=body.revision,
                po_number=body.po_number, line_id=body.line_id,
            )
            if found is None:
                return None
            key, target = _found(role, root, found)
            job = job_service.read_versioned(target)
            if job.line_id != body.line_id:
                return None
            batch, plan = job.workbook.batch, job.workbook.plan
            if part_key(plan.customer, batch.part_number, batch.revision) != part_key(
                body.customer, body.part_number, body.revision,
            ):
                raise ValueError("The linked inspection does not match this customer, part and revision.")
        return LinkedCountsOut(
            path=key, line_id=job.line_id, sha256=job.sha256,
            counts=CountsModel(parts_cut=batch.parts_cut, finished_pieces=batch.finished_pieces),
        )
