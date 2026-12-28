"""Inspection jobs through the API: made, found, read and saved as JSON, only over the version read."""

from dataclasses import replace

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api import accounts
from erp_api.client import ApiClient, ApiError, InspectionJobChangedError
from erp_api.local import LocalApiServer
from inspection_front_end.modules.excel_storage import Characteristic, InspectionPlan, create_plan_workbook
from inspection_front_end.modules.general_inspection import get_inspection_filename
from job_traveler import po_review
from job_traveler.scanning import SCAN_PREFIX
from material_certificates.persistence import Certificate, CertificateStore
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.inspection_documents import PLAN_NEEDED, ProductionCounts

from erp_api_testkit import shop_and_office

PLAN = InspectionPlan(part_number="P-1", revision="A", customer="Example", characteristics=[
    Characteristic(balloon=1, nominal=1.0, plus_tolerance=0.01, minus_tolerance=0.01),
])


def _line():
    """A PO line for 5 of P-1 Rev A whose reviewed traveler is saved: (build, order, line, job, traveler)."""
    build = PartBuild(customer="Example", part_number="P-1", revision="A", operation_lines=[
        OperationLine(op_type="Inspect", description="Inspect", total_minutes=2),
    ])
    PartBuildStore.save(build)
    order = PurchaseOrder(customer="Example", po_number="1001")
    line = order.add_line_item("P-1", "A", 5, "2027-02-01", build.entity_id)
    PurchaseOrderStore.save(order)
    version = po_review.review_line(order.entity_id, line.entity_id).version
    job, traveler = po_review.save_reviewed(order.entity_id, line.entity_id, reviewed_version=version)
    return build, order, line, job, traveler


def _save_plan(root, job_path):
    create_plan_workbook(root / job_path.rsplit("/", 1)[0] / get_inspection_filename("A"), PLAN)


def _noted(workbook, notes):
    return replace(workbook, batch=replace(workbook.batch, notes=notes))


def _refused(call, status, kind):
    with pytest.raises(ApiError) as error:
        call()
    assert (error.value.status, error.value.detail["error"]) == (status, kind), error.value.detail
    return error.value


@pytest.fixture(scope="module")
def local_client():
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


@pytest.fixture
def local_root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)
    return document_store.setup_document_root(tmp_path / "ERP")


def test_desktop_job_is_made_then_found_with_the_plan_saved_since(local_client, local_root):
    client, root = local_client, local_root
    _build, order, line, job, traveler = _line()
    assert client.find_inspection_job(po_id=order.entity_id, line_id=line.entity_id) is None

    made = client.prepare_inspection_job(po_id=order.entity_id, line_id=line.entity_id)
    assert made.note.startswith(PLAN_NEEDED) and made.line_id == line.entity_id
    assert made.path.startswith("100 CUSTOMERS/EX - Example/") and made.path.endswith(".xlsx")
    assert made.sha256 == document_store.file_sha256(root / made.path)
    assert made.workbook.batch.expected_quantity == 5 and not made.workbook.plan.characteristics
    assert client.prepare_inspection_job(scan=SCAN_PREFIX + traveler.entity_id).path == made.path

    _save_plan(root, made.path)
    found = client.find_inspection_job(scan=SCAN_PREFIX + traveler.entity_id)
    assert found.path == made.path and [item.balloon for item in found.workbook.plan.characteristics] == [1]
    assert found.sha256 == document_store.file_sha256(root / made.path) != made.sha256
    assert client.find_inspection_job(po_id=order.entity_id, line_id=line.entity_id).sha256 == found.sha256

    synced = client.sync_inspection_jobs(job.entity_id)
    assert synced.ready and [(item.path, item.ready) for item in synced.jobs] == [(made.path, True)]
    _refused(lambda: client.sync_inspection_jobs("not-a-job"), 404, "not_found")
    _refused(lambda: client.find_inspection_job(scan="1001"), 400, "invalid")
    plan_path = f"{made.path.rsplit('/', 1)[0]}/{get_inspection_filename('A')}"
    _refused(lambda: client.inspection_job(plan_path), 404, "not_found")


def test_desktop_job_saves_only_over_the_version_read_and_not_through_files(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    build, order, line, _job, _traveler = _line()
    made = client.prepare_inspection_job(po_id=order.entity_id, line_id=line.entity_id)

    saved = client.save_inspection_job(made.path, _noted(made.workbook, "checked"), made.sha256)
    assert (saved.path, saved.sha256, saved.note) == (made.path, document_store.file_sha256(root / made.path), "")
    assert client.inspection_job(made.path).workbook.batch.notes == "checked"
    with pytest.raises(InspectionJobChangedError):
        client.save_inspection_job(made.path, _noted(made.workbook, "stale"), made.sha256)
    assert client.save_inspection_job(made.path, _noted(made.workbook, "last")).sha256 != saved.sha256
    other = replace(made.workbook, batch=replace(made.workbook.batch, batch_id="PO-OTHER"))
    assert "different batch" in str(_refused(lambda: client.save_inspection_job(made.path, other), 400, "invalid"))

    latest = client.inspection_job(made.path)
    counted = client.save_inspection_counts(made.path, ProductionCounts(5, 4), latest.sha256, line.entity_id)
    with pytest.raises(InspectionJobChangedError):
        client.save_inspection_counts(made.path, ProductionCounts(6, 6), latest.sha256, line.entity_id)
    row = dict(part_build_id=build.entity_id, part_number="P-1", revision="A", po_number=order.display_number,
               line_id=line.entity_id)
    linked = client.linked_inspection_counts(**row, customer="Example")
    assert (linked.path, linked.sha256, linked.counts) == (made.path, counted, ProductionCounts(5, 4))
    assert client.inspection_job(made.path).workbook.batch.notes == "last"
    assert client.linked_inspection_counts(**{**row, "line_id": "other-line"}, customer="Example") is None
    _refused(lambda: client.linked_inspection_counts(**row, customer="Other"), 400, "invalid")

    copy = tmp_path / "copy.xlsx"
    sha256 = client.download_file(made.path, copy)
    _refused(lambda: client.replace_file(made.path, copy, sha256), 409, "inspection_job")
    assert document_store.file_sha256(root / made.path) == counted


def test_desktop_job_names_a_library_certificate_and_material_recall_finds_it(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    _build, order, line, _job, _traveler = _line()
    made = client.prepare_inspection_job(po_id=order.entity_id, line_id=line.entity_id)
    (tmp_path / "cert.pdf").write_bytes(b"%PDF certificate")
    certificate, _ = CertificateStore.register(Certificate(cert_number="C-7", material="316L"), tmp_path / "cert.pdf")

    stale = replace(certificate, updated_at="2000-01-01T00:00:00")
    _refused(lambda: client.save_inspection_job(made.path, made.workbook, made.sha256, certificate=stale),
             400, "invalid")
    saved = client.save_inspection_job(made.path, made.workbook, made.sha256, certificate=certificate)
    job = client.inspection_job(made.path)
    assert saved.note == "" and job.sha256 == saved.sha256 and job.workbook.batch.material_certificate == "C-7"
    [document] = [d for d in job.workbook.documents if d.document_type == "Material Certificate"]
    assert document.document_id == certificate.entity_id
    assert ((root / made.path).parent / document.relative_path).resolve() == (root / certificate.file_path).resolve()
    [use] = client.certificate_uses(certificate.entity_id)
    assert (use["workbook_path"], use["record_id"]) == (made.path, line.entity_id)

    (root / certificate.file_path).write_bytes(b"%PDF changed after registration")
    _refused(lambda: client.save_inspection_job(made.path, job.workbook, job.sha256, certificate=certificate),
             409, "document")
    assert client.inspection_job(made.path).sha256 == saved.sha256


@pytest.fixture
def server_root(auth_database, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)
    return document_store.setup_document_root(tmp_path / "ERP")


def _job_audit(owner):
    return sorted(
        (entry.action, entry.target_id) for entry in owner.auth_audit_history()
        if entry.action.startswith("inspection_job.")
    )


def test_server_jobs_are_changed_from_the_shop_floor_and_every_change_is_audited(auth_api_url, server_root):
    owner, shop, office = shop_and_office(auth_api_url)
    build, order, line, job, _traveler = _line()

    made = shop.prepare_inspection_job(po_id=order.entity_id, line_id=line.entity_id)
    assert shop.open_inspection_job(made.path).sha256 == made.sha256
    _save_plan(server_root, made.path)
    opened = shop.open_inspection_job(made.path)
    saved = office.save_inspection_job(opened.path, _noted(opened.workbook, "office"), opened.sha256)
    shop.save_inspection_counts(made.path, ProductionCounts(5, 5), saved.sha256, line.entity_id)
    assert office.sync_inspection_jobs(job.entity_id).ready
    assert _job_audit(owner) == sorted([
        ("inspection_job.counts", made.path), ("inspection_job.plan", made.path),
        ("inspection_job.prepare", job.entity_id), ("inspection_job.save", made.path),
        ("inspection_job.sync", job.entity_id),
    ])


def test_server_jobs_need_quality_builder_and_part_file_access(auth_api_url, server_root, monkeypatch):
    owner, shop, office = shop_and_office(auth_api_url)
    build, order, line, job, _traveler = _line()
    made = office.prepare_inspection_job(po_id=order.entity_id, line_id=line.entity_id)
    before = _job_audit(owner)

    monkeypatch.setattr(accounts, "SHOP_FLOOR_PERMISSIONS", frozenset({"master_schedule"}))
    _refused(lambda: shop.open_inspection_job(made.path), 403, "forbidden")
    _refused(lambda: shop.prepare_inspection_job(po_id=order.entity_id, line_id=line.entity_id), 403, "forbidden")
    _refused(lambda: shop.save_inspection_job(made.path, made.workbook, made.sha256), 403, "forbidden")
    _refused(lambda: shop.save_inspection_counts(made.path, ProductionCounts(1, 1), made.sha256), 403, "forbidden")
    _refused(lambda: shop.sync_inspection_jobs(job.entity_id), 403, "forbidden")
    assert shop.inspection_job(made.path).sha256 == made.sha256
    assert shop.linked_inspection_counts(
        part_build_id=build.entity_id, part_number="P-1", revision="A", po_number=order.display_number,
        line_id=line.entity_id, customer="Example",
    ).sha256 == made.sha256
    assert _job_audit(owner) == before
