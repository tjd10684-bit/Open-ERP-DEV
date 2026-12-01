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
