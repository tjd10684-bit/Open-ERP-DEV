"""Shared session-timeout helpers: unattended prompts, autosave results, drafts, setting."""

import json
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog

import pytest

from qms_common import database, session
from qms_common.session import (
    DraftStore, SessionSaveResult, auto_answer_prompts, autosave, find_participants,
    get_timeout_minutes, set_timeout_minutes,
)


class Screen(tk.Frame):
    session_key = "test.screen"

    def __init__(self, master, *, valid=True, ask=None):
        super().__init__(master)
        self.value = tk.StringVar(master=self, value="")
        self.saved_value = ""
        self.valid = valid
        self.ask = ask
        self.saves = 0

    def has_unsaved_changes(self):
        return self.value.get() != self.saved_value

    def session_title(self):
        return f"Screen {self.value.get()}"

    def session_save(self):
        if self.ask and not self.ask():
            return
        if not self.valid:
            messagebox.showerror("Save Failed", "Name is required.")
            return
        self.saves += 1
        self.saved_value = self.value.get()

    def session_draft(self):
        return {"value": self.value.get()}

    def session_restore(self, draft):
        self.value.set(draft["value"])


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def test_prompts_are_recorded_and_questions_answered_cautiously(root):
    originals = (messagebox.showerror, messagebox.askyesno, tk.Misc.wait_window)
    with auto_answer_prompts() as log:
        assert messagebox.askyesno("Overwrite?", "Replace the file?") is False
        assert messagebox.askyesnocancel("Pending", "Apply?") is None
        assert simpledialog.askstring("Name", "Enter a name") is None
        assert filedialog.asksaveasfilename(title="Save As") == ""
        messagebox.showerror("Bad", message="Price must be a number")
        dialog = tk.Toplevel(root)
        dialog.title("Choose Revision")
        root.wait_window(dialog)
        assert not dialog.winfo_exists()
    assert (messagebox.showerror, messagebox.askyesno, tk.Misc.wait_window) == originals
    assert "Overwrite? - Replace the file?" in log.reason()
    assert "Bad - Price must be a number" in log.reason()
    assert "Dialog (cancelled): Choose Revision" in log.reason()


def test_autosave_reports_saved_draft_or_nothing(root):
    clean = Screen(root)
    assert autosave(clean) is None

    good = Screen(root)
    good.value.set("A")
    saved = autosave(good)
    assert saved.status == "saved" and good.saves == 1

    bad = Screen(root, valid=False)
    bad.value.set("B")
    draft = autosave(bad)
    assert draft.status == "draft" and draft.draft == {"value": "B"}
    assert "Name is required." in draft.reason

    asked = Screen(root, ask=lambda: messagebox.askyesno("Rename folder?", "Rename it?"))
    asked.value.set("C")
    result = autosave(asked)
    assert result.status == "draft" and "Rename folder?" in result.reason


def test_autosave_turns_exceptions_into_drafts(root):
    screen = Screen(root)
    screen.value.set("D")
    screen.session_save = lambda: (_ for _ in ()).throw(RuntimeError("database is locked"))
    result = autosave(screen)
    assert result.status == "draft"
    assert "database is locked" in result.reason


def test_find_participants_walks_nested_widgets(root):
    outer = tk.Frame(root)
    inner = tk.Frame(outer)
    screen = Screen(inner)
    assert find_participants(outer) == [screen]


def test_draft_store_round_trip(tmp_path):
    store = DraftStore(tmp_path / "shop.sqlite3")
    result = SessionSaveResult("test.screen", "Screen X", "draft", "Name is required.", {"value": "X"})
    path = store.save("part_builder", result, "0.1.0")
    assert path.parent == tmp_path / "shop_drafts"
    assert result.draft_path == path
    assert json.loads(path.read_text(encoding="utf-8"))["app_version"] == "0.1.0"
    (records,) = store.list()
    assert (records.module_id, records.session_key, records.title, records.draft) == (
        "part_builder", "test.screen", "Screen X", {"value": "X"}
    )
    (path.parent / "broken.draft.json").write_text("{not json", encoding="utf-8")
    assert len(store.list()) == 1
    store.delete(records)
    assert store.list()[:1] == []


def test_server_workspace_drafts_are_kept_on_this_pc_per_workspace_and_account(tmp_path, monkeypatch):
    from qms_common.session_core import server_draft_folder, use_draft_folder

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", tmp_path / "local" / "shop.sqlite3")
    folder = server_draft_folder("c5525fbf-6977-43a8-8465-22dba79477da", "account_7")
    assert folder == tmp_path / "settings" / "Open ERP" / "Server drafts" / "c5525fbf-6977-43a8-8465-22dba79477da" / "account_7"
    for workspace_id, account_id in (("..", "account_7"), ("workspace", "a/b"), ("workspace", "")):
        with pytest.raises(ValueError, match="drafts folder"):
            server_draft_folder(workspace_id, account_id)

    use_draft_folder(folder)
    try:
        assert DraftStore().folder == folder
        assert DraftStore(tmp_path / "other.sqlite3").folder == tmp_path / "other_drafts"
    finally:
        use_draft_folder(None)
    assert DraftStore().folder == tmp_path / "local" / "shop_drafts"


def test_timeout_setting_is_stored_in_the_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    assert get_timeout_minutes() == session.DEFAULT_TIMEOUT_MINUTES == 60
    assert set_timeout_minutes(15) == 15
    assert get_timeout_minutes(path) == 15
    with pytest.raises(ValueError):
        set_timeout_minutes(2)
    assert get_timeout_minutes() == 15
