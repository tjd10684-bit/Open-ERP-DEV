import tkinter as tk
from pathlib import PurePosixPath

import pytest

from qms_common import document_window, documents, folder_actions
from qms_common.document_store import DocumentStoreError, write_folder_tag


@pytest.fixture
def record(tmp_path):
    folder = tmp_path / "ERP" / "PART" / "REV A"
    for name in ("DRAWINGS", "PROGRAMS"):
        (folder / name).mkdir(parents=True)
    return folder


@pytest.fixture
def tk_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


def write(path, text="data"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_suggested_folder_uses_existing_subfolders_only(record, tmp_path):
    assert documents.suggested_folder(record, tmp_path / "print.PDF") == record / "DRAWINGS"
    assert documents.suggested_folder(record, tmp_path / "O1234.nc") == record / "PROGRAMS"
    assert documents.suggested_folder(record, tmp_path / "plan.xlsx") == record
    assert documents.suggested_folder(record, tmp_path / "notes.txt") == record


def test_add_documents_copies_reuses_and_skips_folders(record, tmp_path):
    drawing = write(tmp_path / "in" / "print.pdf")
    note = write(tmp_path / "in" / "notes.txt")

    results = documents.add_documents(record, [drawing, note, tmp_path / "in"])

    assert results[0].result.path == record / "DRAWINGS" / "print.pdf"
    assert results[1].result.path == record / "notes.txt"
    assert results[2].result is None and "folder" in results[2].error
    assert drawing.exists() and note.exists()
    again = documents.add_documents(record, [drawing])
    assert again[0].result.reused
    summary = documents.describe_added(results + again, record)
    assert "Added: DRAWINGS/print.pdf" in summary
    assert "Already there: DRAWINGS/print.pdf" in summary
    assert "Not added:" in summary
    forced = documents.add_documents(record, [drawing], record / "PROGRAMS")
    assert forced[0].result.path == record / "PROGRAMS" / "print.pdf"


def test_folder_entries_lists_folders_first_without_system_files(record):
    write(record / "b.txt")
    write(record / "A.txt")
    write(record / "desktop.ini")
    write(record / "~$plan.xlsx")

    entries = documents.folder_entries(record)

    assert [entry.path.name for entry in entries] == ["DRAWINGS", "PROGRAMS", "A.txt", "b.txt"]
    assert entries[0].is_folder and entries[2].size == 4
    assert documents.size_text(None) == ""
    assert documents.size_text(4) == "4 B"
    assert documents.size_text(2048) == "2 KB"


def _tagged_part(record):
    write_folder_tag(record, "part_build", "build-1")
    write(record / "DRAWINGS" / "print.pdf")
    write(record / "PROGRAMS" / "O1000.nc")
    write(record / "run.bat")
    write(record / "~$plan.xlsx")
    write(record / "temp" / "scratch.pdf")
    job = record / "JOBS" / "PART PO 1"
    write(job / "traveler.pdf")
    write_folder_tag(job, "job", "job-1")


def test_record_documents_list_own_files_and_report_other_records_folders(record):
    _tagged_part(record)

    listing = documents.record_documents(record, "part_build", "build-1")

    assert [(document.path.as_posix(), document.openable) for document in listing.documents] == [
        ("run.bat", False), ("DRAWINGS/print.pdf", True), ("PROGRAMS/O1000.nc", True),
    ]
    assert listing.linked_folders == [documents.LinkedFolder(PurePosixPath("JOBS/PART PO 1"), "job")]
    assert not listing.truncated
    programs = documents.record_documents(record, "part_build", "build-1", "PROGRAMS")
    assert [document.path.as_posix() for document in programs.documents] == ["PROGRAMS/O1000.nc"]
    capped = documents.record_documents(record, "part_build", "build-1", limit=2)
    assert len(capped.documents) == 2 and capped.truncated
    for subfolder in ("JOBS/PART PO 1", "../..", "MISSING"):
        with pytest.raises(DocumentStoreError):
            documents.record_documents(record, "part_build", "build-1", subfolder)


def test_record_document_file_opens_only_allowed_files_inside_the_records_own_folder(record, tmp_path):
    _tagged_part(record)
    write(tmp_path / "ERP" / "PART" / "outside.pdf")

    assert documents.record_document_file(record, "part_build", "build-1", "DRAWINGS\\print.pdf") == (
        record / "DRAWINGS" / "print.pdf"
    )
    for path, message in (
        ("run.bat", "not a document type"),
        ("JOBS/PART PO 1/traveler.pdf", "another record's folder"),
        ("../outside.pdf", "not a path inside"),
        (str(record / "DRAWINGS" / "print.pdf"), "not a path inside"),
        ("DRAWINGS/print.pdf:stream", "not a path inside"),
        ("temp/scratch.pdf", "not a path inside"),
        ("DRAWINGS", "not a file"),
        ("", "not a path inside"),
    ):
        with pytest.raises(DocumentStoreError, match=message):
            documents.record_document_file(record, "part_build", "build-1", path)


def test_documents_window_adds_and_reveals_files(record, tmp_path, tk_root, monkeypatch):
    warnings = []
    monkeypatch.setattr(document_window.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    write(record / "PROGRAMS" / "O1000.nc")
    drawing = write(tmp_path / "in" / "print.pdf")

    window = document_window.DocumentsWindow(tk_root, "Part Documents", record)
    try:
        assert window.tree.get_children("") == (
            str(record / "DRAWINGS"), str(record / "PROGRAMS"),
        )
        window.add([drawing, tmp_path / "in"], None)
        added = str(record / "DRAWINGS" / "print.pdf")
        assert window.tree.exists(added)
        assert window.tree.selection() == (added,)
        assert window.status_var.get() == "1 of 2 file(s) added."
        assert len(warnings) == 1
        window.tree.item(str(record / "PROGRAMS"), open=True)
        window._load_children(str(record / "PROGRAMS"))
        window.refresh()
        assert window.tree.exists(str(record / "PROGRAMS" / "O1000.nc"))
    finally:
        window.window.destroy()


def test_documents_window_opens_on_files_passed_in(record, tmp_path, tk_root, monkeypatch):
    monkeypatch.setattr(folder_actions, "current_document_root", lambda: tmp_path / "ERP")
    note = write(tmp_path / "in" / "notes.txt")
    window = document_window.open_record_documents(
        tk_root, "Part Documents", lambda root: root / "PART" / "REV A", [note]
    )
    try:
        tk_root.update()
        assert (record / "notes.txt").is_file()
        assert window.tree.selection() == (str(record / "notes.txt"),)
    finally:
        window.window.destroy()


def test_record_folder_or_documents_falls_back_to_documents(tmp_path, monkeypatch):
    monkeypatch.setattr(folder_actions.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(folder_actions, "current_document_root", lambda: tmp_path / "ERP")
    assert folder_actions.record_folder_or_documents(lambda root: root / "PART") == tmp_path / "ERP" / "PART"
    assert folder_actions.record_folder_or_documents(None) == tmp_path

    def unavailable():
        raise folder_actions.DocumentRootUnavailable("missing")

    monkeypatch.setattr(folder_actions, "current_document_root", unavailable)
    (tmp_path / "Documents").mkdir()
    assert folder_actions.record_folder_or_documents(lambda root: root) == tmp_path / "Documents"


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows Known Folders API")
@pytest.mark.parametrize("status", [0, -2147024891])
def test_downloads_folder_uses_windows_redirected_path_and_reports_errors(tmp_path, monkeypatch, status):
    import ctypes
    from types import SimpleNamespace
    from unittest.mock import Mock
    from uuid import UUID

    redirected = tmp_path / "redirected downloads"
    buffer = ctypes.create_unicode_buffer(str(redirected))

    def locate(identifier, flags, owner, result):
        assert identifier.raw == UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le + b"\x00"
        if status == 0:
            ctypes.cast(result, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.cast(buffer, ctypes.c_void_p)
        return status

    shell = SimpleNamespace(SHGetKnownFolderPath=Mock(side_effect=locate))
    allocator = SimpleNamespace(CoTaskMemFree=Mock())
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: {"shell32": shell, "ole32": allocator}[name])
    if status == 0:
        assert documents.downloads_folder() == redirected
        allocator.CoTaskMemFree.assert_called_once()
    else:
        with pytest.raises(OSError, match="could not locate the Downloads folder"):
            documents.downloads_folder()
        allocator.CoTaskMemFree.assert_not_called()


@pytest.mark.skipif(not hasattr(__import__("os"), "startfile"), reason="Windows OLE drop handler")
def test_dropping_on_a_folder_row_files_into_that_folder(record, tmp_path, monkeypatch):
    pytest.importorskip("tkinterdnd2")
    root = tk.Tk()
    try:
        drawing = write(tmp_path / "in" / "print.pdf")
        window = document_window.DocumentsWindow(root, "Part Documents", record)
        window.window.deiconify()
        root.update()
        row = str(record / "PROGRAMS")
        x0, y0, _width, height = window.tree.bbox(row)
        x = window.tree.winfo_rootx() + x0 + 20
        y = window.tree.winfo_rooty() + y0 + height // 2
        target = str(window.tree)

        root.tk.call("tkdnd::olednd::HandleDragEnter", target, ["CF_HDROP"], ["copy"], [], x, y, [])
        root.tk.call("tkdnd::olednd::HandleDrop", target, [], x, y, "CF_HDROP", [str(drawing)])

        assert (record / "PROGRAMS" / "print.pdf").is_file()
        assert not (record / "DRAWINGS" / "print.pdf").exists()
    finally:
        root.destroy()
