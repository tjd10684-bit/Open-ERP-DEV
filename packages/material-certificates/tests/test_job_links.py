import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from material_certificates.job_links import (
    CertificateUnavailableError, JobCertificateConflict, JobCertificateStore, StaleJobCertificateError,
    UnknownCertificateError,
)
from material_certificates.persistence import Certificate, CertificateStore
from qms_common import database, document_store
from qms_common.database import open_connection
from qms_common.document_store import DocumentStoreError

ACTOR = {"actor_id": "account-1", "actor_name": "operator", "actor_role": "shop_floor"}


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return document_store.setup_document_root(tmp_path / "ERP", database_path=path)


def register(root, name="cert", **fields):
    source = root / "200 MATERIAL CERTS" / "2026" / f"{name}.pdf"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(f"%PDF {name}".encode())
    record, _ = CertificateStore.register(Certificate(cert_number=name, **fields), source)
    return record


def attach(record, job_id="job-1", **overrides):
    values = {
        "job_id": job_id, "record_id": "line-1", "traveler_id": "traveler-1",
        "certificate_id": record.entity_id, "expected_version": record.updated_at,
        "checks_passed": ("traveler_current",), **ACTOR, **overrides,
    }
    return JobCertificateStore.attach(**values)


def test_attach_records_who_when_and_what_the_server_checked(root):
    record = register(root, supplier="Supply Co", material="304", heat_number="H-1")
    link, created = attach(record)
    assert created
    assert (link.job_id, link.record_id, link.traveler_id) == ("job-1", "line-1", "traveler-1")
    assert (link.attached_by_account_id, link.attached_by_name, link.attached_by_role) == (
        "account-1", "operator", "shop_floor",
    )
    assert link.attached_at
    assert link.checks_passed == (
        "traveler_current", "certificate_registered", "material_available", "pdf_verified", "version_current",
    )
    assert (link.verified_pdf_sha256, link.certificate_version) == (record.sha256, record.updated_at)
    assert (link.cert_number, link.supplier, link.heat_number) == ("cert", "Supply Co", "H-1")
    assert JobCertificateStore.for_job("job-1") == link
    assert JobCertificateStore.for_inspection_record("line-1") == link
    assert JobCertificateStore.for_job("other") is None


def test_reattaching_the_same_certificate_is_a_silent_replay(root):
    record = register(root)
    link, _ = attach(record)
    audited = []
    replay, created = attach(record, before_commit=audited.append)
    assert not created and replay == link
    assert audited == []


def test_a_different_certificate_is_refused_and_leaves_the_link_alone(root):
    first, second = register(root, "first"), register(root, "second")
    link, _ = attach(first)
    with pytest.raises(JobCertificateConflict) as refused:
        attach(second)
    assert refused.value.existing == link
    assert JobCertificateStore.for_job("job-1") == link


def test_attach_rechecks_the_certificate_and_records_nothing_when_it_fails(root):
    record = register(root)
    unknown = Certificate(cert_number="missing")
    with pytest.raises(UnknownCertificateError):
        attach(record, certificate_id=unknown.entity_id)
    with pytest.raises(StaleJobCertificateError):
        attach(record, expected_version="1999-01-01T00:00:00+00:00")
    pdf = root / record.file_path
    pdf.write_bytes(b"%PDF edited")
    with pytest.raises(DocumentStoreError, match="changed since registration"):
        attach(record)
    pdf.unlink()
    with pytest.raises(DocumentStoreError, match="missing"):
        attach(record)
    assert JobCertificateStore.for_job("job-1") is None


def test_a_finished_certificate_cannot_be_attached(root):
    record = register(root)
    record.is_finished = True
    CertificateStore.save_metadata(record)
    with pytest.raises(CertificateUnavailableError, match="Used / Finished"):
        attach(CertificateStore.load(record.entity_id))


def test_a_certificate_changed_since_review_is_stale(root):
    record = register(root)
    edited = CertificateStore.load(record.entity_id)
    edited.notes = "Edited at the registry"
    CertificateStore.save_metadata(edited)
    with pytest.raises(StaleJobCertificateError):
        attach(record)
    link, created = attach(CertificateStore.load(record.entity_id))
    assert created and link.certificate_version == edited.updated_at


def test_a_failing_audit_rolls_the_link_back(root):
    record = register(root)

    def refuse(connection):
        raise RuntimeError("audit failed")

    with pytest.raises(RuntimeError):
        attach(record, before_commit=refuse)
    assert JobCertificateStore.for_job("job-1") is None
    link, created = attach(record)
    assert created


def test_a_linked_certificate_cannot_be_deleted(root):
    record = register(root)
    attach(record)
    with open_connection() as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM material_certificates WHERE id=?", (record.entity_id,))


def test_a_database_from_before_job_links_upgrades_and_keeps_its_certificates(root):
    from material_certificates.persistence import ensure_schema

    record = register(root)
    with open_connection() as connection:
        connection.execute("DROP TABLE job_material_certificates")
        connection.execute("UPDATE schema_migrations SET version=5 WHERE module='material_certificates'")
    assert CertificateStore.load(record.entity_id) == record
    link, created = attach(record)
    assert created and JobCertificateStore.for_job("job-1") == link
    with open_connection() as connection:
        ensure_schema(connection)
        assert connection.execute(
            "SELECT version FROM schema_migrations WHERE module='material_certificates'"
        ).fetchone()["version"] == 6


def test_concurrent_attaches_to_one_job_keep_exactly_one_certificate(root):
    first, second = register(root, "first"), register(root, "second")
    JobCertificateStore.for_job("warm-up")
    ready = Barrier(2, timeout=10)

    def run(record):
        ready.wait()
        try:
            return attach(record)[0]
        except JobCertificateConflict as conflict:
            return conflict.existing

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(run, (first, second)))

    saved = JobCertificateStore.for_job("job-1")
    assert results[0] == results[1] == saved
