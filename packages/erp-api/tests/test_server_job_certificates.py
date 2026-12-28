"""Material tags scanned by a phone at the saw: traveler and tag lookups, checks, attaching and audit."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from erp_api import accounts
from erp_api.client import ApiClient, ApiError
from job_traveler import po_review
from job_traveler.persistence import JobStore, JobTravelerStore
from material_certificates.job_links import JobCertificateStore
from material_certificates.labels import certificate_id_from_scan
from material_certificates.persistence import Certificate, CertificateStore
from material_planner.model import MaterialPlan, PlanLine
from material_planner.persistence import MaterialPlanStore
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import document_store
from qms_common.database import DatabaseError

from erp_api_testkit import NEW_PASSWORD, OPERATOR_PASSWORD, OWNER_PASSWORD, raw_request, role_client


@pytest.fixture
def saw_floor(auth_database, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    build = PartBuild(customer="Synthetic", part_number="SAW-1", revision="A", operation_lines=[
        OperationLine(op_type="Saw Cut", description="Cut stock", total_minutes=2),
    ])
    PartBuildStore.save(build)
    order = PurchaseOrder(customer="Synthetic", po_number="SAW-PO")
    line = order.add_line_item("SAW-1", "A", 5, "2027-02-01", build.entity_id)
    PurchaseOrderStore.save(order)
    version = po_review.review_line(order.entity_id, line.entity_id).version
    job, traveler = po_review.save_reviewed(order.entity_id, line.entity_id, reviewed_version=version)
    return SimpleNamespace(
        root=root, order=order, line=line, job=job, traveler=traveler,
        traveler_scan=f"OPEN-ERP:TRAVELER:{traveler.entity_id}",
    )


def _saw_certificate(root, name="C-100", **fields):
    source = root / "200 MATERIAL CERTS" / "2026" / f"{name}.pdf"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(f"%PDF {name}".encode())
    record, _ = CertificateStore.register(Certificate(cert_number=name, **fields), source)
    return record, f"OPEN-ERP:CERT:{record.entity_id}"


def _saw_users(url, *, role=accounts.AccessRole.SHOP_FLOOR):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(url)
    owner.login("owner", OWNER_PASSWORD)
    account = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    if role is not None:
        accounts.set_account_role("operator", role, password=NEW_PASSWORD)
    phone = ApiClient(url)
    phone.login("operator", NEW_PASSWORD if role is not None else OPERATOR_PASSWORD)
    return owner, phone, account


def _refused(call, status, kind):
    with pytest.raises(ApiError) as error:
        call()
    assert (error.value.status, error.value.detail["error"]) == (status, kind)
    return error.value.detail


def test_server_phone_attaches_a_saw_certificate_and_audits_it(auth_api_url, saw_floor):
    owner, phone, account = _saw_users(auth_api_url)
    record, tag = _saw_certificate(saw_floor.root, supplier="Supply Co", material="304 SS", heat_number="H-7")

    traveler = phone.lookup_job_certificate_traveler(saw_floor.traveler_scan)
    assert (traveler["job_id"], traveler["record_id"]) == (saw_floor.job.entity_id, saw_floor.line.entity_id)
    assert (traveler["part_number"], traveler["revision"], traveler["quantity"], traveler["is_component"]) == (
        "SAW-1", "A", 5, False,
    )
    assert traveler["certificate_link"] is None
    material = phone.lookup_job_certificate(tag)
    assert (material["certificate_id"], material["cert_number"], material["heat_number"]) == (
        record.entity_id, "C-100", "H-7",
    )

    link, created = phone.attach_job_certificate(saw_floor.traveler_scan, tag, material["certificate_version"])
    assert created
    assert (link.job_id, link.record_id, link.certificate_id) == (
        saw_floor.job.entity_id, saw_floor.line.entity_id, record.entity_id,
    )
    assert (link.attached_by_account_id, link.attached_by_name, link.attached_by_role) == (
        account.account_id, "operator", "shop_floor",
    )
    assert link.checks_passed == (
        "traveler_current", "certificate_registered", "material_available", "pdf_verified", "version_current",
    )
    assert (link.verified_pdf_sha256, link.certificate_version) == (record.sha256, record.updated_at)
    retry, created = phone.attach_job_certificate(saw_floor.traveler_scan, tag, material["certificate_version"])
    assert not created and retry == link
    assert phone.job_certificate_for_record(saw_floor.line.entity_id) == link
    assert phone.job_certificate_for_record("no-such-record") is None
    assert phone.lookup_job_certificate_traveler(saw_floor.traveler_scan)["certificate_link"]["link_id"] == link.link_id

    entries = [entry for entry in owner.auth_audit_history() if entry.action == "job_certificate.attach"]
    assert len(entries) == 1
    assert entries[0].actor_id == account.account_id and entries[0].target_id == saw_floor.job.entity_id
    # Attaching only records the link: the traveler, job and certificate are untouched.
    assert JobTravelerStore.load(saw_floor.traveler.entity_id) == saw_floor.traveler
    assert JobStore.load(saw_floor.job.entity_id) == saw_floor.job
    assert CertificateStore.load(record.entity_id) == record


def test_server_phone_refuses_bad_scans_unavailable_material_and_a_second_certificate(auth_api_url, saw_floor):
    owner, phone, _ = _saw_users(auth_api_url)
    first, first_tag = _saw_certificate(saw_floor.root, "first")
    _, second_tag = _saw_certificate(saw_floor.root, "second")
    finished, finished_tag = _saw_certificate(saw_floor.root, "finished")
    changed, changed_tag = _saw_certificate(saw_floor.root, "changed")
    missing, missing_tag = _saw_certificate(saw_floor.root, "missing")
    attach = phone.attach_job_certificate

    _refused(lambda: phone.lookup_job_certificate_traveler("PO 1234"), 400, "invalid")
    _refused(lambda: phone.lookup_job_certificate_traveler(f"OPEN-ERP:TRAVELER:{uuid4()}"), 404, "not_found")
    _refused(lambda: phone.lookup_job_certificate("SUPPLIER-123"), 400, "invalid")
    _refused(lambda: phone.lookup_job_certificate(f"OPEN-ERP:CERT:{uuid4()}"), 404, "not_found")
    _refused(lambda: attach("PO 1234", first_tag, first.updated_at), 400, "invalid")
    _refused(lambda: attach(saw_floor.traveler_scan, "SUPPLIER-123", first.updated_at), 400, "invalid")

    finished.is_finished = True
    CertificateStore.save_metadata(finished)
    _refused(lambda: phone.lookup_job_certificate(finished_tag), 409, "unavailable")
    _refused(lambda: attach(saw_floor.traveler_scan, finished_tag, finished.updated_at), 409, "unavailable")
    (saw_floor.root / changed.file_path).write_bytes(b"%PDF edited after registration")
    _refused(lambda: phone.lookup_job_certificate(changed_tag), 409, "document")
    _refused(lambda: attach(saw_floor.traveler_scan, changed_tag, changed.updated_at), 409, "document")
    (saw_floor.root / missing.file_path).unlink()
    _refused(lambda: attach(saw_floor.traveler_scan, missing_tag, missing.updated_at), 409, "document")
    edited = CertificateStore.load(first.entity_id)
    edited.notes = "Edited after the phone reviewed it"
    CertificateStore.save_metadata(edited)
    _refused(lambda: attach(saw_floor.traveler_scan, first_tag, first.updated_at), 409, "stale")
    assert JobCertificateStore.for_job(saw_floor.job.entity_id) is None

    link, created = attach(saw_floor.traveler_scan, first_tag, edited.updated_at)
    assert created
    detail = _refused(lambda: attach(saw_floor.traveler_scan, second_tag, CertificateStore.load(
        certificate_id_from_scan(second_tag)).updated_at), 409, "already_attached")
    assert detail["certificate_link"]["link_id"] == link.link_id
    assert JobCertificateStore.for_job(saw_floor.job.entity_id) == link

    order = PurchaseOrderStore.load(saw_floor.order.entity_id)
    order.line_items[0].quantity = 9
    PurchaseOrderStore.save(order)
    _refused(lambda: phone.lookup_job_certificate_traveler(saw_floor.traveler_scan), 409, "not_current")
    _refused(lambda: attach(saw_floor.traveler_scan, first_tag, edited.updated_at), 409, "not_current")
    assert len([entry for entry in owner.auth_audit_history() if entry.action == "job_certificate.attach"]) == 1


def test_server_job_certificate_routes_need_a_business_role(auth_api_url, saw_floor):
    _, nobody, _ = _saw_users(auth_api_url, role=None)
    _, tag = _saw_certificate(saw_floor.root)
    routes = (
        lambda: nobody.lookup_job_certificate_traveler(saw_floor.traveler_scan),
        lambda: nobody.lookup_job_certificate(tag),
        lambda: nobody.attach_job_certificate(saw_floor.traveler_scan, tag, "any"),
        lambda: nobody.job_certificate_for_record(saw_floor.line.entity_id),
    )
    for call in routes:
        with pytest.raises(ApiError) as error:
            call()
        assert error.value.status == 403
    assert raw_request(auth_api_url, "POST", "/v1/job-certificates/lookup-traveler", body={"scan": "x"})[0] == 401
    assert JobCertificateStore.for_job(saw_floor.job.entity_id) is None


def test_server_job_certificate_attach_rolls_back_when_the_audit_fails(auth_api_url, saw_floor, monkeypatch):
    owner, phone, account = _saw_users(auth_api_url)
    record, tag = _saw_certificate(saw_floor.root)

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError) as error:
            phone.attach_job_certificate(saw_floor.traveler_scan, tag, record.updated_at)
    assert error.value.status == 503
    assert JobCertificateStore.for_job(saw_floor.job.entity_id) is None

    original_audit = accounts.audit_business_transaction

    def remove_role_before_audit(connection, session_id, role, action, targets):
        connection.execute("DELETE FROM erp_account_roles WHERE account_id=?", (account.account_id,))
        original_audit(connection, session_id, role, action, targets)

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", remove_role_before_audit)
        with pytest.raises(ApiError) as error:
            phone.attach_job_certificate(saw_floor.traveler_scan, tag, record.updated_at)
    assert error.value.status == 403
    assert JobCertificateStore.for_job(saw_floor.job.entity_id) is None
    assert not [entry for entry in owner.auth_audit_history() if entry.action == "job_certificate.attach"]

    link, created = phone.attach_job_certificate(saw_floor.traveler_scan, tag, record.updated_at)
    assert created and link.attached_by_account_id == account.account_id
    assert JobCertificateStore.for_job(saw_floor.job.entity_id) == link


def test_material_recall_merges_inspection_saw_scan_and_plan_rows_per_job(auth_api_url, saw_floor):
    owner, phone, _account = _saw_users(auth_api_url)
    office, _ = role_client(auth_api_url, owner, "office", accounts.AccessRole.OFFICE)
    record, tag = _saw_certificate(saw_floor.root, material="304 SS")
    phone.attach_job_certificate(saw_floor.traveler_scan, tag, phone.lookup_job_certificate(tag)["certificate_version"])
    line_id = saw_floor.line.entity_id
    MaterialPlanStore.save(MaterialPlan(name="Saw week", lines=[
        PlanLine(part_number="SAW-1", revision="A", customer="Synthetic", quantity=5, certificate_id=record.entity_id,
                 source="PO SAW-PO", source_order_id=saw_floor.order.entity_id, source_line_id=line_id),
        PlanLine(part_number="OTHER", quantity=2, certificate_id=record.entity_id),
    ]))
    workbook = "100 CUSTOMERS/Synthetic/PARTS/SAW-1/REV A/JOBS/SAW-1 INSPECTION PO SAW-PO.xlsx"
    # Shop Floor saves jobs in Quality Builder, so it records the certificate a workbook names...
    assert phone.record_inspection_certificate(
        workbook, record.entity_id, record_id=line_id, po_number="SAW-PO", quantity=5, inspection_date="2027-01-15",
    )
    with pytest.raises(ValueError, match="not in the Material Library"):
        phone.record_inspection_certificate(workbook, "no-such-certificate", record_id=line_id)
    # ...but Material Recall is a Material Planner screen.
    with pytest.raises(ApiError) as refused:
        phone.certificate_uses(record.entity_id)
    assert (refused.value.status, refused.value.detail) == (403, "Your business role cannot use this screen on the server.")

    uses = {use["part_number"]: use for use in office.certificate_uses(record.entity_id)}
    assert uses.keys() == {"SAW-1", "OTHER"}
    job = uses["SAW-1"]
    assert job["sources"] == ["Inspection", "Saw scan", "Planned"] and not job["possible"]
    assert (job["record_id"], job["po_number"], job["customer"], job["revision"], job["quantity"], job["date"]) == (
        line_id, "SAW-PO", "Synthetic", "A", 5, "2027-01-15",
    )
    assert job["workbook_path"] == workbook
    assert job["detail"] == "Scanned at the saw by operator; Plan: Saw week"
    assert (uses["OTHER"]["sources"], uses["OTHER"]["detail"]) == (["Planned"], "Plan: Saw week")
    with pytest.raises(ValueError):
        office.certificate_uses("no-such-certificate")

    # The server's folder has no workbooks yet (ADR 0029 phase 4), so Rebuild keeps what PCs recorded.
    assert office.rebuild_inspection_certificates() == {
        "workbooks": 0, "linked": 0, "possible": 0, "unmatched": 0, "unreadable_count": 0, "unreadable": [],
    }
    assert "Inspection" in office.certificate_uses(record.entity_id)[0]["sources"]
