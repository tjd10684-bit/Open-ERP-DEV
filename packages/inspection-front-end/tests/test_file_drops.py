import tkinter as tk
from pathlib import Path

import pytest

from inspection_front_end.app import build_content
from inspection_front_end.gui.job_info import JobInfoFrame
from inspection_front_end.gui.plan_setup import PlanSetupFrame


@pytest.fixture
def tabs(tmp_path, monkeypatch):
    from qms_common import database as suite_database
    from qms_common.database import create_database_file

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    root = tk.Tk()
    root.withdraw()
    notebook = build_content(root)
    frames = [notebook.nametowidget(tab) for tab in notebook.tabs()]
    plan = next(frame for frame in frames if isinstance(frame, PlanSetupFrame))
    job = next(frame for frame in frames if isinstance(frame, JobInfoFrame))
    yield plan, job
    root.destroy()


def test_dropping_on_plan_tab_sets_pdf_or_loads_plan(tabs, tmp_path, monkeypatch):
    plan, _job = tabs
    pdf = tmp_path / "Drawing.pdf"
    pdf.write_bytes(b"%PDF")
    workbook = tmp_path / "inspection_plan_A.xlsx"
    workbook.write_bytes(b"xlsx")
    loaded = []
    monkeypatch.setattr(plan, "load_plan", loaded.append)

    plan.handle_dropped_files([pdf])
    plan.handle_dropped_files([workbook])

    assert plan.pdf_var.get() == str(pdf)
    assert plan.pdf_source_path == pdf
    assert loaded == [workbook]


def test_dropping_on_job_tab_sets_certificate_or_loads_job(tabs, tmp_path, monkeypatch):
    _plan, job = tabs
    cert = tmp_path / "Heat 1234.pdf"
    cert.write_bytes(b"%PDF")
    workbook = tmp_path / "PART INSPECTION PO 1 - QTY 5.xlsx"
    workbook.write_bytes(b"xlsx")
    loaded = []
    monkeypatch.setattr(job, "load_job", loaded.append)

    job.handle_dropped_files([cert])
    job.handle_dropped_files([workbook])

    assert job.cert_path_var.get() == str(cert)
    assert job.cert_source_path == cert
    assert loaded == [workbook]


def test_unsupported_drop_on_plan_tab_warns(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import plan_setup

    plan, _job = tabs
    other = tmp_path / "notes.txt"
    other.write_text("x", encoding="utf-8")
    warnings = []
    monkeypatch.setattr(plan_setup.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args[1]))

    plan.handle_dropped_files([other])

    assert warnings and ".pdf" in warnings[0]
    assert plan.pdf_var.get() == ""


def test_saving_dropped_pdf_files_it_and_jobs_use_the_same_portable_attachment(tabs, tmp_path, monkeypatch):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from inspection_front_end.gui import plan_setup
    from inspection_front_end.modules.excel_storage import load_plan_workbook, load_workbook_data
    from openpyxl import load_workbook
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    document_store.setup_document_root(tmp_path / "ERP")
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)
    plan, job = tabs
    plan.customer_var.set("Acme")
    plan.part_number_var.set("P-1")
    plan.revision_var.set("A")
    source = tmp_path / "Downloads" / "drawing.pdf"
    source.parent.mkdir()
    source.write_bytes(b"PDF")
    plan.handle_dropped_files([source])
    folder = plan_setup.inspection_plan_folder("Acme", "P-1", "A")
    monkeypatch.setattr(plan_setup.filedialog, "askdirectory", lambda **kwargs: str(folder))
    monkeypatch.setattr(plan_setup.messagebox, "showinfo", lambda *a, **k: None)
    errors = []
    monkeypatch.setattr(plan_setup.messagebox, "showerror", lambda *a, **k: errors.append(a))
    plan.save_plan()
    stored = folder / source.name
    assert not errors
    assert stored.read_bytes() == b"PDF"
    assert load_plan_workbook(plan.current_plan_file).inspection_pdf == str(stored)
    assert load_workbook(plan.current_plan_file)["Inspection Plan"]["B7"].value == source.name
    source.unlink()
    job.po_number_var.set("1")
    job.quantity_var.set("2")
    job.create_job()
    assert not errors
    assert job.inspection_frame._inspection_pdf_path() == stored
    job_path = job.current_job_path
    assert job_path.parent == folder
    assert load_workbook(job_path)["Inspection Plan"]["B7"].value == "drawing.pdf"

    unrelated = tmp_path / "previous.pdf"
    unrelated.write_bytes(b"previous PDF")
    plan.pdf_field.set_path(unrelated)
    job.load_job(job_path)
    assert plan.pdf_source_path == stored
    assert plan.pdf_var.get() == str(stored)
    opened = []
    monkeypatch.setattr(plan_setup.os, "startfile", opened.append)
    plan.open_inspection_pdf()
    assert opened == [str(stored)]
    plan.pdf_var.set(str(unrelated))
    plan.open_inspection_pdf()
    assert opened[-1] == str(unrelated)

    replacement = tmp_path / "replacement.pdf"
    replacement.write_bytes(b"replacement")
    plan.handle_dropped_files([replacement])
    job.save_job()
    assert not errors
    assert plan.pdf_source_path == folder / replacement.name
    assert load_workbook_data(job_path).plan.inspection_pdf == str(folder / replacement.name)
    assert not (job_path.parent.parent / replacement.name).exists()


def test_flattened_jobs_share_revision_and_preserve_existing_workbooks(tabs, tmp_path, monkeypatch):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from inspection_front_end.document_folders import inspection_plan_folder
    from inspection_front_end.modules.excel_storage import (
        InspectionPlan, create_plan_workbook, load_workbook_data,
    )
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    document_store.setup_document_root(tmp_path / "ERP")
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"))
    folder = inspection_plan_folder("Acme", "P-1", "A")
    legacy = folder / "INSPECTION PLAN"
    legacy.mkdir(exist_ok=True)
    plan_path = legacy / "inspection_plan_A.xlsx"
    create_plan_workbook(plan_path, InspectionPlan(part_number="P-1", revision="A", customer="Acme"))
    plan, job = tabs
    errors = []
    monkeypatch.setattr("inspection_front_end.gui.job_info.messagebox.showinfo", lambda *a, **k: None)
    monkeypatch.setattr("inspection_front_end.gui.job_info.messagebox.showerror", lambda *a, **k: errors.append(a))
    plan.current_plan_file = plan_path
    job.po_number_var.set("77")
    job.quantity_var.set("10")
    job.create_job()
    assert not errors
    first = job.current_job_path
    assert first == folder / "P-1 INSPECTION PO 77.xlsx"
    original = first.read_bytes()
    job.create_job()
    assert errors and "already exists" in errors[-1][1]
    assert first.read_bytes() == original
    errors.clear()
    job.po_number_var.set("78")
    job.create_job()
    second = job.current_job_path
    assert second == folder / "P-1 INSPECTION PO 78.xlsx"
    assert not errors
    assert load_workbook_data(first).batch.po_number == "77"
    assert load_workbook_data(second).batch.po_number == "78"
    assert plan_path.exists()
    assert not list((folder / "JOBS").iterdir())
    job.load_job(first)
    assert job.plan_output_folder == folder
    assert not errors

def test_plan_with_no_pdf_clears_old_attachment_and_stays_empty_on_load(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import plan_setup
    from inspection_front_end.modules.excel_storage import InspectionPlan, create_plan_workbook

    plan, _job = tabs
    previous = tmp_path / "previous.pdf"
    previous.write_bytes(b"PDF")
    plan.pdf_field.set_path(previous)
    plan.display_plan(InspectionPlan(part_number="P", revision="A"))
    assert plan.pdf_source_path is None
    assert plan.pdf_var.get() == ""
    workbook = create_plan_workbook(
        tmp_path / "inspection_plan_A.xlsx", InspectionPlan(part_number="P", revision="A")
    )
    monkeypatch.setattr(plan_setup.messagebox, "showinfo", lambda *a, **k: None)
    monkeypatch.setattr(plan_setup.messagebox, "askyesno", lambda *a, **k: True)
    plan.load_plan(workbook)
    assert plan.pdf_source_path is None
    assert plan.pdf_var.get() == ""
    assert plan.pdf_field.path() is None


def test_standalone_job_uses_filed_attachments_after_sources_are_removed(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import job_info
    from inspection_front_end.modules.excel_storage import load_workbook_data

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    plan, job = tabs
    folder = tmp_path / "standalone"
    folder.mkdir()
    plan.current_folder = folder
    plan.part_number_var.set("P-1")
    plan.revision_var.set("A")
    pdf = tmp_path / "drawing.pdf"
    cert = tmp_path / "cert.pdf"
    pdf.write_bytes(b"PDF")
    cert.write_bytes(b"cert")
    plan.pdf_field.set_path(pdf)
    job.cert_field.set_path(cert)
    job.material_cert_number_var.set("C-1")
    job.po_number_var.set("1")
    job.quantity_var.set("1")
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(job_info.messagebox, "showinfo", lambda *a, **k: None)
    job.create_job()
    assert not errors
    path = job.current_job_path
    assert job.cert_source_path is None
    assert job.cert_field.path() == path.parent / cert.name
    pdf.unlink()
    cert.unlink()
    job.save_job()
    assert not errors
    job.load_job(path)
    job.save_job()
    assert not errors
    data = load_workbook_data(path)
    assert data.plan.inspection_pdf == str(path.parent / pdf.name)
    assert (path.parent / data.documents[0].relative_path).is_file()


def test_shared_packet_browse_requires_explicit_registry_material_selection(tabs, tmp_path, monkeypatch):
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    source = tmp_path / "packet.pdf"
    source.write_bytes(b"%PDF multi-material")
    first, _ = CertificateStore.register(
        Certificate(cert_number="123", material="316 square", heat_number="H1"), source,
    )
    second, _ = CertificateStore.register(
        Certificate(cert_number="123-2", material="316 round", heat_number="H2"),
        source, separate_material=True,
    )
    _plan, job = tabs
    job.cert_source_path = source
    job.material_cert_number_var.set("123")
    with pytest.raises(ValueError, match="multiple material records"):
        job._certificate_document(root / "JOB", "BATCH")
    assert not job.certificate_id
    job._use_registered_certificate(second)
    document = job._certificate_document(root / "JOB", "BATCH")
    assert document.document_id == second.entity_id
    assert document.document_id != first.entity_id


@pytest.mark.parametrize("shared_packet", [False, True])
def test_registry_certificates_link_multiple_jobs_and_replace_loaded_attachment(
    tabs, tmp_path, monkeypatch, shared_packet,
):
    from inspection_front_end.gui import job_info
    from inspection_front_end.modules.excel_storage import load_workbook_data, save_workbook_data
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF first cert")
    cert, _ = CertificateStore.register(Certificate(cert_number="123", supplier="A"), source)
    other = source
    if shared_packet:
        second, _ = CertificateStore.register(
            Certificate(cert_number="123", supplier="A", material="316 round", heat_number="H2"),
            source, separate_material=True,
        )
        assert second.file_path == cert.file_path
    else:
        other = tmp_path / "other.pdf"
        other.write_bytes(b"%PDF second cert")
        second, _ = CertificateStore.register(Certificate(cert_number="123", supplier="B"), other)
    plan, job = tabs
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(job_info.messagebox, "showinfo", lambda *a, **k: None)
    monkeypatch.setattr(job_info, "choose_certificate", lambda _parent, **_kwargs: cert)
    plan.part_number_var.set("P-1")
    plan.revision_var.set("A")
    plan.current_folder = root / "100 CUSTOMERS" / "ACME" / "PARTS" / "P-1" / "REV A" / "INSPECTION PLAN"
    plan.current_folder.mkdir(parents=True)
    job.quantity_var.set("2")
    job.po_number_var.set("PO1")
    job.choose_registered_certificate()
    job.create_job()
    assert not errors
    first_job = job.current_job_path
    first_data = load_workbook_data(first_job)
    assert first_data.documents[0].document_id == cert.entity_id
    assert first_data.batch.material_certificate == "123"
    assert (first_job.parent / first_data.documents[0].relative_path).resolve() == CertificateStore.pdf(cert)

    job.clear_job_fields()
    job.quantity_var.set("3")
    job.po_number_var.set("PO2")
    job.choose_registered_certificate()
    job.create_job()
    assert not errors
    second_job = job.current_job_path
    assert load_workbook_data(second_job).documents[0].document_id == cert.entity_id
    job.load_job(first_job)
    assert job.certificate_id == cert.entity_id
    monkeypatch.setattr(job_info, "choose_certificate", lambda _parent, **_kwargs: second)
    job.choose_registered_certificate()
    job.save_job()
    assert not errors
    changed = load_workbook_data(first_job)
    assert changed.documents[0].document_id == second.entity_id
    assert (first_job.parent / changed.documents[0].relative_path).resolve() == CertificateStore.pdf(second)
    assert load_workbook_data(second_job).documents[0].document_id == cert.entity_id
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == (1 if shared_packet else 2)
    assert not list(first_job.parent.glob("*.pdf"))
    assert not list(second_job.parent.glob("*.pdf"))
    assert source.exists() and other.exists()
    prior = load_workbook_data(second_job)
    prior.documents[0].heat_number = "Original heat"
    save_workbook_data(second_job, prior)
    cert.cert_number = "Corrected 123"
    CertificateStore.save_metadata(cert)
    job.load_job(second_job)
    job.inspector_var.set("Updated inspector")
    job.save_job()
    assert not errors
    historical = load_workbook_data(second_job)
    assert historical.batch.material_certificate == "123"
    assert historical.documents[0].document_id == cert.entity_id
    assert historical.documents[0].heat_number == "Original heat"


def test_browsed_certificate_registers_once_and_conflicting_number_allows_retry(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import job_info
    from material_certificates.persistence import CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    plan, job = tabs
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(job_info.messagebox, "showinfo", lambda *a, **k: None)
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF cert")
    plan.part_number_var.set("P-1")
    plan.current_folder = root / "100 CUSTOMERS" / "ACME" / "INSPECTION PLAN"
    plan.current_folder.mkdir(parents=True)
    job.quantity_var.set("2")
    job.po_number_var.set("PO1")
    job._certificate_selected(source)
    job.create_job()
    assert errors and "number" in errors[-1][1]
    assert not (Path(plan.current_folder).parent / "JOBS" / "PO PO1 - QTY 2").exists()
    job.material_cert_number_var.set("C1")
    job.create_job()
    assert job.current_job_path is not None
    cert_id = job.certificate_id
    assert len(CertificateStore.list_records()) == 1
    job.clear_job_fields()
    job.quantity_var.set("2")
    job.po_number_var.set("PO2")
    job.material_cert_number_var.set("Wrong")
    job._certificate_selected(source)
    job.create_job()
    assert "registered as certificate" in errors[-1][1]
    assert job.current_job_path is None
    job.material_cert_number_var.set("C1")
    job.create_job()
    assert job.current_job_path is not None and job.certificate_id == cert_id
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 1


def test_unavailable_document_root_does_not_silently_copy_cert_beside_job(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import job_info
    from qms_common.document_store import DocumentRootUnavailable

    _plan, job = tabs
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF cert")
    job._certificate_selected(source)
    job.material_cert_number_var.set("123")

    def unavailable():
        raise DocumentRootUnavailable("Shared drive is not connected")

    monkeypatch.setattr(job_info, "current_document_root", unavailable)
    with pytest.raises(DocumentRootUnavailable, match="not connected"):
        job._certificate_document(tmp_path / "new-job", "PO1")
    assert not (tmp_path / "new-job").exists()


def test_material_tag_scan_selects_exact_record_and_creates_linked_job(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import job_info
    from inspection_front_end.modules.excel_storage import load_workbook_data
    from material_certificates.labels import scan_payload
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    source = tmp_path / "first.pdf"
    source.write_bytes(b"%PDF first")
    first, _ = CertificateStore.register(Certificate(cert_number="123", supplier="A"), source)
    other = tmp_path / "other.pdf"
    other.write_bytes(b"%PDF second")
    second, _ = CertificateStore.register(
        Certificate(cert_number="123", supplier="B", heat_number="H-77"), other,
    )
    plan, job = tabs
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(job_info.messagebox, "showinfo", lambda *a, **k: None)
    job.material_tag_var.set(scan_payload(second) + "\t")
    assert job.scan_material_tag() == "break"
    assert not errors
    assert job.certificate_id == second.entity_id and job.certificate_id != first.entity_id
    assert job.material_cert_number_var.get() == "123"
    assert job.cert_path_var.get() == str(CertificateStore.pdf(second))
    assert job.material_tag_var.get() == ""
    assert "H-77" in job.material_tag_status_var.get()
    assert "Supplier: B" in job.material_tag_status_var.get()
    assert job.material_tag_status_var.get().startswith("Tag accepted: Selected cert 123")
    assert job.scan_material_tag() == "break"
    assert not errors
    assert job.certificate_id == second.entity_id
    assert job.material_tag_status_var.get().startswith("Tag accepted: cert 123 is already selected")
    assert job.current_job_path is None
    plan.part_number_var.set("P-1")
    plan.current_folder = root / "100 CUSTOMERS" / "ACME" / "INSPECTION PLAN"
    plan.current_folder.mkdir(parents=True)
    job.quantity_var.set("2")
    job.po_number_var.set("PO1")
    job.create_job()
    assert not errors
    data = load_workbook_data(job.current_job_path)
    assert data.documents[0].document_id == second.entity_id
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 2
    job.load_job(job.current_job_path)
    job.material_tag_var.set(scan_payload(first))
    job.scan_material_tag()
    job.save_job()
    assert not errors
    assert load_workbook_data(job.current_job_path).documents[0].document_id == first.entity_id
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 2


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_material_tag_field_prompts_without_error(tabs, monkeypatch, value):
    from inspection_front_end.gui import job_info

    _plan, job = tabs
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    job.material_tag_var.set(value)
    assert job.scan_material_tag() == "break"
    assert not errors
    assert job.certificate_id is None
    assert job.material_tag_status_var.get() == "Click the scan field and scan a material tag first."


@pytest.mark.parametrize("failure", ["invalid", "unknown", "missing", "changed", "finished"])
def test_material_scan_errors_preserve_current_attachment(tabs, tmp_path, monkeypatch, failure):
    from uuid import uuid4
    from inspection_front_end.gui import job_info
    from material_certificates.labels import SCAN_PREFIX, scan_payload
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    document_store.setup_document_root(tmp_path / "ERP")
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), source)
    _plan, job = tabs
    job._use_registered_certificate(record)
    previous = (job.certificate_id, job.material_cert_number_var.get(), job.cert_path_var.get())
    if failure == "missing":
        CertificateStore.pdf(record).unlink()
    elif failure == "changed":
        CertificateStore.pdf(record).write_bytes(b"changed")
    elif failure == "finished":
        record.is_finished = True
        CertificateStore.save_metadata(record)
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    value = "supplier-barcode" if failure == "invalid" else (
        SCAN_PREFIX + str(uuid4()) if failure == "unknown" else scan_payload(record)
    )
    job.material_tag_var.set(value)
    assert job.scan_material_tag() == "break"
    assert errors
    assert previous == (job.certificate_id, job.material_cert_number_var.get(), job.cert_path_var.get())
    assert "not changed" in job.material_tag_status_var.get()


@pytest.mark.parametrize("selection", ["selected-before-finished", "browsed-pdf"])
def test_finished_material_cannot_create_job_even_from_stale_selection_or_duplicate_pdf(
    tabs, tmp_path, monkeypatch, selection,
):
    from inspection_front_end.gui import job_info
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), source)
    plan, job = tabs
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    if selection == "selected-before-finished":
        job._use_registered_certificate(record)
    else:
        job._certificate_selected(source)
        job.material_cert_number_var.set("123")
    record.is_finished = True
    CertificateStore.save_metadata(record)
    plan.part_number_var.set("P-1")
    plan.current_folder = root / "100 CUSTOMERS" / "ACME" / "INSPECTION PLAN"
    plan.current_folder.mkdir(parents=True)
    job.quantity_var.set("2")
    job.po_number_var.set("PO1")
    job.create_job()
    assert errors and "Used / Finished" in errors[-1][1]
    assert job.current_job_path is None
    assert not list(root.rglob("*.xlsx"))
    assert CertificateStore.load(record.entity_id).is_finished
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 1


def test_existing_job_can_save_finished_attachment_but_cannot_add_new_finished_material(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import job_info
    from inspection_front_end.modules.excel_storage import load_workbook_data
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = document_store.setup_document_root(tmp_path / "ERP")
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), source)
    plan, job = tabs
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(job_info.messagebox, "showinfo", lambda *a, **k: None)
    plan.part_number_var.set("P-1")
    plan.current_folder = root / "100 CUSTOMERS" / "ACME" / "INSPECTION PLAN"
    plan.current_folder.mkdir(parents=True)
    job._use_registered_certificate(record)
    job.quantity_var.set("2")
    job.po_number_var.set("PO1")
    job.create_job()
    assert not errors
    record.is_finished = True
    CertificateStore.save_metadata(record)
    path = job.current_job_path
    job.load_job(path)
    job.inspector_var.set("Updated inspector")
    job.save_job()
    saved = load_workbook_data(path)
    assert not errors
    assert saved.batch.inspector == "Updated inspector"
    assert saved.documents[0].document_id == record.entity_id
    # A different certificate selected before it is finished is not a historical attachment.
    other = tmp_path / "other.pdf"
    other.write_bytes(b"%PDF other")
    second, _ = CertificateStore.register(Certificate(cert_number="456"), other)
    job._use_registered_certificate(second)
    second.is_finished = True
    CertificateStore.save_metadata(second)
    job.save_job()
    assert errors and "Used / Finished" in errors[-1][1]
    assert load_workbook_data(path).documents[0].document_id == record.entity_id


def test_material_scanner_enter_key_looks_up_tag_without_saving_job(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import job_info
    from material_certificates.labels import scan_payload
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    document_store.setup_document_root(tmp_path / "ERP")
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), source)
    _plan, job = tabs
    errors = []
    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: errors.append(a))
    root = job.winfo_toplevel()
    root.geometry("1200x850+0+0")
    root.deiconify()
    job.master.pack(fill="both", expand=True)
    job.master.select(job)
    root.update()
    job.material_tag_entry.focus_force()
    root.update()
    job.material_tag_entry.insert(0, scan_payload(record))
    job.material_tag_entry.event_generate("<Return>")
    root.update()
    assert not errors
    assert job.certificate_id == record.entity_id
    assert job.current_job_path is None
    assert job.material_tag_var.get() == ""
    assert root.focus_get() == job.material_tag_entry
    root.withdraw()


def test_loading_a_plan_shows_that_file_and_creates_no_other(tabs, tmp_path, monkeypatch):
    from inspection_front_end.gui import plan_setup
    from inspection_front_end.modules.excel_storage import Characteristic, InspectionPlan, create_plan_workbook

    plan, _job = tabs
    folder = tmp_path / "plans"
    folder.mkdir()
    create_plan_workbook(folder / "inspection_plan_A.xlsx", InspectionPlan(
        part_number="P", revision="A",
        characteristics=[Characteristic(balloon=9, nominal=9, description="other plan")],
    ))
    chosen = create_plan_workbook(folder / "customer copy.xlsx", InspectionPlan(
        part_number="P", revision="B",
        characteristics=[Characteristic(balloon=1, nominal=0.5, description="chosen")],
    ))
    monkeypatch.setattr(plan_setup.messagebox, "showinfo", lambda *a, **k: None)
    monkeypatch.setattr(plan_setup.messagebox, "showerror", lambda *a, **k: pytest.fail(a))
    monkeypatch.setattr(plan_setup.messagebox, "askyesno", lambda *a, **k: True)

    plan.load_plan(chosen)
    plan.refresh_balloon_table()

    rows = [plan.tree.item(item, "values") for item in plan.tree.get_children()]
    assert [(row[0], row[5]) for row in rows] == [("1", "chosen")]
    assert sorted(path.name for path in folder.iterdir()) == ["customer copy.xlsx", "inspection_plan_A.xlsx"]
