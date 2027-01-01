"""The document folder served through the API: the desktop's local API and a shop server's role rules."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from urllib.parse import unquote

import pytest
from docx import Document

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerStore
from customer_registry.sales_documents import NOTES_NAME, SALES_CUSTOMER, ensure_sales_folder
from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts, files, owner_export, server_migration
from erp_api.client import ApiClient, ApiError, FileChangedError, RemoteMetrologyStore
from erp_api.local import LocalApiServer
from erp_api.server_migration import copy_sales
from inspection_tools.certificates import CALIBRATION_CERTIFICATES_FOLDER
from job_traveler.job_model import Job
from job_traveler.persistence import JobStore
from material_certificates.inspection_links import InspectionCertificateLink, InspectionLinkStore
from material_certificates.persistence import Certificate, CertificateStore
from part_builder import lifecycle
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import DueDateChange, PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import DatabaseError
from qms_common.record_folders import (
    CUSTOMER, EMPLOYEE, JOB, PART_BUILD, PURCHASE_ORDER, get_record_folder, move_record_folder,
)

from erp_api_testkit import role_client, set_role_permissions, shop_and_office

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
    for sealed in ("000 DATABASE/live.sqlite3", "Shop Data/shop.sqlite3", "Shop Data",
                   "900 INBOX/copy.sqlite3-wal", "900 INBOX/copy.db"):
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


def test_owner_export_finds_documents_by_part_after_disconnect_and_relocation(
    server_root, auth_database, tmp_path, monkeypatch,
):
    from job_traveler.folders import ensure_job_folder
    from po_builder.folders import ensure_purchase_order_folder

    with database.open_connection() as connection:
        for step in server_migration.schema_steps():
            step(connection)
        connection.execute("ALTER TABLE material_plans ADD COLUMN customer_id TEXT")
        workspace = database.ensure_workspace_id(connection)
    build, order, job, employee = _saved_records()
    job_folder = ensure_job_folder(server_root, job)
    workbook = job_folder / "inspection.xlsx"
    workbook.write_bytes(b"inspection")
    drawing = job_folder.parent.parent / "DRAWINGS" / "customer #5 & 6.pdf"
    drawing.write_bytes(b"current drawing")
    order_folder = ensure_purchase_order_folder(server_root, order)
    (order_folder / "notice.pdf").write_bytes(b"rescheduled")
    PurchaseOrderStore.change_due_date(
        order.entity_id, order.line_items[0].entity_id,
        DueDateChange(job.due_date, "2027-01-16", employee.entity_id, employee.name, ["notice.pdf"]),
    )
    mill = tmp_path / "heat.pdf"
    mill.write_bytes(b"%PDF mill certificate")
    cert, _ = CertificateStore.register(Certificate(cert_number="M-1", material="304"), mill)
    InspectionLinkStore.record(InspectionCertificateLink(
        workbook.relative_to(server_root).as_posix(), cert.entity_id, customer=build.customer,
        part_number=build.part_number, revision=build.revision,
    ))
    sales = server_root / "Sales" / "Example"
    (sales / "empty").mkdir(parents=True)
    document_store.write_folder_tag(sales, SALES_CUSTOMER, "example")
    (sales / "notes.docx").write_bytes(b"sales")
    (server_root / document_store.RECYCLE_FOLDER_NAME).mkdir()
    (server_root / document_store.RECYCLE_FOLDER_NAME / "obsolete.pdf").write_bytes(b"old drawing")
    (server_root / "previous.sqlite3").write_bytes(b"old database")
    (server_root / "900 INBOX/previous.db").write_bytes(b"old database")
    (server_root / "900 INBOX/previous.db-wal").write_bytes(b"journal")
    (server_root / "previous_backups").mkdir()
    (server_root / "previous_backups/suite.json").write_bytes(b"old records")
    destination = tmp_path / "Export"
    # A SQLite source file must come through the export byte-for-byte unchanged.
    before = auth_database.read_bytes() if isinstance(auth_database, Path) else None
    with database.open_connection() as connection:
        result = owner_export.export_workspace(connection, destination)
    assert not result.gaps
    if before is not None:
        assert auth_database.read_bytes() == before
    assert drawing.read_bytes() == b"current drawing"

    server_root.rename(tmp_path / "offline")
    moved = destination.rename(tmp_path / "New PC")
    documents = moved / "Documents"
    page, = (moved / "By part").glob("*P-2*.html")
    hits = [
        (page.parent / unquote(link)).resolve(strict=True)
        for link in re.findall('href="([^"]+)"', page.read_text(encoding="utf-8"))
    ]
    assert all(path.is_relative_to(moved) for path in hits)
    assert {path.read_bytes() for path in hits if path.is_relative_to(documents)} == {
        b"current drawing", b"inspection", b"rescheduled", mill.read_bytes(),
    }
    # P-1 was placed directly in the standard tree, without a Part Builder record.
    first, = (moved / "By part").glob("*P-1*.html")
    assert "O1000.nc" in first.read_text(encoding="utf-8")
    assert (documents / "Sales/Example/empty").is_dir()
    assert document_store.read_folder_tag(documents / "Sales/Example").record_id == "example"
    assert (documents / "Sales/Example/notes.docx").read_bytes() == b"sales"
    assert (documents / "300 FINANCE/REPORTS/2026.pdf").read_bytes() == b"%PDF money"
    assert (documents / "500 EMPLOYEES/Pat/review.pdf").read_bytes() == b"%PDF review"
    assert not (documents / document_store.RECYCLE_FOLDER_NAME).exists()
    assert not list(documents.rglob("previous*"))
    restored = documents / "000 DATABASE/Open ERP.sqlite3"
    assert list(documents.rglob("*.sqlite3")) == [restored]
    monkeypatch.setenv("APPDATA", str(tmp_path / "fresh-settings"))
    monkeypatch.setattr(database, "_database_path", restored)
    assert document_store.current_document_root() == documents
    assert PartBuildStore.load(build.entity_id).revision == build.revision
    with database.open_connection() as connection:
        assert database.ensure_workspace_id(connection) == workspace
        assert "customer_id" in database.table_columns(connection, "material_plans")
        assert not any(name.startswith("erp_") for name in database.table_names(connection))
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


def test_owner_export_and_its_json_use_only_their_own_drawings_on_the_original_pc(server_root, tmp_path):
    from erp_api.recovery import restore_database_from_exports
    from qms_common import document_cleanup

    original = document_store.read_root_marker(server_root)
    with database.open_connection() as connection:
        document_cleanup.ensure_schema(connection)
        connection.execute(
            "INSERT INTO deleted_part_folders VALUES (?, 'old', 'folder', 'Example', 'P-1', 'A', '2026-09-01', '')",
            (original.root_id,),
        )
        connection.executemany(
            "INSERT INTO document_cleanup_reminders VALUES (?, ?)",
            [(original.root_id, "2026-12"), ("other-root", "2026-07")],
        )
    destination = tmp_path / "Export"
    with database.open_connection() as connection:
        owner_export.export_workspace(connection, destination)

    documents = destination / "Documents"
    copied = document_store.read_root_marker(documents)
    assert copied.root_id != original.root_id
    folder = documents / "000 DATABASE"
    rebuilt = restore_database_from_exports(folder / "from JSON.sqlite3", folder / "JSON")
    (server_root / DRAWING).write_bytes(b"newer server drawing")
    for path in (folder / "Open ERP.sqlite3", rebuilt):
        root = document_store.current_document_root(database_path=path, drives=[])
        assert root == documents and (root / DRAWING).read_bytes() == b"%PDF drawing"
        with database.open_connection(path) as connection:
            assert document_store.read_root_setting(connection) == document_store.DocumentRootSetting(
                copied.root_id, documents.name,
            )
            assert connection.execute("SELECT root_id FROM deleted_part_folders").fetchone()[0] == copied.root_id
            assert dict(connection.execute("SELECT * FROM document_cleanup_reminders")) == {
                copied.root_id: "2026-12", "other-root": "2026-07",
            }
    assert document_store.current_document_root(drives=[]) == server_root
    assert document_store.read_root_marker(server_root) == original


def test_owner_export_keeps_available_files_but_reports_incomplete_links(
    server_root, auth_database, tmp_path, monkeypatch, capsys,
):
    from qms_common.record_folders import set_record_folder

    set_record_folder(PART_BUILD, "missing", "100 CUSTOMERS/Example/PARTS/missing")
    _, order, job, employee = _saved_records()
    PurchaseOrderStore.change_due_date(
        order.entity_id, order.line_items[0].entity_id,
        DueDateChange(job.due_date, "2027-01-16", employee.entity_id, employee.name, ["notice.pdf"]),
    )
    with database.open_connection() as connection:
        connection.execute("UPDATE purchase_order_date_changes SET documents='broken JSON'")
    original = tmp_path / "mill.pdf"
    original.write_bytes(b"%PDF original")
    cert, _ = CertificateStore.register(Certificate(cert_number="M-2", material="316"), original)
    (server_root / cert.file_path).write_bytes(b"changed")
    destination = tmp_path / "Export"
    monkeypatch.setattr(server_migration, "server_target", lambda: auth_database)
    command = ["server_migration", "owner-export", str(destination)]
    monkeypatch.setattr("sys.argv", command)
    with pytest.raises(SystemExit) as unconfirmed:
        server_migration.main()
    assert unconfirmed.value.code == 2 and not destination.exists()
    monkeypatch.setattr("sys.argv", [*command, "--confirm", "EXPORT"])
    with pytest.raises(SystemExit) as incomplete:
        server_migration.main()
    assert incomplete.value.code == 3 and "INCOMPLETE" in capsys.readouterr().err
    report = (destination / "INCOMPLETE.txt").read_text(encoding="utf-8")
    assert "PARTS/missing" in report and cert.file_path in report and "SHA-256" in report
    assert "Unreadable PO attachment list" in report and order.entity_id in report
    assert "INCOMPLETE" in (destination / "START HERE.html").read_text(encoding="utf-8")
    assert (destination / "Documents" / DRAWING).read_bytes() == b"%PDF drawing"


def test_owner_export_refuses_overwrites_recursive_copies_and_corruption(server_root, tmp_path, monkeypatch):
    destination = tmp_path / "Export"
    existing = tmp_path / "Previous"
    existing.mkdir()
    copy = owner_export.shutil.copy2

    def corrupt(source, target, **options):
        copy(source, target, **options)
        if source.name == "P-1.pdf":
            target.write_bytes(b"incomplete")

    with database.open_connection() as connection, pytest.raises(DatabaseError, match="Nothing was overwritten"):
        owner_export.export_workspace(connection, existing)
    with database.open_connection() as connection, pytest.raises(DatabaseError, match="outside"):
        owner_export.export_workspace(connection, server_root / "Export")
    monkeypatch.setattr(owner_export.shutil, "copy2", corrupt)
    with database.open_connection() as connection, pytest.raises(DatabaseError, match="did not copy"):
        owner_export.export_workspace(connection, destination)
    assert not destination.exists() and not list(tmp_path.glob(".open-erp-export-*"))
    assert (server_root / DRAWING).read_bytes() == b"%PDF drawing" and not list(existing.iterdir())


def test_owner_export_refuses_to_silently_drop_unrecognized_records(server_root, tmp_path):
    with database.open_connection() as connection:
        connection.execute("CREATE TABLE future_records (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO future_records VALUES ('keep this record')")
    destination = tmp_path / "Export"
    with pytest.raises(DatabaseError, match="future_records"), database.open_connection() as connection:
        owner_export.export_workspace(connection, destination)
    assert not destination.exists()


def test_owner_export_staging_does_not_shorten_the_usable_windows_path(server_root, tmp_path):
    destination = tmp_path / "Owner"
    inbox = destination / "Documents/900 INBOX"
    filename = "x" * (document_store.PATH_LIMIT - len(str(inbox / ".pdf"))) + ".pdf"
    (server_root / "900 INBOX" / filename).write_bytes(b"long drawing name")
    with database.open_connection() as connection:
        owner_export.export_workspace(connection, destination)
    assert (inbox / filename).read_bytes() == b"long drawing name"
    if os.name == "nt":
        with database.open_connection() as connection, pytest.raises(DatabaseError, match="shorter export path"):
            owner_export.export_workspace(connection, tmp_path / "Owner2")


def test_owner_export_rechecks_the_source_after_rebuilding_sqlite(server_root, tmp_path, monkeypatch):
    restore = owner_export.restore_database_from_exports

    def change_drawing(target, records):
        restore(target, records)
        (server_root / DRAWING).write_bytes(b"new drawing")

    monkeypatch.setattr(owner_export, "restore_database_from_exports", change_drawing)
    destination = tmp_path / "Export"
    with database.open_connection() as connection, pytest.raises(DatabaseError, match="changed during export"):
        owner_export.export_workspace(connection, destination)
    assert not destination.exists() and not list(tmp_path.glob(".open-erp-export-*"))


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


def test_server_file_areas_require_prices_even_with_the_office_screens(auth_api_url, server_root, tmp_path):
    owner, shop, office = shop_and_office(auth_api_url)
    set_role_permissions("shop_floor", accounts.template_access("office").permissions - {"see_prices"})
    pricing = f"{REVISION}/PRICING ANALYSIS"
    (server_root / pricing).mkdir()
    analysis = f"{pricing}/estimate.json"
    (server_root / analysis).write_text('{"price": 75}')
    copy = tmp_path / "copy"

    assert [entry.name for entry in shop.list_files(REVISION)] == ["DRAWINGS", "PROGRAMS"]
    _refused(lambda: shop.list_files(pricing), 403, "forbidden")
    _refused(lambda: shop.file_info(analysis), 403, "forbidden")
    _refused(lambda: shop.download_file("300 FINANCE/REPORTS/2026.pdf", copy), 403, "forbidden")
    _refused(lambda: shop.record_folder(PURCHASE_ORDER, "missing"), 403, "forbidden")
    _refused(shop.inbox_files, 403, "forbidden")
    _refused(lambda: shop.delete_file(analysis), 403, "forbidden")
    assert not copy.exists() and not _file_audit(owner)
    assert office.download_file(analysis, copy) == document_store.file_sha256(server_root / analysis)
    assert shop.download_file(DRAWING, tmp_path / "drawing.pdf") == document_store.file_sha256(server_root / DRAWING)
    _refused(lambda: shop.add_file(f"{REVISION}/DRAWINGS/new.pdf", copy), 403, "forbidden")


def test_server_office_manages_files_templates_need_admin_and_sensitive_downloads_are_audited(
    auth_api_url, server_root, tmp_path,
):
    owner, _shop, office = shop_and_office(auth_api_url)
    admin, _ = role_client(auth_api_url, owner, "boss", "admin")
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


def test_server_sales_files_follow_customer_identity_and_export_without_overwriting(
    auth_api_url, server_root, tmp_path, monkeypatch,
):
    owner, shop, office = shop_and_office(auth_api_url)
    customer = Customer(name="A/B", contacts=[Contact(name="Current"), Contact(name="Former", inactive=True)])
    CustomerStore.save(customer, as_new=True)
    key = customer.entity_id
    target = tmp_path / "notes.docx"
    _refused(lambda: shop.record_folder(SALES_CUSTOMER, key, create=True), 403, "forbidden")
    _refused(lambda: shop.sales_notes_copy(key, target), 403, "forbidden")
    assert office.record_folder(SALES_CUSTOMER, key) is None
    office.sales_notes_copy(key, target)
    doc = Document(str(target))
    assert "A/B" in "\n".join(p.text for p in doc.paragraphs)
    assert [row.cells[0].text for row in doc.tables[0].rows[1:]] == ["Current"]
    assert not (server_root / "Sales").exists()

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError, match="audit record failed"):
            office.record_folder(SALES_CUSTOMER, key, create=True)
    assert not (server_root / "Sales").exists()
    (server_root / "Sales/A-B").mkdir(parents=True)
    with ThreadPoolExecutor(max_workers=2) as workers:
        folder, simultaneous = workers.map(lambda _: office.record_folder(SALES_CUSTOMER, key, create=True), range(2))
    assert simultaneous == folder
    assert folder == "Sales/A-B (2)"
    path = f"{folder}/{NOTES_NAME}"
    _refused(lambda: shop.list_files(folder), 403, "forbidden")
    _refused(lambda: shop.add_file(path, target), 403, "forbidden")
    doc.add_paragraph("Saved meeting notes")
    doc.save(target)
    office.add_file(path, target)
    _refused(lambda: shop.download_file(path, tmp_path / "private.docx"), 403, "forbidden")
    customer.name = "Renamed"
    CustomerStore.save(customer)
    assert office.record_folder(SALES_CUSTOMER, key) == folder
    copy = tmp_path / "copy.docx"
    office.sales_notes_copy(key, copy)
    assert target.read_bytes() == copy.read_bytes()
    copy.write_bytes(b"do not replace")
    with pytest.raises(ApiError, match="already exists"):
        office.sales_notes_copy(key, copy)
    assert copy.read_bytes() == b"do not replace"
    assert _file_audit(owner).count(("file.make_folder", folder)) == 1
    assert ("file.download", path) in _file_audit(owner)
    duplicate = server_root / "Sales/Duplicate"
    duplicate.mkdir()
    document_store.write_folder_tag(duplicate, SALES_CUSTOMER, key)
    _refused(lambda: office.sales_notes_copy(key, tmp_path / "duplicate.docx"), 409, "document")


def test_server_calibration_pdfs_are_filed_by_metrology_and_viewed_through_the_file_api(
    auth_api_url, server_root, tmp_path,
):
    import fitz

    _owner, shop, office = shop_and_office(auth_api_url)
    store = RemoteMetrologyStore(office)
    tool = store.add_tool({
        "name": "Caliper", "category": "Caliper", "manufacturer": "Acme", "model": "C-1",
        "serial_number": "C-001", "asset_tag": None, "description": None,
        "calibration_interval_days": 365, "last_calibrated_on": None, "next_calibration_due_on": None,
        "status": "serviceable", "range_min": 0.0, "range_max": 150.0, "range_unit": "mm",
    })
    pdf = tmp_path / "certificate.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), "Calibration certificate")
        document.save(pdf)
    performed = {"performed_on": date(2026, 12, 1), "next_due_on": date(2027, 12, 1), "performed_by": "Lab",
                 "certificate_number": "CAL-1", "offset_notes": None, "notes": None}
    filed = store.record_calibration_event(tool.id, performed, pdf)
    later = store.record_calibration_event(tool.id, {**performed, "certificate_number": "CAL-2"})
    attached = store.attach_calibration_certificate(later.id, pdf)

    links = sorted(event.certificate_path for event in store.list_calibration_events(tool.id))
    assert links == sorted([filed.certificate_path, attached.certificate_path])
    assert all(link.startswith(f"{CALIBRATION_CERTIFICATES_FOLDER}/{tool.id}/") for link in links)
    # Metrology's View PDF downloads the event's link through the file API; Shop Floor reads it through Quality.
    for name, client in (("office", office), ("shop", shop)):
        copy = tmp_path / f"{name}.pdf"
        client.download_file(attached.certificate_path, copy)
        assert copy.read_bytes() == pdf.read_bytes()
    _refused(lambda: office.add_file(f"{CALIBRATION_CERTIFICATES_FOLDER}/{tool.id}/extra.pdf", pdf), 403, "forbidden")


def test_sales_requires_transferring_legacy_tagged_files_before_starting_another_folder(local_client, local_root, tmp_path):
    customer = Customer(name="Older Name")
    CustomerStore.save(customer)
    legacy = ensure_sales_folder(database.get_database_path().parent, customer)
    (legacy / NOTES_NAME).write_bytes(b"existing notes")
    (legacy / "Project A.pdf").write_bytes(b"discussion")
    customer.name = "New Name"
    CustomerStore.save(customer)
    key = customer.entity_id
    copy = tmp_path / "export.docx"
    with pytest.raises(ApiError, match="older Sales files"):
        local_client.record_folder(SALES_CUSTOMER, key, create=True)
    with pytest.raises(ApiError, match="older Sales files"):
        local_client.sales_notes_copy(key, copy)
    assert not copy.exists() and not (local_root / "Sales").exists()
    copy_sales(database.get_database_path(), local_root)
    folder = local_client.record_folder(SALES_CUSTOMER, key)
    assert folder == "Sales/Older Name"
    assert {entry.name for entry in local_client.list_files(folder)} == {NOTES_NAME, "Project A.pdf"}
    local_client.sales_notes_copy(key, copy)
    assert copy.read_bytes() == b"existing notes"
    CustomerStore.delete(key)
    _refused(lambda: local_client.record_folder(SALES_CUSTOMER, key), 409, "document")


def test_sales_beside_same_named_database_keeps_backups_sealed(local_client, tmp_path, monkeypatch):
    root = tmp_path / "ERP"
    target = database.create_database_file(root / "Sales.sqlite3")
    monkeypatch.setattr(database, "_database_path", target)
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    document_store.setup_document_root(root)
    customer = Customer(name="Contact")
    CustomerStore.save(customer)
    folder = ensure_sales_folder(root, customer)
    (folder / NOTES_NAME).write_bytes(b"original")
    assert "Already in place" in copy_sales(target, root)
    local_client.sales_notes_copy(customer.entity_id, tmp_path / "copy.docx")
    assert (tmp_path / "copy.docx").read_bytes() == b"original"
    for sealed in ("Sales.sqlite3", "Sales_backups", "Sales_drafts"):
        _refused(lambda: local_client.list_files(sealed), 403, "sealed")


def test_sales_refuses_suppliers_missing_root_and_old_server(local_client, tmp_path, monkeypatch):
    target = database.create_database_file(tmp_path / "test.sqlite3")
    monkeypatch.setattr(database, "_database_path", target)
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    supplier = Customer(name="Supplier", is_customer=False, is_supplier=True)
    CustomerStore.save(supplier)
    export = tmp_path / "copy.docx"
    _refused(lambda: local_client.sales_notes_copy(supplier.entity_id, export), 409, "no_folder")
    root = document_store.setup_document_root(tmp_path / "documents")
    _refused(lambda: local_client.sales_notes_copy(supplier.entity_id, export), 409, "document")
    _refused(lambda: local_client.record_folder(SALES_CUSTOMER, supplier.entity_id, create=True), 409, "document")
    monkeypatch.setattr(local_client, "_features", frozenset({"files"}))
    with pytest.raises(ApiError, match="Update the Open ERP server"):
        local_client.record_folder(SALES_CUSTOMER, supplier.entity_id)
    with pytest.raises(ApiError, match="Update the Open ERP server"):
        local_client.sales_notes_copy(supplier.entity_id, export)
    assert not export.exists() and not (root / "Sales").exists()


def test_server_record_folder_move_follows_saved_part_and_updates_job_links(auth_api_url, server_root, monkeypatch):
    owner, shop, office = shop_and_office(auth_api_url)
    build, _order, job, _employee = _saved_records()
    assert office.plan_record_folder_move(PART_BUILD, build.entity_id) is None
    assert office.record_folder(PART_BUILD, build.entity_id) is None
    job_path = office.record_folder(JOB, job.entity_id, create=True)
    original = office.record_folder(PART_BUILD, build.entity_id)
    (server_root / job_path / "traveler.pdf").write_bytes(b"keep")
    certificate_pdf = server_root / "200 MATERIAL CERTS" / "C1.pdf"
    certificate_pdf.write_bytes(b"%PDF C1")
    cert, _ = CertificateStore.register(Certificate(cert_number="C1"), certificate_pdf)
    workbook = f"{original}/JOBS/inspection.xlsx"
    (server_root / workbook).write_bytes(b"inspection")
    shop.record_inspection_certificate(workbook, cert.entity_id)
    assert office.plan_record_folder_move(PART_BUILD, build.entity_id) is None
    build.revision = "C"
    PartBuildStore.save(build)
    _refused(lambda: shop.plan_record_folder_move(PART_BUILD, build.entity_id), 403, "forbidden")
    move = office.plan_record_folder_move(PART_BUILD, build.entity_id)
    assert move.path == original and move.to == original.replace("REV B", "REV C")
    assert not (server_root / move.to).exists()
    _refused(lambda: shop.move_record_folder(move), 403, "forbidden")
    _refused(lambda: office.move_record_folder(replace(move, to="100 CUSTOMERS/Other")), 409, "document")
    _refused(lambda: office.move_record_folder(replace(move, root_id="other")), 409, "document")

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError, match="audit record failed"):
            office.move_record_folder(move)

    def fail_rename(*_args):
        raise PermissionError("folder busy")

    with monkeypatch.context() as patch:
        patch.setattr(files, "rename_folder", fail_rename)
        _refused(lambda: office.move_record_folder(move), 503, "unavailable")

    @contextmanager
    def fail_commit():
        with database.open_connection() as connection:
            yield connection
            if (server_root / move.to).is_dir():
                raise DatabaseError("commit failed after rename")

    with monkeypatch.context() as patch:
        patch.setattr(files, "open_connection", fail_commit)
        error = _refused(lambda: office.move_record_folder(move), 503, "unavailable")
        assert "folder links" in str(error)
    assert get_record_folder(JOB, job.entity_id) == job_path and (server_root / job_path).is_dir()
    assert office.certificate_uses(cert.entity_id)[0]["workbook_path"] == workbook
    assert office.move_record_folder(move) == move.to
    new_job = job_path.replace(original, move.to)
    assert get_record_folder(PART_BUILD, build.entity_id) == move.to
    assert get_record_folder(JOB, job.entity_id) == new_job
    assert not (server_root / original).exists()
    assert (server_root / new_job / "traveler.pdf").read_bytes() == b"keep"
    recalled = office.certificate_uses(cert.entity_id)[0]["workbook_path"]
    assert recalled == workbook.replace(original, move.to)
    assert (server_root / recalled).read_bytes() == b"inspection"
    _refused(lambda: office.move_record_folder(move), 409, "document")
    assert _file_audit(owner) == sorted([
        ("file.make_folder", job_path), ("file.move", original), ("file.move", move.to),
    ])


def test_record_folder_move_refuses_late_rename_occupied_target_and_missing_tag(auth_api_url, server_root, monkeypatch):
    owner, _shop, office = shop_and_office(auth_api_url)
    _build, order, *_ = _saved_records()
    original = office.record_folder(PURCHASE_ORDER, order.entity_id, create=True)
    order.po_number = "4501"
    PurchaseOrderStore.save(order)
    move = office.plan_record_folder_move(PURCHASE_ORDER, order.entity_id)

    def edit_before_lock(connection):
        order.po_number = "4502"
        PurchaseOrderStore.save(order)
        database.begin_write(connection)

    with monkeypatch.context() as patch:
        patch.setattr(files, "begin_write", edit_before_lock)
        _refused(lambda: office.move_record_folder(move), 409, "document")
    assert not (server_root / move.to).exists()
    _refused(lambda: office.move_record_folder(move), 409, "document")
    move = office.plan_record_folder_move(PURCHASE_ORDER, order.entity_id)
    sealed = server_root / original / "backup.sqlite3"
    sealed.write_bytes(b"protected")
    _refused(lambda: office.move_record_folder(move), 403, "sealed")
    sealed.unlink()
    taken = server_root / move.to
    taken.mkdir()
    assert office.plan_record_folder_move(PURCHASE_ORDER, order.entity_id) is None
    _refused(lambda: office.move_record_folder(move), 409, "document")
    assert taken.is_dir() and not list(taken.iterdir())
    taken.rmdir()
    (server_root / original / document_store.FOLDER_TAG_NAME).unlink()
    _refused(lambda: office.move_record_folder(move), 409, "document")
    assert (server_root / original).is_dir() and not taken.exists()
    assert get_record_folder(PURCHASE_ORDER, order.entity_id) == original
    assert _file_audit(owner) == [("file.make_folder", original)]


def test_server_save_as_copies_only_drawings_and_audits_the_actual_name(auth_api_url, server_root):
    owner, shop, office = shop_and_office(auth_api_url)
    target, *_ = _saved_records()
    source = PartBuild(customer="Example", part_number="P-1", revision="A")
    PartBuildStore.save(source)
    assert office.record_folder(PART_BUILD, source.entity_id, create=True) == REVISION
    nested = server_root / REVISION / "DRAWINGS" / "CAD" / "P-1.step"
    nested.parent.mkdir()
    nested.write_bytes(b"model")
    _refused(lambda: shop.part_drawings_to_copy(source.entity_id, target), 403, "forbidden")
    _refused(lambda: office.part_drawings_to_copy(source.entity_id, replace(target, customer="Unknown")), 409, "document")
    drawings = office.part_drawings_to_copy(source.entity_id, target)
    assert [item.name for item in drawings] == ["P-1.pdf", "P-1.step"]
    assert office.record_folder(PART_BUILD, target.entity_id) is None
    drawing = drawings[0]
    _refused(lambda: shop.copy_part_drawing(target.entity_id, drawing), 403, "forbidden")
    _refused(lambda: office.copy_part_drawing(target.entity_id, office.file_info(PROGRAM)), 400, "invalid")
    _refused(lambda: office.copy_part_drawing(target.entity_id, replace(drawing, sha256=None)), 428, "version_required")
    _refused(lambda: office.copy_part_drawing("missing", drawing), 409, "document")
    folder = office.record_folder(PART_BUILD, target.entity_id, create=True)
    existing = server_root / folder / "DRAWINGS" / drawing.name
    existing.write_bytes(b"different")
    saved = office.copy_part_drawing(target.entity_id, drawing)
    assert saved.changed and saved.path == f"{folder}/DRAWINGS/P-1-02.pdf"
    assert not office.copy_part_drawing(target.entity_id, drawing).changed
    assert existing.read_bytes() == b"different"
    assert (server_root / saved.path).read_bytes() == (server_root / DRAWING).read_bytes() == b"%PDF drawing"
    assert _file_audit(owner) == sorted([
        ("file.make_folder", REVISION), ("file.make_folder", folder), ("file.add", saved.path),
    ])


def test_server_drawing_copy_rechecks_source_and_removes_unaudited_copies(
    auth_api_url, server_root, monkeypatch,
):
    owner, _shop, office = shop_and_office(auth_api_url)
    target, *_ = _saved_records()
    folder = office.record_folder(PART_BUILD, target.entity_id, create=True)
    drawing = office.file_info(DRAWING)
    original = server_root / DRAWING
    destination = server_root / folder / "DRAWINGS" / drawing.name
    copy = files.shutil.copy2

    def change_after_staging(source, staged):
        copy(source, staged)
        original.write_bytes(b"new version")

    with monkeypatch.context() as patch:
        patch.setattr(files.shutil, "copy2", change_after_staging)
        _refused(lambda: office.copy_part_drawing(target.entity_id, drawing), 412, "changed")
    _refused(lambda: office.copy_part_drawing(target.entity_id, drawing), 412, "changed")
    assert not destination.exists()

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError, match="audit record failed"):
            office.copy_part_drawing(target.entity_id, office.file_info(DRAWING))
    assert not destination.exists() and original.read_bytes() == b"new version"
    assert not list(server_root.glob(".open-erp-copy-*"))
    assert _file_audit(owner) == [("file.make_folder", folder)]


def test_server_folder_cleanup_is_admin_only_rechecked_and_audited(auth_api_url, server_root, monkeypatch):
    owner, shop, office = shop_and_office(auth_api_url)
    admin, _ = role_client(auth_api_url, owner, "boss", "admin")
    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)
    build = PartBuild(customer="Example", part_number="P-8", revision="A")
    PartBuildStore.save(build)
    folder = admin.record_folder(PART_BUILD, build.entity_id, create=True)
    (server_root / folder / "DRAWINGS").mkdir(exist_ok=True)
    (server_root / folder / "DRAWINGS" / "P-8.pdf").write_bytes(b"%PDF old")
    lifecycle.delete_unused(build.entity_id)

    for person in (shop, office):
        _refused(person.cleanup_folders, 403, "forbidden")
        _refused(person.acknowledge_cleanup_reminder, 403, "forbidden")
    deleted, orphan = sorted(admin.cleanup_folders(), key=lambda found: not found.eligible)
    assert (deleted.path, deleted.eligible, deleted.status) == (folder, True, "Deleted part")
    assert "DRAWINGS/P-8.pdf" in deleted.contents and deleted.size >= len(b"%PDF old")
    # The seeded, untagged revision folder has no recorded deletion, so it cannot be deleted.
    assert (orphan.path, orphan.eligible) == (REVISION, False)
    assert admin.cleanup_reminder_due()
    admin.acknowledge_cleanup_reminder()
    assert not admin.cleanup_reminder_due()

    _refused(lambda: admin.delete_cleanup_folder(replace(deleted, path="../outside")), 400, "invalid")
    _refused(lambda: admin.delete_cleanup_folder(replace(deleted, deleted_at="2000-01-01")), 409, "document")
    _refused(lambda: admin.flag_orphan_folder(deleted), 409, "document")
    _refused(lambda: admin.rebuild_orphan_part(deleted, "P-8", "A"), 409, "document")

    added = server_root / folder / "DRAWINGS" / "added-after-review.pdf"
    added.write_bytes(b"keep this")
    with pytest.raises(ApiError, match="changed since the scan") as stale:
        admin.delete_cleanup_folder(deleted)
    assert stale.value.status == 409 and added.read_bytes() == b"keep this"
    assert _file_audit(owner) == [("file.make_folder", folder)]
    deleted, = [item for item in admin.cleanup_folders() if item.eligible]
    assert "DRAWINGS/added-after-review.pdf" in deleted.contents

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError, match="audit record failed"):
            admin.delete_cleanup_folder(deleted)
    assert (server_root / folder / "DRAWINGS" / "P-8.pdf").is_file()

    admin.delete_cleanup_folder(deleted)
    flagged = admin.flag_orphan_folder(orphan)
    assert not (server_root / folder).exists() and (server_root / flagged / "DRAWINGS" / "P-1.pdf").is_file()
    assert flagged == REVISION.replace("REV A", "ORPHANED - REV A")
    reviewed, = admin.cleanup_folders()
    assert reviewed.path == flagged and reviewed.contents == orphan.contents and not reviewed.eligible
    assert _file_audit(owner) == sorted([
        ("file.cleanup.delete", folder), ("file.cleanup.rename", REVISION), ("file.make_folder", folder),
    ])


def test_server_rebuilds_an_orphan_as_a_blank_part_for_admins_with_an_audit(auth_api_url, server_root, monkeypatch):
    owner, shop, office = shop_and_office(auth_api_url)
    admin, _ = role_client(auth_api_url, owner, "boss", "admin")
    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)
    orphan, = admin.cleanup_folders()
    for person in (shop, office):
        _refused(lambda: person.rebuild_orphan_part(orphan, "P-1", "A"), 403, "forbidden")
    _refused(lambda: admin.rebuild_orphan_part(orphan, "P-2", "A"), 409, "document")

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError, match="audit record failed"):
            admin.rebuild_orphan_part(orphan, "P-1", "A")
    assert PartBuildStore.list_summaries() == [] and _file_audit(owner) == []

    part_id, path = admin.rebuild_orphan_part(orphan, "P-1", "A")
    saved = PartBuildStore.load(part_id)
    assert path == REVISION and (saved.customer, saved.part_number, saved.revision) == ("Example", "P-1", "A")
    assert admin.cleanup_folders() == [] and (server_root / DRAWING).read_bytes() == b"%PDF drawing"
    assert _file_audit(owner) == [("file.cleanup.rebuild", REVISION)]


def test_server_cleanup_refuses_unlisted_folders_and_edits_beyond_the_preview(auth_api_url, server_root):
    owner, _shop, _office = shop_and_office(auth_api_url)
    admin, _ = role_client(auth_api_url, owner, "boss", "admin")
    archive = server_root / REVISION / "manual archive"
    archive.mkdir()
    for index in range(101):
        (archive / f"file-{index:03}.txt").write_bytes(b"first")
    orphan, = admin.cleanup_folders()
    assert orphan.file_count == 103 and len(orphan.contents) == 100
    unlisted = replace(orphan, path=archive.relative_to(server_root).as_posix())
    with pytest.raises(ApiError, match="not a current orphan candidate"):
        admin.flag_orphan_folder(unlisted)
    assert archive.is_dir()

    last = archive / "file-100.txt"
    assert last.relative_to(server_root / REVISION).as_posix() not in orphan.contents
    last.write_bytes(b"other")
    _refused(lambda: admin.flag_orphan_folder(orphan), 409, "document")
    assert last.read_bytes() == b"other" and _file_audit(owner) == []
    refreshed, = admin.cleanup_folders()
    assert (refreshed.size, refreshed.contents) == (orphan.size, orphan.contents)
    flagged = admin.flag_orphan_folder(refreshed)
    assert (server_root / flagged / archive.name / last.name).read_bytes() == b"other"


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
