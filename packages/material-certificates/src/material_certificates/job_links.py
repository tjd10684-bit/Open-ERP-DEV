"""The audited link between a job and the material tag a phone scanned at the saw.

The link is a database record, so every client (desktop, phone, other) reads the same answer and the
server never edits an inspection workbook. One certificate per job for now; ``UNIQUE(job_id)`` is the
only thing to relax when a job may carry several.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from qms_common.database import Connection, begin_write, open_connection

from .persistence import Certificate, CertificateStore, ensure_schema

# What this store verifies itself on every attach; the caller adds checks it ran (e.g. the traveler).
STORE_CHECKS = ("certificate_registered", "material_available", "pdf_verified", "version_current")

_COLUMNS = (
    "id", "job_id", "record_id", "traveler_id", "certificate_id", "attached_at",
    "attached_by_account_id", "attached_by_name", "attached_by_role", "checks_passed",
    "verified_pdf_sha256", "certificate_version", "cert_number", "supplier", "material",
    "material_tag", "heat_number", "material_class", "material_subclass", "file_path",
)


class UnknownCertificateError(ValueError):
    """The scanned tag is not in the certificate registry."""


class CertificateUnavailableError(ValueError):
    """The certificate is marked Used / Finished."""


class StaleJobCertificateError(ValueError):
    def __init__(self) -> None:
        super().__init__("The certificate changed after it was reviewed. Scan the material tag again.")


class JobCertificateConflict(ValueError):
    """The job already carries a different certificate; correcting a link is a separate, audited step."""

    def __init__(self, existing: JobCertificateLink) -> None:
        super().__init__(
            f"This job already has certificate {existing.cert_number!r} attached. "
            "Ask an office user to correct it."
        )
        self.existing = existing


@dataclass(frozen=True)
class JobCertificateLink:
    """One attachment, with who made it, when, and what the server verified at that moment."""

    link_id: str
    job_id: str
    record_id: str
    traveler_id: str
    certificate_id: str
    attached_at: str
    attached_by_account_id: str
    attached_by_name: str
    attached_by_role: str
    checks_passed: tuple[str, ...]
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


def _link(row: sqlite3.Row) -> JobCertificateLink:
    values = {name: row[name] for name in _COLUMNS}
    values["link_id"] = values.pop("id")
    values["checks_passed"] = tuple(part for part in values["checks_passed"].split(",") if part)
    return JobCertificateLink(**values)


def _load(connection: Connection, column: str, value: str) -> JobCertificateLink | None:
    row = connection.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM job_material_certificates WHERE {column}=? "
        "ORDER BY attached_at DESC, id LIMIT 1",
        (value,),
    ).fetchone()
    return None if row is None else _link(row)


class JobCertificateStore:
    @staticmethod
    def verify(certificate_id: str) -> Certificate:
        """The Quality Builder checks: registered, available, and its PDF present and unchanged."""
        try:
            record = CertificateStore.load(certificate_id)
        except ValueError as error:
            raise UnknownCertificateError(str(error)) from error
        try:
            CertificateStore.require_available(record)
        except ValueError as error:
            raise CertificateUnavailableError(str(error)) from error
        CertificateStore.pdf(record)
        return record

    @staticmethod
    def for_job(job_id: str) -> JobCertificateLink | None:
        with open_connection() as connection:
            ensure_schema(connection)
            return _load(connection, "job_id", job_id)

    @staticmethod
    def for_inspection_record(record_id: str) -> JobCertificateLink | None:
        """Quality Builder's lookup, keyed like the inspection workbook's ERP Link."""
        with open_connection() as connection:
            ensure_schema(connection)
            return _load(connection, "record_id", record_id)

    @staticmethod
    def attach(
        *, job_id: str, record_id: str, traveler_id: str, certificate_id: str, expected_version: str,
        actor_id: str, actor_name: str, actor_role: str, checks_passed: Sequence[str] = (),
        before_commit: Callable[[Connection], None] | None = None,
    ) -> tuple[JobCertificateLink, bool]:
        """Verify the certificate again, then record the link; returns (link, created).

        Re-attaching the same certificate to the same job changes nothing and is not audited, so a
        phone can safely retry after a dropped connection. A different certificate is a conflict.
        ``before_commit`` runs inside the write transaction, so a failed audit rolls the link back."""
        required = {"job_id": job_id, "record_id": record_id, "traveler_id": traveler_id,
                    "certificate_id": certificate_id, "actor_id": actor_id, "actor_name": actor_name,
                    "actor_role": actor_role}
        if not all(value.strip() for value in required.values()):
            raise ValueError("A job, traveler, certificate and signed-in user are required.")
        record = JobCertificateStore.verify(certificate_id)
        if record.updated_at != expected_version:
            raise StaleJobCertificateError()
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            existing = _load(connection, "job_id", job_id)
            if existing is not None:
                if existing.certificate_id == certificate_id:
                    return existing, False
                raise JobCertificateConflict(existing)
            current = connection.execute(
                "SELECT updated_at, is_finished, sha256 FROM material_certificates WHERE id=?",
                (certificate_id,),
            ).fetchone()
            if (
                current is None or current["updated_at"] != record.updated_at
                or current["is_finished"] or current["sha256"] != record.sha256
            ):
                raise StaleJobCertificateError()
            link = JobCertificateLink(
                link_id=str(uuid4()), job_id=job_id, record_id=record_id, traveler_id=traveler_id,
                certificate_id=certificate_id, attached_at=datetime.now(timezone.utc).isoformat(),
                attached_by_account_id=actor_id, attached_by_name=actor_name, attached_by_role=actor_role,
                checks_passed=(*dict.fromkeys((*checks_passed, *STORE_CHECKS)),),
                verified_pdf_sha256=record.sha256, certificate_version=record.updated_at,
                cert_number=record.cert_number, supplier=record.supplier, material=record.material,
                material_tag=record.material_tag, heat_number=record.heat_number,
                material_class=record.material_class, material_subclass=record.material_subclass,
                file_path=record.file_path,
            )
            values = {name: getattr(link, name) for name in _COLUMNS if name not in ("id", "checks_passed")}
            connection.execute(
                f"INSERT INTO job_material_certificates (id, checks_passed, {', '.join(values)}) "
                f"VALUES (?, ?, {', '.join('?' * len(values))})",
                (link.link_id, ",".join(link.checks_passed), *values.values()),
            )
            if before_commit is not None:
                before_commit(connection)
        return link, True
