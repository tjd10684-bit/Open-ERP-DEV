from copy import deepcopy
from io import BytesIO
import tkinter as tk

import fitz
from PIL import Image
import pytest

from invoicing import gui
from invoicing import packing_labels
from invoicing.invoice_model import Invoice
from invoicing.packing_labels import default_labels_filename, generate_packing_images, generate_packing_labels
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.company_profile import CompanyProfile, load_company_profile, save_company_profile


@pytest.fixture
def shipment():
    order = PurchaseOrder(po_number="78325", customer="EXAMPLE CUSTOMER")
    first = order.add_line_item("PART-100", "A", 100, "2026-10-21")
    second = order.add_line_item("PART-100", "B", 50, "2026-11-15")
    invoice = Invoice(invoice_number="EX261015", customer=order.customer,
                      customer_po_number=order.po_number, purchase_order_id=order.entity_id)
    invoice.add_line_item(first.entity_id, first.part_number, first.revision, 12, 25, quantity_shipped=8)
    invoice.add_line_item(second.entity_id, second.part_number, second.revision, 5, 30)
    return invoice, order


def test_pdf_exact_media_layout_shipment_quantities_and_linked_due_dates(tmp_path, shipment):
    invoice, order = shipment
    before = deepcopy((invoice, order))
    logo = BytesIO()
    Image.new("RGB", (180, 80), "red").save(logo, format="PNG")
    path = generate_packing_labels(invoice, order, tmp_path / "labels.pdf",
                                  CompanyProfile(name="Example Shop", logo=logo.getvalue()))
    with fitz.open(path) as document:
        assert len(document) == 2
        for page, quantity, due in zip(document, ("8", "5"), ("10/21/2026", "11/15/2026")):
            assert page.rect.width == pytest.approx(62 / 25.4 * 72, abs=.001)
            assert page.rect.height == pytest.approx(62 / 25.4 * 72, abs=.001)
            text = page.get_text()
            assert "EXAMPLE CUSTOMER" in text
            assert "PART-100" in text and "78325" in text
            assert f"\n{quantity}\n" in text
            assert due in text
            assert "100" not in text.splitlines() and "$" not in text
            assert len(page.get_images()) == 1
            spans = [span for block in page.get_text("dict")["blocks"] if "lines" in block
                     for line in block["lines"] for span in line["spans"]]
            assert any(span["color"] == 0xD71920 for span in spans)
            for span in spans:
                assert page.rect.contains(fitz.Rect(span["bbox"]))
    assert (invoice, order) == before


def test_release_reference_missing_due_date_and_company_name_fallback(tmp_path, shipment):
    invoice, order = shipment
    order.order_type = "Release"
    order.release_number = 3
    order.line_items[0].due_date = ""
    path = generate_packing_labels(invoice, order, tmp_path / "labels.pdf", CompanyProfile(name="Example Shop"))
    with fitz.open(path) as document:
        text = document[0].get_text()
        assert "78325-R03" in text
        assert "Example Shop" in text
        assert "\n-\n" in text
        assert not document[0].get_images()


def test_release_suffix_typed_into_the_po_number_prints_once(tmp_path, shipment):
    # Release R04 of blanket 78051 was saved with PO number "78051-R04" (the invoice copies it).
    invoice, order = shipment
    order.order_type = "Release"
    order.release_number = 4
    invoice.customer_po_number = order.po_number = "78051-R04"
    path = generate_packing_labels(invoice, order, tmp_path / "labels.pdf", CompanyProfile(name="Example Shop"))
    with fitz.open(path) as document:
        text = document[0].get_text()
        assert "78051-R04" in text
        assert "R04-R04" not in text


@pytest.mark.parametrize("mode", ["Color", "Monochrome"])
def test_label_pdf_and_png_use_shared_color_or_grayscale_including_logo(tmp_path, monkeypatch, shipment, mode):
    invoice, order = shipment
    logo = BytesIO()
    Image.new("RGB", (180, 80), (230, 30, 90)).save(logo, format="PNG")
    company = CompanyProfile(logo=logo.getvalue(), report_color="#1234CD", packing_label_mode=mode)
    original = company.logo
    database_path = database.create_database_file(tmp_path / "suite.sqlite3")
    monkeypatch.setattr(database, "_database_path", database_path)
    save_company_profile(company, database_path)
    folder = generate_packing_images(invoice, order, tmp_path / "labels.png")
    with fitz.open(folder.with_suffix(".pdf")) as document:
        for page in document:
            spans = [span for block in page.get_text("dict")["blocks"] if "lines" in block
                     for line in block["lines"] for span in line["spans"]]
            customer = next(span for span in spans if "EXAMPLE CUSTOMER" in span["text"])
            assert customer["color"] == (0x1234CD if mode == "Color" else 0)
    for path in folder.glob("Label *.png"):
        with Image.open(path) as image:
            counts = image.convert("RGB").getcolors(maxcolors=image.width * image.height)
            assert counts is not None
            pixels = [rgb for _count, rgb in counts]
            if mode == "Monochrome":
                assert all(r == g == b for r, g, b in pixels)
            else:
                assert any(b > r + 50 and b > g + 50 for r, g, b in pixels)
                assert any(r > g + 50 and r > b + 50 for r, g, b in pixels)
    assert company.logo == original
    assert load_company_profile(database_path).logo == original


@pytest.mark.parametrize("background", ["white", (255, 255, 255, 0)])
def test_logo_blank_margins_trimmed_and_layout_enlarged_without_resizing_label(
    tmp_path, shipment, background,
):
    invoice, order = shipment
    image = Image.new("RGBA", (400, 300), background)
    image.paste((210, 0, 0, 255), (100, 100, 300, 200))
    stream = BytesIO()
    image.save(stream, format="PNG")
    company = CompanyProfile(logo=stream.getvalue())
    original = company.logo
    path = generate_packing_labels(invoice, order, tmp_path / "labels.pdf", company)
    mm = 72 / 25.4
    with fitz.open(path) as document:
        page = document[0]
        assert page.rect.width == pytest.approx(62 * mm, abs=.001)
        assert page.rect.height == pytest.approx(62 * mm, abs=.001)
        logo = page.get_image_info()[0]
        assert (logo["width"], logo["height"]) == (200, 100)
        rectangle = fitz.Rect(logo["bbox"])
        assert rectangle.height == pytest.approx(24.5 * mm, abs=.01)
        assert rectangle.width == pytest.approx(49 * mm, abs=.01)
        assert page.rect.contains(rectangle)
        header = page.search_for("EXAMPLE CUSTOMER")[0]
        assert header.y1 < 9.5 * mm
        table_bottom = (9.5 + 24) * mm
        assert rectangle.y0 >= table_bottom
    assert company.logo == original


@pytest.mark.parametrize("case,match", [
    ("empty", "at least one"), ("wrong-po", "does not belong"), ("missing-line", "no longer exists"),
    ("blank-customer", "Customer and"), ("blank-part", "part number"),
    ("bad-date", "invalid due date"), ("bad-quantity", "positive whole number"),
    ("too-long", "too long"), ("bad-logo", "logo could not be read"),
])
def test_invalid_labels_never_replace_existing_file(tmp_path, shipment, case, match):
    invoice, order = shipment
    company = CompanyProfile()
    if case == "empty":
        invoice.line_items.clear()
    elif case == "wrong-po":
        invoice.purchase_order_id = "other"
    elif case == "missing-line":
        invoice.line_items[0].purchase_order_line_item_id = "missing"
    elif case == "blank-customer":
        invoice.customer = ""
    elif case == "blank-part":
        invoice.line_items[0].part_number = ""
    elif case == "bad-date":
        order.line_items[0].due_date = "2026-02-30"
    elif case == "bad-quantity":
        invoice.line_items[0].quantity_shipped = 0
    elif case == "too-long":
        invoice.line_items[0].part_number = "LONG-PART-" * 80
    elif case == "bad-logo":
        company.logo = b"not an image"
    path = tmp_path / "labels.pdf"
    path.write_bytes(b"existing file")
    with pytest.raises(ValueError, match=match):
        generate_packing_labels(invoice, order, path, company)
    assert path.read_bytes() == b"existing file"
    assert list(tmp_path.iterdir()) == [path]


def test_long_text_fits_and_xml_characters_are_literal(tmp_path, shipment):
    invoice, order = shipment
    invoice.customer = "CUSTOMER & <SONS> MANUFACTURING COMPANY"
    invoice.line_items[0].part_number = "ABCDEFGHIJKLMN-123456789-REVISION-A"
    path = generate_packing_labels(invoice, order, tmp_path / "labels.pdf", CompanyProfile())
    with fitz.open(path) as document:
        text = document[0].get_text().replace("\n", "")
        assert "CUSTOMER & <SONS>" in text
        assert invoice.line_items[0].part_number in text
        assert not document[0].get_images()


def test_default_filename_is_stable_safe_and_distinct_from_invoice(shipment):
    invoice, _ = shipment
    assert default_labels_filename(invoice) == "PACKING LABELS EX261015.pdf"
    invoice.invoice_number = 'bad/:*?"<>|number'
    assert not any(char in default_labels_filename(invoice) for char in '/:*?"<>|')
    invoice.invoice_number = ""
    assert invoice.entity_id in default_labels_filename(invoice)


def test_job_tag_is_one_packing_label_for_a_po_line(tmp_path, shipment):
    _invoice, order = shipment
    second = order.line_items[1]
    path = packing_labels.generate_job_tag(order, second.entity_id, 7, tmp_path / "tag.pdf",
                                           CompanyProfile(name="Example Shop"))
    with fitz.open(path) as document:
        assert len(document) == 1
        text = document[0].get_text()
        assert "EXAMPLE CUSTOMER" in text and "PART-100" in text and "78325" in text
        assert "\n7\n" in text and "11/15/2026" in text
    order.release_number = 3
    path = packing_labels.generate_job_tag(order, second.entity_id, 7, tmp_path / "tag.pdf",
                                           CompanyProfile(name="Example Shop"))
    with fitz.open(path) as document:
        assert "78325-R03" in document[0].get_text()
    with pytest.raises(ValueError, match="positive whole number"):
        packing_labels.generate_job_tag(order, second.entity_id, 0, tmp_path / "tag.pdf", CompanyProfile())
    with pytest.raises(ValueError, match="no longer exists"):
        packing_labels.generate_job_tag(order, "missing-line", 1, tmp_path / "tag.pdf", CompanyProfile())


def test_job_tag_images_go_to_downloads_job_tags_and_replace_a_reprint(tmp_path, shipment, monkeypatch):
    _invoice, order = shipment
    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "Downloads")
    second = order.line_items[1]
    folder = packing_labels.generate_job_tag_images(order, second.entity_id, 7, company=CompanyProfile())
    assert folder == tmp_path / "Downloads" / "Open ERP - Job Tags" / "JOB TAG 78325 LINE 2 PART-100"
    assert sorted(path.name for path in folder.iterdir()) == ["Label 001.png"]
    with fitz.open(folder.with_suffix(".pdf")) as document:
        assert "\n7\n" in document[0].get_text()
    packing_labels.generate_job_tag_images(order, second.entity_id, 5, company=CompanyProfile())
    with fitz.open(folder.with_suffix(".pdf")) as document:
        assert "\n5\n" in document[0].get_text()


@pytest.fixture
def label_screen(tmp_path, monkeypatch, shipment):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    invoice, order = shipment
    root = tk.Tk()
    root.withdraw()
    frame = gui.InvoicingFrame(root)
    frame.invoice = invoice
    frame._write_header_from_invoice()
    monkeypatch.setattr(gui.PurchaseOrderStore, "load", lambda _identity: order)
    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "Downloads")
    notices, errors, dialogs = [], [], []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **kw: notices.append(a))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **kw: errors.append(a))

    def destination(*args, **kwargs):
        dialogs.append((args, kwargs))
        return tmp_path / "labels.png", True

    monkeypatch.setattr(gui, "generated_destination", destination)
    monkeypatch.setattr(gui, "show_generated_files", lambda *args, **kwargs: notices.append((args, kwargs)))
    yield frame, tmp_path, notices, errors, dialogs
    root.destroy()


def test_gui_label_action_current_shipment_and_overwrite_confirmation(label_screen):
    frame, folder, notices, errors, dialogs = label_screen
    before = deepcopy(frame.invoice)
    frame._generate_packing_labels()
    assert not errors
    assert dialogs[0][0][3] == "PACKING LABELS EX261015.png"
    assert dialogs[0][1]["extension"] == ".png"
    with fitz.open(folder / "labels.pdf") as document:
        assert len(document) == 2 and "\n8\n" in document[0].get_text()
    assert frame.invoice == before
    assert "Actual Size / 100%" in notices[-1][1]["details"]
    assert notices[-1][0][2].is_dir()
    assert (folder / "labels" / "Label 001.png").exists()


def test_gui_cancel_empty_stale_lookup_missing_po_and_generation_failure(label_screen, monkeypatch):
    frame, folder, notices, errors, dialogs = label_screen
    monkeypatch.setattr(gui, "generated_destination", lambda *args, **kwargs: None)
    frame._generate_packing_labels()
    assert not list(folder.glob("*.pdf")) and not errors and not notices
    monkeypatch.setattr(gui.PurchaseOrderStore, "load", lambda _id: None)
    frame._generate_packing_labels()
    assert "no longer exists" in errors[-1][1]
    frame.customer_po_var.set("wrong PO")
    frame._generate_packing_labels()
    assert errors[-1][0] == "Select a Record"
    frame.invoice.line_items.clear()
    frame._generate_packing_labels()
    assert notices[-1][0] == "Packing Labels"


def test_gui_reports_invalid_label_data(label_screen):
    frame, folder, notices, errors, dialogs = label_screen
    frame.invoice.line_items[0].quantity_shipped = 0
    frame._generate_packing_labels()
    assert errors[-1][0] == "Packing Labels Error"
    assert not list(folder.glob("*.pdf")) and not notices


def test_png_export_dimensions_dpi_color_and_gathering_pdf(tmp_path, shipment):
    invoice, order = shipment
    target = tmp_path / default_labels_filename(invoice)
    folder = generate_packing_images(invoice, order, target.with_suffix(".png"), CompanyProfile())
    assert sorted(path.name for path in folder.iterdir()) == ["Label 001.png", "Label 002.png"]
    with Image.open(folder / "Label 001.png") as image:
        assert image.size == (733, 733)
        assert image.info["dpi"] == pytest.approx((300, 300), abs=.1)
        assert image.mode == "RGB"
        assert any(red > 150 and green < 80 and blue < 80
                   for red, green, blue in image.get_flattened_data())
    with fitz.open(target) as document:
        assert len(document) == 2
        assert "\n8\n" in document[0].get_text()
    invoice.line_items.pop()
    generate_packing_images(invoice, order, target.with_suffix(".png"), CompanyProfile())
    assert sorted(path.name for path in folder.iterdir()) == ["Label 001.png"]
    assert not list(tmp_path.glob(".packing-labels-*"))


@pytest.mark.parametrize("metadata_name", ["desktop.ini", "Desktop.ini"])
def test_regenerate_labels_preserves_folder_metadata(tmp_path, shipment, monkeypatch, metadata_name):
    invoice, order = shipment
    target = tmp_path / "labels.png"
    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "Downloads")
    folder = generate_packing_images(invoice, order, target, CompanyProfile())
    destination = packing_labels.copy_labels_to_downloads(invoice, folder)
    metadata = b"[.ShellClassInfo]\r\nInfoTip=Packing labels\r\n"
    for directory in (folder, destination):
        (directory / metadata_name).write_bytes(metadata)
    invoice.line_items.pop()
    invoice.line_items[0].quantity_shipped = 99

    generate_packing_images(invoice, order, target, CompanyProfile())
    packing_labels.copy_labels_to_downloads(invoice, folder)

    for directory in (folder, destination):
        assert (directory / metadata_name).read_bytes() == metadata
        assert (directory / "Label 001.png").is_file()
        assert not (directory / "Label 002.png").exists()
    with fitz.open(target.with_suffix(".pdf")) as document:
        assert len(document) == 1 and "\n99\n" in document[0].get_text()
    packing_labels.copy_labels_to_downloads(invoice, target.with_suffix(".pdf"))
    assert (destination / metadata_name).read_bytes() == metadata
    assert not (destination / "Label 001.png").exists()
    assert (destination / "Packing Labels.pdf").read_bytes() == target.with_suffix(".pdf").read_bytes()


def test_png_invalid_render_preserves_previous_set_and_unrelated_files(tmp_path, shipment):
    invoice, order = shipment
    target = tmp_path / "labels.png"
    folder = generate_packing_images(invoice, order, target, CompanyProfile())
    before = (folder / "Label 001.png").read_bytes()
    invoice.line_items[0].part_number = "LONG" * 1000
    with pytest.raises(ValueError, match="too long"):
        generate_packing_images(invoice, order, target, CompanyProfile())
    assert (folder / "Label 001.png").read_bytes() == before
    (folder / "important.txt").write_text("keep")
    with pytest.raises(ValueError, match="other files"):
        generate_packing_images(invoice, order, target, CompanyProfile())
    assert (folder / "important.txt").read_text() == "keep"


def test_gui_png_default_and_replace_cancel(label_screen, monkeypatch):
    frame, folder, notices, errors, dialogs = label_screen
    monkeypatch.setattr(gui, "generated_destination",
                        lambda *args, **kwargs: (folder / "PACKING LABELS EX261015.png", True))
    frame._generate_packing_labels()
    images = folder / "PACKING LABELS EX261015"
    assert (images / "Label 001.png").exists()
    assert (folder / "PACKING LABELS EX261015.pdf").exists()
    assert not errors and "300-DPI PNG" in notices[-1][1]["details"]
    original = (images / "Label 001.png").read_bytes()
    frame.invoice.line_items[0].quantity_shipped = 99
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **kw: False)
    frame._generate_packing_labels()
    assert (images / "Label 001.png").read_bytes() == original


def test_gui_creates_customer_invoice_folder_for_packing_labels(label_screen, monkeypatch):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from qms_common import generated_files
    from qms_common.document_store import create_document_root

    frame, folder, notices, errors, _dialogs = label_screen
    root = create_document_root(folder / "ERP", "packing-test-root")
    CustomerStore.save(Customer(name=frame.invoice.customer, customer_code="EX"))
    monkeypatch.setattr(generated_files, "current_document_root", lambda: root)
    monkeypatch.setattr(gui, "generated_destination", generated_files.generated_destination)
    frame._generate_packing_labels()
    assert not errors
    managed = list(root.rglob("PACKING LABELS EX261015.pdf"))
    assert len(managed) == 1 and "INVOICES" in managed[0].parts
    downloads = notices[-1][0][2]
    assert (downloads / "Packing Labels.pdf").read_bytes() == managed[0].read_bytes()
    assert (downloads / "Label 001.png").exists()


def test_png_replacement_failure_restores_previous_images(tmp_path, shipment, monkeypatch):
    from invoicing import packing_labels

    invoice, order = shipment
    target = tmp_path / "labels.png"
    folder = generate_packing_images(invoice, order, target, CompanyProfile())
    previous_image = (folder / "Label 001.png").read_bytes()
    previous_pdf = target.with_suffix(".pdf").read_bytes()
    (folder / "desktop.ini").write_bytes(b"Preserve folder metadata")
    replace = packing_labels.os.replace

    def fail_final_pdf(source, destination):
        if destination == target.with_suffix(".pdf"):
            raise PermissionError("PDF is open")
        return replace(source, destination)

    monkeypatch.setattr(packing_labels.os, "replace", fail_final_pdf)
    invoice.line_items[0].quantity_shipped = 99
    with pytest.raises(PermissionError, match="PDF is open"):
        generate_packing_images(invoice, order, target, CompanyProfile())
    assert (folder / "Label 001.png").read_bytes() == previous_image
    assert (folder / "desktop.ini").read_bytes() == b"Preserve folder metadata"
    assert target.with_suffix(".pdf").read_bytes() == previous_pdf


def test_downloads_copy_png_pdf_and_replace_shorter_batch(tmp_path, shipment, monkeypatch):
    invoice, order = shipment
    invoice.invoice_number = "EX.1"
    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "redirected-downloads")
    source = generate_packing_images(
        invoice, order, tmp_path / default_labels_filename(invoice).replace(".pdf", ".png"), CompanyProfile(),
    )
    destination = packing_labels.copy_labels_to_downloads(invoice, source)
    assert destination.parent == tmp_path / "redirected-downloads" / "Open ERP - Packing Slips"
    assert sorted(path.name for path in destination.iterdir()) == [
        "Label 001.png", "Label 002.png", "Packing Labels.pdf",
    ]
    assert (destination / "Label 001.png").read_bytes() == (source / "Label 001.png").read_bytes()
    invoice.line_items.pop()
    generate_packing_images(invoice, order, source.parent / f"{source.name}.png", CompanyProfile())
    packing_labels.copy_labels_to_downloads(invoice, source)
    assert not (destination / "Label 002.png").exists()
    pdf = source.parent / f"{source.name}.pdf"
    packing_labels.copy_labels_to_downloads(invoice, pdf)
    assert [path.name for path in destination.iterdir()] == ["Packing Labels.pdf"]
    (destination / "keep.txt").write_text("keep")
    with pytest.raises(ValueError, match="unrelated"):
        packing_labels.copy_labels_to_downloads(invoice, pdf)
    assert (destination / "keep.txt").read_text() == "keep"
    assert source.exists() and pdf.exists()


def test_download_copy_failure_is_explicit_and_managed_output_survives(label_screen, monkeypatch):
    frame, folder, notices, errors, dialogs = label_screen

    def fail(*args):
        raise PermissionError("Downloads unavailable")

    monkeypatch.setattr(gui, "copy_labels_to_downloads", fail)
    frame._generate_packing_labels()
    assert (folder / "labels.pdf").exists()
    assert not notices
    assert errors[-1][0] == "Packing Labels - Downloads Copy Failed"
    assert "labels were saved" in errors[-1][1]
