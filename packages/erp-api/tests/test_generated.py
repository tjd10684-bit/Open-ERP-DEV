"""Documents the API makes and files: the desktop's local API and a shop server's role rules."""

import json
import os
import time
from dataclasses import replace
from datetime import date

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api import accounts, files, generated
from erp_api.client import (
    ApiClient, ApiError, DocumentExistsError, InspectionJobChangedError, RemoteBoardStore, ServerRole, is_folder_problem,
)
from erp_api.local import LocalApiServer
from inspection_front_end.modules.excel_storage import (
    Characteristic, Measurement, create_plan_workbook, create_workbook, save_workbook_data,
)
from inspection_tools import db as metrology_db
from inspection_tools.certificates import CALIBRATION_CERTIFICATES_FOLDER
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from job_traveler import po_review
from job_traveler.folders import ensure_job_folder_by_id
from job_traveler.persistence import JobStore
from material_certificates.persistence import Certificate, CertificateStore
from material_planner.model import MaterialPlan, PlanLine
from part_builder.folders import ensure_part_build_folder_by_id, ensure_revision_folder
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.folders import ensure_purchase_order_folder_by_id
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import DatabaseError
from qms_common.inspection_documents import is_full_report
from quote_builder.quote_model import Quote
from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
from tooling_library.persistence import ToolingStore

from erp_api_testkit import OWNER_PASSWORD, role_client, set_role_permissions, shop_and_office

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


def _inspection(client):
    order, job = _job()
    inspection = client.prepare_inspection_job(po_id=order.entity_id, line_id=order.line_items[0].entity_id)
    batch = inspection.workbook.batch.batch_id
    inspection.workbook.plan.characteristics = [
        Characteristic(1, "Height", "twogauge", nominal=1.25),
        Characteristic(2, "Finish", "visual"), Characteristic(3, "Width"),
    ]
    inspection.workbook.measurements = [
        Measurement(
            "M1", batch, "piece-1", 1, "twogauge", final_measurement=1.25, result="PASS",
            gauge_equipment="H-7", equipment_name="Original gauge", calibration_certificate_number="CERT-7",
            indicator_asset_tag="I-2", indicator_equipment_name="Dial indicator",
            indicator_calibration_certificate_number="CERT-2",
        ),
        Measurement("M2", batch, "piece-1", 2, "visual", result="PASS", gauge_equipment="VISUAL-TAG"),
        Measurement("M3", batch, "piece-1", 3, result="SKIP", gauge_equipment="SKIPPED-TAG"),
    ]
    return job, inspection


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


def test_owner_export_finds_saved_customer_reports_even_without_part_numbers_in_filenames(
    local_client, local_root, tmp_path,
):
    from erp_api.owner_export import export_workspace
    from quote_builder.persistence import QuoteStore

    quote = _quote()
    QuoteStore.save(quote)
    local_client.generate_quote(quote)
    other = local_root / QUOTE_PDF.replace("EX - Example", "Another customer")
    other.parent.mkdir(parents=True)
    other.write_bytes(b"unrelated")
    invoice = _invoice()
    local_client.generate_invoice(invoice.entity_id)
    local_client.generate_packing_labels(invoice.entity_id)
    sources = local_client.invoice_packet_sources(invoice.entity_id)
    packet, = local_client.generate_invoice_packet(invoice.entity_id, sources.documents)
    unrelated = local_root / packet.path.replace(invoice.entity_id, "deleted-invoice")
    unrelated.parent.mkdir()
    unrelated.write_bytes(b"different invoice with the same number")
    destination = tmp_path / "Owner"
    with database.open_connection() as connection:
        export_workspace(connection, destination)

    parts = destination / "By part"
    quote_page = (parts / "Part P.html").read_text(encoding="utf-8")
    assert QUOTE_PDF in quote_page and "Another customer" not in quote_page
    for number in ("PART-100", "PART-200"):
        page = (parts / f"Part {number}.html").read_text(encoding="utf-8")
        assert INVOICE_PDF in page and f"{LABELS}.pdf" in page and f"{LABELS}/Label 001.png" in page
        assert packet.path in page and "deleted-invoice" not in page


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


def test_desktop_inspection_reports_preserve_recorded_evidence_and_packet_names(local_client, local_root, tmp_path):
    client, root = local_client, local_root
    job, inspection = _inspection(client)
    certificates = root / CALIBRATION_CERTIFICATES_FOLDER
    certificates.mkdir(parents=True, exist_ok=True)
    for name in ("original", "newer", "indicator"):
        _write_pdf(certificates / f"{name}.pdf", f"Calibration evidence: {name}")
    with database.open_connection() as connection:
        metrology_db.initialize_schema(connection)
        gauge = metrology_db.add_tool(connection, {
            "name": "Renamed gauge", "category": "Height Gauge", "asset_tag": "H-7", "status": "serviceable",
            "manufacturer": None, "model": None, "serial_number": None, "description": None,
            "calibration_interval_days": 365, "last_calibrated_on": None, "next_calibration_due_on": None,
        })
        original = metrology_db.add_calibration_event(connection, gauge.id, {
            "performed_on": date(2026, 1, 1), "certificate_path": f"{CALIBRATION_CERTIFICATES_FOLDER}/original.pdf",
        })
        metrology_db.add_calibration_event(connection, gauge.id, {
            "performed_on": date(2027, 1, 1), "certificate_path": f"{CALIBRATION_CERTIFICATES_FOLDER}/newer.pdf",
        })
    measured = inspection.workbook.measurements[0]
    measured.calibration_event_id = str(original.id)
    measured.indicator_calibration_certificate_path = f"{CALIBRATION_CERTIFICATES_FOLDER}/indicator.pdf"
    saved = client.save_inspection_job(inspection.path, inspection.workbook, inspection.sha256)
    result = client.generate_inspection_reports(saved.path, saved.sha256)
    full, summary = result.files
    assert not result.warnings
    folder = saved.path.rsplit("/", 1)[0]
    assert full.path == f"{folder}/TR-1 INSPECTION REPORT PO TR-PO.pdf"
    assert summary.path == f"{folder}/TR-1 INSPECTION SUMMARY REPORT PO TR-PO.pdf"
    assert is_full_report(root / full.path) and not is_full_report(root / summary.path)
    text = _pdf_text(root / full.path)
    assert "PART ID: piece-1" in text and "INCOMPLETE" in text and "BATCH ASSET LIST" in text
    assert "Calibration evidence: original" in text and "Calibration evidence: indicator" in text
    assert "newer" not in text and "Renamed gauge" not in text and str(root) not in text
    front = _pdf_text(root / summary.path)
    assert "TR-PO" in front and "TWO-GAUGE MEASUREMENTS" in front
    assert all(item not in front for item in ("PART ID", "BATCH ASSET LIST", "Calibration evidence"))
    packet = client.traveler_packet_sources(job.entity_id)
    assert {item.path for item in packet.documents if item.category == "Inspection Reports"} == {full.path, summary.path}
    assert not any("No saved asset list" in note for note in packet.warnings)

    asset, = client.generate_inspection_reports(saved.path, saved.sha256, asset_list_only=True).files
    assert asset.path == f"{folder}/TR-1 ASSET LIST PO TR-PO.pdf"
    equipment = _pdf_text(root / asset.path)
    assert all(item in equipment for item in ("H-7", "Original gauge", "CERT-7", "I-2", "Dial indicator", "CERT-2"))
    assert "SKIPPED-TAG" not in equipment and "VISUAL-TAG" not in equipment
    assert _pdf_text(client.inspection_asset_pdf(saved.path, saved.sha256, tmp_path / "list.pdf")) == equipment
    assert asset.path in {item.path for item in client.traveler_packet_sources(job.entity_id).documents}
    assert document_store.file_sha256(root / saved.path) == saved.sha256 and not _staging(root)


def test_inspection_reports_reject_wrong_or_changing_sources_and_empty_assets(local_client, local_root, monkeypatch):
    client, root = local_client, local_root
    _job_record, inspection = _inspection(client)
    path = root / inspection.path
    plan = create_plan_workbook(path.with_name("plan.xlsx"), inspection.workbook.plan)
    _refused(lambda: client.generate_inspection_reports(plan.relative_to(root).as_posix(), inspection.sha256),
             404, "not_found")
    inspection.workbook.measurements.pop(0)
    saved = client.save_inspection_job(inspection.path, inspection.workbook, inspection.sha256)
    empty = _refused(lambda: client.generate_inspection_reports(saved.path, saved.sha256, asset_list_only=True),
                     400, "invalid")
    assert "Pass/Fail measurement made with equipment" in str(empty)
    with pytest.raises(InspectionJobChangedError, match="Refresh Results"):
        client.generate_inspection_reports(inspection.path, inspection.sha256)

    draw = generated.inspection_reports.write_report

    def change_after_full(*args, **kwargs):
        result = draw(*args, **kwargs)
        if kwargs["full"]:
            inspection.workbook.batch.inspector = "A second inspector"
            save_workbook_data(path, inspection.workbook)
        return result

    monkeypatch.setattr(generated.inspection_reports, "write_report", change_after_full)
    with pytest.raises(InspectionJobChangedError, match="Refresh Results"):
        client.generate_inspection_reports(saved.path, saved.sha256)
    assert not list(path.parent.glob("*.pdf")) and not _staging(root)


def test_desktop_board_documents_match_the_job_even_for_two_lines_of_the_same_part(local_client, local_root):
    order, first = _job()
    order = PurchaseOrderStore.load(order.entity_id)
    second_line = order.add_line_item("TR-1", "A", 2, "2027-02-02", first.part_build_id)
    PurchaseOrderStore.save(order)
    second, _ = po_review.save_reviewed(
        order.entity_id, second_line.entity_id,
        reviewed_version=po_review.source_version(order.entity_id, second_line.entity_id),
    )
    folder = ensure_job_folder_by_id(local_root, first.entity_id)
    _write_pdf(folder / "TRAVELER A.pdf", "First line")
    _write_pdf(folder.parent.parent / f"TRAVELER TR-1 PO TR-PO JOB {first.entity_id}.pdf", "Flat copy of A")
    other = folder.parent / "TR-1 PO OTHER"
    other.mkdir()
    _write_pdf(other / "TRAVELER unrelated.pdf", "Other order")
    selected = ensure_job_folder_by_id(local_root, second.entity_id) / "TRAVELER B.pdf"
    _write_pdf(selected, "Second line")
    card = next(c for c in RemoteBoardStore(local_client).load_state([])[1] if c.row.line_id == second_line.entity_id)
    found = local_client.shop_board_documents(card)
    assert [item.path for item in found.documents if item.category == "Travelers"] == [
        selected.relative_to(local_root).as_posix(),
    ]
    assert any(not item.include and item.category == "Other PO Documents - OTHER" for item in found.documents)

    # The line can change before Job Builder updates the old traveler.
    second_line.revision, second_line.part_build_id = "B", ""
    PurchaseOrderStore.save(order)
    _refused(lambda: local_client.shop_board_documents(card), 409, "changed")
    updated = ensure_revision_folder(local_root, "Example", "TR-1", "B") / "DRAWINGS" / "new.pdf"
    _write_pdf(updated, "New revision")
    changed = next(c for c in RemoteBoardStore(local_client).load_state([])[1] if c.row.line_id == second_line.entity_id)
    assert [item.path for item in local_client.shop_board_documents(changed).documents] == [
        updated.relative_to(local_root).as_posix(),
    ]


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


def test_server_inspection_reports_check_permissions_and_only_attach_calibration_pdfs(
    auth_api_url, server_root, tmp_path, monkeypatch,
):
    owner, shop, _office = shop_and_office(auth_api_url)
    _job_record, inspection = _inspection(shop)
    root = server_root
    private = f"{document_store.FINANCE_FOLDER}/private.pdf"
    _write_pdf(root / private, "Unrelated document")
    protected = f"{document_store.FINANCE_FOLDER}/private.xlsx"
    create_workbook(root / protected, inspection.workbook)
    _refused(lambda: shop.generate_inspection_reports(protected, inspection.sha256), 403, "forbidden")
    broken = f"{CALIBRATION_CERTIFICATES_FOLDER}/broken.pdf"
    (root / broken).parent.mkdir(parents=True, exist_ok=True)
    (root / broken).write_bytes(b"not a PDF")
    recorded = inspection.workbook.measurements[0]
    recorded.calibration_certificate_path = private
    recorded.indicator_calibration_certificate_path = broken
    saved = shop.save_inspection_job(inspection.path, inspection.workbook, inspection.sha256)
    made = shop.generate_inspection_reports(saved.path, saved.sha256)
    full, summary = made.files
    notes = "\n".join(made.warnings)
    assert "H-7" in notes and "I-2" in notes and str(root) not in notes and "private.pdf" not in notes
    text = _pdf_text(root / full.path)
    assert "could not be attached" in text and "Unrelated document" not in text and str(root) not in text
    outside, brief = tmp_path / "copy.pdf", tmp_path / "brief.pdf"
    assert shop.inspection_report_pdfs(saved.path, saved.sha256, outside, brief) == made.warnings
    assert _pdf_text(outside) == text and _pdf_text(brief) == _pdf_text(root / summary.path)
    asset, = shop.generate_inspection_reports(saved.path, saved.sha256, asset_list_only=True).files
    set_role_permissions("shop_floor", {"master_schedule", "make_changes"})
    _refused(lambda: shop.generate_inspection_reports(saved.path, saved.sha256, replace=True), 403, "forbidden")
    _refused(lambda: shop.inspection_asset_pdf(saved.path, saved.sha256, tmp_path / "no.pdf"), 403, "forbidden")
    assert _file_audit(owner) == sorted(("file.generate", item.path) for item in (full, summary, asset))
    assert not (tmp_path / "no.pdf").exists() and not _staging(root)


def test_server_inspection_reports_replace_and_roll_back_as_a_pair(auth_api_url, server_root, monkeypatch):
    owner, shop, _office = shop_and_office(auth_api_url)
    _job_record, inspection = _inspection(shop)
    saved = shop.save_inspection_job(inspection.path, inspection.workbook, inspection.sha256)
    first = shop.generate_inspection_reports(saved.path, saved.sha256).files
    with pytest.raises(DocumentExistsError) as existing:
        shop.generate_inspection_reports(saved.path, saved.sha256)
    assert existing.value.paths == tuple(item.path for item in first)
    inspection.workbook.batch.inspector = "New inspection"
    saved = shop.save_inspection_job(saved.path, inspection.workbook, saved.sha256)
    move = generated._move_into_place

    def fail_summary(item):
        if item.path == first[1].path:
            raise PermissionError("Summary is in use")
        move(item)

    with monkeypatch.context() as patch:
        patch.setattr(generated, "_move_into_place", fail_summary)
        _refused(lambda: shop.generate_inspection_reports(saved.path, saved.sha256, replace=True), 503, "unavailable")
    assert all(document_store.file_sha256(server_root / item.path) == item.sha256 for item in first)
    second = shop.generate_inspection_reports(saved.path, saved.sha256, replace=True).files
    for old, new in zip(first, second, strict=True):
        assert old.path == new.path and "New inspection" in _pdf_text(server_root / new.path)
        assert _recycle_record(server_root, new.recycled)["by"] == "shop"
        original = server_root / RECYCLE / new.recycled / (server_root / old.path).name
        assert document_store.file_sha256(original) == old.sha256
    assert _file_audit(owner) == sorted([("file.generate", item.path) for item in first] * 2)
    assert not _staging(server_root)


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


def test_server_custom_role_needs_prices_for_filed_and_unfiled_documents(auth_api_url, server_root, tmp_path):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    accounts.set_account_roles("owner", ["admin"], password=OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    screens = ServerRole("dispatch", "Dispatch", frozenset({
        "invoicing", "quote_builder", "tooling_library", "job_traveler", "make_changes",
    }))
    prices = ServerRole("pricing", "Pricing", frozenset({"see_prices"}))
    owner.save_server_roles([*owner.server_roles(), screens, prices], confirm_password=OWNER_PASSWORD)
    dispatch, _ = role_client(auth_api_url, owner, "dispatcher", "dispatch")
    lead, _ = role_client(auth_api_url, owner, "lead", ["dispatch", "pricing"])
    invoice, assembly = _invoice(), _assembly()
    copy = tmp_path / "copy.pdf"

    _refused(lambda: dispatch.generate_quote(_quote()), 403, "forbidden")
    _refused(lambda: dispatch.invoice_pdf(invoice.entity_id, copy), 403, "forbidden")
    _refused(lambda: dispatch.invoice_packets(invoice.entity_id), 403, "forbidden")
    _refused(lambda: dispatch.tool_build_sheet_pdf([assembly], copy, include_cost=True), 403, "forbidden")
    assert not copy.exists() and not list(server_root.rglob("*.pdf")) and not _file_audit(owner)

    assert "EX260901" in _pdf_text(lead.invoice_pdf(invoice.entity_id, copy))
    sheet, = lead.generate_tool_build_sheet([assembly], include_cost=True)
    assert "$48.00" in _pdf_text(server_root / sheet.path)
    # Job Builder also reads tool sheets, which can contain costs even when filed by someone else.
    _refused(lambda: dispatch.download_file(sheet.path, tmp_path / "sheet.pdf"), 403, "forbidden")
    assert lead.download_file(sheet.path, tmp_path / "lead.pdf") == sheet.sha256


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


def test_reconciliation_export_downloads_verified_bank_invoice_and_payment_files(auth_api_url, server_root, tmp_path):
    import fitz

    from erp_api.client import RemoteReconciliationStore
    from finance.reconciliation import parse_statement
    from finance.reconciliation_html import create_reconciliation_report

    owner, shop, office = shop_and_office(auth_api_url)
    invoice = _invoice()
    office.generate_invoice(invoice.entity_id)
    payment = tmp_path / "remittance.pdf"
    _write_pdf(payment, "Bank transfer confirmation")
    paid = "2026-09-15"
    _refused(lambda: shop.file_payment_document(str(payment), paid, invoice.invoice_number), 403, "forbidden")
    link = office.file_payment_document(str(payment), paid, invoice.invoice_number)
    assert office.file_payment_document(link, paid, invoice.invoice_number) == link
    office.record_invoice_payment([invoice.entity_id], paid, "Bank transfer", link,
                                  expected_payments={invoice.entity_id: ("", "", "")})
    bank = RemoteReconciliationStore(office)
    account = bank.add_account("Server checking", "Checking")
    period = bank.save_period(account, "2026-09-01", "2026-09-30", "0", "350")
    csv = tmp_path / "statement.csv"
    csv.write_bytes(b"Transaction Date,Transaction Description,Amount,Balance\r\n2026-09-15,Transfer,350,350\r\n")
    bank.import_with_files(account, parse_statement(csv), csv, period_id=period)
    entry, = bank.report(period)["entries"]
    candidate = next(c for c in bank.candidates(entry["id"]) if c["id"] == invoice.entity_id)
    bank.match(entry["id"], [("Invoice", invoice.entity_id, "350", candidate["hash"])], entry["token"])
    entry, = bank.report(period)["entries"]
    evidence = office.file_receipt(payment, paid, "Bank evidence")
    bank.annotate(entry["id"], "Same supporting file", evidence, entry["token"])

    def export():
        return create_reconciliation_report(
            period, tmp_path, snapshot=bank.reconciliation_snapshot, download=office.download_file,
            document_root=lambda: pytest.fail("Desktop folder lookup"),
        )

    report = export()
    html = report.read_text(encoding="utf-8")
    assert html.count("Original CSV</a>") == 2
    assert "Invoice PDF</a>" in html and "Payment document</a>" in html and "Attached bank evidence</a>" in html
    assert {path.read_bytes() for path in (report.parent / "documents").iterdir()} == {
        csv.read_bytes(), payment.read_bytes(), (server_root / INVOICE_PDF).read_bytes(),
    }
    with fitz.open(report.parent / "printable.pdf") as packet:
        assert "".join(page.get_text() for page in packet).count("Bank transfer confirmation") == 1
    assert {("file.download", link), ("file.download", evidence)} <= set(_file_audit(owner))

    stored_csv = bank.report(period)["imports"][0]["csv_link"]
    (server_root / stored_csv).write_bytes(b"Changed original")
    office.delete_file(link)
    entry, = bank.report(period)["entries"]
    bank.annotate(entry["id"], "Legacy path", str(payment), entry["token"])
    repeated = export()
    html = repeated.read_text(encoding="utf-8")
    assert "changed since import" in html and "outside the ERP document folder" in html
    assert "Payment document unavailable" in html
    included, = (repeated.parent / "documents").iterdir()
    assert included.read_bytes() == (server_root / INVOICE_PDF).read_bytes()
    assert repeated != report and report.is_file()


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


def test_server_no_price_packets_are_separate_from_saved_packets_with_order_attachments(
    auth_api_url, server_root, tmp_path,
):
    _owner, shop, office = shop_and_office(auth_api_url)
    set_role_permissions("shop_floor", {"job_traveler", "po_builder", "make_changes"})
    order, job = _job()
    _write_pdf(ensure_purchase_order_folder_by_id(server_root, order.entity_id) / "order.pdf", "Price $100")
    traveler, = shop.generate_traveler(job.entity_id)
    full, = office.generate_traveler_packet(job.entity_id, office.traveler_packet_sources(job.entity_id).documents)
    assert "Price $100" in _pdf_text(server_root / full.path)
    _refused(lambda: shop.download_file(full.path, tmp_path / "order.pdf"), 403, "forbidden")

    sources = shop.traveler_packet_sources(job.entity_id)
    assert [item.path for item in sources.documents] == [traveler.path]
    safe, = shop.generate_traveler_packet(job.entity_id, sources.documents)
    copy = tmp_path / "shop.pdf"
    assert shop.download_file(safe.path, copy) == safe.sha256 and "Price $100" not in _pdf_text(copy)
    assert document_store.file_sha256(server_root / full.path) == full.sha256


def test_server_board_documents_check_the_saved_card_and_filter_files_and_warnings(
    auth_api_url, server_root, tmp_path, monkeypatch,
):
    owner, shop, office = shop_and_office(auth_api_url)
    order, job = _job()
    traveler, = shop.generate_traveler(job.entity_id)
    revision = ensure_part_build_folder_by_id(server_root, job.part_build_id)
    drawing = revision / "DRAWINGS" / "print.pdf"
    _write_pdf(drawing, "Shop print")
    wrong = revision.parent / "REV B" / "DRAWINGS"
    wrong.mkdir(parents=True)
    _write_pdf(wrong / "old.pdf", "Another revision")
    po = ensure_purchase_order_folder_by_id(server_root, order.entity_id)
    attachment = po / "private instructions.pdf"
    attachment.write_bytes(drawing.read_bytes())
    (po / "private notes.xlsx").write_bytes(b"damaged workbook")
    card, = RemoteBoardStore(shop).load_state([])[1]
    with pytest.raises(ApiError) as error:
        owner.shop_board_documents(card)
    assert error.value.status == 403
    found = shop.shop_board_documents(card)
    key = drawing.relative_to(server_root).as_posix()
    assert {(item.category, item.path) for item in found.documents} == {
        ("Manufacturing Drawings", key), ("Travelers", traveler.path),
    }
    assert found.warnings and "private" not in str(found) and str(server_root) not in str(found)
    target = tmp_path / "view.pdf"
    assert shop.download_file(key, target) == next(item.sha256 for item in found.documents if item.path == key)
    assert "Shop print" in _pdf_text(target)
    office_files = office.shop_board_documents(card)
    assert {item.path for item in office_files.documents} == {
        key, traveler.path, attachment.relative_to(server_root).as_posix(),
    }
    assert str(server_root) not in str(office_files.warnings)
    stale = replace(card, row=replace(card.row, revision="B", part_build_id=""))
    _refused(lambda: shop.shop_board_documents(stale), 409, "changed")
    missing = replace(card, row=replace(card.row, line_id="missing"))
    _refused(lambda: shop.shop_board_documents(missing), 409, "changed")
    before = set_role_permissions("shop_floor", {"job_traveler", "make_changes"})
    _refused(lambda: shop.shop_board_documents(card), 403, "forbidden")
    set_role_permissions("shop_floor", before)
    PurchaseOrderStore.set_line_closed(card.row.line_id, True)
    _refused(lambda: shop.shop_board_documents(card), 409, "changed")


def test_server_board_documents_follow_a_moved_component_job_and_its_release(auth_api_url, server_root):
    _owner, shop, office = shop_and_office(auth_api_url)
    component = PartBuild(customer="Example", part_number="INSERT", revision="B")
    PartBuildStore.save(component)
    step = OperationLine(op_type="Sub Component", description="Insert")
    assembly = PartBuild(
        customer="Example", part_number="UNIT", revision="A", operation_lines=[step],
        expense_lines=[ExpenseLine(name="Insert", component_build_id=component.entity_id, component_quantity=2,
                                   linked_operation_id=step.entity_id)],
    )
    PartBuildStore.save(assembly)
    blanket = PurchaseOrder(customer="Example", po_number="999", order_type="Blanket")
    blanket.add_line_item("UNIT", "A", 100, "2027-02-15", assembly.entity_id)
    PurchaseOrderStore.save(blanket)
    _write_pdf(ensure_purchase_order_folder_by_id(server_root, blanket.entity_id) / "blanket.pdf", "Parent")
    for name in ("other", "selected"):
        release = PurchaseOrder(customer="Example", po_number="999", order_type="Release",
                                blanket_order_id=blanket.entity_id)
        line = release.add_line_item("UNIT", "A", 5, "2027-02-01", assembly.entity_id)
        PurchaseOrderStore.save(release)
        _write_pdf(ensure_purchase_order_folder_by_id(server_root, release.entity_id) / f"{name}.pdf", name)
    parent, _ = po_review.save_reviewed(
        release.entity_id, line.entity_id,
        reviewed_version=po_review.source_version(release.entity_id, line.entity_id),
    )
    child, = JobStore.children(parent.entity_id)
    _write_pdf(ensure_job_folder_by_id(server_root, parent.entity_id) / "parent.pdf", "Parent traveler")
    folder = ensure_job_folder_by_id(server_root, child.entity_id)
    moved = folder.rename(folder.with_name("Legacy insert job"))
    _write_pdf(moved / "TRAVELER insert.pdf", "Child traveler")
    _write_pdf(moved.parent.parent / "DRAWINGS" / "insert.pdf", "Insert")
    card = next(c for c in RemoteBoardStore(shop).load_state([])[1] if c.row.is_component_job)
    assert card.row.line_id == child.entity_id
    found = office.shop_board_documents(card)
    assert {(item.category, (server_root / item.path).name) for item in found.documents} == {
        ("Manufacturing Drawings", "insert.pdf"), ("Travelers", "TRAVELER insert.pdf"),
        ("PO Attachments", "selected.pdf"), ("PO Attachments", "blanket.pdf"),
    }
    assert {item.category for item in shop.shop_board_documents(card).documents} == {
        "Manufacturing Drawings", "Travelers",
    }


def test_server_crystal_ball_reports_need_the_screen_and_pricing_pairs_are_never_replaced(
    auth_api_url, server_root, tmp_path,
):
    owner, shop, office = shop_and_office(auth_api_url)
    OperationRates().save(60, [OperationRate("Mill", 2)])
    build = PartBuild(customer="Example", part_number="P-1", revision="A", operation_lines=[
        OperationLine(op_type="Mill", description="Mill the profile", total_minutes=5),
    ])
    PartBuildStore.save(build)
    year = date.today().year
    order = PurchaseOrder(po_number="PO-1", customer="Example", date_received=f"{year}-01-02")
    order.add_line_item("P-1", "A", 9, f"{year}-06-01", build.entity_id).unit_price = 12
    PurchaseOrderStore.save(order)

    _refused(lambda: shop.save_pricing_analysis("Example", "P-1", "A", year), 403, "forbidden")
    _refused(lambda: shop.stock_label_files("Example", "P-1", "A", year, 5.0, tmp_path), 403, "forbidden")
    _refused(lambda: office.save_pricing_analysis("Example", "P-1", "A", year, proposed="0"), 400, "invalid")
    _refused(lambda: office.save_pricing_analysis("Example", "P-9", "A", year), 400, "invalid")

    first = sorted(office.save_pricing_analysis("Example", "P-1", "A", year, proposed="19.75"), key=lambda item: item.path)
    second = sorted(office.save_pricing_analysis("Example", "P-1", "A", year), key=lambda item: item.path)
    sidecar, pdf = first
    assert "/PARTS/P-1/REV A/PRICING ANALYSIS/P-1 ANALYSIS (" in pdf.path and sidecar.path == pdf.path[:-4] + ".json"
    saved = json.loads((server_root / sidecar.path).read_text(encoding="utf-8"))
    assert (saved["build_id"], saved["proposed"], saved["year"]) == (build.entity_id, "19.75", year)
    assert "$19.75" in _pdf_text(server_root / pdf.path)
    assert [item.path for item in second] == [sidecar.path[:-5] + "-02.json", pdf.path[:-4] + "-02.pdf"]
    assert json.loads((server_root / second[0].path).read_text(encoding="utf-8"))["proposed"] is None

    png, label = office.stock_label_files("Example", "P-1", "A", year, 5.0, tmp_path)
    assert (png.name, label.name) == (f"Stock Label P-1-A {year} - Example.png", f"Stock Label P-1-A {year} - Example.pdf")
    assert png.read_bytes().startswith(b"\x89PNG") and f"{year} AVG" in _pdf_text(label)
    assert not list(server_root.rglob("Stock Label*")) and not _staging(server_root)
    assert _file_audit(owner) == sorted(("file.generate", item.path) for item in (*first, *second))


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
