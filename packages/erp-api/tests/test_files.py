"""The document folder served through the API: the desktop's local API and a shop server's role rules."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts, files
from erp_api.client import ApiClient, ApiError, FileChangedError
from erp_api.local import LocalApiServer
from job_traveler.job_model import Job
from job_traveler.persistence import JobStore
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import DatabaseError
from qms_common.record_folders import CUSTOMER, EMPLOYEE, JOB, PART_BUILD, PURCHASE_ORDER, move_record_folder

from erp_api_testkit import role_client, shop_and_office

REVISION = "100 CUSTOMERS/EX - Example/PARTS/P-1/REV A"
DRAWING = f"{REVISION}/DRAWINGS/P-1.pdf"
PROGRAM = f"{REVISION}/PROGRAMS/O1000.nc"


def _seed(root: Path) -> None:
    for relative, content in (
        (DRAWING, b"%PDF drawing"), (PROGRAM, b"O1000 (first)"), ("300 FINANCE/REPORTS/2026.pdf", b"%PDF money"),
        ("500 EMPLOYEES/Pat/review.pdf", b"%PDF review"), ("800 TEMPLATES/quote.docx", b"template"),
        ("000 DATABASE/live.sqlite3", b"SQLite format 3"), ("900 INBOX/notes.txt", b"inbox"),
    ):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _refused(call, status, kind):
    with pytest.raises(ApiError) as error:
        call()
    assert (error.value.status, error.value.detail["error"]) == (status, kind), error.value.detail
    return error.value


def _file_audit(owner):
    return sorted((entry.action, entry.target_id) for entry in owner.auth_audit_history() if entry.action.startswith("file."))


def _saved_records():
    """A part build with an order and a job for it, and an employee, saved in the database."""
    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)
    build = PartBuild(customer="Example", part_number="P-2", revision="B")
    PartBuildStore.save(build)
    order = PurchaseOrder(customer="Example", po_number="4500", date_received="2026-12-01")
    line = order.add_line_item("P-2", "B", 5, "2027-01-15", build.entity_id)
    PurchaseOrderStore.save(order)
    job = Job(customer="Example", part_number="P-2", revision="B", quantity=5, due_date="2027-01-15",
              purchase_order_id=order.entity_id, purchase_order_line_item_id=line.entity_id,
              part_build_id=build.entity_id, po_number="4500")
    JobStore.save(job)
    employee = Employee(name="Pat Smith")
    EmployeeStore.save(employee)
    return build, order, job, employee


@pytest.fixture(scope="module")
def local_client():
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


@pytest.fixture
def local_root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    # The database sits inside the document folder, as some shops keep it.
    target = database.create_database_file(tmp_path / "ERP" / "Shop Data" / "shop.sqlite3")
    monkeypatch.setattr(database, "_database_path", target)
    root = document_store.setup_document_root(tmp_path / "ERP")
    _seed(root)
    return root


def test_desktop_files_round_trip_without_overwriting_or_losing_anything(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    work = tmp_path / "work"
    work.mkdir()

    names = [entry.name for entry in client.list_files()]
    assert "000 DATABASE" not in names and "Shop Data" not in names and "500 EMPLOYEES" in names
    assert names == sorted(names, key=str.casefold) and {entry.kind for entry in client.list_files()} == {"folder"}
    drawings = client.list_files(f"{REVISION}/DRAWINGS")
    assert [(entry.path, entry.kind, entry.size) for entry in drawings] == [(DRAWING, "file", 12)]

    local = work / "P-1.pdf"
    version = client.download_file(DRAWING, local)
    assert local.read_bytes() == b"%PDF drawing"
    assert version == client.file_info(DRAWING).sha256 == document_store.file_sha256(root / DRAWING)
    assert [path.name for path in work.iterdir()] == ["P-1.pdf"]

    local.write_bytes(b"%PDF drawing rev 2")
    replaced = client.replace_file(DRAWING, local, version)
    assert (replaced.path, replaced.changed) == (DRAWING, True)
    assert (root / DRAWING).read_bytes() == b"%PDF drawing rev 2"
    recycled = root / document_store.RECYCLE_FOLDER_NAME / replaced.recycled
    assert (recycled / "P-1.pdf").read_bytes() == b"%PDF drawing"
    assert json.loads((recycled / document_store.RECYCLE_RECORD_NAME).read_text(encoding="utf-8"))["reason"] == "replaced"
    assert client.replace_file(DRAWING, local, replaced.sha256).changed is False

    # Someone else's copy, downloaded before the change, is refused rather than overwriting it.
    local.write_bytes(b"%PDF a stale edit")
    with pytest.raises(FileChangedError) as stale:
        client.replace_file(DRAWING, local, version)
    assert stale.value.sha256 == replaced.sha256
    assert "changed after you opened it" in str(stale.value)
    assert (root / DRAWING).read_bytes() == b"%PDF drawing rev 2"

    added = client.add_file(DRAWING, local)
    assert (added.path, added.changed) == (f"{REVISION}/DRAWINGS/P-1-02.pdf", True)
    assert client.add_file(f"{REVISION}/DRAWINGS/P-1.pdf", local).path == added.path
    assert client.add_file(f"{REVISION}/MODELS/new folder/P-1.step", local).path == f"{REVISION}/MODELS/new folder/P-1.step"

    assert client.make_folder("900 INBOX/To sort") is True
    assert client.make_folder("900 INBOX/To sort") is False
    assert client.move_file(added.path, "900 INBOX/To sort/stale edit.pdf") == "900 INBOX/To sort/stale edit.pdf"
    _refused(lambda: client.move_file(DRAWING, "900 INBOX/notes.txt"), 409, "exists")
    _refused(lambda: client.move_file("900 INBOX", "900 INBOX/To sort/inbox"), 403, "layout")
    assert client.move_file("900 INBOX/notes.txt", "900 INBOX/Notes.txt") == "900 INBOX/Notes.txt"
    assert "Notes.txt" in [entry.name for entry in client.list_files("900 INBOX")]

    big = work / "scan.tif"
    big.write_bytes(bytes(range(256)) * (12 * 1024 + 7))
    assert client.add_file("900 INBOX/scan.tif", big).size == big.stat().st_size
    assert client.download_file("900 INBOX/scan.tif", work / "scan copy.tif") == document_store.file_sha256(big)
    assert (work / "scan copy.tif").read_bytes() == big.read_bytes()

    entry = client.delete_file("900 INBOX/To sort")
    assert (root / document_store.RECYCLE_FOLDER_NAME / entry / "To sort" / "stale edit.pdf").is_file()
    assert not (root / "900 INBOX" / "To sort").exists()
    assert document_store.RECYCLE_FOLDER_NAME not in [entry.name for entry in client.list_files()]
    assert not list(root.glob(".open-erp-copy-*"))


def test_desktop_files_refuse_escapes_housekeeping_files_and_the_database(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    source = tmp_path / "a.txt"
    source.write_bytes(b"a")

    _refused(lambda: client.file_info("../outside.txt"), 400, "invalid")
    _refused(lambda: client.file_info("C:/Windows/win.ini"), 400, "invalid")
    _refused(lambda: client.file_info(f"{document_store.RECYCLE_FOLDER_NAME}/x"), 404, "not_found")
    _refused(lambda: client.file_info(document_store.ROOT_MARKER_NAME), 404, "not_found")
    _refused(lambda: client.file_info("900 INBOX/missing.pdf"), 404, "not_found")
    for sealed in ("000 DATABASE/live.sqlite3", "Shop Data/shop.sqlite3", "Shop Data", "900 INBOX/copy.sqlite3-wal"):
        _refused(lambda: client.file_info(sealed), 403, "sealed")
    # Names Windows would quietly read as another file.
    for alias in ("000 DATABASE.", "Shop Data /shop.sqlite3", "900 INBOX/notes.txt::$DATA"):
        _refused(lambda: client.file_info(alias), 400, "invalid")
    _refused(lambda: client.add_file("000 DATABASE/note.txt", source), 403, "sealed")
    _refused(lambda: client.add_file("900 INBOX/bad|name/a.txt", source), 400, "invalid")
    _refused(lambda: client.replace_file("900 INBOX/notes.txt", source, "0" * 64), 412, "changed")
    assert "000 DATABASE" not in [entry.name for entry in client.list_files()]
    assert "Shop Data" not in [entry.name for entry in client.list_files()]
    assert (root / "900 INBOX" / "notes.txt").read_bytes() == b"inbox"


def test_desktop_files_refuse_files_over_the_size_limit(local_client, local_root, tmp_path, monkeypatch):
    source = tmp_path / "big.bin"
    source.write_bytes(b"x" * 20)
    monkeypatch.setattr(files, "MAX_FILE_BYTES", 10)
    _refused(lambda: local_client.add_file("900 INBOX/big.bin", source), 413, "too_large")
    monkeypatch.setattr("erp_api.client.MAX_DOCUMENT_BYTES", 10)
    with pytest.raises(ApiError, match="larger than"):
        local_client.add_file("900 INBOX/big.bin", source)
    assert not (local_root / "900 INBOX" / "big.bin").exists()
    assert not list(local_root.glob(".open-erp-copy-*"))


def test_desktop_record_folders_are_found_without_making_them_and_made_on_request(local_client, local_root):
    client, root = local_client, local_root
    build, order, _job, employee = _saved_records()

    assert client.record_folder(PART_BUILD, build.entity_id) is None
    assert not (root / "100 CUSTOMERS" / "EX - Example" / "PARTS" / "P-2").exists()
    made = client.record_folder(PART_BUILD, build.entity_id, create=True)
    assert made.endswith("/PARTS/P-2/REV B") and (root / made / "DRAWINGS").is_dir()
    assert client.record_folder(PART_BUILD, build.entity_id) == made
    assert client.record_folder(PART_BUILD, build.entity_id, create=True) == made
    assert client.record_folder(EMPLOYEE, employee.entity_id, create=True) == (
        f"500 EMPLOYEES/Pat Smith - {employee.entity_id}"
    )
    assert "/ORDERS/" in client.record_folder(PURCHASE_ORDER, order.entity_id, create=True)

    _refused(lambda: client.record_folder("quote", "Q-1"), 400, "invalid")
    _refused(lambda: client.record_folder(PURCHASE_ORDER, "missing", create=True), 409, "document")


@pytest.fixture
def server_root(auth_database, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    _seed(root)
    return root


def test_server_shop_floor_reads_part_files_and_sends_back_programs_only(auth_api_url, server_root, tmp_path):
    owner, shop, office = shop_and_office(auth_api_url)
    local = tmp_path / "O1000.nc"

    assert [entry.name for entry in shop.list_files(REVISION)] == ["DRAWINGS", "PROGRAMS"]
    assert shop.download_file(DRAWING, tmp_path / "P-1.pdf") == document_store.file_sha256(server_root / DRAWING)
    version = shop.download_file(PROGRAM, local)
    local.write_bytes(b"O1000 (proved out)")
    assert shop.replace_file(PROGRAM, local, version).changed
    assert shop.add_file(f"{REVISION}/PROGRAMS/O1001.nc", local).changed

    _refused(lambda: shop.list_files(), 403, "forbidden")
    _refused(lambda: shop.download_file("300 FINANCE/REPORTS/2026.pdf", tmp_path / "r.pdf"), 403, "forbidden")
    _refused(lambda: shop.file_info("500 EMPLOYEES/Pat/review.pdf"), 403, "forbidden")
    _refused(lambda: shop.add_file(f"{REVISION}/DRAWINGS/P-1.pdf", local), 403, "forbidden")
    _refused(lambda: shop.delete_file(PROGRAM), 403, "forbidden")
    _refused(lambda: shop.move_file(PROGRAM, f"{REVISION}/PROGRAMS/renamed.nc"), 403, "forbidden")
    assert (server_root / DRAWING).read_bytes() == b"%PDF drawing"

    assert _file_audit(owner) == [
        ("file.add", f"{REVISION}/PROGRAMS/O1001.nc"), ("file.replace", PROGRAM),
    ]


def test_server_office_manages_files_templates_need_admin_and_sensitive_downloads_are_audited(
    auth_api_url, server_root, tmp_path,
):
    owner, _shop, office = shop_and_office(auth_api_url)
    admin, _ = role_client(auth_api_url, owner, "boss", accounts.AccessRole.ADMIN)
    source = tmp_path / "quote.docx"
    source.write_bytes(b"new template")

    listed = [entry.name for entry in office.list_files()]
    assert "000 DATABASE" not in listed and "300 FINANCE" in listed
    office.download_file(DRAWING, tmp_path / "P-1.pdf")
    office.download_file("300 FINANCE/REPORTS/2026.pdf", tmp_path / "2026.pdf")
    _refused(lambda: office.download_file("000 DATABASE/live.sqlite3", tmp_path / "db"), 403, "sealed")
    _refused(lambda: office.add_file("800 TEMPLATES/new.docx", source), 403, "forbidden")
    assert office.download_file("800 TEMPLATES/quote.docx", tmp_path / "t.docx")
    assert admin.add_file("800 TEMPLATES/new.docx", source).path == "800 TEMPLATES/new.docx"

    moved = office.move_file(DRAWING, f"{REVISION}/DRAWINGS/P-1 old.pdf")
    recycled = office.delete_file(moved)
    assert (server_root / document_store.RECYCLE_FOLDER_NAME / recycled / "P-1 old.pdf").is_file()
    record = json.loads(
        (server_root / document_store.RECYCLE_FOLDER_NAME / recycled / document_store.RECYCLE_RECORD_NAME)
        .read_text(encoding="utf-8")
    )
    assert record["by"] == "office"

    assert _file_audit(owner) == sorted([
        ("file.add", "800 TEMPLATES/new.docx"), ("file.delete", moved), ("file.download", "300 FINANCE/REPORTS/2026.pdf"),
        ("file.move", DRAWING), ("file.move", moved),
    ])


def test_server_file_change_is_not_made_when_its_audit_record_fails(
    auth_api_url, server_root, tmp_path, monkeypatch,
):
    owner, _shop, office = shop_and_office(auth_api_url)
    local = tmp_path / "P-1.pdf"
    version = office.download_file(DRAWING, local)
    local.write_bytes(b"%PDF edited")

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError) as added:
            office.add_file(f"{REVISION}/DRAWINGS/P-1.pdf", local)
        with pytest.raises(ApiError) as replaced:
            office.replace_file(DRAWING, local, version)
        with pytest.raises(ApiError) as deleted:
            office.delete_file(DRAWING)

    assert {added.value.status, replaced.value.status, deleted.value.status} == {503}
    assert sorted(path.name for path in (server_root / REVISION / "DRAWINGS").iterdir()) == ["P-1.pdf"]
    assert (server_root / DRAWING).read_bytes() == b"%PDF drawing"
    assert not (server_root / document_store.RECYCLE_FOLDER_NAME).exists()
    assert _file_audit(owner) == []


def test_server_record_folders_follow_role_rules_and_new_ones_are_audited(auth_api_url, server_root):
    owner, shop, office = shop_and_office(auth_api_url)
    build, order, job, employee = _saved_records()

    _refused(lambda: shop.record_folder(PURCHASE_ORDER, order.entity_id, create=True), 403, "forbidden")
    _refused(lambda: shop.record_folder(EMPLOYEE, employee.entity_id), 403, "forbidden")
    assert not (server_root / "100 CUSTOMERS" / "EX - Example" / "ORDERS").exists()
    # Shop Floor files its own job documents; the job folder sits in the part's revision folder.
    job_folder = shop.record_folder(JOB, job.entity_id, create=True)
    assert "/PARTS/P-2/REV B/JOBS/" in job_folder and (server_root / job_folder).is_dir()
    assert shop.record_folder(PART_BUILD, build.entity_id) == job_folder.split("/JOBS/")[0]

    order_folder = office.record_folder(PURCHASE_ORDER, order.entity_id, create=True)
    assert office.record_folder(PURCHASE_ORDER, order.entity_id, create=True) == order_folder
    assert office.record_folder(EMPLOYEE, employee.entity_id) is None

    assert _file_audit(owner) == sorted([("file.make_folder", job_folder), ("file.make_folder", order_folder)])


def test_server_inbox_files_nested_documents_to_saved_records_only(auth_api_url, server_root):
    owner, shop, office = shop_and_office(auth_api_url)
    build, order, job, employee = _saved_records()
    supplier = Customer(name="Former Supplier", customer_code="OLD", inactive=True, is_customer=False, is_supplier=True)
    CustomerStore.save(supplier)
    nested = server_root / "900 INBOX" / "Scans"
    nested.mkdir()
    for name in ("print.pdf", "cut.nc", "plan.xlsx", "backup.sqlite3", "~$temp.xlsx"):
        (nested / name).write_bytes(name.encode())
    _refused(shop.inbox_files, 403, "forbidden")
    _refused(lambda: shop.add_to_inbox(nested / "print.pdf"), 403, "forbidden")
    entries = {entry.name: entry for entry in office.inbox_files()}
    assert set(entries) == {"print.pdf", "cut.nc", "plan.xlsx", "notes.txt"}
    drawing = entries["print.pdf"]
    assert drawing.path == "900 INBOX/Scans/print.pdf" and drawing.size == len(b"print.pdf")
    assert drawing.sha256 == document_store.file_sha256(nested / "print.pdf")
    _refused(lambda: shop.file_from_inbox(drawing, PART_BUILD, build.entity_id), 403, "forbidden")
    _refused(lambda: office.file_from_inbox(office.file_info(DRAWING), PART_BUILD, build.entity_id), 400, "invalid")
    _refused(lambda: office.file_from_inbox(drawing, EMPLOYEE, employee.entity_id), 400, "invalid")
    _refused(lambda: office.file_from_inbox(drawing, CUSTOMER, "missing"), 409, "document")
    _refused(lambda: office.file_from_inbox(replace(drawing, sha256=None), JOB, job.entity_id), 428, "version_required")
    assert _file_audit(owner) == []

    for entry, kind, key, suffix in (
        (drawing, PART_BUILD, build.entity_id, "/PARTS/P-2/REV B/DRAWINGS/print.pdf"),
        (entries["cut.nc"], PART_BUILD, build.entity_id, "/PROGRAMS/cut.nc"),
        (entries["plan.xlsx"], PART_BUILD, build.entity_id, "/INSPECTION PLAN/plan.xlsx"),
        (drawing, PURCHASE_ORDER, order.entity_id, "/ORDERS/2026/PO 4500/print.pdf"),
        (drawing, JOB, job.entity_id, "/JOBS/P-2 PO 4500/print.pdf"),
        (drawing, CUSTOMER, supplier.entity_id, "100 CUSTOMERS/OLD - Former Supplier/print.pdf"),
    ):
        saved = office.file_from_inbox(entry, kind, key)
        assert saved.changed and saved.path.endswith(suffix)
        assert (server_root / saved.path).read_bytes() == (server_root / entry.path).read_bytes()
    assert CustomerStore.load(supplier.entity_id).inactive
    moved = move_record_folder(server_root, CUSTOMER, supplier.entity_id, "800 TEMPLATES/Moved")
    _refused(lambda: office.file_from_inbox(entries["notes.txt"], CUSTOMER, supplier.entity_id), 403, "forbidden")
    assert not (moved / "notes.txt").exists()
    assert not list(server_root.glob(".open-erp-copy-*"))
    old = ApiClient(auth_api_url)
    old._features = frozenset({"files"})
    with pytest.raises(ApiError, match="Update the Open ERP server"):
        old.inbox_files()


def test_server_inbox_reuses_copies_and_rechecks_both_versions_before_recycling(
    auth_api_url, server_root, monkeypatch,
):
    owner, shop, office = shop_and_office(auth_api_url)
    build, *_ = _saved_records()
    entry, = office.inbox_files()
    source = server_root / entry.path
    target = server_root / office.record_folder(PART_BUILD, build.entity_id, create=True)
    (target / entry.name).write_bytes(b"already filed")
    saved = office.file_from_inbox(entry, PART_BUILD, build.entity_id)
    assert saved.changed and saved.path.endswith("/notes-02.txt")
    reused = office.file_from_inbox(entry, PART_BUILD, build.entity_id)
    assert not reused.changed and reused.path == saved.path and source.read_bytes() == b"inbox"
    _refused(lambda: shop.recycle_inbox_file(entry, saved), 403, "forbidden")
    _refused(lambda: office.recycle_inbox_file(entry, replace(saved, path=entry.path)), 400, "invalid")
    filed = server_root / saved.path
    filed.write_bytes(b"revised at destination")
    _refused(lambda: office.recycle_inbox_file(entry, saved), 412, "changed")
    assert source.read_bytes() == b"inbox"
    filed.write_bytes(b"inbox")
    source.write_bytes(b"new scan")
    _refused(lambda: office.recycle_inbox_file(entry, saved), 412, "changed")
    _refused(lambda: office.file_from_inbox(entry, PART_BUILD, build.entity_id), 412, "changed")
    assert source.read_bytes() == b"new scan" and not (target / "notes-03.txt").exists()
    entry, = office.inbox_files()

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError, match="audit record failed"):
            office.file_from_inbox(entry, PART_BUILD, build.entity_id)
    assert not (target / "notes-03.txt").exists() and source.read_bytes() == b"new scan"
    latest = office.file_from_inbox(entry, PART_BUILD, build.entity_id)
    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError, match="audit record failed"):
            office.recycle_inbox_file(entry, latest)
    assert source.read_bytes() == b"new scan"
    recycled = server_root / document_store.RECYCLE_FOLDER_NAME / office.recycle_inbox_file(entry, latest)
    assert office.inbox_files() == [] and (recycled / entry.name).read_bytes() == b"new scan"
    record = json.loads((recycled / document_store.RECYCLE_RECORD_NAME).read_text(encoding="utf-8"))
    assert (record["by"], record["reason"], record["path"]) == ("office", "filed", entry.path)
    assert filed.read_bytes() == b"inbox" and (target / "notes-03.txt").read_bytes() == b"new scan"
    assert _file_audit(owner) == sorted([
        ("file.make_folder", target.relative_to(server_root).as_posix()), ("file.add", saved.path),
        ("file.add", latest.path), ("file.delete", entry.path),
    ])
