"""Attach a material certificate to a job at the saw, for phones and other thin clients.

The server parses the scanned codes and runs the Quality Builder checks, so a client in any language
only sends what the camera read. Server workspaces expose the three role-protected routes; the local
desktop API exposes only the read Quality Builder uses. Nothing here completes an operation, changes
inventory, or touches an inspection workbook.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response
from pydantic import BaseModel, Field

from job_traveler import po_review
from job_traveler.job_model import Job
from job_traveler.persistence import JobTravelerStore
from job_traveler.scanning import traveler_id_from_scan
from material_certificates.job_links import (
    CertificateUnavailableError, JobCertificateConflict, JobCertificateLink, JobCertificateStore,
    StaleJobCertificateError, UnknownCertificateError,
)
from material_certificates.labels import certificate_id_from_scan
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError

from . import accounts, audit, auth

logger = logging.getLogger(__name__)

record_id_path = Annotated[str, Path(min_length=1, max_length=128)]
TRAVELER_CHECK = "traveler_current"


class ScanIn(BaseModel):
    scan: str = Field(min_length=1, max_length=200)


class AttachIn(BaseModel):
    traveler_scan: str = Field(min_length=1, max_length=200)
    certificate_scan: str = Field(min_length=1, max_length=200)
    certificate_version: str = Field(min_length=1, max_length=64)


class JobCertificateLinkOut(BaseModel):
    link_id: str
    job_id: str
    record_id: str
    traveler_id: str
    certificate_id: str
    attached_at: str
    attached_by_account_id: str
    attached_by_name: str
    attached_by_role: str
    checks_passed: list[str]
    verified_pdf_sha256: str
    certificate_version: str
    cert_number: str
    supplier: str
    material: str
    material_tag: str
    heat_number: str
    material_class: str
    material_subclass: str
    file_path: str

    @classmethod
    def from_link(cls, link: JobCertificateLink) -> JobCertificateLinkOut:
        return cls.model_validate(asdict(link))


class JobCertificateLinkLookupOut(BaseModel):
    certificate_link: JobCertificateLinkOut | None


class TravelerLookupOut(BaseModel):
    traveler_id: str
    job_id: str
    record_id: str
    part_number: str
    revision: str
    quantity: int
    due_date: str
    customer: str
    po_number: str
    is_component: bool
    certificate_link: JobCertificateLinkOut | None


class CertificateLookupOut(BaseModel):
    certificate_id: str
    cert_number: str
    supplier: str
    material: str
    material_tag: str
    heat_number: str
    material_class: str
    material_subclass: str
    notes: str
    certificate_version: str
    pdf_sha256: str


class AttachOut(BaseModel):
    created: bool
    certificate_link: JobCertificateLinkOut


def inspection_record_id(job: Job) -> str:
    """The id Quality Builder's inspection workbook is keyed by (its ERP Link)."""
    return job.entity_id if job.parent_job_id else job.purchase_order_line_item_id


def _detail(kind: str, message: str, **extra: object) -> dict[str, object]:
    return {"error": kind, "message": message, **extra}


@contextmanager
def _certificate_errors() -> Iterator[None]:
    try:
        yield
    except HTTPException:
        raise
    except UnknownCertificateError as error:
        raise HTTPException(404, _detail("not_found", str(error))) from error
    except CertificateUnavailableError as error:
        raise HTTPException(409, _detail("unavailable", str(error))) from error
    except StaleJobCertificateError as error:
        raise HTTPException(409, _detail("stale", str(error))) from error
    except JobCertificateConflict as error:
        raise HTTPException(409, _detail(
            "already_attached", str(error),
            certificate_link=JobCertificateLinkOut.from_link(error.existing).model_dump(),
        )) from error
    except DocumentStoreError as error:
        raise HTTPException(409, _detail("document", str(error))) from error
    except ValueError as error:
        raise HTTPException(400, _detail("invalid", str(error))) from error
    except (DatabaseError, sqlite3.Error, OSError) as error:
        logger.exception("Job certificate storage failed")
        raise HTTPException(503, _detail("unavailable", "The server could not reach the certificate records.")) from error


def _current_traveler(scan: str):
    try:
        traveler_id = traveler_id_from_scan(scan)
    except ValueError as error:
        raise HTTPException(400, _detail("invalid", str(error))) from error
    if JobTravelerStore.load(traveler_id) is None:
        raise HTTPException(404, _detail("not_found", "This traveler is not in the system."))
    try:
        job, traveler = po_review.require_current(traveler_id)
    except ValueError as error:
        raise HTTPException(409, _detail("not_current", str(error))) from error
    record_id = inspection_record_id(job)
    if not record_id:
        raise HTTPException(409, _detail(
            "not_current", "This job has no purchase order line, so a certificate cannot be tied to its inspection.",
        ))
    return job, traveler, record_id


def _certificate_id(scan: str) -> str:
    try:
        return certificate_id_from_scan(scan)
    except ValueError as error:
        raise HTTPException(400, _detail("invalid", str(error))) from error


def _link_out(link: JobCertificateLink | None) -> JobCertificateLinkOut | None:
    return None if link is None else JobCertificateLinkOut.from_link(link)


def _link_for_record(record_id: str) -> JobCertificateLinkLookupOut:
    with _certificate_errors():
        link = JobCertificateStore.for_inspection_record(record_id)
    return JobCertificateLinkLookupOut(certificate_link=_link_out(link))


def register_local(app: FastAPI) -> None:
    """The desktop API: Quality Builder reads the material tag a phone scanned for a job."""

    @app.get("/v1/job-certificates/by-record/{record_id}")
    def local_job_certificate(record_id: record_id_path) -> JobCertificateLinkLookupOut:
        return _link_for_record(record_id)


def register_server(app: FastAPI) -> None:
    @app.post("/v1/job-certificates/lookup-traveler")
    def lookup_traveler(
        payload: ScanIn, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> TravelerLookupOut:
        with _certificate_errors():
            job, traveler, record_id = _current_traveler(payload.scan)
            link = JobCertificateStore.for_job(job.entity_id)
        return TravelerLookupOut(
            traveler_id=traveler.entity_id, job_id=job.entity_id, record_id=record_id,
            part_number=job.part_number, revision=job.revision, quantity=job.quantity,
            due_date=job.due_date, customer=job.customer, po_number=job.po_number,
            is_component=bool(job.parent_job_id), certificate_link=_link_out(link),
        )

    @app.post("/v1/job-certificates/lookup-certificate")
    def lookup_certificate(
        payload: ScanIn, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> CertificateLookupOut:
        with _certificate_errors():
            record = JobCertificateStore.verify(_certificate_id(payload.scan))
        return CertificateLookupOut(
            certificate_id=record.entity_id, cert_number=record.cert_number, supplier=record.supplier,
            material=record.material, material_tag=record.material_tag, heat_number=record.heat_number,
            material_class=record.material_class, material_subclass=record.material_subclass,
            notes=record.notes, certificate_version=record.updated_at, pdf_sha256=record.sha256,
        )

    @app.post("/v1/job-certificates")
    def attach_certificate(
        payload: AttachIn, request: Request, response: Response,
        role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> AttachOut:
        account = request.state.user_session.account
        with _certificate_errors():
            certificate_id = _certificate_id(payload.certificate_scan)
            job, traveler, record_id = _current_traveler(payload.traveler_scan)
            link, created = JobCertificateStore.attach(
                job_id=job.entity_id, record_id=record_id, traveler_id=traveler.entity_id,
                certificate_id=certificate_id, expected_version=payload.certificate_version,
                actor_id=account.account_id, actor_name=account.username, actor_role=role.value,
                checks_passed=(TRAVELER_CHECK,),
                before_commit=audit.business_before_commit(
                    request, role, "job_certificate.attach", [job.entity_id],
                ),
            )
        response.status_code = 201 if created else 200
        return AttachOut(created=created, certificate_link=_link_out(link))

    @app.get("/v1/job-certificates/by-record/{record_id}")
    def server_job_certificate(
        record_id: record_id_path, role: Annotated[accounts.AccessRole, Depends(auth.require_role)],
    ) -> JobCertificateLinkLookupOut:
        return _link_for_record(record_id)
