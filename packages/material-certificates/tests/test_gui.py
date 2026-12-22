import tkinter as tk

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from material_certificates import gui
from material_certificates import labels
from material_certificates.persistence import Certificate, CertificateStore
from qms_common import database, document_store


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    db = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", db)
    document_store.setup_document_root(tmp_path / "ERP", database_path=db)
    root = tk.Tk()
    root.withdraw()
    frame = gui.CertificateRegistryFrame(root)
    errors, infos = [], []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: infos.append(a))
    monkeypatch.setattr(labels, "downloads_folder", lambda: tmp_path / "Downloads")
    yield frame, errors, infos
    root.destroy()


def test_form_registers_searches_updates_and_reuses_existing_pdf(frame, tmp_path, monkeypatch):
    screen, errors, infos = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    screen.variables["cert_number"].set("123")
    screen.variables["supplier"].set("Supply Co")
    screen.variables["heat_number"].set("Heat 77")
    screen.file.set_path(source)
    screen.save()
    assert not errors
    internal_id = screen.current.entity_id
    path = CertificateStore.pdf(screen.current)
    screen.variables["material"].set("304")
    screen.save()
    assert CertificateStore.load(internal_id).material == "304"
    screen.list.search.set("supply 77")
    assert screen.list.tree.get_children("") == (internal_id,)
    screen.list.search.set("missing")
    assert screen.list.tree.get_children("") == ()
    screen.new()
    screen.variables["cert_number"].set("123")
    screen.file.set_path(source)
    screen.save()
    assert screen.current.entity_id == internal_id
    assert infos and "already registered" in infos[0][1]
    assert CertificateStore.pdf(screen.current) == path
    screen.variables["notes"].set("Unsaved")
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: None)
    assert not screen.confirm_discard()
    screen.new()
    assert screen.current.entity_id == internal_id


@pytest.mark.parametrize("available_only", [False, True])
def test_multiline_material_preview_and_selected_details(frame, tmp_path, available_only):
    screen, errors, _ = frame
    source = tmp_path / "multiline.pdf"
    source.write_bytes(b"%PDF multiline")
    material = "Extreme-Strength Highly Machinable\n1144 Carbon Steel, 1 inch"
    record, _ = CertificateStore.register(Certificate(
        cert_number="MULTI", material=material, material_class="STAINLESS STEEL", material_subclass="316L",
    ), source)
    listing = gui.CertificateList(screen, available_only=available_only)
    try:
        assert listing.tree.set(record.entity_id, "material") == (
            "Extreme-Strength Highly Machinable 1144 Carbon Steel, 1 inch"
        )
        listing.tree.selection_set(record.entity_id)
        screen.update()
        assert listing.material_detail.get("1.0", "end-1c") == material
        assert str(listing.material_detail.cget("state")) == "disabled"
        listing.search.set("1144 carbon")
        screen.update()
        assert listing.tree.get_children() == (record.entity_id,)
        assert listing.material_detail.get("1.0", "end-1c") == material
        listing.search.set("no matching certificate")
        screen.update()
        assert listing.material_detail.get("1.0", "end-1c") == ""
        updated = CertificateStore.load(record.entity_id)
        assert updated.material == material
        assert (updated.material_class, updated.material_subclass) == ("STAINLESS STEEL", "316L")
        assert not errors
    finally:
        listing.destroy()


def test_saving_other_metadata_preserves_multiline_material(frame, tmp_path):
    screen, errors, _ = frame
    source = tmp_path / "multiline.pdf"
    source.write_bytes(b"%PDF multiline")
    material = "First line\nSecond line"
    record, _ = CertificateStore.register(Certificate(cert_number="MULTI", material=material), source)
    screen.list.refresh()
    screen.list.tree.selection_set(record.entity_id)
    screen.update()
    assert screen.variables["material"].get() == material
    assert screen.list.material_detail.get("1.0", "end-1c") == material
    screen.variables["notes"].set("Updated notes")
    screen.save()
    assert not errors
    assert CertificateStore.load(record.entity_id).material == material


def test_new_material_line_keeps_pdf_and_creates_separate_spec_and_restores_draft(frame, tmp_path):
    screen, errors, _ = frame
    source = tmp_path / "packet.pdf"
    source.write_bytes(b"%PDF shared packet")
    screen.variables["cert_number"].set("ORDER-001")
    screen.variables["supplier"].set("Supplier")
    screen.variables["material"].set("316 SQ")
    screen.variables["heat_number"].set("H1")
    screen.file.set_path(source)
    screen.save()
    first = screen.current
    screen.new_material_line()
    assert screen.current is None and screen.separate_material
    assert screen.has_unsaved_changes()
    assert screen.variables["supplier"].get() == "Supplier"
    assert screen.variables["material"].get() == ""
    screen.variables["cert_number"].set("ORDER-002")
    screen.variables["material"].set("316 RD")
    screen.variables["heat_number"].set("H2")
    draft = screen.session_draft()
    screen.display(None)
    assert not screen.separate_material
    screen.session_restore(draft)
    assert screen.separate_material
    screen.save()
    assert not errors
    second = screen.current
    assert not screen.separate_material
    assert second.entity_id != first.entity_id and second.file_path == first.file_path
    assert CertificateStore.load(first.entity_id) == first
    assert len(screen.list.tree.get_children()) == 2


def test_supplier_choices_and_validation(frame):
    screen, errors, _ = frame
    CustomerStore.save(Customer(name="Customer"))
    CustomerStore.save(Customer(name="Supplier", is_customer=False, is_supplier=True))
    CustomerStore.save(Customer(name="Both", is_supplier=True))
    CustomerStore.save(Customer(name="Inactive", is_supplier=True, inactive=True))
    screen.supplier.tk.call(screen.supplier.cget("postcommand"))
    assert list(screen.supplier.cget("values")) == ["Both", "Supplier"]
    assert [row.value for row in screen.supplier.suggestions.search("ppl")] == ["Supplier"]
    screen.save()
    assert errors and "Select a PDF" in errors[0][1]


def test_inactive_supplier_stays_on_saved_certificate_but_is_not_offered(frame, tmp_path):
    screen, errors, _ = frame
    contact = Customer(name="Former Supplier", customer_code="OLD", is_customer=False, is_supplier=True)
    CustomerStore.save(contact)
    source = tmp_path / "old-certificate.pdf"
    source.write_bytes(b"%PDF old supplier")
    saved, _ = CertificateStore.register(Certificate(cert_number="OLD-1", supplier=contact.name), source)
    screen.display(saved)
    contact.inactive = True
    CustomerStore.save(contact)
    screen.supplier.tk.call(screen.supplier.cget("postcommand"))
    assert contact.name not in screen.supplier.cget("values")
    assert screen.supplier.suggestions.search("OLD") == []
    assert screen.variables["supplier"].get() == contact.name
    screen.variables["notes"].set("Historical note")
    screen.save()
    assert CertificateStore.load(saved.entity_id).supplier == contact.name
    assert CertificateStore.load(saved.entity_id).notes == "Historical note"
    contact.inactive = False
    CustomerStore.save(contact)
    screen.supplier.tk.call(screen.supplier.cget("postcommand"))
    assert [result.value for result in screen.supplier.suggestions.search("OLD")] == [contact.name]
    assert errors == []


def test_picker_returns_selected_id_without_copying(frame, tmp_path):
    screen, errors, _ = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    screen.variables["cert_number"].set("123")
    screen.file.set_path(source)
    screen.save()
    assert not errors
    record = screen.current

    def choose():
        window = next(widget for widget in screen.winfo_children() if isinstance(widget, tk.Toplevel))
        listing = next(widget for widget in window.winfo_children() if isinstance(widget, gui.CertificateList))
        listing.tree.selection_set(record.entity_id)
        buttons = next(widget for widget in window.winfo_children() if type(widget) is gui.ttk.Frame)
        next(button for button in buttons.winfo_children() if button.cget("text") == "Use Selected").invoke()

    screen.after(100, choose)
    chosen = gui.choose_certificate(screen)
    assert chosen.entity_id == record.entity_id
    assert len(CertificateStore.list_records()) == 1


def test_finished_checkbox_retains_registry_row_but_excludes_picker(frame, tmp_path, monkeypatch):
    screen, errors, _ = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    screen.variables["cert_number"].set("123")
    screen.file.set_path(source)
    screen.save()
    record_id = screen.current.entity_id
    screen.is_finished.set(True)
    assert screen.snapshot() != screen.saved
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: None)
    screen.new()
    assert screen.current.entity_id == record_id
    screen.save()
    assert not errors
    assert CertificateStore.load(record_id).is_finished
    assert screen.list.tree.get_children("") == (record_id,)
    assert screen.list.tree.set(record_id, "status") == "Used / Finished"
    assert CertificateStore.pdf(screen.current).is_file()
    seen = []

    def cancel_picker():
        window = next(widget for widget in screen.winfo_children() if isinstance(widget, tk.Toplevel))
        listing = next(widget for widget in window.winfo_children() if isinstance(widget, gui.CertificateList))
        seen.append(listing.tree.get_children(""))
        window.destroy()

    screen.after(100, cancel_picker)
    assert gui.choose_certificate(screen) is None
    assert seen == [()]
    screen.is_finished.set(False)
    screen.save()
    available = gui.CertificateList(screen, available_only=True)
    assert available.tree.get_children("") == (record_id,)
    available.destroy()


def test_picker_rechecks_status_if_material_finishes_while_dialog_is_open(frame, tmp_path):
    screen, errors, _ = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    screen.variables["cert_number"].set("123")
    screen.file.set_path(source)
    screen.save()
    record = screen.current

    def choose_finished():
        window = next(widget for widget in screen.winfo_children() if isinstance(widget, tk.Toplevel))
        listing = next(widget for widget in window.winfo_children() if isinstance(widget, gui.CertificateList))
        listing.tree.selection_set(record.entity_id)
        record.is_finished = True
        CertificateStore.save_metadata(record)
        buttons = next(widget for widget in window.winfo_children() if type(widget) is gui.ttk.Frame)
        next(button for button in buttons.winfo_children() if button.cget("text") == "Use Selected").invoke()
        assert window.winfo_exists()
        window.destroy()

    screen.after(100, choose_finished)
    assert gui.choose_certificate(screen) is None
    assert errors and "Used / Finished" in errors[-1][1]


@pytest.mark.parametrize("layout", ["registry", "picker"])
def test_saved_rows_are_visible_and_clickable_after_refresh_and_search(frame, tmp_path, layout):
    screen, errors, _ = frame
    source = tmp_path / "visible.pdf"
    source.write_bytes(b"%PDF visible")
    screen.variables["cert_number"].set("TEST-266-0158")
    screen.file.set_path(source)
    screen.save()
    assert not errors
    record_id = screen.current.entity_id
    root = screen.winfo_toplevel()
    root.geometry("1100x750+0+0")
    root.attributes("-topmost", True)
    root.deiconify()
    if layout == "registry":
        screen.pack(fill=tk.BOTH, expand=True)
        listing = screen.list
    else:
        listing = gui.CertificateList(root)
        listing.pack(fill=tk.BOTH, expand=True)
    try:
        for search in ("", "266-0158"):
            listing.search.set(search)
            listing.refresh()
            root.update()
            assert listing.tree.get_children("") == (record_id,)
            bounds = listing.tree.bbox(record_id, "cert_number")
            assert bounds
            x, y, width, height = bounds
            row_x, row_y = x + width // 2, y + height // 2
            assert root.winfo_containing(
                listing.tree.winfo_rootx() + row_x,
                listing.tree.winfo_rooty() + row_y,
            ) == listing.tree
            listing.tree.event_generate("<Button-1>", x=row_x, y=row_y)
            root.update()
            assert listing.tree.selection() == (record_id,)
    finally:
        root.withdraw()


def test_label_action_saves_png_beside_cert_and_copies_to_downloads(frame, tmp_path, monkeypatch):
    screen, errors, _ = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    screen.variables["cert_number"].set("266-0158")
    screen.variables["material_tag"].set("1144 Carbon Steel, 3/4 Sq Bar")
    screen.file.set_path(source)
    screen.save()
    prompts = []
    monkeypatch.setattr(gui, "show_generated_files", lambda *args, **kwargs: prompts.append((args, kwargs)))
    screen.material_label()
    assert not errors
    stored = CertificateStore.pdf(screen.current)
    output = stored.parent / "Labels" / f"Material Tag {screen.current.entity_id}.png"
    download_folder = tmp_path / "Downloads" / "Open ERP - Material Labels"
    assert output.is_file()
    assert (download_folder / output.name).read_bytes() == output.read_bytes()
    assert prompts[-1][0][2] == download_folder / output.name
    assert prompts[-1][1]["folder"] == download_folder
    assert "Actual Size / 100%" in prompts[-1][1]["details"]
    assert "P-touch Editor" in prompts[-1][1]["details"]
    assert "62 x 88 mm" in prompts[-1][1]["details"]
    assert "88 mm label length" in prompts[-1][1]["details"]
    assert str(output) not in prompts[-1][1]["erp_message"]
    assert CertificateStore.pdf(screen.current).read_bytes() == source.read_bytes()


def test_material_tag_line_hint_updates_and_save_rejects_overlong_text(frame, tmp_path):
    screen, errors, _ = frame
    assert screen.material_tag_hint.get().startswith("Required")
    screen.variables["material_tag"].set("1144 Carbon Steel, 3/4 Sq Bar")
    assert screen.material_tag_hint.get().startswith("Fits: ")
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    screen.variables["cert_number"].set("123")
    screen.variables["material_tag"].set("X" * 200)
    assert "too long" in screen.material_tag_hint.get()
    screen.file.set_path(source)
    screen.save()
    assert screen.current is None
    assert errors and "too long" in errors[-1][1]


def test_label_action_requires_material_tag_line(frame, tmp_path):
    screen, errors, _ = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    screen.variables["cert_number"].set("123")
    screen.variables["material"].set("Full supplier specification")
    screen.file.set_path(source)
    screen.save()
    screen.material_label()
    assert "Enter a Material Tag Line" in errors[-1][1]
    assert not list(CertificateStore.pdf(screen.current).parent.glob("Labels/*.png"))


def test_label_action_rejects_unsaved_edits(frame, tmp_path, monkeypatch):
    screen, errors, _ = frame
    warnings = []
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    screen.variables["cert_number"].set("266-0158")
    screen.file.set_path(source)
    screen.save()
    stored = CertificateStore.pdf(screen.current)
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warnings.append(a))
    screen.variables["heat_number"].set("Unsaved heat")
    screen.material_label()
    assert warnings and "Save your changes" in warnings[-1][1]
    assert not errors
    assert not (stored.parent / "Labels").exists()
    assert stored.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("case", ["missing", "changed", "download-error", "generation-error"])
def test_label_action_reports_unavailable_cert_and_output_failures(frame, tmp_path, monkeypatch, case):
    screen, errors, _ = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF certificate")
    screen.variables["cert_number"].set("123")
    screen.variables["material_tag"].set("304 SS")
    screen.file.set_path(source)
    screen.save()
    stored = CertificateStore.pdf(screen.current)
    prompts = []
    monkeypatch.setattr(gui, "show_generated_files", lambda *a, **k: prompts.append(a))

    def fail(*args, **kwargs):
        raise OSError("Access denied")

    if case == "missing":
        stored.unlink()
    elif case == "changed":
        stored.write_bytes(b"changed")
    elif case == "download-error":
        monkeypatch.setattr(gui, "copy_label_to_downloads", fail)
    elif case == "generation-error":
        monkeypatch.setattr(gui, "save_material_label", fail)
    screen.material_label()
    assert errors
    if case == "download-error":
        assert list((stored.parent / "Labels").glob("*.png"))
        assert "managed label was saved" in errors[-1][1]
        assert "do not assume the Downloads copy is current" in errors[-1][1]
        assert not prompts
    else:
        assert not (stored.parent / "Labels").exists()
        assert not prompts


def test_label_action_requires_a_selected_record(frame, monkeypatch):
    screen, errors, infos = frame
    monkeypatch.setattr(gui, "save_material_label", lambda record: pytest.fail("No selection"))
    screen.material_label()
    assert not errors
    assert "Select a certificate first" in infos[-1][1]
