"""Backup Settings dialog: SQLite options vs the PostgreSQL server-managed message."""

import tkinter as tk

import pytest

from master_front_end.backup_dialog import BackupSettingsDialog
from qms_common import database
from qms_common.database_targets import PostgreSQLTarget


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "app.sqlite3"))
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def _labels(dialog):
    out = []

    def walk(widget):
        for child in widget.winfo_children():
            if child.winfo_class() in ("TLabel", "Label") and child.cget("text"):
                out.append(str(child.cget("text")))
            walk(child)

    walk(dialog.window)
    return out


def test_sqlite_backend_shows_retention_and_copy_controls(root):
    dialog = BackupSettingsDialog(root)
    try:
        labels = _labels(dialog)
        assert any("Keep backups" in child.cget("text") for child in dialog.window.winfo_children()
                   if child.winfo_class() == "TFrame" for child in child.winfo_children()
                   if child.winfo_class() == "TLabelframe")
        assert any("Second drive:" in text for text in labels)
        assert any("Offsite:" in text or "offsite" in text.lower() for text in labels)
    finally:
        dialog.window.destroy()


def test_postgresql_backend_shows_server_managed_message(root, monkeypatch):
    monkeypatch.setattr(database, "_database_path", PostgreSQLTarget("erp-host", "erp", "operator"))
    dialog = BackupSettingsDialog(root)
    try:
        text = "\n".join(_labels(dialog))
        assert "Backups are handled by the server" in text
        assert "not scheduled by Open ERP" in text
        assert "PO deletion also requires a fresh recovery snapshot" in text
        # No SQLite-only controls are offered.
        assert not any("Second drive:" in line for line in _labels(dialog))
    finally:
        dialog.window.destroy()
