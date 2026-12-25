import os
import shutil
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from tkinter import ttk

import fitz
import pytest
from openpyxl import Workbook

from customer_registry.customer_model import Customer
from customer_registry.folders import ensure_invoices_folder, ensure_quotes_folder
from customer_registry.persistence import CustomerStore
from inspection_front_end.modules.excel_storage import (
    Batch, Document, InspectionPlan, InspectionWorkbook, Measurement, create_plan_workbook, create_workbook,
    linked_pdf_paths,
)
from invoicing import document_packet, gui
from invoicing.document_packet import DocumentPart, collect_documents
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from invoicing.packing_labels import default_labels_filename
from job_traveler import po_review
from job_traveler.folders import ensure_job_folder
from job_traveler.job_model import Job
from job_traveler.persistence import JobStore
from master_schedule import gui as schedule_gui
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.folders import ensure_purchase_order_folder
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.document_gathering import DOCUMENT_CATEGORIES, GatheredDocuments
from qms_common.document_store import DocumentStoreError, setup_document_root
from qms_common.pdf_packet import combine_pdfs, unique_pdfs
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote
from quote_builder.report_generator import default_report_filename


def pdf(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), text)
        document.save(path)
    return path


@pytest.fixture
def records(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    selected = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", selected)
    root = setup_document_root(tmp_path / "ERP", database_path=selected)
    customer = Customer(name="Acme", customer_code="ACM")
    CustomerStore.save(customer)
    builds = [PartBuild(customer="Acme", part_number=number, revision="A") for number in ("PART", "OTHER")]
    for build in builds:
        PartBuildStore.save(build)
    folders = [ensure_part_build_folder(root, build) for build in builds]
    order = PurchaseOrder(customer="Acme", po_number="PO-1", date_received="2026-10-08")
    for build in builds:
        order.add_line_item(build.part_number, build.revision, 10, "2026-11-01", build.entity_id)
    PurchaseOrderStore.save(order)
    return SimpleNamespace(root=root, customer=customer, builds=builds, folders=folders, order=order)


def requests(records):
    return [
        DocumentPart(build.part_number, build.revision, line.entity_id, build.entity_id)
        for build, line in zip(records.builds, records.order.line_items)
    ]


def test_saved_packets_find_legacy_output_and_only_this_invoice_across_date_changes(records):
    from invoicing.packet_files import ensure_packet_folder, saved_packets

    invoice = Invoice(customer="Acme", invoice_number="AC-1", date="2025-12-31")
    older = ensure_invoices_folder(records.root, invoice.customer, invoice.date) / "DOCUMENT PACKETS"
    legacy = pdf(older / "AC-1 DOCUMENTS.pdf", "Old standard name")
    pdf(older / "AC-10 DOCUMENTS.pdf", "Different invoice")
    reissued = Invoice(customer="Acme", invoice_number="AC-1", date=invoice.date)
    pdf(ensure_packet_folder(records.root, reissued) / legacy.name, "Same number, different ID")
    folder = ensure_packet_folder(records.root, invoice)
    saved = pdf(folder / legacy.name, "Saved packet")
    second = pdf(folder / "AC-1 DOCUMENTS-02.pdf", "Second packet")
    pdf(folder / ".open-erp-packet-pending.pdf", "Still being written")
    (folder / "notes.txt").write_text("Not a packet")
    os.utime(legacy, (1_700_000_000, 1_700_000_000))
    os.utime(second, ns=(saved.stat().st_atime_ns, saved.stat().st_mtime_ns))
    invoice.date = "2026-01-01"
    assert [path for path, _ in saved_packets(records.root, invoice)] == [second, saved, legacy]
    assert not (older.parent.parent / "2026").exists()


def test_asset_list_and_exact_calibration_certificates_gather_under_one_heading(records):
    from inspection_front_end.modules.asset_report import generate_asset_report
    from qms_common.company_profile import CompanyProfile

    folder = records.folders[0]
    first = pdf(records.root / "400 QUALITY" / "cert-A.pdf", "CALIBRATION A")
    second = pdf(records.root / "400 QUALITY" / "cert-B.pdf", "CALIBRATION B")
    unrelated = pdf(records.root / "400 QUALITY" / "unrelated.pdf", "UNUSED CALIBRATION")
    workbook = folder / "PART INSPECTION PO PO-1 - QTY 10.xlsx"
    batch = InspectionWorkbook(
        plan=InspectionPlan(customer="Acme", part_number="PART", revision="A"),
        batch=Batch(batch_id="batch", po_number=records.order.display_number),
        measurements=[
            Measurement("M1", "batch", "P1", 1, result="PASS", gauge_equipment="A",
                        equipment_name="Gauge A", calibration_certificate_number="CERT-A",
                        calibration_certificate_path=first.relative_to(records.root).as_posix()),
            Measurement("M2", "batch", "P2", 1, result="PASS", gauge_equipment="A",
                        equipment_name="Gauge A", calibration_certificate_number="CERT-A",
                        calibration_certificate_path=first.relative_to(records.root).as_posix()),
            Measurement("M3", "batch", "P1", 2, result="PASS", gauge_equipment="B",
                        equipment_name="Gauge B", calibration_certificate_number="CERT-B",
                        calibration_certificate_path=second.relative_to(records.root).as_posix()),
        ],
    )
    create_workbook(workbook, batch)
    report = generate_asset_report(workbook, company=CompanyProfile())
    other_workbook = folder / "PART INSPECTION PO OTHER - QTY 10.xlsx"
    batch.batch.po_number = "OTHER"
    batch.measurements = [Measurement("M1", "batch", "P1", 1, result="PASS", gauge_equipment="OTHER",
                                    calibration_certificate_path=unrelated.relative_to(records.root).as_posix())]
    create_workbook(other_workbook, batch)
    other_report = generate_asset_report(other_workbook, company=CompanyProfile())
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert set(gathered.paths) == {first, second, report}
    assert len(gathered.unique_documents()) == 3
    assert not gathered.warnings
    assert all(gathered.categories[path.resolve()] == "Calibration Records" for path in gathered.paths)
    assert unrelated not in gathered.paths and other_report not in gathered.paths
    second.unlink()
    report.unlink()
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert gathered.paths == [first]
    assert any("Missing calibration certificate" in warning for warning in gathered.warnings)
    assert any("No saved asset list" in warning for warning in gathered.warnings)


def test_gathers_all_revision_pdfs_legacy_links_jobs_and_exact_quotes(records):
    folder = records.folders[0]
    drawing = pdf(folder / "DRAWINGS" / "drawing.PDF", "DRAWING")
    flat = pdf(folder / "inspection report.pdf", "FLAT")
    legacy = pdf(folder / "JOBS" / "OLD PO" / "inspection.pdf", "LEGACY")
    cert = pdf(records.root / "200 MATERIAL CERTS" / "2026" / "cert.pdf", "CERT")
    workbook = folder / "JOBS" / "OLD PO" / "inspection.xlsx"
    create_workbook(workbook, InspectionWorkbook(
        plan=InspectionPlan(part_number="PART", revision="A", inspection_pdf=str(drawing)),
        batch=Batch(batch_id="batch"),
        documents=[Document(
            "certificate", "batch", "material_cert", cert.name,
            Path(os.path.relpath(cert, workbook.parent)).as_posix(),
        )],
    ))
    assert set(linked_pdf_paths(workbook)) == {drawing, cert}
    job = Job(
        purchase_order_id=records.order.entity_id,
        purchase_order_line_item_id=records.order.line_items[0].entity_id,
        part_build_id=records.builds[0].entity_id,
        customer="Acme", part_number="PART", revision="A",
        po_number="PO-1", quantity=10, due_date="2026-11-01",
    )
    JobStore.save(job)
    job_folder = ensure_job_folder(records.root, job)
    traveler = pdf(job_folder / "traveler.pdf", "TRAVELER")
    po_folder = ensure_purchase_order_folder(records.root, records.order)
    po_pdf = pdf(po_folder / "order.pdf", "ORDER")
    attachment = pdf(po_folder / "attachments" / "instructions.pdf", "INSTRUCTIONS")
    unrelated_release = pdf(po_folder / "RELEASE 2026-12-01" / "other.pdf", "OTHER RELEASE")
    unrelated_part = pdf(records.folders[1] / "other.pdf", "OTHER PART")
    wrong_rev = pdf(folder.parent / "REV B" / "report.pdf", "WRONG REV")
    (folder / "PROGRAMS" / "program.nc").write_text("G0")
    pdf(folder / "~$temporary.pdf", "TEMP")
    pdf(folder / ".open-erp-packet-pending.pdf", "PARTIAL PACKET")
    quote = Quote(customer="Acme", part_number="PART", revision="A", quote_number="Q-1")
    QuoteStore.save(quote)
    quote_folder = ensure_quotes_folder(records.root, "Acme", 2026)
    quote_pdf = pdf(quote_folder / default_report_filename(quote), "QUOTE")
    unrelated_quote = pdf(quote_folder / "QUOTE Q-2.pdf", "OTHER QUOTE")
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert set(gathered.paths) == {drawing, flat, legacy, cert, traveler, po_pdf, attachment, quote_pdf}
    assert not gathered.warnings
    assert not {unrelated_part, wrong_rev, unrelated_release, unrelated_quote} & set(gathered.paths)


def test_gathers_component_job_folder_when_requested_by_component_job_id(records):
    component = PartBuild(customer="Acme", part_number="COMP-1", revision="B")
    PartBuildStore.save(component)
    assembly = records.builds[0]
    component_step = OperationLine(op_type="Sub Component", description="Install component")
    assembly.operation_lines.append(component_step)
    assembly.expense_lines.append(ExpenseLine(
        name="Component", component_build_id=component.entity_id, component_quantity=1,
        linked_operation_id=component_step.entity_id,
    ))
    PartBuildStore.save(assembly)
    line = records.order.line_items[0]
    root_job, _traveler = po_review.save_reviewed(
        records.order.entity_id, line.entity_id,
        reviewed_version=po_review.source_version(records.order.entity_id, line.entity_id),
    )
    component_job = JobStore.children(root_job.entity_id)[0]
    component_pdf = pdf(
        ensure_job_folder(records.root, component_job) / "component traveler.pdf", "COMPONENT TRAVELER",
    )

    gathered = collect_documents(
        records.root, "Acme",
        [DocumentPart(component.part_number, component.revision, component_job.entity_id, component.entity_id)],
        records.order.entity_id,
    )

    assert component_pdf in gathered.paths
    assert gathered.categories[component_pdf.resolve()] == "Travelers"


def test_two_invoice_parts_shared_certificate_and_identical_copies_are_unique(records):
    cert = pdf(records.root / "200 MATERIAL CERTS" / "cert.pdf", "CERT")
    for index, folder in enumerate(records.folders):
        drawing = pdf(folder / "DRAWINGS" / "drawing.pdf", f"DRAWING {index}")
        workbook = folder / "job.xlsx"
        create_workbook(workbook, InspectionWorkbook(
            plan=InspectionPlan(part_number=records.builds[index].part_number, inspection_pdf=str(drawing)),
            batch=Batch(batch_id=str(index)),
            documents=[Document(
                "cert", str(index), "material_cert", cert.name,
                Path(os.path.relpath(cert, folder)).as_posix(),
            )],
        ))
        shutil.copyfile(cert, folder / "certificate copy.pdf")
    gathered = collect_documents(records.root, "Acme", requests(records) * 2, records.order.entity_id)
    unique = unique_pdfs(gathered.paths)
    assert len(unique) == 3
    assert sorted(len(document.copies) for document in unique) == [1, 1, 3]
    assert not gathered.warnings


def test_existing_moved_folder_and_no_build_id_resolve_exact_customer(records):
    old = records.folders[0]
    drawing = pdf(old / "drawing.pdf", "DRAWING")
    moved = old.with_name("Moved revision")
    old.rename(moved)
    gathered = collect_documents(records.root, "Acme", [DocumentPart("PART", "A")])
    assert gathered.paths == [moved / drawing.name]
    assert not old.exists()
    foreign = PartBuild(customer="Other customer", part_number="PART", revision="B")
    PartBuildStore.save(foreign)
    gathered = collect_documents(records.root, "Acme", [DocumentPart("PART", "B")])
    assert not gathered.paths
    assert "REV B" in gathered.warnings[0]


def test_missing_link_and_corrupt_workbook_are_visible(records):
    folder = records.folders[0]
    missing = folder / "missing.pdf"
    create_plan_workbook(folder / "plan.xlsx", InspectionPlan(inspection_pdf=str(missing)))
    (folder / "broken.xlsx").write_bytes(b"broken")
    unrelated = Workbook()
    unrelated.save(folder / "notes.xlsx")
    gathered = collect_documents(records.root, "Acme", requests(records)[:1])
    assert not gathered.paths
    assert len(gathered.warnings) == 2
    assert any("missing.pdf" in warning for warning in gathered.warnings)
    assert any("broken.xlsx" in warning for warning in gathered.warnings)


def test_linked_pdf_outside_erp_folder_is_excluded_and_reported(records, tmp_path):
    folder = records.folders[0]
    saved = pdf(folder / "drawing.pdf", "SAVED DRAWING")
    temporary = pdf(tmp_path / "open-erp-traveler-temp" / "traveler.pdf", "TEMP TRAVELER")
    workbook = folder / "linked.xlsx"
    create_workbook(workbook, InspectionWorkbook(
        plan=InspectionPlan(part_number="PART", revision="A", inspection_pdf=str(saved)),
        batch=Batch(batch_id="batch"),
        documents=[Document("temp", "batch", "other", temporary.name, str(temporary))],
    ))
    gathered = collect_documents(records.root, "Acme", requests(records)[:1])
    assert saved in gathered.paths
    assert temporary not in gathered.paths
    assert any("outside the ERP document folder" in warning and str(temporary) in warning
               for warning in gathered.warnings)
    assert temporary.is_file()


@pytest.mark.parametrize("legacy", [False, True])
def test_packet_adapter_reads_legacy_and_current_recorded_calibration_events(records, legacy):
    from inspection_front_end.modules.asset_report import default_asset_report_path
    from openpyxl import load_workbook

    folder = records.folders[0]
    certificate = pdf(records.root / "400 QUALITY" / "recorded.pdf", "RECORDED EVENT")
    newer = pdf(records.root / "400 QUALITY" / "newer.pdf", "DO NOT SUBSTITUTE")
    with database.open_connection() as connection:
        connection.execute("CREATE TABLE calibration_events (id TEXT PRIMARY KEY, certificate_path TEXT)")
        connection.executemany(
            "INSERT INTO calibration_events VALUES (?, ?)",
            [("recorded", certificate.relative_to(records.root).as_posix()),
             ("newer", newer.relative_to(records.root).as_posix())],
        )
    batch = InspectionWorkbook(
        plan=InspectionPlan(part_number="PART", revision="A"),
        batch=Batch(batch_id="batch", part_number="PART", revision="A", po_number="PO-1", expected_quantity=10),
        measurements=[Measurement(
            "M1", "batch", "P1", 1, result="PASS", gauge_equipment="GAUGE",
            calibration_event_id="recorded",
        )],
    )
    workbook = folder / "legacy-batch.xlsx"
    create_workbook(workbook, batch)
    if legacy:
        saved = load_workbook(workbook)
        sheet = saved["Measurements"]
        sheet.delete_rows(1, sheet.max_row)
        sheet.append([
            "Measurement ID", "Batch ID", "Part ID", "Balloon", "Measurement Type",
            "Raw Measurement", "Final Measurement", "Nominal", "Plus Tol", "Minus Tol",
            "Lower Limit", "Upper Limit", "Result", "Inspector", "Measured At",
            "Gauge / Equipment", "Comments", "Calibration Event ID",
        ])
        sheet.append(["M1", "batch", "P1", 1, "direct", 1, 1, 1, 0, 0, 1, 1,
                      "PASS", "", "", "GAUGE", "", "recorded"])
        saved.save(workbook)
        saved.close()
    asset_list = pdf(default_asset_report_path(workbook, batch), "BATCH ASSET LIST")
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert set(gathered.paths) == {certificate, asset_list}
    assert not gathered.warnings
    assert all(gathered.categories[path.resolve()] == "Calibration Records" for path in gathered.paths)


@pytest.mark.parametrize("damage", ["sheet", "batch", "measurement"])
def test_packet_keeps_read_links_and_warns_on_invalid_batch(records, damage):
    from openpyxl import load_workbook

    folder = records.folders[0]
    drawing = pdf(folder / "DRAWINGS" / "linked.pdf", "DRAWING")
    workbook = folder / "damaged.xlsx"
    create_workbook(workbook, InspectionWorkbook(
        plan=InspectionPlan(part_number="PART", revision="A", inspection_pdf=str(drawing)),
        batch=Batch(batch_id="batch"),
        measurements=[Measurement("M1", "batch", "P1", 1, result="PASS")],
    ))
    saved = load_workbook(workbook)
    if damage == "sheet":
        del saved["Parts"]
    elif damage == "batch":
        saved["Batch"].cell(2, 5).value = "not an integer"
    else:
        saved["Measurements"].cell(2, 4).value = "not a balloon"
    saved.save(workbook)
    saved.close()
    gathered = collect_documents(records.root, "Acme", requests(records)[:1])
    assert drawing in gathered.paths
    assert len(gathered.warnings) == 1
    assert "Could not read attachments in" in gathered.warnings[0]


def test_packet_warns_about_stale_full_report_and_asset_list(records):
    from inspection_front_end.modules.asset_report import default_asset_report_path
    from inspection_front_end.modules.report_generator import default_report_path

    workbook = records.folders[0] / "PART INSPECTION PO PO-1 - QTY 10.xlsx"
    batch = InspectionWorkbook(
        plan=InspectionPlan(part_number="PART", revision="A"),
        batch=Batch(batch_id="batch", po_number="PO-1"),
        measurements=[Measurement("M1", "batch", "P1", 1, result="PASS", gauge_equipment="NO-CERT")],
    )
    create_workbook(workbook, batch)
    full = default_report_path(workbook, batch)
    with fitz.open() as document:
        document.new_page()
        document.set_metadata({"subject": "Open ERP full inspection report"})
        document.save(full)
    asset_list = pdf(default_asset_report_path(workbook, batch), "ASSET LIST")
    changed = max(full.stat().st_mtime_ns, asset_list.stat().st_mtime_ns) + 1_000_000_000
    os.utime(workbook, ns=(changed, changed))
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert {full, asset_list} <= set(gathered.paths)
    assert gathered.warnings == [
        f"Inspection report may be out of date for {workbook.name}. Regenerate it from Quality Builder > Results.",
        f"Asset list may be out of date for {workbook.name}. Regenerate it from Quality Builder > Results.",
        f"No calibration certificate PDF recorded for asset NO-CERT when the measurements were saved in "
        f"{workbook.name}. Check its calibration record in Metrology Library.",
    ]


def test_rejects_wrong_revision_build_and_empty_parts(records):
    with pytest.raises(DocumentStoreError, match="does not match"):
        collect_documents(records.root, "Acme", [DocumentPart("PART", "B", part_build_id=records.builds[0].entity_id)])
    with pytest.raises(DocumentStoreError, match="at least one"):
        collect_documents(records.root, "Acme", [])


def test_release_includes_parent_po_but_not_other_release_documents(records):
    blanket = records.order
    blanket.order_type = "Blanket"
    PurchaseOrderStore.save(blanket)
    parent_folder = ensure_purchase_order_folder(records.root, blanket)
    original_po = pdf(parent_folder / "original PO.pdf", "ORIGINAL PO")
    releases = []
    for due in ("2026-10-20", "2026-10-25"):
        release = PurchaseOrder(
            customer="Acme", po_number=blanket.po_number, date_received="2026-10-08",
            order_type="Release", blanket_order_id=blanket.entity_id,
        )
        release.add_line_item("PART", "A", 3, due, records.builds[0].entity_id)
        PurchaseOrderStore.save(release)
        releases.append(release)
    release_folders = [ensure_purchase_order_folder(records.root, release) for release in releases]
    selected = pdf(release_folders[0] / "release.pdf", "SELECTED RELEASE")
    other = pdf(release_folders[1] / "release.pdf", "OTHER RELEASE")
    moved_other = release_folders[1].with_name("Renamed release")
    release_folders[1].rename(moved_other)
    gathered = collect_documents(
        records.root, "Acme",
        [DocumentPart("PART", "A", releases[0].line_items[0].entity_id, records.builds[0].entity_id)],
        releases[0].entity_id,
    )
    assert set(gathered.paths) == {original_po, selected}
    assert not gathered.warnings
    assert moved_other / other.name not in gathered.paths


def test_invoice_gather_separates_selected_other_and_unmatched_po_documents(records):
    part_folder = records.folders[0]
    drawing = pdf(part_folder / "DRAWINGS" / "drawing.pdf", "SHARED DRAWING")
    selected_job = Job(
        purchase_order_id=records.order.entity_id,
        purchase_order_line_item_id=records.order.line_items[0].entity_id,
        part_build_id=records.builds[0].entity_id,
        part_number="PART", revision="A", quantity=5, due_date="2026-11-01", customer="Acme",
        po_number="PO-1",
    )
    JobStore.save(selected_job)
    selected_folder = ensure_job_folder(records.root, selected_job)
    selected_traveler = pdf(selected_folder / "TRAVELER PART.pdf", "SELECTED TRAVELER")
    selected_report = pdf(selected_folder / "PART INSPECTION REPORT PO PO-1.pdf", "SELECTED REPORT")
    renamed_folder = selected_folder.with_name("Moved selected job")
    selected_folder.rename(renamed_folder)
    selected_traveler = renamed_folder / selected_traveler.name
    selected_report = renamed_folder / selected_report.name

    other_order = PurchaseOrder(customer="Acme", po_number="PO-2")
    other_order.add_line_item("PART", "A", 5, "2026-11-10", records.builds[0].entity_id)
    PurchaseOrderStore.save(other_order)
    other_job = Job(
        purchase_order_id=other_order.entity_id,
        purchase_order_line_item_id=other_order.line_items[0].entity_id,
        part_build_id=records.builds[0].entity_id,
        part_number="PART", revision="A", quantity=5, due_date="2026-11-10", customer="Acme",
        po_number="PO-2",
    )
    JobStore.save(other_job)
    other_folder = ensure_job_folder(records.root, other_job)
    other_traveler = pdf(other_folder / "TRAVELER PART.pdf", "OTHER TRAVELER")
    other_report = pdf(part_folder / "PART INSPECTION SUMMARY REPORT PO PO-2.pdf", "OTHER REPORT")
    other_certificate = pdf(records.root / "200 MATERIAL CERTS" / "po-2-certificate.pdf", "OTHER CERT")
    create_workbook(other_folder / "inspection.xlsx", InspectionWorkbook(
        plan=InspectionPlan(part_number="PART", revision="A"),
        batch=Batch(batch_id="other-batch", part_number="PART", revision="A", po_number="PO-2"),
        measurements=[Measurement("M1", "other-batch", "P1", 1, result="PASS")],
        documents=[Document(
            "certificate", "other-batch", "material_cert", other_certificate.name,
            Path(os.path.relpath(other_certificate, other_folder)).as_posix(),
        )],
    ))
    unmatched_report = pdf(part_folder / "legacy inspection report.pdf", "UNMATCHED REPORT")

    gathered = collect_documents(
        records.root, "Acme", [DocumentPart("PART", "A", records.order.line_items[0].entity_id,
                                             records.builds[0].entity_id)],
        records.order.entity_id,
    )
    assert {drawing, selected_traveler, selected_report, other_traveler, other_report, unmatched_report} <= set(
        gathered.paths
    )
    assert other_certificate not in gathered.paths
    assert not {drawing, selected_traveler, selected_report} & gathered.initially_excluded_paths
    assert {other_traveler, other_report, unmatched_report} <= gathered.initially_excluded_paths
    assert gathered.categories[other_traveler.resolve()] == "Other PO Documents - PO-2"
    assert gathered.categories[other_report.resolve()] == "Other PO Documents - PO-2"
    assert gathered.categories[unmatched_report.resolve()] == "Other PO Documents - Unmatched PO"
    assert gathered.categories[drawing.resolve()] == "Manufacturing Drawings"
    assert gathered.categories[selected_traveler.resolve()] == "Travelers"


def test_unavailable_document_root_shows_error(tk_root, monkeypatch):
    errors = []

    def unavailable():
        raise DocumentStoreError("The shared drive is unavailable.")

    monkeypatch.setattr(document_packet, "current_document_root", unavailable)
    monkeypatch.setattr(document_packet.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    document_packet.gather_documents(tk_root, "Acme", [DocumentPart("PART", "A")])
    assert "shared drive" in errors[0][1]


@pytest.fixture
def tk_root(records):
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


@pytest.mark.parametrize("saved_report", [True, False])
@pytest.mark.parametrize("saved_labels", [True, False])
def test_gather_uses_existing_invoice_or_omits_it(
    records, tk_root, monkeypatch, tmp_path, saved_report, saved_labels,
):
    pdf(records.folders[0] / "drawing.pdf", "DRAWING")
    invoice = Invoice(customer="Acme", invoice_number="ACM-1", purchase_order_id=records.order.entity_id)
    invoice.add_line_item(records.order.line_items[0].entity_id, "PART", "A", 5, 12)
    invoice_path = ensure_invoices_folder(records.root, "Acme", invoice.date) / "INVOICE ACM-1.pdf"
    if saved_report:
        pdf(invoice_path, "SAVED INVOICE")
    labels_path = invoice_path.parent / "PACKING LABELS ACM-1.pdf"
    if saved_labels:
        pdf(labels_path, "SAVED PACKING LABELS")
    gathered_paths = []
    output = tmp_path / "packet.pdf"

    class Dialog:
        def __init__(self, parent, documents, **kwargs):
            self.documents = documents
            gathered_paths.extend(document.path for document in documents)
            assert parent is tk_root
            assert kwargs["initialdir"] == invoice_path.parent / "DOCUMENT PACKETS"
            assert "ACM-1" in kwargs["filename"]
            assert kwargs["categories"].get(invoice_path) == ("Invoice" if saved_report else None)
            assert kwargs["categories"].get(labels_path) == ("Packing Slips" if saved_labels else None)

        def show(self):
            combine_pdfs(self.documents, output)

    monkeypatch.setattr(document_packet, "PdfPacketDialog", Dialog)
    document_packet.gather_documents(
        tk_root, "Acme", requests(records)[:1], purchase_order_id=records.order.entity_id,
        invoices=[invoice], label=invoice.invoice_number,
    )
    assert (invoice_path in gathered_paths) == saved_report
    assert invoice_path.exists() == saved_report
    assert (labels_path in gathered_paths) == saved_labels
    assert labels_path.exists() == saved_labels
    assert InvoiceStore.load(invoice.entity_id) is None
    with fitz.open(output) as document:
        assert document.page_count == 1 + int(saved_report) + int(saved_labels)
        if saved_report:
            assert "SAVED INVOICE" in document[-1].get_text()
        if saved_labels:
            assert "SAVED PACKING LABELS" in document[-2 if saved_report else -1].get_text()


def test_generated_packing_label_with_repeated_spaces_is_gathered(records, tk_root, monkeypatch):
    from qms_common import generated_files

    invoice = Invoice(customer="Acme", invoice_number="ACM  1", purchase_order_id=records.order.entity_id)
    invoice.add_line_item(records.order.line_items[0].entity_id, "PART", "A", 5, 12)
    label = ensure_invoices_folder(records.root, "Acme", invoice.date) / default_labels_filename(invoice)
    target = generated_files.generated_destination(
        tk_root, "Packing Labels", lambda root: label.parent,
        Path(default_labels_filename(invoice)).with_suffix(".png").name,
        extension=".png", filetypes=[("PNG", "*.png")],
    )
    assert target is not None
    assert target[0].with_suffix(".pdf") == label
    pdf(label, "SAVED PACKING LABELS")
    gathered_paths = []

    class Dialog:
        def __init__(self, _parent, documents, **_kwargs):
            gathered_paths.extend(document.path for document in documents)

        def show(self):
            pass

    monkeypatch.setattr(document_packet, "PdfPacketDialog", Dialog)
    document_packet.gather_documents(
        tk_root, "Acme", requests(records)[:1], purchase_order_id=records.order.entity_id,
        invoices=[invoice], label=invoice.invoice_number,
    )
    assert label in gathered_paths


def test_full_report_combines_assets_and_certificates_and_gather_offers_both_levels(records):
    from inspection_front_end.modules.asset_report import generate_asset_report
    from inspection_front_end.modules.report_generator import (
        generate_report, generate_summary_report, is_full_report,
    )
    from qms_common.company_profile import CompanyProfile

    folder = records.folders[0]
    first = pdf(records.root / "400 QUALITY" / "cert-A.pdf", "CALIBRATION A")
    second = pdf(records.root / "400 QUALITY" / "cert-B.pdf", "CALIBRATION B")
    workbook = folder / "PART INSPECTION PO PO-1 - QTY 10.xlsx"
    linked = {"A": first.relative_to(records.root).as_posix(), "B": second.relative_to(records.root).as_posix()}
    create_workbook(workbook, InspectionWorkbook(
        plan=InspectionPlan(customer="Acme", part_number="PART", revision="A"),
        batch=Batch(batch_id="batch", po_number=records.order.display_number),
        measurements=[
            Measurement(f"M{index}", "batch", part, balloon, result="PASS", gauge_equipment=tag,
                        equipment_name=f"Gauge {tag}", calibration_certificate_number=f"CERT-{tag}",
                        calibration_certificate_path=linked.get(tag, ""))
            for index, (part, balloon, tag) in enumerate(
                [("P1", 1, "A"), ("P2", 1, "A"), ("P1", 2, "B"), ("P1", 3, "C")], start=1)
        ],
    ))
    asset_list = generate_asset_report(workbook, company=CompanyProfile())
    warnings = []
    full = generate_report(workbook, company=CompanyProfile(), warnings=warnings)
    summary = generate_summary_report(workbook, company=CompanyProfile())
    assert full.name == "PART INSPECTION REPORT PO PO-1 - QTY 10.pdf"
    assert summary.name == "PART INSPECTION SUMMARY REPORT PO PO-1 - QTY 10.pdf"
    assert warnings == ["No calibration certificate PDF is on file for asset C."]
    assert not list(folder.glob(".open-erp-report-*"))
    with fitz.open(full) as document:
        pages = [page.get_text() for page in document]
        text = "".join(pages)
        assert "PART ID: P1" in text and "BATCH ASSET LIST" in text
        assert "No calibration certificate PDF is on file for asset C." in text
        assert "CALIBRATION A" in pages[-2] and "CALIBRATION B" in pages[-1]
        assert text.count("CALIBRATION A") == 1
    with fitz.open(summary) as document:
        text = "".join(page.get_text() for page in document)
        assert "INSPECTION REPORT" in text and "PART ID:" not in text
        assert "BATCH ASSET LIST" not in text and "CALIBRATION A" not in text
    assert is_full_report(full) and not is_full_report(summary) and not is_full_report(asset_list)

    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert {full, summary, asset_list, first, second} <= set(gathered.paths)
    assert gathered.categories[full] == gathered.categories[summary] == "Inspection Reports"
    assert gathered.warnings == [
        "No calibration certificate PDF recorded for asset C when the measurements were saved in "
        "PART INSPECTION PO PO-1 - QTY 10.xlsx. Check its calibration record in Metrology Library."
    ]
    asset_list.unlink()
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert {full, summary, first, second} <= set(gathered.paths)
    assert not any("No saved asset list" in warning for warning in gathered.warnings)

    pdf(full, "OLD SINGLE REPORT")
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert any("No saved asset list" in warning for warning in gathered.warnings)


def test_document_categories_and_working_files(records):
    folder = records.folders[0]
    paths = {
        "Manufacturing Drawings": pdf(folder / "DRAWINGS" / "part.pdf", "MANUFACTURING"),
        "Unmatched Traveler": pdf(folder / "JOBS" / "TRAVELER PART.pdf", "TRAVELER"),
        "Inspection Drawings": pdf(folder / "PART BALLOONED-02.pdf", "BALLOONED"),
        "Unmatched Inspection Report": pdf(folder / "PART INSPECTION REPORT.pdf", "REPORT"),
        "Material Certificates": pdf(records.root / "200 MATERIAL CERTS" / "cert.pdf", "CERT"),
        "Other Documents": pdf(folder / "notes.pdf", "NOTES"),
    }
    categories = {
        "Unmatched Traveler": "Other PO Documents - Unmatched PO",
        "Unmatched Inspection Report": "Other PO Documents - Unmatched PO",
    }
    order_folder = ensure_purchase_order_folder(records.root, records.order)
    paths["PO Attachments"] = pdf(order_folder / "order.pdf", "ORDER")
    temporary = [
        pdf(folder / "~working.pdf", "WORKING"),
        pdf(folder / ".open-erp-packet-pending.pdf", "PACKET"),
        pdf(folder / "TEMP" / "working.pdf", "TEMP"),
    ]
    create_plan_workbook(folder / "plan.xlsx", InspectionPlan(inspection_pdf=str(paths["Material Certificates"])))
    gathered = collect_documents(records.root, "Acme", requests(records)[:1], records.order.entity_id)
    assert not gathered.warnings
    assert not set(temporary) & set(gathered.paths)
    for label, path in paths.items():
        assert path in gathered.paths
        assert gathered.categories[path] == categories.get(label, label)
    assert set(paths[label] for label in categories) <= gathered.initially_excluded_paths
    documents = gathered.unique_documents()
    document_categories = [gathered.categories[document.path] for document in documents]
    assert set(document_categories) == {categories.get(label, label) for label in paths}
    category_order = [
        DOCUMENT_CATEGORIES.index(
            "Other PO Documents" if category.startswith("Other PO Documents") else category
        )
        for category in document_categories
    ]
    assert category_order == sorted(category_order)


def test_identical_drawing_copies_use_first_category_not_scan_order(tmp_path):
    manufacturing = pdf(tmp_path / "drawing.pdf", "SAME DRAWING")
    inspection = tmp_path / "BALLOONED.pdf"
    shutil.copyfile(manufacturing, inspection)
    gathered = GatheredDocuments(
        [inspection, manufacturing], [],
        {inspection: "Inspection Drawings", manufacturing: "Manufacturing Drawings"},
    )
    documents = gathered.unique_documents()
    assert len(documents) == 1
    assert documents[0].path == manufacturing
    assert documents[0].copies == (manufacturing, inspection)


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def test_invoice_button_passes_only_its_parts_to_shared_workflow(records, tk_root, monkeypatch):
    frame = gui.InvoicingFrame(tk_root)
    frame.invoice = Invoice(customer="Acme", purchase_order_id=records.order.entity_id, invoice_number="ACM-1")
    for line in records.order.line_items:
        frame.invoice.add_line_item(line.entity_id, line.part_number, line.revision, 5, 12)
    frame._write_header_from_invoice()
    calls = []
    monkeypatch.setattr(gui, "gather_documents", lambda *args, **kwargs: calls.append((args, kwargs)))
    next(widget for widget in widgets(frame)
         if isinstance(widget, ttk.Button) and widget.cget("text") == "Gather Documents...").invoke()
    args, kwargs = calls[0]
    assert args == (frame, "Acme", requests(records))
    assert kwargs["purchase_order_id"] == records.order.entity_id
    assert kwargs["invoices"] == [frame.invoice]
    frame.destroy()


def test_master_schedule_context_menu_uses_same_workflow(records, tk_root, monkeypatch):
    invoice = Invoice(customer="Acme", purchase_order_id=records.order.entity_id, invoice_number="ACM-1")
    line = records.order.line_items[0]
    invoice.add_line_item(line.entity_id, "PART", "A", 5, 12)
    InvoiceStore.save(invoice)
    frame = schedule_gui.MasterScheduleFrame(tk_root)
    row = ScheduleRow(
        line.entity_id, records.order.entity_id, "PO-1", "Acme", "PART", "A", 10, "2026-11-01",
        invoices=[InvoiceRef(invoice.entity_id, "ACM-1", invoice.date, "NET30", "", 5, 12)],
    )
    monkeypatch.setattr(frame, "_selected_row", lambda: row)
    calls, commands = [], {}
    monkeypatch.setattr(schedule_gui, "gather_documents", lambda *args, **kwargs: calls.append((args, kwargs)))

    class Menu:
        def __init__(self, *args, **kwargs):
            pass

        def add_command(self, *, label, command, state):
            commands[label] = command

        def add_separator(self):
            pass

        def tk_popup(self, *args):
            commands["Gather Documents..."]()

        def grab_release(self):
            pass

    monkeypatch.setattr(schedule_gui.tk, "Menu", Menu)
    monkeypatch.setattr(frame.tree, "identify_row", lambda _: line.entity_id)
    frame._show_context_menu(SimpleNamespace(y=1, x_root=0, y_root=0))
    args, kwargs = calls[0]
    assert args == (frame, "Acme", requests(records)[:1])
    assert kwargs["purchase_order_id"] == records.order.entity_id
    assert [item.entity_id for item in kwargs["invoices"]] == [invoice.entity_id]
    frame.destroy()
