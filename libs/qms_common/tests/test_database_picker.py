import sqlite3
import threading
import time
import tkinter as tk

import pytest

from qms_common import database_picker as picker
from qms_common.database import DatabaseRegistry, create_database_file


def test_health_checks_are_readonly_and_distinguish_missing_from_corrupt(tmp_path):
    good = create_database_file(tmp_path / "good.sqlite3")
    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"Not a SQLite database" * 100)
    for path, expected in ((good, "Ready"), (broken, "Corrupt")):
        before = path.read_bytes(), path.stat().st_mtime_ns
        assert picker.check_database(path)[0] == expected
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    missing = tmp_path / "missing.sqlite3"
    assert picker.check_database(missing)[0] == "Unavailable"
    assert not missing.exists()


@pytest.mark.parametrize("code,status", [
    (sqlite3.SQLITE_BUSY, "Not checked"),
    (sqlite3.SQLITE_INTERRUPT, "Not checked"),
    (sqlite3.SQLITE_IOERR, "Unavailable"),
    (sqlite3.SQLITE_CANTOPEN, "Unavailable"),
])
def test_non_corruption_errors_are_not_marked_corrupt(tmp_path, monkeypatch, code, status):
    def fail(*args, **kwargs):
        error = sqlite3.OperationalError("Synthetic check failure")
        error.sqlite_errorcode = code
        raise error
    monkeypatch.setattr(picker, "connect_existing", fail)
    assert picker.check_database(tmp_path / "unused.sqlite3")[0] == status


def test_picker_background_status_and_recovery_without_open_database(tmp_path, monkeypatch):
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    registry = DatabaseRegistry(tmp_path / "settings.json")
    good = create_database_file(tmp_path / "good.sqlite3")
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"corrupt" * 100)
    missing = tmp_path / "missing.sqlite3"
    for path in (good, bad, missing):
        registry.remember(path)
    calls = []
    root = tk.Tk()
    root.withdraw()
    try:
        dialog = picker.DatabasePicker(root, registry, recover_database=lambda parent: calls.append(parent))
        deadline = time.monotonic() + 5
        while len(dialog.health) < 3 and time.monotonic() < deadline:
            root.update()
            time.sleep(.01)
        assert dialog.health[str(good)][0] == "Ready"
        assert dialog.health[str(bad)][0] == "Corrupt"
        assert dialog.health[str(missing)][0] == "Unavailable"
        errors = []
        monkeypatch.setattr(picker.messagebox, "showerror", lambda *a, **k: errors.append(a))
        dialog._attach(bad)
        assert dialog.window.winfo_exists()
        assert dialog.selected_path is None
        assert "Recover Database..." in errors[0][1]
        dialog.recover()
        assert calls == [dialog.window]
        assert dialog.selected_path is None
        dialog.cancel()
        assert dialog._poll_id is None
    finally:
        root.destroy()


def test_slow_check_does_not_block_picker_or_cancel(tmp_path, monkeypatch):
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    release = threading.Event()
    monkeypatch.setattr(picker, "check_database", lambda path: (
        release.wait(5) and ("Ready", "Synthetic ready")
    ))
    registry = DatabaseRegistry(tmp_path / "settings.json")
    registry.remember(tmp_path / "offline.sqlite3")
    root = tk.Tk()
    root.withdraw()
    try:
        dialog = picker.DatabasePicker(root, registry)
        root.update()
        assert "[Checking...]" in dialog.database_list.get(0)
        dialog.cancel()
        assert dialog._poll_id is None
    finally:
        release.set()
        root.destroy()


def test_workspace_view_labels_example_and_preserves_saved_selection(tmp_path, monkeypatch):
    from qms_common import database

    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    monkeypatch.setattr(database, "_database_path", None)
    registry = DatabaseRegistry(tmp_path / "settings.json")
    example = create_database_file(tmp_path / "example.sqlite3")
    local = create_database_file(tmp_path / "local.sqlite3")
    registry.remember(example)
    registry.remember(local)
    opened = []
    root = tk.Tk()
    root.withdraw()
    try:
        dialog = picker.DatabasePicker(
            root, registry, example_path=example, workspace_view=True,
            authorize=lambda path, employee: opened.append((path, employee)),
        )
        entries = dialog.database_list.get(0, tk.END)
        assert any(f"Example | {example}" in entry for entry in entries)
        assert any(f"Local | {local}" in entry for entry in entries)
        dialog.employee_number.set("123")
        dialog.open_selected()
        assert dialog.selected_path == local
        assert opened == [(local, "123")]
    finally:
        root.destroy()


@pytest.mark.parametrize("answer", [True, False, None])
def test_picker_handles_an_identity_shared_with_another_saved_workspace(tmp_path, monkeypatch, answer):
    import shutil
    from qms_common import database
    from qms_common.database import ensure_workspace_id, open_connection

    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    monkeypatch.setattr(database, "_database_path", None)
    original = create_database_file(tmp_path / "original.sqlite3")
    duplicate = tmp_path / "duplicate.sqlite3"
    shutil.copy2(original, duplicate)
    with open_connection(original) as connection:
        original_id = ensure_workspace_id(connection)
    registry = DatabaseRegistry(tmp_path / "databases.json")
    registry.remember(original, workspace_id=original_id)
    registry.remember(duplicate, workspace_id=original_id)
    prompts = []
    monkeypatch.setattr(picker.messagebox, "askyesnocancel", lambda *args, **kwargs: prompts.append(args) or answer)
    root = tk.Tk()
    root.withdraw()
    try:
        dialog = picker.DatabasePicker(root, registry, workspace_view=True)
        dialog._attach(duplicate)
        with open_connection(duplicate) as connection:
            duplicate_id = ensure_workspace_id(connection)
        assert len(prompts) == 1
        if answer is True:
            assert duplicate_id != original_id
            assert dialog.selected_path == duplicate.resolve()
            assert registry.matching_workspace_ids(duplicate, duplicate_id) == []
        elif answer is False:
            assert duplicate_id == original_id
            assert dialog.selected_path == duplicate.resolve()
            assert registry.matching_workspace_ids(duplicate, duplicate_id) == []
            assert registry.load()["databases"] == [str(duplicate.resolve())]
        else:
            assert duplicate_id == original_id
            assert dialog.selected_path is None
            assert dialog.window.winfo_exists()
    finally:
        root.destroy()


def test_copy_as_new_workspace_preserves_data_and_assigns_new_identity(tmp_path, monkeypatch):
    from qms_common import database

    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    monkeypatch.setattr(database, "_database_path", None)
    source = create_database_file(tmp_path / "shop.sqlite3")
    with database.open_connection(source) as connection:
        original_id = database.ensure_workspace_id(connection)
        connection.execute("CREATE TABLE sample_data (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample_data VALUES ('preserved')")
    target = tmp_path / "shop-copy.sqlite3"
    registry = DatabaseRegistry(tmp_path / "databases.json")
    registry.remember(source, workspace_id=original_id)
    monkeypatch.setattr(picker.filedialog, "asksaveasfilename", lambda **kwargs: str(target))
    root = tk.Tk()
    root.withdraw()
    try:
        dialog = picker.DatabasePicker(root, registry, workspace_view=True)
        dialog.database_list.selection_set(0)
        dialog.copy_selected_workspace()

        assert dialog.selected_path == target.resolve()
        with database.open_connection(source) as connection:
            assert database.ensure_workspace_id(connection) == original_id
        with database.open_connection(target) as connection:
            assert database.ensure_workspace_id(connection) != original_id
            assert connection.execute("SELECT value FROM sample_data").fetchone()[0] == "preserved"
        assert registry.load()["default"] == str(target.resolve())
    finally:
        root.destroy()


def test_failed_workspace_copy_removes_only_its_incomplete_target(tmp_path, monkeypatch):
    from qms_common import database

    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    monkeypatch.setattr(database, "_database_path", None)
    source = create_database_file(tmp_path / "invalid-id.sqlite3")
    with database.open_connection(source) as connection:
        connection.execute("UPDATE suite_metadata SET value='invalid' WHERE key='workspace_id'")
    target = tmp_path / "failed-copy.sqlite3"
    registry = DatabaseRegistry(tmp_path / "databases.json")
    registry.remember(source)
    monkeypatch.setattr(picker.filedialog, "asksaveasfilename", lambda **kwargs: str(target))
    errors = []
    monkeypatch.setattr(picker.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    root = tk.Tk()
    root.withdraw()
    try:
        dialog = picker.DatabasePicker(root, registry, workspace_view=True)
        dialog.database_list.selection_set(0)
        dialog.copy_selected_workspace()

        assert errors and "identity is invalid" in errors[0][1]
        assert not target.exists()
        assert source.is_file()
    finally:
        root.destroy()
