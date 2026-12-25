import shutil
import tkinter as tk
import fitz
import pytest

from qms_common import generated_files, pdf_packet
from qms_common.document_store import DocumentStoreError


def make_pdf(path, *pages):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as document:
        for text in pages:
            document.new_page().insert_text((72, 72), text)
        document.save(path)
    return path


def texts(path):
    with fitz.open(path) as document:
        return [page.get_text().strip() for page in document]


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


@pytest.fixture(autouse=True)
def isolate_convenience_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files", lambda *args, **kwargs: None)
    monkeypatch.setattr(generated_files, "open_file", lambda path: pdf_packet.open_file(path))


def test_unique_content_not_filename_and_stable_order(tmp_path):
    first = make_pdf(tmp_path / "first" / "report.pdf", "FIRST", "SECOND")
    same_name = make_pdf(tmp_path / "second" / "report.pdf", "DIFFERENT")
    copy = tmp_path / "copied.pdf"
    shutil.copyfile(first, copy)
    documents = pdf_packet.unique_pdfs([first, same_name, copy, first])
    assert [document.path for document in documents] == [first, same_name]
    assert documents[0].copies == (first, copy)
    assert documents[1].copies == (same_name,)
    packet = pdf_packet.combine_pdfs(documents, tmp_path / "packet.pdf")
    assert texts(packet) == ["FIRST", "SECOND", "DIFFERENT"]
    assert texts(first) == ["FIRST", "SECOND"]


def test_selected_subset_and_output_overwrite_are_atomic(tmp_path):
    first = make_pdf(tmp_path / "first.pdf", "FIRST")
    second = make_pdf(tmp_path / "second.pdf", "SECOND")
    destination = make_pdf(tmp_path / "packet.pdf", "OLD PACKET")
    documents = pdf_packet.unique_pdfs([first, second])
    pdf_packet.combine_pdfs(documents[1:], destination)
    assert texts(destination) == ["SECOND"]
    assert not list(tmp_path.glob(".open-erp-packet-*"))


def test_versioned_packets_keep_every_successful_selection(tmp_path):
    first = make_pdf(tmp_path / "first.pdf", "FIRST")
    second = make_pdf(tmp_path / "second.pdf", "SECOND")
    documents = pdf_packet.unique_pdfs([first, second])
    target = tmp_path / "packet.pdf"
    original = pdf_packet.combine_pdfs(documents, target, keep_versions=True)
    before = original.read_bytes()
    subset = pdf_packet.combine_pdfs(documents[1:], target, keep_versions=True)
    repeated = pdf_packet.combine_pdfs(documents[1:], target, keep_versions=True)
    second.write_bytes(b"changed since gathering")
    with pytest.raises(DocumentStoreError, match="changed after gathering"):
        pdf_packet.combine_pdfs(documents, target, keep_versions=True)
    assert sorted(tmp_path.glob("packet*.pdf")) == sorted([original, subset, repeated])
    assert original == target and original.read_bytes() == before
    assert texts(original) == ["FIRST", "SECOND"]
    assert texts(subset) == texts(repeated) == ["SECOND"]
    assert not list(tmp_path.glob(".open-erp-packet-*"))


@pytest.mark.parametrize("copy", [False, True])
def test_cannot_overwrite_deselected_source_or_duplicate(tmp_path, copy):
    first = make_pdf(tmp_path / "first.pdf", "FIRST")
    duplicate = tmp_path / "copy.pdf"
    shutil.copyfile(first, duplicate)
    second = make_pdf(tmp_path / "second.pdf", "SECOND")
    documents = pdf_packet.unique_pdfs([first, duplicate, second])
    protected = [path for document in documents for path in document.copies]
    with pytest.raises(DocumentStoreError, match="source document"):
        pdf_packet.combine_pdfs(documents[1:], duplicate if copy else first, protected_paths=protected)
    assert texts(first) == texts(duplicate) == ["FIRST"]


@pytest.mark.parametrize("problem", ["changed", "missing", "corrupt", "encrypted"])
def test_failure_does_not_replace_existing_packet(tmp_path, problem):
    source = make_pdf(tmp_path / "source.pdf", "SOURCE")
    if problem == "corrupt":
        source.write_bytes(b"not a pdf")
    elif problem == "encrypted":
        with fitz.open(source) as document:
            encrypted = tmp_path / "encrypted.pdf"
            document.save(encrypted, encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="secret")
        source = encrypted
    documents = pdf_packet.unique_pdfs([source])
    destination = make_pdf(tmp_path / "packet.pdf", "PREVIOUS")
    old_bytes = destination.read_bytes()
    if problem == "changed":
        source.write_bytes(b"modified")
    elif problem == "missing":
        source.unlink()
    with pytest.raises(DocumentStoreError, match="Could not combine"):
        pdf_packet.combine_pdfs(documents, destination)
    assert destination.read_bytes() == old_bytes
    assert not list(tmp_path.glob(".open-erp-packet-*"))


def test_requires_selection_and_pdf_extension(tmp_path):
    with pytest.raises(DocumentStoreError, match="Select"):
        pdf_packet.combine_pdfs([], tmp_path / "output.pdf")
    source = make_pdf(tmp_path / "source.pdf", "SOURCE")
    with pytest.raises(DocumentStoreError, match="extension"):
        pdf_packet.combine_pdfs(pdf_packet.unique_pdfs([source]), tmp_path / "output.xlsx")


def test_checklist_selection_preview_and_combine(root, tmp_path, monkeypatch):
    first = make_pdf(tmp_path / "first.pdf", "FIRST")
    second = make_pdf(tmp_path / "second.pdf", "SECOND")
    destination = tmp_path / "packet.pdf"
    opened = []
    messages = []
    monkeypatch.setattr(pdf_packet, "open_file", opened.append)
    monkeypatch.setattr(pdf_packet.messagebox, "showinfo", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(pdf_packet, "generated_destination", lambda *args, **kwargs: (destination, True))
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([first, second]), initialdir=tmp_path, filename="packet.pdf",
    )
    assert dialog.selected == {0, 1}
    dialog._select_all(False)
    dialog.save()
    assert not destination.exists()
    dialog._select_all(True)
    dialog.tree.focus("0")
    assert dialog._toggle_focused(None) == "break"
    assert dialog.selected == {1}
    assert dialog.tree.set("0", "include") == "[ ]"
    dialog.tree.selection_set("1")
    dialog.preview()
    assert opened == [second]
    dialog.save()
    copy = tmp_path / "Downloads" / "Open ERP - Document Packets" / destination.name
    assert opened == [second, copy]
    assert copy.read_bytes() == destination.read_bytes()
    assert texts(destination) == ["SECOND"]
    assert "1 of 2" in dialog.count_var.get()
    dialog.window.destroy()


def test_packet_automatically_saves_in_record_folder_and_excludes_previous_packets(root, tmp_path, monkeypatch):
    from qms_common.document_gathering import DocumentCollector

    erp = tmp_path / "ERP"
    source = make_pdf(erp / "job" / "source.pdf", "SOURCE")
    packet_folder = erp / "job" / "DOCUMENT PACKETS"
    packet_folder.mkdir()
    make_pdf(packet_folder / "old.pdf", "OLD PACKET")
    monkeypatch.setattr(generated_files, "current_document_root", lambda: erp)
    opened = []
    monkeypatch.setattr(pdf_packet, "open_file", opened.append)
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([source]), initialdir=packet_folder, filename="packet.pdf",
    )
    try:
        dialog.save()
        target = packet_folder / "packet.pdf"
        copy = tmp_path / "Downloads" / "Open ERP - Document Packets" / target.name
        assert texts(target) == ["SOURCE"] and copy.read_bytes() == target.read_bytes()
        assert opened == [copy]
        collector = DocumentCollector(erp, lambda *_args: None)
        collector.scan(erp / "job")
        collector.add(target, "Other Documents")
        assert collector.gathered.paths == [source]
    finally:
        dialog.window.destroy()


def test_category_headers_are_not_documents(root, tmp_path, monkeypatch):
    first = make_pdf(tmp_path / "drawing.pdf", "DRAWING")
    second = make_pdf(tmp_path / "invoice.pdf", "INVOICE")
    opened, messages = [], []
    monkeypatch.setattr(pdf_packet, "open_file", opened.append)
    monkeypatch.setattr(pdf_packet.messagebox, "showinfo", lambda *a, **k: messages.append(a))
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([first, second]), initialdir=tmp_path, filename="packet.pdf",
        categories={first: "Manufacturing Drawings", second: "Invoice"},
    )
    try:
        groups = dialog.tree.get_children()
        assert [dialog.tree.item(group, "text") for group in groups] == ["Manufacturing Drawings", "Invoice"]
        assert dialog.tree.get_children(groups[0]) == ("0",)
        dialog.tree.focus(groups[0])
        dialog._toggle_focused(None)
        assert dialog.selected == {0, 1}
        dialog.tree.selection_set(groups[0])
        dialog.preview()
        dialog.delete_selected()
        assert not opened
        assert first.exists() and second.exists()
        dialog.tree.selection_set("1")
        dialog.preview()
        assert opened == [second]
        dialog._populate_documents()
        assert dialog.tree.parent("1") == "group-1"
    finally:
        dialog.window.destroy()


def test_other_po_documents_start_unchecked_and_can_be_shown(root, tmp_path):
    selected = make_pdf(tmp_path / "selected.pdf", "SELECTED PO")
    other = make_pdf(tmp_path / "other.pdf", "OTHER PO")
    documents = pdf_packet.unique_pdfs([selected, other])
    categories = {
        selected.resolve(): "Inspection Reports",
        other.resolve(): "Other PO Documents - PO-2",
    }
    dialog = pdf_packet.PdfPacketDialog(
        root, documents, initialdir=tmp_path, filename="packet.pdf",
        categories=categories, initially_excluded_paths={other},
    )
    try:
        assert dialog.selected == {0}
        groups = dialog.tree.get_children()
        assert [dialog.tree.item(group, "text") for group in groups] == ["Inspection Reports"]
        assert "1 other-PO PDFs hidden" in dialog.count_var.get()
        dialog._show_other_po_documents.set(True)
        dialog._populate_documents()
        groups = dialog.tree.get_children()
        assert [dialog.tree.item(group, "text") for group in groups] == [
            "Inspection Reports", "Other PO Documents - PO-2",
        ]
        assert dialog.tree.get_children(groups[1]) == ("1",)
        dialog._select_all(True)
        assert dialog.selected == {0, 1}
        dialog._select_all(False)
        assert not dialog.selected
    finally:
        dialog.window.destroy()


def test_checklist_reports_incomplete_gather_and_open_failure(root, tmp_path, monkeypatch):
    source = make_pdf(tmp_path / "source.pdf", "SOURCE")
    destination = tmp_path / "packet.pdf"
    warnings, errors = [], []
    monkeypatch.setattr(pdf_packet.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    monkeypatch.setattr(pdf_packet.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    monkeypatch.setattr(pdf_packet, "generated_destination", lambda *args, **kwargs: (destination, True))

    def fail_open(path):
        raise OSError("No PDF viewer")

    monkeypatch.setattr(pdf_packet, "open_file", fail_open)
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([source]), initialdir=tmp_path, filename="packet.pdf",
        warnings=["missing certificate.pdf"],
    )
    dialog.save()
    assert texts(destination) == ["SOURCE"]
    assert "missing certificate.pdf" in warnings[0][1]
    assert "packet.pdf" in errors[0][1] and "No PDF viewer" in errors[0][1]
    dialog.window.destroy()


def test_before_output_blocks_preview_and_combine_after_save_dialog(root, tmp_path, monkeypatch):
    source = make_pdf(tmp_path / "source.pdf", "SOURCE")
    destination = tmp_path / "packet.pdf"
    opened, errors, checks = [], [], []
    monkeypatch.setattr(pdf_packet, "open_file", opened.append)
    monkeypatch.setattr(pdf_packet.messagebox, "showerror", lambda *a, **k: errors.append(a))
    changed = False

    def validate():
        checks.append(changed)
        if changed:
            raise ValueError("The PO changed during review.")

    def choose_destination(*args, **kwargs):
        nonlocal changed
        changed = True
        return destination, True

    monkeypatch.setattr(pdf_packet, "generated_destination", choose_destination)
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([source]), initialdir=tmp_path, filename="packet.pdf",
        before_output=validate,
    )
    try:
        dialog.tree.selection_set("0")
        dialog.preview()
        assert opened == [source]
        dialog.save()
        assert checks == [False, False, True]
        assert not destination.exists()
        dialog.preview()
        assert len(errors) == 2 and opened == [source]
    finally:
        dialog.window.destroy()


@pytest.mark.parametrize("grouped", [True, False])
def test_delete_highlighted_only_confirms_paths_and_promotes_identical_copy(root, tmp_path, monkeypatch, grouped):
    first = make_pdf(tmp_path / "first.pdf", "FIRST")
    duplicate = tmp_path / "duplicate.pdf"
    shutil.copyfile(first, duplicate)
    second = make_pdf(tmp_path / "second.pdf", "SECOND")
    third = make_pdf(tmp_path / "third.pdf", "THIRD")
    confirmations = []
    monkeypatch.setattr(pdf_packet.messagebox, "askyesno",
                        lambda *a, **k: confirmations.append((a, k)) or True)
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([first, duplicate, second, third]),
        initialdir=tmp_path, filename="packet.pdf",
        categories={first: "Drawings", duplicate: "Drawings", second: "Invoice", third: "Invoice"}
        if grouped else None,
    )
    try:
        dialog._toggle(0)  # Deletion follows highlight, not inclusion.
        dialog.tree.selection_set("0", "1")
        dialog.delete_selected()
        assert not first.exists() and not second.exists()
        assert duplicate.exists() and third.exists()
        assert str(first) in confirmations[0][0][1] and str(second) in confirmations[0][0][1]
        assert confirmations[0][1]["default"] == "no"
        assert [item.path for item in dialog.documents] == [duplicate, third]
        assert dialog.documents[0].copies == (duplicate,)
        assert dialog.selected == {1}
        assert dialog.tree.set("0", "include") == "[ ]"
        assert "1 of 2" in dialog.count_var.get()
        if grouped:
            groups = dialog.tree.get_children()
            assert [dialog.tree.item(group, "text") for group in groups] == ["Drawings", "Invoice"]
            assert dialog.tree.get_children(groups[0]) == ("0",)
        packet = pdf_packet.combine_pdfs(dialog.documents, tmp_path / "combined.pdf")
        assert texts(packet) == ["FIRST", "THIRD"]
    finally:
        dialog.window.destroy()


def test_delete_cancel_and_no_highlight_preserve_files(root, tmp_path, monkeypatch):
    source = make_pdf(tmp_path / "source.pdf", "SOURCE")
    notices = []
    monkeypatch.setattr(pdf_packet.messagebox, "showinfo", lambda *a, **k: notices.append(a))
    monkeypatch.setattr(pdf_packet.messagebox, "askyesno", lambda *a, **k: False)
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([source]), initialdir=tmp_path, filename="packet.pdf",
    )
    try:
        dialog.delete_selected()
        assert notices and source.exists()
        dialog.tree.selection_set("0")
        dialog.delete_selected()
        assert source.exists() and len(dialog.documents) == 1
        assert str(dialog.delete_button.cget("state")) == "normal"
    finally:
        dialog.window.destroy()


@pytest.mark.parametrize("problem", ["changed", "missing", "generated"])
def test_delete_refuses_invalid_selection_before_any_removal(root, tmp_path, monkeypatch, problem):
    first = make_pdf(tmp_path / "first.pdf", "FIRST")
    second = make_pdf(tmp_path / "second.pdf", "SECOND")
    errors = []
    monkeypatch.setattr(pdf_packet.messagebox, "showerror", lambda *a, **k: errors.append(a))

    def confirm(*args, **kwargs):
        if problem == "changed":
            second.write_bytes(b"replaced after confirmation")
        elif problem == "missing":
            second.unlink()
        return True

    monkeypatch.setattr(pdf_packet.messagebox, "askyesno", confirm)
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([first, second]), initialdir=tmp_path, filename="packet.pdf",
        non_deletable_paths=[second] if problem == "generated" else [],
    )
    try:
        dialog.tree.selection_set("0", "1")
        dialog.delete_selected()
        assert errors and first.exists()
        assert len(dialog.documents) == 2
    finally:
        dialog.window.destroy()


def test_delete_partial_permission_failure_refreshes_successes_and_reports_failed_path(root, tmp_path, monkeypatch):
    from pathlib import Path

    first = make_pdf(tmp_path / "first.pdf", "FIRST")
    second = make_pdf(tmp_path / "second.pdf", "SECOND")
    errors = []
    monkeypatch.setattr(pdf_packet.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(pdf_packet.messagebox, "askyesno", lambda *a, **k: True)
    original = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == second:
            raise PermissionError("File is open")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    dialog = pdf_packet.PdfPacketDialog(
        root, pdf_packet.unique_pdfs([first, second]), initialdir=tmp_path, filename="packet.pdf",
    )
    try:
        dialog.tree.selection_set("0", "1")
        dialog.delete_selected()
        assert not first.exists() and second.exists()
        assert [item.path for item in dialog.documents] == [second]
        assert dialog.selected == {0}
        assert "Deleted 1" in errors[0][1] and str(second) in errors[0][1]
    finally:
        dialog.window.destroy()
