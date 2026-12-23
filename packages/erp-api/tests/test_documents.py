from datetime import date
from types import SimpleNamespace

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from employee_registry.persistence import Employee, EmployeeStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from job_traveler.document_gathering import collect_documents
from job_traveler.job_model import Job
from job_traveler.persistence import JobStore
from part_builder import folder_cleanup, lifecycle
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, desktop_api, document_cleanup, document_store, record_folders
from qms_common.document_gathering import DocumentPart
from qms_common.inspection_documents import certificate_link
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem
from quote_builder.report_generator import default_report_filename, generate_report


@pytest.fixture(scope="module")
def client():
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


@pytest.fixture
def shop(tmp_path, monkeypatch, client):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    target = database.create_database_file(tmp_path / "shop.sqlite3")
    monkeypatch.setattr(database, "_database_path", target)
    root = document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    build = PartBuild(customer="Example", part_number="TEST", revision="A")
    PartBuildStore.save(build)

    def server_only():
        assert desktop_api.current() is None, "desktop tried to open the database"
        return target

    monkeypatch.setattr(database, "get_database_target", server_only)
    previous = desktop_api.current()
    try:
        yield root, build
    finally:
        desktop_api.configure(previous)


def test_inbox_folder_moves_and_packets_use_api_records_and_local_files(shop, client):
    inbox = pytest.importorskip("master_front_end.document_inbox", reason="the Tk document inbox is desktop-only")
    root, build = shop
    order = PurchaseOrder(customer="Example", po_number="123", date_received="2026-10-08")
    line = order.add_line_item("TEST", "A", 10, "2026-11-01", build.entity_id)
    PurchaseOrderStore.save(order)
    job = Job(customer="Example", part_number="TEST", revision="A", quantity=10, due_date="2026-11-01",
              purchase_order_id=order.entity_id, purchase_order_line_item_id=line.entity_id,
              part_build_id=build.entity_id, po_number="123")
    JobStore.save(job)
    employee = Employee(name="Sales")
    EmployeeStore.save(employee)
    quote = Quote(customer="Example", part_number="TEST", revision="A", quote_number="Q123",
                  salesperson_id=employee.entity_id, line_items=[
                      QuoteLineItem(part_number="TEST", revision="A", quantity=1, price_each=10, extended_price=10),
                  ])
    QuoteStore.save(quote)
    expected = {kind: inbox.record_choices(kind) for kind in inbox.RECORD_KINDS}
    desktop_api.configure(client)
    folders = {}
    for kind, choices in expected.items():
        assert inbox.record_choices(kind) == choices
        folders[kind] = inbox.record_folder_resolver(kind, choices[0][0])(root)
    quote_file = folders[inbox.CUSTOMER] / "QUOTES" / default_report_filename(quote)
    quote_file.parent.mkdir(exist_ok=True)
    generate_report(quote, quote_file)
    moved = record_folders.move_record_folder(root, record_folders.PART_BUILD, build.entity_id, "Moved/TEST")
    job_folder = moved / folders[inbox.JOB].relative_to(folders[inbox.PART_BUILD])
    assert record_folders.get_record_folder("job", job.entity_id) == job_folder.relative_to(root).as_posix()
    traveler = job_folder / "traveler.pdf"
    traveler.write_bytes(b"traveler")
    gathered = collect_documents(root, "Example", [DocumentPart("TEST", "A", line.entity_id)], order.entity_id)
    assert set(gathered.paths) == {traveler, quote_file}


def test_cleanup_checks_remote_history_before_removing_local_files(shop, client):
    root, build = shop
    folder = ensure_part_build_folder(root, build)
    lifecycle.delete_unused(build.entity_id)
    desktop_api.configure(client)
    candidate, = folder_cleanup.scan(root)
    assert candidate.eligible
    month = date(2026, 10, 1)
    document_cleanup.acknowledge_reminder(candidate.root_id, month)
    assert not document_cleanup.reminder_due(candidate.root_id, month)
    assert document_cleanup.reminder_due(candidate.root_id, date(2026, 11, 1))
    record_folders.set_record_folder("job", "other", document_store.to_relative(root, folder / "DRAWINGS"))
    with pytest.raises(document_store.DocumentStoreError, match="protects"):
        folder_cleanup.delete_folder(root, candidate)
    assert folder.exists()
    record_folders.set_record_folder("job", "other", "Elsewhere")
    folder_cleanup.delete_folder(root, candidate)
    assert not folder.exists()
    assert client._get("/v1/documents/cleanup", {"root_id": candidate.root_id})["deleted"] == []


def test_orphan_rename_and_exact_calibration_link(shop, client):
    root, build = shop
    folder = ensure_part_build_folder(root, build)
    with database.open_connection() as connection:
        connection.execute("DELETE FROM part_builds WHERE id=?", (build.entity_id,))
        connection.execute("CREATE TABLE calibration_events (id TEXT, certificate_path TEXT)")
        connection.execute("INSERT INTO calibration_events VALUES ('old', 'Quality/old.pdf')")
    desktop_api.configure(client)
    candidate, = folder_cleanup.scan(root)
    renamed = folder_cleanup.rename_orphan(root, candidate)
    assert renamed.is_dir() and not folder.exists()
    assert record_folders.locate_record_folder(root, record_folders.PART_BUILD, build.entity_id) == renamed
    measurement = SimpleNamespace(calibration_certificate_path="", calibration_event_id="old")
    assert certificate_link(measurement) == "Quality/old.pdf"
