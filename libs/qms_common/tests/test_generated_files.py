import tkinter as tk
from pathlib import Path
from tkinter import ttk

import pytest

from qms_common import generated_files
from qms_common.document_store import DocumentStoreError


@pytest.fixture
def root():
    window = tk.Tk()
    yield window
    window.destroy()


def test_destination_uses_erp_folder_and_safe_filename(root, tmp_path, monkeypatch):
    monkeypatch.setattr(generated_files, "current_document_root", lambda: tmp_path)
    calls = []

    def resolve(base):
        calls.append(base)
        folder = base / "customer" / "quotes"
        folder.mkdir(parents=True)
        return folder

    result = generated_files.generated_destination(
        root, "Generate", resolve, "QUOTE invalid/name.pdf",
        extension=".pdf", filetypes=[("PDF", "*.pdf")],
    )
    assert calls == [tmp_path]
    assert result == (tmp_path / "customer" / "quotes" / "QUOTE invalid-name.pdf", True)


def test_destination_preserves_existing_report_filename_contract(root, tmp_path, monkeypatch):
    monkeypatch.setattr(generated_files, "current_document_root", lambda: tmp_path)
    filename = "P" * 100 + " INSPECTION SUMMARY REPORT PO 1.pdf"
    result = generated_files.generated_destination(
        root, "Generate", lambda folder: folder, filename,
        extension=".pdf", filetypes=[("PDF", "*.pdf")],
    )
    assert result == (tmp_path / filename, True)


@pytest.mark.parametrize("response", [False, True])
def test_destination_explains_fallback_and_honors_cancel(root, tmp_path, monkeypatch, response):
    def unavailable():
        raise DocumentStoreError("Customer not registered")

    messages = []
    monkeypatch.setattr(generated_files, "current_document_root", unavailable)
    monkeypatch.setattr(generated_files.messagebox, "askyesno",
                        lambda *args, **kwargs: messages.append(args) or response)
    monkeypatch.setattr(generated_files.filedialog, "asksaveasfilename",
                        lambda **kwargs: str(tmp_path / "chosen.pdf"))
    result = generated_files.generated_destination(
        root, "Generate", lambda folder: folder, "QUOTE test.pdf",
        extension=".pdf", filetypes=[("PDF", "*.pdf")],
    )
    assert "Customer not registered" in messages[0][1]
    assert "will not create an ERP copy" in messages[0][1]
    assert result == ((tmp_path / "chosen.pdf", False) if response else None)


@pytest.mark.parametrize("event", ["<Button-1>", "<Return>", "<space>"])
def test_confirmation_link_opens_download_folder(root, tmp_path, monkeypatch, event):
    opened = []
    monkeypatch.setattr(generated_files, "open_file", opened.append)
    download = tmp_path / "Downloads" / "example.pdf"
    window = generated_files.show_generated_files(
        root, "Saved", download, folder=download.parent,
        erp_message="ERP copy saved in the customer folder.",
    )
    root.update()
    labels = [widget for widget in window.winfo_children()[0].winfo_children() if isinstance(widget, ttk.Label)]
    link = next(widget for widget in labels if widget.cget("text") == str(download))
    link.focus_force()
    root.update()
    link.event_generate(event)
    root.update()
    assert opened == [download.parent]
    window.destroy()


def test_confirmation_reports_open_failure_without_closing(root, tmp_path, monkeypatch):
    errors = []

    def fail(_path: Path):
        raise OSError("Explorer unavailable")

    monkeypatch.setattr(generated_files, "open_file", fail)
    monkeypatch.setattr(generated_files.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    download = tmp_path / "example.pdf"
    window = generated_files.show_generated_files(
        root, "Saved", download, folder=tmp_path, erp_message="ERP copy saved.",
    )
    root.update()
    link = next(widget for widget in window.winfo_children()[0].winfo_children()
                if isinstance(widget, ttk.Label) and widget.cget("text") == str(download))
    link.event_generate("<Button-1>")
    root.update()
    assert "Explorer unavailable" in errors[0][1]
    assert window.winfo_exists()
    window.destroy()


def test_complete_copies_current_documents_and_preserves_previous_versions(root, tmp_path, monkeypatch):
    source = tmp_path / "ERP" / "report.pdf"
    source.parent.mkdir()
    source.write_bytes(b"first PDF")
    downloads = tmp_path / "Downloads"
    notices = []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: downloads)
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append((args, kwargs)))
    kwargs = dict(downloads_subfolder="Open ERP - Reports", erp_message="ERP copy saved.")
    first = generated_files.complete_generated_files(root, "Generated", [source], **kwargs)
    assert first == (downloads / "Open ERP - Reports" / source.name,)
    assert first[0].read_bytes() == source.read_bytes()
    assert generated_files.complete_generated_files(root, "Generated", [source], **kwargs) == first
    source.write_bytes(b"updated PDF")
    second = generated_files.complete_generated_files(root, "Generated", [source], **kwargs)
    assert second[0].name == "report-02.pdf" and second[0].read_bytes() == source.read_bytes()
    assert first[0].read_bytes() == b"first PDF"
    assert notices[-1][0][2] == second[0]


def test_complete_preserves_extension_of_long_pdf_filename(root, tmp_path, monkeypatch):
    source = tmp_path / ("P" * 100 + " INSPECTION SUMMARY REPORT PO 1.pdf")
    source.write_bytes(b"synthetic PDF")
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files", lambda *args, **kwargs: None)

    copies = generated_files.complete_generated_files(
        root, "Generated", [source], downloads_subfolder="Reports", erp_message="Saved.",
    )

    assert copies[0].suffix == ".pdf"
    assert len(copies[0].name) <= 120
    assert copies[0].read_bytes() == source.read_bytes()


def test_multi_file_confirmation_and_copy_failure(root, tmp_path, monkeypatch):
    first, second = tmp_path / "full.pdf", tmp_path / "summary.pdf"
    first.write_bytes(b"Full")
    second.write_bytes(b"Summary")
    notices, errors = [], []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append((args, kwargs)))
    monkeypatch.setattr(generated_files.messagebox, "showerror",
                        lambda *args, **kwargs: errors.append(args))
    copies = generated_files.complete_generated_files(
        root, "Generated", [first, second], downloads_subfolder="Reports", erp_message="Saved.",
    )
    assert [path.read_bytes() for path in copies] == [b"Full", b"Summary"]
    assert notices[-1][0][2] == copies[0].parent
    assert all(path.name in notices[-1][1]["details"] for path in copies)
    notices.clear()
    second.unlink()
    assert generated_files.complete_generated_files(
        root, "Generated", [first, second], downloads_subfolder="Reports", erp_message="Saved.",
    ) is None
    assert not notices and first.read_bytes() == b"Full"
    assert "incomplete or out of date" in errors[-1][1]


def test_open_pdf_failure_preserves_both_copies_and_reports_error(root, tmp_path, monkeypatch):
    source = tmp_path / "report.pdf"
    source.write_bytes(b"PDF")
    errors = []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files", lambda *args, **kwargs: None)
    monkeypatch.setattr(generated_files.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))

    def fail(_path):
        raise OSError("Viewer unavailable")

    monkeypatch.setattr(generated_files, "open_file", fail)
    copies = generated_files.complete_generated_files(
        root, "Generated", [source], downloads_subfolder="Reports", erp_message="Saved.", open_output=True,
    )
    assert copies[0].read_bytes() == source.read_bytes()
    assert "Viewer unavailable" in errors[-1][1]


def test_overwrite_requires_explicit_confirmation(root, tmp_path, monkeypatch):
    source = tmp_path / "old.pdf"
    assert generated_files.confirm_generated_replacement(root, "Replace", [source])
    source.write_bytes(b"old")
    monkeypatch.setattr(generated_files.messagebox, "askyesno", lambda *args, **kwargs: False)
    assert not generated_files.confirm_generated_replacement(root, "Replace", [source])
    assert source.read_bytes() == b"old"
