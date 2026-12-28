"""Documents the API makes and files: the desktop's local API and a shop server's role rules."""

import json
import os
import time
from dataclasses import replace
from datetime import date

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api import accounts, files
from erp_api.client import ApiClient, ApiError, DocumentExistsError, is_folder_problem
from erp_api.local import LocalApiServer
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from job_traveler import po_review
from job_traveler.folders import ensure_job_folder_by_id
from material_certificates.persistence import Certificate, CertificateStore
from material_planner.model import MaterialPlan, PlanLine
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.folders import ensure_purchase_order_folder_by_id
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import DatabaseError
from quote_builder.quote_model import Quote
from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
from tooling_library.persistence import ToolingStore

from erp_api_testkit import shop_and_office

QUOTES = f"100 CUSTOMERS/EX - Example/QUOTES/{date.today().year}"
QUOTE_PDF = f"{QUOTES}/QUOTE Q-1.pdf"
INVOICE_PDF = "100 CUSTOMERS/EX - Example/INVOICES/2026/INVOICE EX260901.pdf"
LABELS = "100 CUSTOMERS/EX - Example/INVOICES/2026/PACKING LABELS EX260901"
RECYCLE = document_store.RECYCLE_FOLDER_NAME


def _quote(customer="Example", number="Q-1"):
    quote = Quote(customer=customer, quote_number=number, part_number="P", part_cost_snapshot=5)
    quote.add_line_item(2)
    return quote


def _invoice():
    """A saved invoice shipping 8 of 100 PART-100 and 5 of 50 PART-200."""
    order = PurchaseOrder(po_number="78325", customer="Example")
    first = order.add_line_item("PART-100", "A", 100, "2026-10-21")
    second = order.add_line_item("PART-200", "B", 50, "2026-11-15")
    PurchaseOrderStore.save(order)
    invoice = Invoice(
        invoice_number="EX260901", date="2026-09-01", customer="Example", customer_po_number="78325",
        purchase_order_id=order.entity_id,
    )
    invoice.add_line_item(first.entity_id, "PART-100", "A", 8, 25)
    invoice.add_line_item(second.entity_id, "PART-200", "B", 5, 30)
    InvoiceStore.save(invoice, as_new=True)
    return invoice


def _plan(certificate_id=""):
    return MaterialPlan(name="Job 7/Rev B", lines=[PlanLine(
        part_number="A100", quantity=3, max_cut_in=12, bar_length_in=72, material="316L",
        certificate_id=certificate_id,
    )])


def _assembly():
    """An unsaved assembly using a saved cutter that costs $24, two per assembly."""
    item = ToolItem(description="Quarter-inch cutter", suppliers=[
        SupplierPrice(supplier="Toolmaker", supplier_part="C-25", price=24),
    ])
    ToolingStore.save_item(item)
    return ToolAssembly(
        name="Roughing Tool", machine="Test Mill", tool_number=7,
        components=[Component(item.entity_id, quantity=2, role="Cutter")],
    )


def _job():
    """A PO line for 5 of TR-1 Rev A whose reviewed traveler is saved: (order, job)."""
    build = PartBuild(customer="Example", part_number="TR-1", revision="A", operation_lines=[
        OperationLine(op_type="Saw Cut", description="Cut stock", total_minutes=2),
    ])
    PartBuildStore.save(build)
    order = PurchaseOrder(customer="Example", po_number="TR-PO")
    line = order.add_line_item("TR-1", "A", 5, "2027-02-01", build.entity_id)
    PurchaseOrderStore.save(order)
    version = po_review.review_line(order.entity_id, line.entity_id).version
    job, _traveler = po_review.save_reviewed(order.entity_id, line.entity_id, reviewed_version=version)
    return order, job


def _pdf_text(path):
    import fitz

    with fitz.open(path) as document:
        return "".join(page.get_text() for page in document)


def _write_pdf(path, text):
    import fitz

    with fitz.open() as document:
        document.new_page().insert_text((72, 72), text)
        document.save(path)


def _refused(call, status, kind):
    with pytest.raises(ApiError) as error:
        call()
    assert (error.value.status, error.value.detail["error"]) == (status, kind), error.value.detail
    return error.value


def _file_audit(owner):
    return sorted((entry.action, entry.target_id) for entry in owner.auth_audit_history() if entry.action.startswith("file."))


def _recycle_record(root, entry):
    return json.loads((root / RECYCLE / entry / document_store.RECYCLE_RECORD_NAME).read_text(encoding="utf-8"))


def _staging(root):
    return list(root.glob(f"{files._STAGED_PREFIX}*"))


@pytest.fixture(scope="module")
def local_client():
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)


@pytest.fixture
def local_root(workspace, tmp_path):
    return document_store.setup_document_root(tmp_path / "ERP")


def test_desktop_quote_pdf_is_filed_and_replaced_only_when_asked(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    quote = _quote()

    filed, = client.generate_quote(quote)
    assert (filed.path, filed.recycled, filed.size) == (QUOTE_PDF, None, (root / QUOTE_PDF).stat().st_size)
    assert filed.sha256 == document_store.file_sha256(root / QUOTE_PDF)
    assert client.download_file(filed.path, tmp_path / "copy.pdf") == filed.sha256
    assert (tmp_path / "copy.pdf").read_bytes().startswith(b"%PDF")

    with pytest.raises(DocumentExistsError) as exists:
        client.generate_quote(quote)
    assert exists.value.paths == (QUOTE_PDF,) and document_store.file_sha256(root / QUOTE_PDF) == filed.sha256

    again, = client.generate_quote(quote, replace=True)
    assert again.path == QUOTE_PDF and again.sha256 == document_store.file_sha256(root / QUOTE_PDF)
    assert document_store.file_sha256(root / RECYCLE / again.recycled / "QUOTE Q-1.pdf") == filed.sha256
    assert _recycle_record(root, again.recycled)["reason"] == "replaced"
    assert not _staging(root)


def test_desktop_quote_pdf_without_an_erp_place_can_be_saved_outside_it(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    outside = tmp_path / "outside"
    outside.mkdir()

    problem = _refused(lambda: client.generate_quote(_quote("Walk-in")), 409, "document")
    assert is_folder_problem(problem) and "not in Contact Registry" in str(problem)
    assert client.quote_pdf(_quote("Walk-in"), outside / "Walk-in.pdf").read_bytes().startswith(b"%PDF")
    assert [path.name for path in outside.iterdir()] == ["Walk-in.pdf"]

    empty = Quote(customer="Example", quote_number="Q-2")
    assert not is_folder_problem(_refused(lambda: client.generate_quote(empty), 400, "invalid"))
    _refused(lambda: client.quote_pdf(empty, outside / "empty.pdf"), 400, "invalid")
    no_lead_time = _quote()
    no_lead_time.lead_time_weeks = 0
    assert "Lead time" in str(_refused(lambda: client.generate_quote(no_lead_time), 400, "invalid"))
    assert [path.name for path in outside.iterdir()] == ["Walk-in.pdf"]
    assert not list(root.rglob("*.pdf")) and not _staging(root)


def test_desktop_quote_pdf_needs_a_document_folder_only_to_be_filed(local_client, workspace, tmp_path):
    problem = _refused(lambda: local_client.generate_quote(_quote()), 409, "no_folder")
    assert is_folder_problem(problem)
    assert local_client.quote_pdf(_quote(), tmp_path / "Q-1.pdf").read_bytes().startswith(b"%PDF")


def test_filing_tidies_staging_left_by_a_stopped_server(local_client, local_root):
    root = local_root
    stale_folder, stale_upload, fresh = (root / name for name in (
        f"{files._STAGED_PREFIX}old", f"{files._STAGED_PREFIX}old.tmp", f"{files._STAGED_PREFIX}new",
    ))
    (stale_folder / "0").mkdir(parents=True)
    (stale_folder / "0" / "QUOTE Q-1.pdf").write_bytes(b"%PDF half")
    stale_upload.write_bytes(b"half")
    fresh.mkdir()
    old = time.time() - files._STALE_STAGED_SECONDS - 60
    for path in (stale_folder, stale_upload):
        os.utime(path, (old, old))

    local_client.generate_quote(_quote())
    assert _staging(root) == [fresh]


def test_desktop_cut_sheet_is_filed_under_production_with_certificate_numbers(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    (tmp_path / "cert.pdf").write_bytes(b"%PDF certificate")
    certificate, _ = CertificateStore.register(Certificate(cert_number="C-19", material="316L"), tmp_path / "cert.pdf")
    plan = _plan(certificate.entity_id)

    filed, = client.generate_material_plan(plan)
    assert filed.path == "400 PRODUCTION/MATERIAL PLANS/Material Plan Job 7-Rev B.pdf"
    assert "C-19" in _pdf_text(root / filed.path)
    assert "C-19" in _pdf_text(client.material_plan_pdf(plan, tmp_path / "outside.pdf"))

    empty = MaterialPlan(name="Empty")
    assert "at least one line" in str(_refused(lambda: client.generate_material_plan(empty), 400, "invalid"))
    unreadable = {"plan": {"name": "Bad", "lines": ["A100"]}}
    _refused(lambda: client._request("POST", "/v1/generated/material-plan", payload=unreadable), 400, "invalid")
    production = root / "400 PRODUCTION"
    assert [path.relative_to(root).as_posix() for path in production.rglob("*.pdf")] == [filed.path]


def test_desktop_material_label_is_filed_beside_its_certificate_and_reused_while_unchanged(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    (tmp_path / "cert.pdf").write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(
        Certificate(cert_number="C-21", material="316L", material_tag="316L bar"), tmp_path / "cert.pdf",
    )
    labels = f"{record.file_path.rsplit('/', 1)[0]}/Labels"

    filed, = client.generate_material_label(record)
    assert filed.path == f"{labels}/Material Tag {record.entity_id}.png"
    assert (root / filed.path).read_bytes().startswith(b"\x89PNG")
    assert client.generate_material_label(record) == [filed]

    CertificateStore.save_metadata(replace(record, material_tag="Corrected bar"))
    stale = _refused(lambda: client.generate_material_label(record), 400, "invalid")
    assert "changed on another computer" in str(stale)
    second, = client.generate_material_label(CertificateStore.load(record.entity_id))
    assert second.path == f"{labels}/Material Tag {record.entity_id}-02.png" and (root / filed.path).is_file()

    missing = {"certificate_id": "missing"}
    _refused(lambda: client._request("POST", "/v1/generated/material-label", payload=missing), 404, "not_found")
    (root / record.file_path).write_bytes(b"%PDF changed")
    changed = _refused(lambda: client.generate_material_label(CertificateStore.load(record.entity_id)), 409, "document")
    assert "changed since it was registered" in str(changed)


def test_desktop_tool_build_sheet_is_filed_under_production_with_costs_only_when_asked(
    local_client, local_root, tmp_path,
):
    client, root = local_client, local_root
    assembly = _assembly()

    filed, = client.generate_tool_build_sheet([assembly], include_cost=True)
    assert filed.path == "400 PRODUCTION/TOOL BUILD SHEETS/Tool Build Sheet T7 Roughing Tool.pdf"
    assert "Roughing Tool" in (text := _pdf_text(root / filed.path)) and "$48.00" in text

    both = [assembly, replace(assembly, name="Finishing Tool", tool_number=8)]
    text = _pdf_text(client.tool_build_sheet_pdf(both, tmp_path / "both.pdf"))
    assert "Roughing Tool" in text and "Finishing Tool" in text and "$" not in text
    assert "at least one tool assembly" in str(_refused(lambda: client.generate_tool_build_sheet([]), 400, "invalid"))
    assert [path.relative_to(root).as_posix() for path in root.rglob("*.pdf")] == [filed.path]


def test_desktop_invoice_pdf_is_drawn_from_the_saved_invoice_and_its_order(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    invoice = _invoice()

    filed, = client.generate_invoice(invoice.entity_id)
    assert (filed.path, filed.sha256) == (INVOICE_PDF, document_store.file_sha256(root / INVOICE_PDF))
    text = _pdf_text(root / INVOICE_PDF)
    assert "EX260901" in text and "PART-200" in text and "78325" in text
    assert "EX260901" in _pdf_text(client.invoice_pdf(invoice.entity_id, tmp_path / "outside.pdf"))
    with pytest.raises(DocumentExistsError):
        client.generate_invoice(invoice.entity_id)

    missing = _refused(lambda: client.generate_invoice("not-an-invoice"), 404, "not_found")
    assert not is_folder_problem(missing) and "not saved" in str(missing)
    assert not _staging(root)


def test_desktop_packing_labels_file_a_pdf_and_an_image_folder_replaced_as_a_whole(local_client, local_root, tmp_path):
    import fitz

    client, root = local_client, local_root
    invoice = _invoice()

    made = client.generate_packing_labels(invoice.entity_id)
    assert [item.path for item in made] == [f"{LABELS}.pdf", f"{LABELS}/Label 001.png", f"{LABELS}/Label 002.png"]
    assert all(item.sha256 == document_store.file_sha256(root / item.path) and not item.recycled for item in made)
    assert (root / LABELS / "Label 002.png").read_bytes().startswith(b"\x89PNG")
    with fitz.open(root / f"{LABELS}.pdf") as document:
        assert len(document) == 2
    with pytest.raises(DocumentExistsError) as exists:
        client.generate_packing_labels(invoice.entity_id)
    assert exists.value.paths == (f"{LABELS}.pdf", LABELS)

    (root / LABELS / "desktop.ini").write_text("[.ShellClassInfo]")
    invoice.line_items.pop()
    InvoiceStore.save(invoice)
    pdf, image = client.generate_packing_labels(invoice.entity_id, replace=True)
    assert (pdf.path, image.path) == (f"{LABELS}.pdf", f"{LABELS}/Label 001.png")
    assert [path.name for path in (root / LABELS).iterdir()] == ["Label 001.png"]
    old = root / RECYCLE / image.recycled / "PACKING LABELS EX260901"
    assert sorted(path.name for path in old.iterdir()) == ["Label 001.png", "Label 002.png", "desktop.ini"]
    assert _recycle_record(root, image.recycled)["kind"] == "folder" and pdf.recycled != image.recycled

    outside = tmp_path / "outside"
    outside.mkdir()
    saved = client.packing_labels_files(invoice.entity_id, outside)
    assert [path.relative_to(outside).as_posix() for path in saved] == [
        "PACKING LABELS EX260901.pdf", "PACKING LABELS EX260901/Label 001.png",
    ]
    assert saved[1].read_bytes() == (root / image.path).read_bytes()
    assert sorted(path.name for path in outside.iterdir()) == ["PACKING LABELS EX260901", "PACKING LABELS EX260901.pdf"]

    (root / LABELS / "notes.txt").write_text("keep")
    problem = _refused(lambda: client.generate_packing_labels(invoice.entity_id, replace=True), 409, "document")
    assert is_folder_problem(problem) and "other files" in str(problem)
    assert sorted(path.name for path in (root / LABELS).iterdir()) == ["Label 001.png", "notes.txt"]
    assert not _staging(root)


def test_desktop_traveler_pdf_is_filed_in_the_job_folder_only_while_it_matches_the_po(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    order, job = _job()
    reviewed = po_review.review_stamp(po_review.source_version(order.entity_id, order.line_items[0].entity_id))

    filed, = client.generate_traveler(job.entity_id, reviewed_version=reviewed)
    pdf = root / filed.path
    assert pdf.name == f"TRAVELER TR-1 REV A PO {order.display_number} JOB {job.entity_id}.pdf"
    assert pdf.parent == ensure_job_folder_by_id(root, job.entity_id) and filed.sha256 == document_store.file_sha256(pdf)
    assert "TR-1" in _pdf_text(pdf) and order.display_number in _pdf_text(pdf)
    with pytest.raises(DocumentExistsError):
        client.generate_traveler(job.entity_id)
    assert "TR-1" in _pdf_text(client.traveler_pdf(job.entity_id, tmp_path / "outside.pdf"))

    stale = _refused(lambda: client.generate_traveler(job.entity_id, reviewed_version="old", replace=True), 400, "invalid")
    assert "changed since review" in str(stale)
    order.line_items[0].quantity += 1
    PurchaseOrderStore.save(order)
    assert "OUT OF SYNC" in str(_refused(lambda: client.generate_traveler(job.entity_id, replace=True), 400, "invalid"))
    assert document_store.file_sha256(pdf) == filed.sha256
    _refused(lambda: client.generate_traveler("not-a-job"), 404, "not_found")
    assert not _staging(root)


def test_desktop_traveler_packets_combine_only_gathered_unchanged_documents(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    order, job = _job()
    attachment = ensure_purchase_order_folder_by_id(root, order.entity_id) / "customer.pdf"
    _write_pdf(attachment, "Customer instructions")

    found = client.traveler_packet_sources(job.entity_id)
    customer = attachment.relative_to(root).as_posix()
    assert [(source.path, source.include) for source in found.documents] == [(customer, True)]
    assert any("No saved PDF for this traveler" in warning for warning in found.warnings)
    filed, = client.generate_traveler(job.entity_id)
    found = client.traveler_packet_sources(job.entity_id)
    traveler, = (source for source in found.documents if source.path == filed.path)
    assert traveler.sha256 == filed.sha256 and not any("No saved PDF" in warning for warning in found.warnings)

    packet, = client.generate_traveler_packet(job.entity_id, [traveler])
    folder = ensure_job_folder_by_id(root, job.entity_id).relative_to(root).as_posix()
    assert packet.path == f"{folder}/{document_store.DOCUMENT_PACKETS_FOLDER}/TR-1 TRAVELER PACKET.pdf"
    assert "TR-1" in _pdf_text(root / packet.path) and "Customer instructions" not in _pdf_text(root / packet.path)
    with pytest.raises(DocumentExistsError):
        client.generate_traveler_packet(job.entity_id, found.documents)
    again, = client.generate_traveler_packet(job.entity_id, found.documents, replace=True)
    assert again.recycled and "Customer instructions" in _pdf_text(root / packet.path)
    assert "TR-1" in _pdf_text(client.traveler_packet_pdf(job.entity_id, [traveler], tmp_path / "outside.pdf"))

    _write_pdf(attachment, "Changed instructions")
    changed = _refused(
        lambda: client.generate_traveler_packet(job.entity_id, found.documents, replace=True), 400, "invalid",
    )
    assert "changed after gathering" in str(changed) and str(root) not in str(changed)
    stray = replace(traveler, path=f"{folder}/other.pdf")
    unknown = _refused(lambda: client.generate_traveler_packet(job.entity_id, [stray], replace=True), 400, "invalid")
    assert "not one of this packet's documents" in str(unknown)
    assert document_store.file_sha256(root / packet.path) == again.sha256 and not _staging(root)


def test_desktop_invoice_packets_are_filed_as_new_versions_listed_newest_first(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    invoice = _invoice()
    assert client.invoice_packets(invoice.entity_id) == []
    client.generate_invoice(invoice.entity_id)
    client.generate_packing_labels(invoice.entity_id)

    found = client.invoice_packet_sources(invoice.entity_id)
    assert [(source.path, source.category) for source in found.documents] == [
        (f"{LABELS}.pdf", "Packing Slips"), (INVOICE_PDF, "Invoice"),
    ]
    first, = client.generate_invoice_packet(invoice.entity_id, found.documents)
    second, = client.generate_invoice_packet(invoice.entity_id, found.documents)
    folder = f"100 CUSTOMERS/EX - Example/INVOICES/2026/DOCUMENT PACKETS/EX260901 - {invoice.entity_id}"
    assert (first.path, second.path) == (f"{folder}/EX260901 DOCUMENTS.pdf", f"{folder}/EX260901 DOCUMENTS-02.pdf")
    assert [packet.path for packet in client.invoice_packets(invoice.entity_id)] == [second.path, first.path]
    assert _pdf_text(root / second.path) == _pdf_text(root / f"{LABELS}.pdf") + _pdf_text(root / INVOICE_PDF)
    outside = client.invoice_packet_pdf(invoice.entity_id, found.documents[1:], tmp_path / "outside.pdf")
    assert _pdf_text(outside) == _pdf_text(root / INVOICE_PDF)
    assert len(client.invoice_packets(invoice.entity_id)) == 2 and not _staging(root)


@pytest.fixture
def server_root(auth_database, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)
    return document_store.setup_document_root(tmp_path / "ERP")


def test_server_quote_pdfs_need_the_quote_screen_and_filing_is_audited(auth_api_url, server_root, tmp_path):
    owner, shop, office = shop_and_office(auth_api_url)
    quote = _quote()

    _refused(lambda: shop.generate_quote(quote), 403, "forbidden")
    _refused(lambda: shop.quote_pdf(quote, tmp_path / "shop.pdf"), 403, "forbidden")
    assert not (server_root / "100 CUSTOMERS" / "EX - Example").exists() and not (tmp_path / "shop.pdf").exists()

    filed, = office.generate_quote(quote)
    assert filed.path == QUOTE_PDF and office.download_file(QUOTE_PDF, tmp_path / "office.pdf") == filed.sha256
    again, = office.generate_quote(quote, replace=True)
    assert _recycle_record(server_root, again.recycled)["by"] == "office"
    assert office.quote_pdf(quote, tmp_path / "outside.pdf").is_file()
    assert _file_audit(owner) == [("file.generate", QUOTE_PDF)] * 2


def test_server_production_documents_need_their_screens_and_filing_is_audited(auth_api_url, server_root, tmp_path):
    owner, shop, office = shop_and_office(auth_api_url)
    plan, assembly = _plan(), _assembly()

    _refused(lambda: shop.generate_material_plan(plan), 403, "forbidden")
    _refused(lambda: shop.tool_build_sheet_pdf([assembly], tmp_path / "shop.pdf"), 403, "forbidden")
    assert not list(server_root.rglob("*.pdf")) and not (tmp_path / "shop.pdf").exists()

    cut, = office.generate_material_plan(plan)
    sheet, = office.generate_tool_build_sheet([assembly])
    assert _file_audit(owner) == sorted([("file.generate", cut.path), ("file.generate", sheet.path)])


def test_server_material_labels_need_the_certificates_screen_and_only_labels_take_new_files(
    auth_api_url, server_root, tmp_path,
):
    owner, shop, office = shop_and_office(auth_api_url)
    (tmp_path / "cert.pdf").write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(
        Certificate(cert_number="C-22", material="316L", material_tag="316L bar"), tmp_path / "cert.pdf",
    )
    folder = record.file_path.rsplit("/", 1)[0]

    _refused(lambda: shop.generate_material_label(record), 403, "forbidden")
    filed, = office.generate_material_label(record)
    assert filed.path.startswith(f"{folder}/Labels/") and _file_audit(owner) == [("file.generate", filed.path)]

    (tmp_path / "note.txt").write_text("note")
    assert office.add_file(f"{folder}/Labels/note.txt", tmp_path / "note.txt").path == f"{folder}/Labels/note.txt"
    _refused(lambda: office.add_file(f"{folder}/note.txt", tmp_path / "note.txt"), 403, "forbidden")
    _refused(lambda: shop.add_file(f"{folder}/Labels/shop.txt", tmp_path / "note.txt"), 403, "forbidden")


def test_server_invoice_documents_need_the_invoicing_screen_and_filing_is_audited(auth_api_url, server_root, tmp_path):
    owner, shop, office = shop_and_office(auth_api_url)
    invoice = _invoice()

    _refused(lambda: shop.generate_invoice(invoice.entity_id), 403, "forbidden")
    _refused(lambda: shop.packing_labels_files(invoice.entity_id, tmp_path), 403, "forbidden")
    assert not (server_root / "100 CUSTOMERS" / "EX - Example").exists() and not list(tmp_path.glob("*.zip"))

    office.generate_invoice(invoice.entity_id)
    labels = office.generate_packing_labels(invoice.entity_id)
    assert [item.path for item in labels] == [f"{LABELS}.pdf", f"{LABELS}/Label 001.png", f"{LABELS}/Label 002.png"]
    assert _file_audit(owner) == sorted([
        ("file.generate", INVOICE_PDF), ("file.generate", f"{LABELS}.pdf"), ("file.generate", LABELS),
    ])


def test_server_travelers_can_be_printed_from_the_shop_floor_and_filing_is_audited(auth_api_url, server_root, tmp_path):
    owner, shop, office = shop_and_office(auth_api_url)
    _order, job = _job()

    filed, = shop.generate_traveler(job.entity_id)
    assert shop.download_file(filed.path, tmp_path / "shop.pdf") == filed.sha256
    again, = office.generate_traveler(job.entity_id, replace=True)
    assert again.path == filed.path and _recycle_record(server_root, again.recycled)["by"] == "office"
    assert _file_audit(owner) == [("file.generate", filed.path)] * 2


def test_server_shop_floor_packets_leave_out_order_files_and_filing_is_audited(auth_api_url, server_root):
    owner, shop, office = shop_and_office(auth_api_url)
    order, job = _job()
    _write_pdf(ensure_purchase_order_folder_by_id(server_root, order.entity_id) / "customer.pdf", "Customer instructions")
    traveler, = shop.generate_traveler(job.entity_id)

    found = shop.traveler_packet_sources(job.entity_id)
    assert [source.path for source in found.documents] == [traveler.path]
    assert any("left out because your business role cannot read them" in warning for warning in found.warnings)
    assert len(office.traveler_packet_sources(job.entity_id).documents) == 2
    packet, = shop.generate_traveler_packet(job.entity_id, found.documents)
    assert "Customer instructions" not in _pdf_text(server_root / packet.path)
    _refused(lambda: shop.invoice_packet_sources(_invoice().entity_id), 403, "forbidden")
    assert _file_audit(owner) == sorted([("file.generate", traveler.path), ("file.generate", packet.path)])


def test_server_quote_pdf_is_not_filed_when_its_audit_record_fails(auth_api_url, server_root, monkeypatch):
    owner, _shop, office = shop_and_office(auth_api_url)
    quote = _quote()
    filed, = office.generate_quote(quote)

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError) as added:
            office.generate_quote(_quote(number="Q-2"))
        with pytest.raises(ApiError) as replaced:
            office.generate_quote(quote, replace=True)

    assert {added.value.status, replaced.value.status} == {503}
    assert [path.relative_to(server_root).as_posix() for path in server_root.rglob("*.pdf")] == [QUOTE_PDF]
    assert document_store.file_sha256(server_root / QUOTE_PDF) == filed.sha256
    assert not (server_root / RECYCLE).exists() and not _staging(server_root)
    assert _file_audit(owner) == [("file.generate", QUOTE_PDF)]
