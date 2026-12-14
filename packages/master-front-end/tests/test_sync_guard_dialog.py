import tkinter as tk

import pytest

from master_front_end import sync_guard_dialog
from master_front_end.sync_guard_dialog import EXIT, OPEN_ANYWAY, RETRY, confirm_safe_to_open
from qms_common import sync_guard
from qms_common.database import create_database_file


@pytest.fixture
def stale_db(tmp_path, monkeypatch):
    monkeypatch.setattr(sync_guard, "machine_name", lambda: "SHOP-PC")
    path = create_database_file(tmp_path / "Shop.sqlite3")
    sync_guard.write_stamp(path)
    sync_guard.stamp_path(path).write_text(
        sync_guard.SaveStamp(5, "2026-12-14T15:00:00+00:00", "OFFICE-PC").to_json(), encoding="utf-8"
    )
    return path


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def test_retry_opens_once_drive_has_delivered_the_newer_copy(root, stale_db):
    choices = []

    def ask(stale):
        choices.append(stale.newer.machine)
        sync_guard.write_stamp(stale_db)  # Drive caught up: this copy now carries the newest stamp
        return RETRY

    assert confirm_safe_to_open(root, stale_db, ask=ask) == (True, False)
    assert choices == ["OFFICE-PC"]


def test_exit_stops_start_up(root, stale_db):
    assert confirm_safe_to_open(root, stale_db, ask=lambda _stale: EXIT) == (False, False)


def test_open_anyway_is_reported_so_the_copy_is_adopted(root, stale_db):
    assert confirm_safe_to_open(root, stale_db, ask=lambda _stale: OPEN_ANYWAY) == (True, True)


def test_open_anyway_needs_the_confirmation_word(root, stale_db):
    dialog = sync_guard_dialog.StaleCopyDialog(root, stale_db, sync_guard.check_stale(stale_db))
    assert "OFFICE-PC" in dialog.message.cget("text")
    assert str(dialog.open_button.cget("state")) == "disabled"

    dialog._finish(OPEN_ANYWAY)
    assert dialog.window.winfo_exists()

    dialog.confirm_text.set("open")
    assert str(dialog.open_button.cget("state")) == "normal"
    dialog._finish(OPEN_ANYWAY)
    assert dialog.result == OPEN_ANYWAY


def test_open_on_another_computer_warns_and_lets_the_user_decide(root, tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "Shop.sqlite3")
    monkeypatch.setattr(sync_guard, "machine_name", lambda: "OFFICE-PC")
    sync_guard.SyncSession(path).mark_in_use()
    monkeypatch.setattr(sync_guard, "machine_name", lambda: "SHOP-PC")
    asked = []

    def answer(_title, message, **_kwargs):
        asked.append(message)
        return answers.pop(0)

    answers = [False, True]
    monkeypatch.setattr(sync_guard_dialog.messagebox, "askyesno", answer)

    assert confirm_safe_to_open(root, path) == (False, False)
    assert confirm_safe_to_open(root, path) == (True, False)
    assert "OFFICE-PC" in asked[0]
