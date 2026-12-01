"""Stable job folders: ``<part revision>/JOBS/<part> PO <order/release>``."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from customer_registry.folders import customer_by_name, customer_folder_relative
from part_builder.folders import (
    ensure_part_build_folder,
    ensure_revision_folder,
    part_build_target,
)
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from qms_common.document_store import DocumentStoreError, sanitize_component, part_folder, revision_folder
from qms_common.record_folders import (
    JOB,
    PART_BUILD,
    ensure_record_folder,
    locate_record_folder,
    relative_folder,
)

from .job_model import Job
from .persistence import JobStore


def _check(job: Job) -> None:
    if not job.due_date.strip():
        raise DocumentStoreError("The job needs a due date before its folder can be created.")
    if not job.part_number.strip():
        raise DocumentStoreError("The job needs a Part # before its folder can be created.")


def _job_path(revision: PurePosixPath, job: Job) -> PurePosixPath:
    order = PurchaseOrderStore.load(job.purchase_order_id) if job.purchase_order_id else None
    number = order.display_number if order else job.po_number or "NONE"
    return revision / "JOBS" / sanitize_component(f"{job.part_number} PO {number}")


def job_target(root: Path, job: Job) -> PurePosixPath:
    """Where this job's folder belongs; creates nothing."""
    _check(job)
    part_build = PartBuildStore.load(job.part_build_id) if job.part_build_id else None
    if part_build is not None:
        existing = locate_record_folder(root, PART_BUILD, part_build.entity_id)
        revision = (
            relative_folder(root, existing) if existing is not None
            else part_build_target(root, part_build)
        )
    else:
        customer = customer_folder_relative(root, customer_by_name(job.customer))
        revision = revision_folder(part_folder(customer, job.part_number), job.revision)
    target = _job_path(revision, job)
    existing = locate_record_folder(root, JOB, job.entity_id)
    if existing is not None:
        relative = relative_folder(root, existing)
        if relative.parent == target.parent and (
            relative.name == f"{target.name} - JOB {job.entity_id}"
            or re.fullmatch(re.escape(target.name) + r" \(\d+\)", relative.name)
        ):
            return relative
    return target


def ensure_job_folder(root: Path, job: Job) -> Path:
    if locate_record_folder(root, JOB, job.entity_id) is not None:
        return ensure_record_folder(root, JOB, job.entity_id, PurePosixPath())
    _check(job)
    part_build = PartBuildStore.load(job.part_build_id) if job.part_build_id else None
    if part_build is not None:
        revision = ensure_part_build_folder(root, part_build)
    else:
        revision = ensure_revision_folder(root, job.customer, job.part_number, job.revision)
    return ensure_record_folder(root, JOB, job.entity_id, _job_path(relative_folder(root, revision), job))

def ensure_job_folder_by_id(root: Path, job_id: str) -> Path:
    job = JobStore.load(job_id) if job_id else None
    if job is None:
        raise DocumentStoreError("This job is not saved in the database.")
    return ensure_job_folder(root, job)
