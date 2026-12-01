"""A screen that handles an error with a dialog must still fail the startup self-test."""

import pytest

from master_front_end import __main__ as startup


@pytest.mark.parametrize("keyword_arguments", [False, True])
def test_error_dialog_fails_self_test_and_messagebox_is_restored(monkeypatch, keyword_arguments):
    original = startup.messagebox.showerror
    monkeypatch.setattr(startup, "setup_logging", lambda: None)

    def run_session(_modules):
        if keyword_arguments:
            startup.messagebox.showerror(title="Master Schedule", message="Query failed")
        else:
            startup.messagebox.showerror("Master Schedule", "Query failed")
        return []

    monkeypatch.setattr(startup, "_run_self_test_session", run_session)
    assert startup.run_self_test() == 1
    assert startup.messagebox.showerror is original


def test_informational_dialog_does_not_fail_self_test(monkeypatch):
    monkeypatch.setattr(startup, "setup_logging", lambda: None)

    def run_session(_modules):
        startup.messagebox.showinfo("Information", "No records yet")
        return []

    monkeypatch.setattr(startup, "_run_self_test_session", run_session)
    assert startup.run_self_test() == 0


def test_prepare_failure_returns_to_picker_with_recovery_available(monkeypatch, tmp_path):
    from unittest.mock import Mock
    import sqlite3

    root = Mock()
    monkeypatch.setattr(startup.tk, "Tk", lambda: root)
    for name in ("setup_logging", "install_error_handler", "_set_window_icon", "apply_saved_theme"):
        monkeypatch.setattr(startup, name, lambda *args: None)
    monkeypatch.setattr(startup, "register_example_on_first_run", lambda registry: None)
    monkeypatch.setattr(startup, "DatabaseRegistry", Mock)
    calls, errors = [], []
    def choose(*args, **kwargs):
        calls.append(kwargs)
        return tmp_path / "corrupt.sqlite3" if len(calls) == 1 else None
    def prepare(path):
        raise sqlite3.DatabaseError("database disk image is malformed")
    monkeypatch.setattr(startup, "choose_database", choose)
    monkeypatch.setattr(startup, "_prepare_database", prepare)
    monkeypatch.setattr(startup.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    startup.main()
    assert len(calls) == 2
    assert all(call["recover_database"] is startup.recover_database_dialog for call in calls)
    assert "Returning to the database chooser" in errors[0][1]
    root.destroy.assert_called_once()
