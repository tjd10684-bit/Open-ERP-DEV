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


def test_remote_backup_settings_never_use_local_policy_or_mirror_paths(root, monkeypatch):
    from master_front_end import backup_dialog

    class Client:
        def _request(self, method, path, **kwargs):
            assert path == "/v1/backups/policy"
            if method == "GET":
                return {"keep_daily_days": 11}
            assert method == "PUT"
            assert kwargs["params"] == {"cleanup": "True"}
            assert "second_location" not in kwargs["payload"]
            assert kwargs["payload"]["keep_daily_days"] == 5
            return {"policy": kwargs["payload"], "removed": 3}

    monkeypatch.setattr(backup_dialog, "get_database_target", lambda: pytest.fail("local database access"))
    messages = []
    monkeypatch.setattr(backup_dialog.messagebox, "showinfo", lambda _, text, **kwargs: messages.append(text))
    dialog = BackupSettingsDialog(root, Client())
    assert dialog.days_var.get() == "11"
    assert not any("Second drive:" in text for text in _labels(dialog))
    dialog.days_var.set("5")
    dialog.clean_up_now()
    assert "Removed 3" in messages[0]
    dialog.window.destroy()


def test_shell_routes_manual_hourly_close_and_timeout_snapshots_to_host(root, monkeypatch):
    from master_front_end import shell as shell_module

    calls = []

    class Client:
        def _request(self, method, path, **kwargs):
            assert (method, path) == ("POST", "/v1/backups/snapshots")
            calls.append(kwargs["payload"]["automatic"])
            return {"snapshot": "snapshot"}

    shell = shell_module.MasterShell(root)
    shell._api_client = Client()
    monkeypatch.setattr(shell_module, "backups_enabled", lambda: pytest.fail("local policy access"))
    monkeypatch.setattr(shell_module, "create_recovery_snapshot", lambda: pytest.fail("local snapshot"))
    monkeypatch.setattr(shell_module.sync_guard, "stamp_if_changed", lambda: pytest.fail("local stamp"))
    monkeypatch.setattr(shell_module.messagebox, "showinfo", lambda *args, **kwargs: None)
    shell._manual_backup()
    shell._periodic_backup()
    assert shell._confirm_close()
    shell.session_timeout.time_out()
    assert calls == [False, True, True, True]


def test_shell_restores_selected_host_snapshot_without_local_file_picker(root, monkeypatch):
    from master_front_end import shell as shell_module

    class Client:
        def _request(self, method, path, **kwargs):
            if method == "GET":
                assert path == "/v1/backups/snapshots"
                return ["newer", "older"]
            assert (method, path) == ("POST", "/v1/backups/restore")
            assert kwargs["payload"] == {"snapshot_id": "older"}
            return {"database": "restored.sqlite3", "missing_exports": ["finance.json"]}

    messages = []
    monkeypatch.setattr(shell_module.messagebox, "showinfo", lambda _, text, **kwargs: messages.append(text))
    shell = shell_module.MasterShell(root)
    shell._api_client = Client()
    shell._restore_exports()
    dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel) and w.title() == "Recovery Snapshots")
    widgets = dialog.winfo_children()[0].winfo_children()
    next(w for w in widgets if w.winfo_class() == "TCombobox").current(1)
    next(w for w in widgets if w.winfo_class() == "TButton" and w.cget("text").startswith("Restore")).invoke()
    assert "restored.sqlite3" in messages[0]
    assert "finance.json" in messages[0]
