"""Inspection job workbooks, read and saved through the Open ERP server (ADR 0029).

A job is named by its path in the document folder ("Customer/Part/Job.xlsx") and versioned by the sha256
of its workbook, so this PC never needs to see the document folder to inspect parts. Saving a large job
takes a moment, so Inspection queues saves: one worker keeps them in order, and every read or save of a
job first waits for that job's queued save, so nothing in this process sees an out-of-date job.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_all
from pathlib import Path
import threading

from erp_api.client import ApiClient, InspectionJob, SavedInspectionJob
from inspection_front_end.modules.excel_storage import InspectionWorkbook
from material_certificates.persistence import Certificate
from qms_common.document_store import DocumentStoreError, current_document_root, to_absolute

from .requests import api_context

_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inspection-job")
_queued: dict[str, Future] = {}
_queued_lock = threading.Lock()


def local_path(client: ApiClient | None, key: str | None) -> Path | None:
    """Where this PC sees the job, or None when it cannot see the document folder. Plans, drawings and
    images beside a job are still opened from there until they move to the server too."""
    if not key:
        return None
    try:
        with api_context(client):
            return to_absolute(current_document_root(), key)
    except (RuntimeError, OSError, ValueError):
        return None


def local_file(client: ApiClient | None, key: str) -> Path:
    """The job's workbook on this PC, for the reports still made here."""
    path = local_path(client, key)
    if path is None or not path.is_file():
        raise DocumentStoreError(
            f"This PC can't see the document folder, so it can't make this report yet:\n{key}"
        )
    return path


def wait(key: str) -> None:
    """Block until the job's queued save (if any) has finished; a failure goes to whoever queued it."""
    with _queued_lock:
        future = _queued.get(key)
    if future is not None:
        wait_all([future])


def read(client: ApiClient, key: str) -> InspectionJob:
    wait(key)
    return client.inspection_job(key)


def open_job(client: ApiClient, key: str) -> InspectionJob:
    """Read a job, first adding the inspection plan QC saved since it was made without one."""
    wait(key)
    return client.open_inspection_job(key)


def current_version(client: ApiClient, key: str) -> str | None:
    """The job's saved version, without reading the workbook."""
    wait(key)
    return client.file_info(key).sha256


def save(
    client: ApiClient, key: str, workbook: InspectionWorkbook, expected: str | None = None, *,
    certificate: Certificate | None = None,
) -> SavedInspectionJob:
    wait(key)
    return client.save_inspection_job(key, workbook, expected, certificate=certificate)


def save_in_background(
    client: ApiClient, key: str, workbook: InspectionWorkbook, expected: str | None = None,
) -> Future:
    """Queue a save of the whole ``workbook``, which the caller must not change afterwards.

    The future's result is the saved version, or None when a newer save of the same job was queued first
    and replaced this one (each save is the whole job). With ``expected``, a job changed since that version
    is not saved."""
    holder: list[Future] = []

    def write() -> str | None:
        with _queued_lock:
            if _queued.get(key) is not holder[0]:
                return None
        return client.save_inspection_job(key, workbook, expected).sha256

    with _queued_lock:  # held until ``holder`` is filled, so ``write`` can't run ahead of it
        future = _writer.submit(write)
        holder.append(future)
        _queued[key] = future
    return future
