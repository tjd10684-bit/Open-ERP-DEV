import os
import time
from datetime import date, timedelta
from decimal import Decimal

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QMessageBox

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from erp_api.maintenance_client import RemoteBackups
from master_front_end.access import FULL_ACCESS, Access
from master_qt import shell as shell_module, todo
from master_qt.backups import BackupSettingsDialog, HostSnapshotsDialog
from master_qt.connection import WorkspaceSession
from master_qt.drafts import DraftsDialog
from master_qt.margin_colors import MarginColorsDialog
from master_qt.shell import LOCAL_ONLY, MasterQtShell
from master_qt.todo import TodoSettingsDialog
from master_qt.widgets import colors_for
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.session import DraftStore, SessionSaveResult
from qms_common.todo_settings import INVOICE, PO, QUOTE, TodoSettings
from quote_builder.margin import MarginLimits


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "workspace.sqlite3"))
    with LocalApiServer() as server:
        yield server, ApiClient(server.base_url, server.token)


def shell(tmp_path, client, server=None) -> MasterQtShell:
    return MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Test", local_server=server),
        settings=QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat),
    )


def action(window: MasterQtShell, text: str):
    return next(item for item in window.database_menu.actions() if item.text() == text.replace("&", "&&"))


def wait_for(app, condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        # processEvents can run slow timers left by earlier tests, so look again before giving up.
        if time.monotonic() > deadline and not condition():
            pytest.fail("The workspace request did not finish")
        time.sleep(0.01)
    app.processEvents()


def keep_draft(module_id: str, session_key: str, draft: dict, title: str = "Draft screen"):
    store = DraftStore()
    store.save(module_id, SessionSaveResult(session_key, title, "draft", "Timed out while editing.", draft))
    return store


def test_session_timeout_changes_the_shared_idle_limit(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    asked, shown = [], []

    def get_int(_parent, title, _label, current, minimum, maximum):
        asked.append((title, current, minimum, maximum))
        return 15, True

    monkeypatch.setattr(QInputDialog, "getInt", get_int)
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: shown.append(text))
    window = shell(tmp_path, client, server)
    try:
        action(window, "Session Timeout...").trigger()
        wait_for(app, lambda: shown)
    finally:
        window.close()
    assert asked == [("Session Timeout", 60, 5, 480)]
    assert client.timeout_minutes() == 15
    assert shown == ["The idle timeout is now 15 minutes for every computer using this workspace."]


def test_private_server_disables_local_only_commands(app, workspace, tmp_path):
    _server, client = workspace
    window = shell(tmp_path, client)
    try:
        for text in ("Session Timeout...", "Unsaved Drafts...", "To Do Settings..."):
            assert not action(window, text).isEnabled() and action(window, text).toolTip() == LOCAL_ONLY
        assert not window.todo_action.isEnabled() and window.todo_action.toolTip() == LOCAL_ONLY
        assert action(window, "Company Profile...").isEnabled()
    finally:
        window.close()


def test_unsaved_drafts_reopen_in_their_screen_and_can_be_deleted(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    drafts = {"tooling_library.item": {"description": "Quarter-inch end mill"}}
    store = keep_draft("tooling_library", "tooling_library", drafts, "Tooling Library")
    keep_draft("tooling_library", "tooling_library.missing", {}, "Unknown screen")
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
    window = shell(tmp_path, client, server)
    try:
        dialog = DraftsDialog(window, window.restore_draft, window._module_label)
        assert dialog.table.topLevelItemCount() == 2
        assert {dialog.table.topLevelItem(row).text(0) for row in range(2)} == {"Tooling Library"}
        assert dialog.reason.text() == "Why it wasn't saved:\nTimed out while editing."

        unknown = dialog.table.findItems("Unknown screen", Qt.MatchFlag.MatchExactly, 1)[0]
        dialog.table.setCurrentItem(unknown)
        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
        dialog.open_selected()
        assert errors == ["Tooling Library has no screen for this draft."] and len(store.list()) == 2
        dialog.delete_selected()
        assert [record.session_key for record in store.list()] == ["tooling_library"]

        # A screen with unsaved work is only replaced after the user agrees.
        window.open_module("tooling_library")
        page = window.pages["tooling_library"]
        wait_for(app, lambda: not page.busy)
        monkeypatch.setattr(page, "has_unsaved_changes", lambda: True, raising=False)
        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.No)
        dialog.refresh()
        dialog.open_selected()
        assert len(store.list()) == 1 and page.drafts == {}

        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
        dialog.open_selected()
        assert store.list() == [] and page.drafts == drafts
        assert window.active_module_id == "tooling_library"
    finally:
        # Closing asks whether to discard the restored Tooling drafts.
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Discard)
        window.close()


def test_startup_offers_drafts_only_when_some_exist(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    opened = []
    window = shell(tmp_path, client, server)
    try:
        monkeypatch.setattr(window, "show_drafts", lambda: opened.append(True))
        window.offer_drafts()
        assert opened == []
        keep_draft("tooling_library", "tooling_library", {})
        window.offer_drafts()
        assert opened == [True]
    finally:
        window.close()


def test_todo_lists_due_lines_opens_them_and_prints(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    today = date.today()
    order = PurchaseOrder(po_number="PO-77", customer="Example Co")
    order.add_line_item("LATE-1", "A", 5, (today - timedelta(days=2)).isoformat())
    order.add_line_item("SOON-1", "B", 7, (today + timedelta(days=2)).isoformat())
    order.add_line_item("LATER-1", "C", 9, (today + timedelta(days=60)).isoformat())
    PurchaseOrderStore.save(order)
    printed, loaded = [], []
    monkeypatch.setattr(todo, "open_document", lambda _parent, _title, path, _what: printed.append(path))
    window = shell(tmp_path, client, server)
    try:
        window.todo_action.trigger()
        todo_window = window.todo_window
        wait_for(app, lambda: todo_window.summary is not None)
        po_rows = todo_window.trees[PO]
        assert [po_rows.topLevelItem(row).text(2) for row in range(po_rows.topLevelItemCount())] == [
            "LATE-1 Rev A", "SOON-1 Rev B",
        ]
        late, soon = po_rows.topLevelItem(0), po_rows.topLevelItem(1)
        colors = colors_for(todo_window)
        assert late.text(5) == "2 days late" and late.foreground(0).color().name() == colors["warning"]
        assert soon.foreground(0).color().name() == colors["purchase_stock"]
        assert todo_window.boxes[PO].title().startswith("Purchase Orders (2)")
        assert todo_window.empty[INVOICE].isVisibleTo(todo_window) and not todo_window.message_label.isVisibleTo(todo_window)

        window.open_module("po_builder")
        monkeypatch.setattr(window.pages["po_builder"], "load_purchase_order", loaded.append)
        po_rows.setCurrentItem(soon)
        todo_window.open_selected()
        assert loaded == [order.entity_id] and window.active_module_id == "po_builder"

        todo_window.print_summary()
        wait_for(app, lambda: printed)
        assert printed[0].suffix == ".pdf" and printed[0].stat().st_size > 0
        printed[0].unlink()

        todo_window.skip.setChecked(True)
        todo_window.close()
        window.todo_action.trigger()
        assert window.todo_window is todo_window and todo_window.isVisible()  # the button always opens it
    finally:
        window.close()

    restarted = shell(tmp_path, client, server)
    try:
        restarted.show_todo(automatic=True)
        assert restarted.todo_window is None  # "Don't show again today" holds for the start-up call
    finally:
        restarted.close()


def test_todo_all_clear_message_and_record_permissions(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    client.save_todo_settings(TodoSettings(messages=("All clear here.",)))
    access = Access(permissions=frozenset({"master_schedule_full"}))
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
    window = MasterQtShell(
        session=WorkspaceSession(client, access, "Test", local_server=server),
        settings=QSettings(str(tmp_path / "limited.ini"), QSettings.Format.IniFormat),
    )
    try:
        window.show_todo()
        todo_window = window.todo_window
        wait_for(app, lambda: todo_window.summary is not None)
        assert todo_window.message_label.text() == "All clear here."
        with pytest.raises(PermissionError, match="access to PO Builder"):
            window.open_todo_record("po", "missing")
    finally:
        window.close()


def test_todo_settings_save_days_and_messages(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    edited = []

    class Edited(TodoSettingsDialog):
        def exec(self):
            edited.append(self)
            assert self.days[PO].value() == 14
            self.days[PO].setValue(21)
            self.days[QUOTE].setValue(2)
            self.messages.setPlainText("First\n\n  Second  ")
            self.accept()
            wait_for(app, lambda: not self.busy)
            saved = self.saved
            self.use_defaults()
            assert self.settings() == TodoSettings()
            return saved

    monkeypatch.setattr(shell_module, "TodoSettingsDialog", Edited)
    window = shell(tmp_path, client, server)
    try:
        action(window, "To Do Settings...").trigger()
        wait_for(app, lambda: edited and client.todo_settings().po_days == 21)
        assert client.todo_settings() == TodoSettings(21, 5, 2, ("First", "Second"))
    finally:
        window.close()

def test_recovery_snapshot_is_created_listed_and_restored_to_a_new_database(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, title, text: shown.append((title, text)))
    restores = []

    def restore_first(self):
        restores.append(self.snapshot.count())
        self.restore()
        wait_for(app, lambda: self.restored is not None)
        return 1

    monkeypatch.setattr(HostSnapshotsDialog, "exec", restore_first)
    window = shell(tmp_path, client, server)
    try:
        action(window, "Browse and Restore Host Snapshots...").trigger()
        wait_for(app, lambda: shown)
        assert shown.pop() == ("Recovery Snapshots", "No snapshots are available on the API host.")
        action(window, "Create Recovery Snapshot Now").trigger()
        wait_for(app, lambda: shown)
        title, text = shown.pop()
        assert title == "Recovery Snapshot Created" and text.startswith("Recovery snapshot saved on the API host:")
        action(window, "Browse and Restore Host Snapshots...").trigger()
        wait_for(app, lambda: shown)
        title, text = shown.pop()
        assert restores == [1] and title == "Database Restored"
        # The host names the new database; it sits beside the original.
        restored = database.get_database_path().parent / text.splitlines()[1]
        assert restored.is_file() and restored != database.get_database_path()
    finally:
        window.close()


def test_backup_settings_save_retention_and_clean_up(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: shown.append(text))
    edited = []

    class Edited(BackupSettingsDialog):
        def exec(self):
            edited.append(self)
            assert self.enabled.isChecked() and self.hours.maximum() == 720
            self.hours.setValue(12)
            self.monthly.setChecked(False)
            self.save(cleanup=True)
            wait_for(app, lambda: not self.busy)
            assert shown == ["Removed 0 old backups from the primary folder (mirrors pruned with the same rules)."]
            self.weeks.setValue(8)
            self.accept()
            wait_for(app, lambda: not self.busy)
            return 1

    monkeypatch.setattr(shell_module, "BackupSettingsDialog", Edited)
    window = shell(tmp_path, client, server)
    try:
        action(window, "Backup Settings...").trigger()
        wait_for(app, lambda: edited and not edited[0].isVisible() and not window.busy)
    finally:
        window.close()
    policy = RemoteBackups(client).policy()
    assert (policy.keep_all_hours, policy.keep_weekly_weeks, policy.keep_monthly) == (12, 8, False)

    managed = BackupSettingsDialog(None, RemoteBackups(client), None)
    assert not hasattr(managed, "enabled")  # PostgreSQL: the server owns backups
    managed.accept()
    assert managed.result() == QDialog.DialogCode.Accepted

def test_margin_colors_validate_save_and_recolor_open_screens(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    edited = []

    class Edited(MarginColorsDialog):
        def exec(self):
            edited.append(self)
            assert [chip.text() for chip in self.chips] == ["< 25%", "25-50%", "> 50%"]
            self.red.setValue(30)
            self.green.setValue(20)
            assert self.problem.text() == "Green above must be higher than Red below."
            self.green.setValue(62.5)
            assert self.problem.text() == "" and [chip.text() for chip in self.chips] == ["< 30%", "30-62.5%", "> 62.5%"]
            self.accept()
            wait_for(app, lambda: not self.busy)
            return 1

    monkeypatch.setattr(shell_module, "MarginColorsDialog", Edited)
    window = shell(tmp_path, client, server)
    try:
        window.open_module("quote_builder")
        quotes = window.pages["quote_builder"]
        wait_for(app, lambda: not quotes.busy)
        action(window, "Margin Colors...").trigger()
        wait_for(app, lambda: edited and edited[0].saved is not None and not window.busy)
        expected = MarginLimits(Decimal("0.3"), Decimal("0.625"))
        assert client.crystal_ball_margin_limits() == expected
        assert quotes.margin_limits == expected
    finally:
        window.close()