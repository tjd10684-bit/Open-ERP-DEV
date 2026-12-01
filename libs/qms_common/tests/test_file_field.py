import tkinter as tk
from pathlib import Path

import pytest

from qms_common import file_field as ff
from qms_common.document_store import create_document_root


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def test_extensions_follow_file_dialog_filetypes():
    assert ff.extensions_from_filetypes([("PDF Files", "*.pdf"), ("Images", "*.PNG *.jpg")]) == {
        ".pdf", ".png", ".jpg",
    }
    assert ff.extensions_from_filetypes([("PDF Files", "*.pdf"), ("All Files", "*.*")]) == frozenset()


def test_dropped_paths_handle_braced_paths_with_spaces(root):
    assert ff.dropped_paths(root, "{C:/My Drive/a b.pdf} C:/x.pdf") == [Path("C:/My Drive/a b.pdf"), Path("C:/x.pdf")]


def test_single_file_from_drop_rejects_wrong_drops(tmp_path):
    pdf = tmp_path / "Drawing.PDF"
    pdf.write_bytes(b"%PDF")
    other = tmp_path / "notes.txt"
    other.write_text("x", encoding="utf-8")

    assert ff.single_file_from_drop([pdf], {".pdf"}) == (pdf, "")
    assert ff.single_file_from_drop([other])[0] == other
    assert "one" in ff.single_file_from_drop([pdf, other], {".pdf"})[1]
    assert "folder" in ff.single_file_from_drop([tmp_path], {".pdf"})[1]
    assert "not a file" in ff.single_file_from_drop([tmp_path / "missing.pdf"], {".pdf"})[1]
    assert ".pdf" in ff.single_file_from_drop([other], {".pdf"}, kind="PDF")[1]


def test_drag_and_drop_loads_into_existing_root(root):
    pytest.importorskip("tkinterdnd2")
    assert ff.enable_drag_and_drop(root) is True
    assert root.tk.call("package", "present", "tkdnd")


def test_drag_and_drop_can_be_disabled_and_fields_still_work(monkeypatch, root, tmp_path):
    monkeypatch.setenv(ff.DISABLE_ENV, "1")
    field = ff.FileField(root)
    assert field.drop_enabled is False
    assert ff.register_file_drop(root, lambda paths: None) is False
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF")
    field.set_path(pdf)
    assert field.path() == pdf


def test_include_children_registers_descendants_but_keeps_field_handlers(root):
    pytest.importorskip("tkinterdnd2")
    area = tk.Frame(root)
    label = tk.Label(area)
    field = ff.FileField(area)
    received = []

    assert ff.register_file_drop(area, received.append, include_children=True)

    assert getattr(label, ff._DROP_REGISTERED)
    assert getattr(field.entry, ff._DROP_REGISTERED)
    assert field.drop_enabled


def test_file_field_drop_validates_type_and_notifies(monkeypatch, root, tmp_path):
    pdf = tmp_path / "plan.pdf"
    pdf.write_bytes(b"%PDF")
    text = tmp_path / "plan.txt"
    text.write_text("x", encoding="utf-8")
    warnings = []
    monkeypatch.setattr(ff.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args[1]))
    changes = []
    field = ff.FileField(root, filetypes=[("PDF Files", "*.pdf")], kind="PDF", on_change=changes.append)

    field.handle_drop([text])
    assert field.variable.get() == ""
    assert warnings and ".pdf" in warnings[0]

    field.handle_drop([pdf])
    assert field.variable.get() == str(pdf)
    assert changes == [pdf]


def test_file_field_stores_root_relative_links_and_flags_missing_files(root, tmp_path):
    document_root = create_document_root(tmp_path / "ERP", "db-1")
    inside = document_root / "900 INBOX" / "cert.pdf"
    inside.write_bytes(b"%PDF")
    outside = tmp_path / "elsewhere.pdf"
    outside.write_bytes(b"%PDF")
    current_root = {"path": document_root}
    field = ff.FileField(root, root_provider=lambda: current_root["path"])

    field.set_path(inside)
    assert field.variable.get() == "900 INBOX/cert.pdf"
    assert field.path() == inside
    root.update_idletasks()
    assert not field.status_label.winfo_ismapped() and field.status_label.grid_info() == {}

    field.set_path(outside)
    assert field.variable.get() == str(outside)

    field.variable.set("900 INBOX/missing.pdf")
    assert field.status_label.grid_info() != {}
    current_root["path"] = None
    field.variable.set("900 INBOX/cert.pdf")
    assert field.path() is None
    assert field.status_label.grid_info() == {}


def test_file_field_browse_uses_dialog_selection(monkeypatch, root, tmp_path):
    pdf = tmp_path / "picked.pdf"
    pdf.write_bytes(b"%PDF")
    seen = {}

    def ask(**kwargs):
        seen.update(kwargs)
        return str(pdf)

    monkeypatch.setattr(ff.filedialog, "askopenfilename", ask)
    field = ff.FileField(root, title="Select PDF", filetypes=[("PDF Files", "*.pdf")])
    field.browse()
    assert field.variable.get() == str(pdf)
    assert seen["title"] == "Select PDF"
    assert seen["filetypes"] == [("PDF Files", "*.pdf")]


def test_suite_database_picker_opens_a_dropped_database(monkeypatch, root, tmp_path):
    from qms_common import database_picker
    from qms_common.database import DatabaseRegistry, create_database_file

    database = create_database_file(tmp_path / "dropped.sqlite3")
    configured = []
    monkeypatch.setattr(database_picker, "configure_database", configured.append)
    warnings = []
    monkeypatch.setattr(database_picker.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args[1]))
    picker = database_picker.DatabasePicker(root, DatabaseRegistry(tmp_path / "databases.json"))

    picker.handle_drop([tmp_path])
    assert warnings and picker.selected_path is None

    picker.handle_drop([database])
    assert picker.selected_path == database.resolve()
    assert configured == [database.resolve()]


@pytest.mark.skipif(not hasattr(__import__("os"), "startfile"), reason="Windows OLE drop handler")
def test_file_field_receives_a_windows_shell_drop(root, tmp_path):
    pytest.importorskip("tkinterdnd2")
    pdf = tmp_path / "My Cert 01.pdf"
    pdf.write_bytes(b"%PDF")
    changes = []
    field = ff.FileField(root, filetypes=[("PDF Files", "*.pdf")], on_change=changes.append)
    field.pack()
    root.update()
    x, y = field.entry.winfo_rootx() + 5, field.entry.winfo_rooty() + 5

    root.tk.call("tkdnd::olednd::HandleDragEnter", str(field.entry), ["CF_HDROP"], ["copy"], [], x, y, [])
    action = root.tk.call("tkdnd::olednd::HandleDrop", str(field.entry), [], x, y, "CF_HDROP", [str(pdf)])

    assert str(action) == "copy"
    assert changes == [pdf]
