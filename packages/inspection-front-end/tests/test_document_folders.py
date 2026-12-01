import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from qms_common import database as suite_database
from qms_common import document_store as ds

from datetime import date

from customer_registry.folders import ensure_invoices_folder, ensure_quotes_folder
from inspection_front_end.document_folders import (
    ballooned_copy_target,
    drawings_folder,
    file_material_certificate,
    is_clean_drawing,
    make_ballooned_copy,
    inspection_plan_folder,
    job_inspection_folder,
    link_from_job,
)


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = suite_database.create_database_file(tmp_path / "suite.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def test_plan_folder_is_the_part_revision_folder(database, tmp_path):
    assert inspection_plan_folder("Acme", "P-1", "A") is None
    root = ds.setup_document_root(tmp_path / "ERP", database_path=database)
    with pytest.raises(ds.DocumentStoreError):
        inspection_plan_folder("Acme", "P-1", "A")
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)

    folder = inspection_plan_folder("acme", "P-1", "A")

    assert folder == root / "100 CUSTOMERS" / "ACM - Acme" / "PARTS" / "P-1" / "REV A"
    assert folder.is_dir()


def test_po_inspections_go_beside_plans_outside_the_document_folder(database, tmp_path):
    assert job_inspection_folder(tmp_path / "plans", "45/1", 5) == (
        tmp_path / "plans" / "PO 45_1", True
    )


def test_po_inspections_use_revision_even_with_legacy_plan_and_job_folders(database, tmp_path):
    root = ds.setup_document_root(tmp_path / "ERP", database_path=database)
    revision = root / "REV A"
    plan = revision / "INSPECTION PLAN"
    plan.mkdir(parents=True)
    assert job_inspection_folder(plan, "77", 10) == (revision, True)
    assert job_inspection_folder(revision, "77", 10) == (revision, True)

    job = revision / "JOBS" / "PO 77 - 2025-05-02 - QTY 10"
    job.mkdir(parents=True)
    (revision / "JOBS" / "PO 77 - 2025-06-02 - QTY 12").mkdir()
    assert job_inspection_folder(plan, "77", 10) == (revision, True)

    (revision / "JOBS" / "PO 77 - 2025-07-02 - QTY 10").mkdir()
    assert job_inspection_folder(plan, "77", 10) == (revision, True)
    assert job.is_dir()


def test_quote_and_invoice_folders_sit_under_the_customer_by_year(database, tmp_path):
    root = ds.setup_document_root(tmp_path / "ERP", database_path=database)
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)

    quotes = ensure_quotes_folder(root, "acme", 2026)
    invoices = ensure_invoices_folder(root, "Acme", "2027-01-05")

    assert quotes == root / "100 CUSTOMERS" / "ACM - Acme" / "QUOTES" / "2026"
    assert invoices == root / "100 CUSTOMERS" / "ACM - Acme" / "INVOICES" / "2027"
    assert quotes.is_dir() and invoices.is_dir()
    with pytest.raises(ds.DocumentStoreError):
        ensure_quotes_folder(root, "Unknown Co", 2026)


def test_material_certs_go_to_the_shared_cert_folder_inside_the_document_root(database, tmp_path):
    root = ds.setup_document_root(tmp_path / "ERP", database_path=database)
    job = root / "100 CUSTOMERS" / "ACM - Acme" / "JOBS" / "PO 1"
    job.mkdir(parents=True)
    cert = tmp_path / "heat 123.pdf"
    cert.write_text("cert", encoding="utf-8")

    filed = file_material_certificate(cert, job, "C-77")

    year = str(date.today().year)
    assert filed == root / "200 MATERIAL CERTS" / year / "C-77 - heat 123.pdf"
    assert file_material_certificate(cert, job, "C-77") == filed
    assert link_from_job(job, filed) == f"../../../../200 MATERIAL CERTS/{year}/C-77 - heat 123.pdf"
    assert (job / link_from_job(job, filed)).resolve() == filed.resolve()
    assert file_material_certificate(cert, job, "heat").name == "heat 123.pdf"


def test_material_certs_stay_beside_jobs_outside_the_document_root(database, tmp_path):
    job = tmp_path / "legacy" / "PO 1"
    job.mkdir(parents=True)
    cert = tmp_path / "cert.pdf"
    cert.write_text("cert", encoding="utf-8")

    filed = file_material_certificate(cert, job, "C-1")

    assert filed == job / "cert.pdf"
    assert link_from_job(job, filed) == "cert.pdf"
    other = tmp_path / "other" / "cert.pdf"
    other.parent.mkdir()
    other.write_text("different", encoding="utf-8")
    with pytest.raises(FileExistsError):
        file_material_certificate(other, job)


def test_clean_drawings_get_a_ballooned_copy_in_the_revision_folder(database, tmp_path):
    root = ds.setup_document_root(tmp_path / "ERP", database_path=database)
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)
    drawings = drawings_folder("Acme", "P-1", "A")
    assert drawings == root / "100 CUSTOMERS" / "ACM - Acme" / "PARTS" / "P-1" / "REV A" / "DRAWINGS"
    clean = drawings / "customer print.pdf"
    clean.write_bytes(b"%PDF clean")
    outside = tmp_path / "DRAWINGS" / "print.pdf"
    outside.parent.mkdir()
    outside.write_bytes(b"%PDF")

    assert is_clean_drawing(clean)
    assert not is_clean_drawing(outside)
    assert not is_clean_drawing(root / "100 CUSTOMERS" / "x.pdf")
    target = ballooned_copy_target(clean, "P-1", "A")
    assert target == drawings.parent / "P-1 REV A BALLOONED.pdf"
    assert ballooned_copy_target(clean, "", "").name == "customer print BALLOONED.pdf"

    copy = make_ballooned_copy(clean, target)
    assert copy == target and target.read_bytes() == b"%PDF clean"
    target.write_bytes(b"%PDF with balloons")
    second = make_ballooned_copy(clean, target)
    assert second.name == "P-1 REV A BALLOONED-02.pdf"
    assert target.read_bytes() == b"%PDF with balloons"
    assert clean.read_bytes() == b"%PDF clean"


def test_plan_setup_balloons_a_copy_and_never_the_clean_drawing(database, tmp_path, monkeypatch):
    import tkinter as tk

    from inspection_front_end.gui import plan_setup

    ds.setup_document_root(tmp_path / "ERP", database_path=database)
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)
    clean = drawings_folder("Acme", "P-1", "A") / "print.pdf"
    clean.write_bytes(b"%PDF")
    answers = []
    monkeypatch.setattr(plan_setup.messagebox, "showinfo", lambda *args, **kwargs: None)
    monkeypatch.setattr(plan_setup.messagebox, "askyesnocancel", lambda *args, **kwargs: answers.pop(0))
    root = tk.Tk()
    root.withdraw()
    try:
        frame = plan_setup.PlanSetupFrame(root)
        frame.customer_var.set("Acme")
        frame.part_number_var.set("P-1")
        frame.revision_var.set("A")
        assert frame.pdf_field.initialdir() == clean.parent

        frame.pdf_field.set_path(clean)
        ballooned = clean.parent.parent / "P-1 REV A BALLOONED.pdf"
        assert frame.pdf_source_path == ballooned and frame.pdf_var.get() == str(ballooned)

        answers.append(True)
        frame.pdf_field.set_path(clean)
        assert frame.pdf_source_path == ballooned

        answers.append(None)
        frame.pdf_field.set_path(clean)
        assert frame.pdf_var.get() == str(ballooned)
        assert sorted(path.name for path in ballooned.parent.glob("*.pdf")) == ["P-1 REV A BALLOONED.pdf"]
    finally:
        root.destroy()


def test_inspection_picker_follows_a_moved_part_folder(database, tmp_path):
    from part_builder.folders import ensure_part_build_folder
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore

    root = ds.setup_document_root(tmp_path / "ERP", database_path=database)
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)
    build = PartBuild(part_number="P-1", revision="A", customer="Acme")
    build.entity_id = PartBuildStore.save(build, as_new=True)
    original = ensure_part_build_folder(root, build)
    moved = original.with_name("REV A - relocated")
    original.rename(moved)

    assert drawings_folder("Acme", "P-1", "A") == moved / "DRAWINGS"
    assert inspection_plan_folder("Acme", "P-1", "A") == moved
    assert not original.exists()


def test_outside_pdfs_are_copied_safely_and_managed_pdfs_are_reused(database, tmp_path):
    from inspection_front_end.document_folders import file_inspection_pdf

    root = ds.setup_document_root(tmp_path / "ERP", database_path=database)
    folder = root / "revision" / "INSPECTION PLAN"
    source = tmp_path / "Downloads" / "drawing.pdf"
    source.parent.mkdir()
    source.write_bytes(b"first PDF")
    stored = file_inspection_pdf(source, folder, "P-1", "A")
    assert stored == folder / source.name
    assert source.read_bytes() == stored.read_bytes()
    assert file_inspection_pdf(source, folder, "P-1", "A") == stored
    source.write_bytes(b"new PDF")
    second = file_inspection_pdf(source, folder, "P-1", "A")
    assert second.name == "drawing-02.pdf"
    assert stored.read_bytes() == b"first PDF"
    assert file_inspection_pdf(stored, folder, "P-1", "A") == stored
    source.unlink()
    with pytest.raises(ds.DocumentStoreError, match="does not exist"):
        file_inspection_pdf(source, folder, "P-1", "A")


def test_unavailable_root_does_not_silently_file_attachments_elsewhere(database, tmp_path, monkeypatch):
    from inspection_front_end import document_folders

    source = tmp_path / "drawing.pdf"
    source.write_bytes(b"PDF")

    def unavailable():
        raise ds.DocumentRootUnavailable("Locate your document folder.")

    monkeypatch.setattr(document_folders, "current_document_root", unavailable)
    with pytest.raises(ds.DocumentRootUnavailable):
        document_folders.file_inspection_pdf(source, tmp_path / "job", "P", "A")
    with pytest.raises(ds.DocumentRootUnavailable):
        file_material_certificate(source, tmp_path / "job", "C-1")
    with pytest.raises(ds.DocumentRootUnavailable):
        inspection_plan_folder("Acme", "P", "A")
    assert not (tmp_path / "job").exists()


def test_workbook_pdf_links_survive_root_move_and_job_creation(tmp_path):
    from shutil import move

    from openpyxl import load_workbook
    from inspection_front_end.modules.excel_storage import (
        Batch, Document, InspectionPlan, InspectionWorkbook, create_plan_workbook, create_workbook,
        load_plan_workbook, load_workbook_data, save_plan_workbook, save_workbook_data,
    )

    old_root = tmp_path / "PC1" / "ERP"
    folder = old_root / "REV A" / "INSPECTION PLAN"
    folder.mkdir(parents=True)
    pdf = folder / "BALLOONED.pdf"
    pdf.write_bytes(b"PDF")
    plan = InspectionPlan(part_number="P-1", revision="A", inspection_pdf=str(pdf))
    plan_path = create_plan_workbook(folder / "inspection_plan_A.xlsx", plan)
    assert load_workbook(plan_path)["Inspection Plan"]["B7"].value == "BALLOONED.pdf"
    assert plan.inspection_pdf == str(pdf)
    loaded = load_plan_workbook(plan_path)
    assert loaded.inspection_pdf == str(pdf)
    job_path = old_root / "REV A" / "JOBS" / "PO 1" / "job.xlsx"
    cert = old_root / "200 MATERIAL CERTS" / "2026" / "certificate.pdf"
    cert.parent.mkdir(parents=True)
    cert.write_bytes(b"certificate")
    inspection = InspectionWorkbook(
        plan=loaded, batch=Batch(batch_id="PO-1", part_number="P-1"),
        documents=[Document(
            document_id="C-1", batch_id="PO-1", document_type="Material Certificate",
            file_name=cert.name,
            relative_path=link_from_job(job_path.parent, cert),
        )],
    )
    create_workbook(job_path, inspection)
    expected_link = "../../INSPECTION PLAN/BALLOONED.pdf"
    assert load_workbook(job_path)["Inspection Plan"]["B7"].value == expected_link
    save_workbook_data(job_path, load_workbook_data(job_path))
    save_plan_workbook(plan_path, loaded)

    new_root = tmp_path / "PC2" / "ERP"
    new_root.parent.mkdir()
    move(old_root, new_root)
    moved_pdf = new_root / pdf.relative_to(old_root)
    moved_job = new_root / job_path.relative_to(old_root)
    moved_plan = new_root / plan_path.relative_to(old_root)
    assert load_plan_workbook(moved_plan).inspection_pdf == str(moved_pdf)
    moved_data = load_workbook_data(moved_job)
    assert moved_data.plan.inspection_pdf == str(moved_pdf)
    assert (moved_job.parent / moved_data.documents[0].relative_path).resolve() == new_root / cert.relative_to(old_root)
    save_workbook_data(moved_job, load_workbook_data(moved_job))
    assert load_workbook(moved_job)["Inspection Plan"]["B7"].value == expected_link


def test_legacy_relative_absolute_and_empty_pdf_links(tmp_path):
    from inspection_front_end.modules.excel_storage import (
        InspectionPlan, create_plan_workbook, load_plan_workbook,
    )
    from openpyxl import load_workbook

    path = tmp_path / "plan.xlsx"
    for value, expected in [
        ("drawing.pdf", str(tmp_path / "drawing.pdf")),
        ("", ""),
    ]:
        create_plan_workbook(path, InspectionPlan(inspection_pdf=value))
        assert load_plan_workbook(path).inspection_pdf == expected
    workbook = load_workbook(path)
    legacy_path = str(tmp_path / "legacy" / "drawing.pdf")
    workbook["Inspection Plan"]["B7"] = legacy_path
    workbook.save(path)
    assert load_plan_workbook(path).inspection_pdf == legacy_path


def test_characteristic_image_links_survive_plan_job_saves_and_root_move(tmp_path):
    from shutil import move

    from openpyxl import load_workbook
    from inspection_front_end.modules.excel_storage import (
        Batch, Characteristic, InspectionPlan, InspectionWorkbook, create_plan_workbook, create_workbook,
        load_plan_workbook, load_workbook_data, save_plan_workbook, save_workbook_data,
    )
    from qms_common.inspection_documents import load_workbook_data as read_shared

    root = tmp_path / "PC1"
    revision = root / "REV A"
    custom = revision / "INSPECTION PLAN" / "part.png"
    stock = root / "800 TEMPLATES" / "INSPECTION IMAGES" / "Caliper" / "OD.png"
    for path in (custom, stock):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"image bytes are not embedded in Excel")
    plan = InspectionPlan(part_number="P-1", characteristics=[
        Characteristic(1, image=str(custom)), Characteristic(2, image=str(stock)), Characteristic(3),
    ])
    plan_path = create_plan_workbook(revision / "plan.xlsx", plan)
    assert load_workbook(plan_path)["Characteristics"]["P2"].value == "INSPECTION PLAN/part.png"
    assert plan.characteristics[0].image == str(custom)
    saved = load_plan_workbook(plan_path)
    save_plan_workbook(plan_path, saved)
    job = revision / "JOBS" / "PO 1" / "job.xlsx"
    create_workbook(job, InspectionWorkbook(plan=saved, batch=Batch("PO-1")))
    expected = "../../INSPECTION PLAN/part.png"
    assert load_workbook(job)["Characteristics"]["P2"].value == expected
    save_workbook_data(job, load_workbook_data(job))
    assert load_workbook(job)["Characteristics"]["P2"].value == expected

    moved = tmp_path / "PC2"
    move(root, moved)
    plan_path = moved / plan_path.relative_to(root)
    job = moved / job.relative_to(root)
    for loaded in (load_plan_workbook(plan_path), load_workbook_data(job).plan, read_shared(job).plan):
        assert [characteristic.image for characteristic in loaded.characteristics] == [
            str(moved / custom.relative_to(root)), str(moved / stock.relative_to(root)), "",
        ]
    save_plan_workbook(plan_path, load_plan_workbook(plan_path))
    save_workbook_data(job, load_workbook_data(job))
    assert load_workbook(job)["Characteristics"]["P2"].value == expected


def test_image_column_is_optional_and_read_by_header_including_legacy_plan_rows(tmp_path):
    from openpyxl import load_workbook
    from inspection_front_end.modules.excel_storage import (
        Characteristic, InspectionPlan, create_plan_workbook, load_plan_workbook,
    )
    from qms_common.inspection_documents import loaded_plan, read_plan

    path = create_plan_workbook(
        tmp_path / "plan.xlsx",
        InspectionPlan(characteristics=[Characteristic(1, image="example.png", asset_id="tool-uuid")]),
    )
    workbook = load_workbook(path)
    sheet = workbook["Characteristics"]
    # Optional columns may be reordered by users.
    sheet["O1"], sheet["P1"] = "Image", "Asset ID"
    sheet["O2"], sheet["P2"] = "example.png", "tool-uuid"
    workbook.save(path)
    characteristic = load_plan_workbook(path).characteristics[0]
    assert characteristic.image == str(tmp_path / "example.png")
    assert characteristic.asset_id == "tool-uuid"

    legacy = workbook["Inspection Plan"]
    for row in sheet.iter_rows():
        for cell in row:
            legacy.cell(cell.row + 12, cell.column, cell.value)
    assert loaded_plan(read_plan(legacy), path).characteristics[0].image == str(tmp_path / "example.png")
    sheet.delete_cols(15)
    workbook.save(path)
    assert load_plan_workbook(path).characteristics[0].image == ""
    assert load_plan_workbook(path).characteristics[0].asset_id == "tool-uuid"
