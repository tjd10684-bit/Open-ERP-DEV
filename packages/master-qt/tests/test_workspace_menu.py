import os
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from threading import Event

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QSettings, QTimer, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from erp_api.backup_status import BackupJob, BackupStatus
from erp_api.client import ApiClient, ApiError, NewerClientAttempt, UserSessionSummary
from erp_api.local import LocalApiServer
from erp_api.maintenance_client import RemoteBackups
from erp_api.monitoring import HealthTile, MonitorAlert, ServerHealth
from erp_api.server_updates import ServerUpdate
from erp_api.access import ADMIN_ROLE, FULL_ACCESS, OFFICE_ROLE, SHOP_FLOOR_ROLE, Access, role_template
from master_front_end.workspace_connection import ServerSession
from master_qt import shell as shell_module, todo
from master_qt.backups import DatabaseBackupsPage
from master_qt.connection import WorkspaceSession
from master_qt.drafts import DraftsDialog
from master_qt.requests import Request
from master_qt.shell import SETUP_ADMIN_ONLY, MasterQtShell
from master_qt.widgets import colors_for
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.session_core import DraftStore, SessionSaveResult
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


def server_shell(tmp_path, client, role: str, *, is_admin: bool = False) -> MasterQtShell:
    template = role_template(role)
    remote = ServerSession(client, "c5525fbf-6977-43a8-8465-22dba79477da", "postgresql", "user1", "operator",
                           is_admin, ((role, template.name),), template.permissions)
    return MasterQtShell(
        session=WorkspaceSession(client, remote.access, "Server", server_session=remote),
        settings=QSettings(str(tmp_path / f"{role}.ini"), QSettings.Format.IniFormat),
    )


def close_when_idle(app, window: MasterQtShell) -> None:
    """A shell refuses to close mid-request; one left open would keep checking the stopped test server."""
    wait_for(app, lambda: not any(request.running for request in window.findChildren(Request)))
    window.close()
    assert not window.session_timer.isActive()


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


def test_session_timeout_changes_the_shared_idle_limit(app, workspace, tmp_path):
    server, client = workspace
    window = shell(tmp_path, client, server)
    try:
        window.navigation.buttons["company_settings"].click()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        assert [page.tabs.tabText(i) for i in range(page.tabs.count())] == [
            "Company Profile", "Messages", "Business Defaults", "Security",
        ]
        page.tabs.setCurrentIndex(3)
        assert (page.minutes.value(), page.minutes.minimum(), page.minutes.maximum()) == (60, 5, 480)
        page.minutes.setValue(15)
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert window.local_timeout.minutes == 15
    finally:
        close_when_idle(app, window)
    assert client.timeout_minutes() == 15


def test_local_permissions_and_updates_share_pages_with_ribbon_commands(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    monkeypatch.setattr("master_qt.updates.fetch_latest_release", lambda: None)
    monkeypatch.setattr("master_qt.updates.QtModuleUpdates.scan", lambda _self: None)
    window = shell(tmp_path, client, server)
    try:
        window.resize(1000, 600)
        window.show()
        page = window.stack.currentWidget()
        groups = window.navigation.groups
        admin = groups["Administration"].buttons
        systems = groups["IT & Systems"].buttons
        assert admin["users_permissions"].label == "Users & Permissions"
        assert set(systems) == {"database_backups", "updates"}
        assert systems["updates"].label == "Updates & Troubleshooting"
        assert not {"current_database", "backup_status", "backup_settings", "create_snapshot", "restore_snapshots"} & systems.keys()
        admin["users_permissions"].click()
        permissions = window.stack.currentWidget()
        assert window.active_module_id == "users_permissions" and admin["users_permissions"].active
        assert permissions is not page and window.back_history == ["part_builder"]
        assert "users_permissions" not in window.agent_api_modules()
        window.go_back()
        assert window.stack.currentWidget() is page
        action(window, "Users & Permissions").trigger()
        systems["updates"].click()
        updates = window.stack.currentWidget()
        app.processEvents()
        assert not updates.isWindow() and systems["updates"].active and updates.panel.file_button.isEnabled()
        assert updates.minimumSizeHint().width() <= updates.width() and updates.minimumSizeHint().height() <= updates.height()
        window.go_back()
        assert window.stack.currentWidget() is permissions
        help_items = {item.text(): item for item in window.help_menu.actions()}
        help_items["Troubleshoot..."].trigger()
        assert window.stack.currentWidget() is updates and not window.update_checker.running
        help_items["Check for Updates..."].trigger()
        wait_for(app, lambda: not window.update_checker.running)
        assert updates.result.text() == "No installer release has been published yet."
        assert window.back_history == ["part_builder", "users_permissions"]

        def offline():
            raise OSError("private-" + "unreachable" * 20 + "\nConnection timed out." * 16)

        monkeypatch.setattr("master_qt.updates.fetch_latest_release", offline)
        updates.check_button.click()
        wait_for(app, lambda: not window.update_checker.running)
        assert "Connection timed out" in updates.result.text() and "private-" not in updates.panel.report.toPlainText()
        assert updates.minimumSizeHint().width() <= updates.width() and updates.minimumSizeHint().height() <= updates.height()
    finally:
        close_when_idle(app, window)


def test_local_idle_warning_resets_on_activity(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    clock = [1000.0]
    monkeypatch.setattr("master_qt.local_timeout.monotonic", lambda: clock[0])
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        wait_for(app, lambda: timeout.minutes is not None and not window.pages["part_builder"].busy)
        timeout.set_minutes(5)
        clock[0] += 180
        timeout.timer.setInterval(10)
        wait_for(app, lambda: timeout.warning is not None)
        assert timeout.warning is not None and timeout.warning.isVisible()
        assert "may be lost" in timeout.countdown.text()
        QApplication.sendEvent(window, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier))
        assert timeout.warning is None
        assert timeout.last_activity == clock[0]
        clock[0] += 179
        timeout.check()
        assert timeout.warning is None
    finally:
        window.close()


def test_local_timeout_keeps_supported_draft_and_discards_unsupported_dialog(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: shown.append(text))
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        page = window.pages["part_builder"]
        wait_for(app, lambda: timeout.minutes is not None and not page.busy)
        page.part_number.setText("unfinished part")
        unsupported = QDialog(page)
        unsupported.show()
        timeout.last_activity -= timeout.minutes * 60
        timeout.check()
        wait_for(app, lambda: not window.isVisible())
        records = DraftStore().list()
        assert len(records) == 1
        assert records[0].session_key == page.session_key
        assert records[0].draft["fields"]["part_number"] == "unfinished part"
        assert not unsupported.isVisible()
        snapshots = RemoteBackups(client).snapshots()
        assert len(snapshots) == 1
        assert shown and snapshots[0] in shown[0] and "may have been discarded" in shown[0]
        reopened = shell(tmp_path, client, server)
        try:
            wait_for(app, lambda: not reopened.pages["part_builder"].busy)
            assert reopened.restore_draft(records[0])
            wait_for(app, lambda: not reopened.pages["part_builder"].busy)
            assert reopened.pages["part_builder"].part_number.text() == "unfinished part"
        finally:
            reopened.pages["part_builder"].dirty = False
            reopened.close()
    finally:
        window.close()


def test_local_timeout_draft_failure_keeps_window_open(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    warnings = []
    monkeypatch.setattr(DraftStore, "save", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        page = window.pages["part_builder"]
        wait_for(app, lambda: timeout.minutes is not None and not page.busy)
        page.part_number.setText("unfinished part")
        timeout.last_activity -= timeout.minutes * 60
        timeout.check()
        assert window.isVisible() and window.isEnabled()
        assert page.part_number.text() == "unfinished part"
        assert warnings and "disk full" in warnings[0]
    finally:
        page.dirty = False
        window.close()


def test_unexpected_timeout_error_does_not_leave_window_disabled(app, workspace, tmp_path, monkeypatch):
    server, client = workspace

    def fail(_store, *_args, **_kwargs):
        raise ArithmeticError("unexpected failure")

    monkeypatch.setattr(DraftStore, "save", fail)
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        page = window.pages["part_builder"]
        wait_for(app, lambda: timeout.minutes is not None and not page.busy)
        page.part_number.setText("unfinished part")
        timeout.last_activity -= timeout.minutes * 60
        with pytest.raises(ArithmeticError, match="unexpected failure"):
            timeout.check()
        assert window.isVisible() and window.isEnabled() and not timeout.finishing
        assert page.part_number.text() == "unfinished part"
    finally:
        page.dirty = False
        window.close()


def test_local_timeout_preserves_open_part_line_editor(app, workspace, tmp_path, monkeypatch):
    from master_qt.part_dialogs import RateBook

    server, client = workspace
    shown = []
    monkeypatch.setattr(RemoteBackups, "snapshot", lambda _self, *, automatic: "test-snapshot")
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: shown.append(text))
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        page = window.pages["part_builder"]
        wait_for(app, lambda: timeout.minutes is not None and not page.busy)
        monkeypatch.setattr(page, "with_rates", lambda callback: callback(RateBook()))
        page.part_number.setText("unfinished part")

        def expire():
            dialog = page._active_line_editor[0]
            dialog.description.setText("unfinished operation")
            dialog.minutes.setText("unfinished")
            timeout.last_activity -= timeout.minutes * 60
            timeout.check()

        QTimer.singleShot(0, expire)
        QTimer.singleShot(5000, lambda: page._active_line_editor and
                          QDialog.done(page._active_line_editor[0], QDialog.DialogCode.Rejected))
        page.edit_step()
        wait_for(app, lambda: not window.isVisible())
        record = DraftStore().list()[0]
        assert record.draft["line_editor"]["fields"]["description"] == "unfinished operation"
        assert record.draft["line_editor"]["fields"]["minutes"] == "unfinished"
        assert shown
    finally:
        window.close()


def test_local_timeout_snapshot_failure_keeps_window_and_draft(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    warnings = []

    def fail_snapshot(_self, *, automatic):
        raise OSError("snapshot unavailable")

    monkeypatch.setattr(RemoteBackups, "snapshot", fail_snapshot)
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        page = window.pages["part_builder"]
        wait_for(app, lambda: timeout.minutes is not None and not page.busy)
        page.part_number.setText("unfinished part")
        timeout.last_activity -= timeout.minutes * 60
        timeout.check()
        wait_for(app, lambda: bool(warnings))
        assert window.isVisible() and window.isEnabled()
        assert "snapshot unavailable" in warnings[0]
        assert page.part_number.text() == "unfinished part"
        assert DraftStore().list()[0].draft["fields"]["part_number"] == "unfinished part"
    finally:
        page.dirty = False
        window.close()


def test_local_timeout_waits_for_running_request(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    gate = Event()
    shown = []
    monkeypatch.setattr(RemoteBackups, "snapshot", lambda _self, *, automatic: "test-snapshot")
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: shown.append(text))
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        page = window.pages["part_builder"]
        wait_for(app, lambda: timeout.minutes is not None and not page.busy)
        assert window.launch(lambda: gate.wait(10), lambda _result: None, lambda error: pytest.fail(str(error)))
        timeout.last_activity -= timeout.minutes * 60
        timeout.check()
        assert window.isVisible() and not timeout.finishing and not shown
        gate.set()
        wait_for(app, lambda: not window.busy)
        timeout.check()
        wait_for(app, lambda: not window.isVisible())
        assert shown
    finally:
        gate.set()
        window.close()


@pytest.mark.real_dialogs
def test_local_timeout_report_is_visible_and_respects_disabled_backups(app, workspace, tmp_path):
    server, client = workspace
    backups = RemoteBackups(client)
    policy = backups.policy()
    policy.enabled = False
    backups.save(policy)
    seen = []
    timer = QTimer()

    def acknowledge():
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QMessageBox) and widget.isVisible():
                seen.append(widget.text())
                widget.button(QMessageBox.StandardButton.Ok).click()
                timer.stop()
                return

    timer.timeout.connect(acknowledge)
    window = shell(tmp_path, client, server)
    window.show()
    try:
        timeout = window.local_timeout
        wait_for(app, lambda: timeout.minutes is not None and not window.pages["part_builder"].busy)
        timer.start(10)
        timeout.last_activity -= timeout.minutes * 60
        timeout.check()
        wait_for(app, lambda: bool(seen))
        wait_for(app, lambda: not window.isVisible())
        assert seen and "snapshots are disabled" in seen[0]
        assert backups.snapshots() == []
    finally:
        timer.stop()
        window.close()


SERVER_COMMANDS = (
    "Database & Backups", "Current Database...", "Create Recovery Snapshot Now", "Browse and Restore Host Snapshots...",
    "Document Management", "Document Folder...",
    "Open Document Folder", "Document Inbox...", "Folder Cleanup...", "Company Settings", "Company Profile...", "Session Timeout...",
    "Unsaved Drafts...", "Users & Permissions", "Server Access", "Server Health", "Backup Settings...", "To Do Settings...",
    "Margin Colors...", "Backup Status...",
)


def server_commands(window: MasterQtShell) -> dict[str, str]:
    """The Database menu's workspace commands: "" when usable, otherwise the reason shown."""
    found = {item.text().replace("&&", "&"): item for item in window.database_menu.actions()}
    return {text: "" if found[text].isEnabled() else found[text].toolTip() for text in SERVER_COMMANDS if text in found}


def test_server_database_menu_follows_the_role_and_the_setup_administrator(app, workspace, tmp_path):
    _server, client = workspace
    document_store.setup_document_root(tmp_path / "ERP")
    everyone = {
        "Database & Backups": "", "Document Management": "",
        "Open Document Folder": "", "Company Settings": "", "Unsaved Drafts...": "",
    }
    expected = {
        (SHOP_FLOOR_ROLE, False): everyone,
        # The setup administrator runs backups and manages accounts; shop-wide settings still need the Admin role.
        (OFFICE_ROLE, True): everyone | {"Server Access": "", "Server Health": ""},
        (ADMIN_ROLE, False): everyone | {"Users & Permissions": SETUP_ADMIN_ONLY},
        (ADMIN_ROLE, True): everyone | {"Users & Permissions": "", "Server Access": "", "Server Health": ""},
    }
    for (role, is_admin), commands in expected.items():
        window = server_shell(tmp_path, client, role, is_admin=is_admin)
        try:
            assert window.local_timeout is None
            assert server_commands(window) == commands, role
            assert window.todo_action.isEnabled()
            groups = window.navigation.groups
            assert ("Administration" in groups) == (role == ADMIN_ROLE)
            assert ("IT & Systems" in groups) == is_admin
            if is_admin:
                tools = groups["IT & Systems"].buttons
                assert {"server_access", "server_health", "database_backups", "updates"} <= tools.keys()
                assert not {"backup_status", "backup_settings", "create_snapshot", "restore_snapshots"} & tools.keys()
            if role == ADMIN_ROLE:
                tools = groups["Administration"].buttons
                assert {"document_management", "company_settings"} <= tools.keys()
                assert not {"document_folder", "document_inbox", "folder_cleanup"} & tools.keys()
                assert not {"company_profile", "session_timeout", "margin_colors", "todo_settings"} & tools.keys()
                assert tools["users_permissions"].isEnabled() == is_admin
            action(window, "Database & Backups").trigger()
            backups = window.stack.currentWidget()
            assert backups.location.isReadOnly() and backups.location.text() == "Server"
            assert (backups.snapshot_tab is not None) == is_admin
            assert backups.snapshots is None and backups.settings is None
            assert (window.backup_status is not None) == is_admin
            action(window, "Document Management").trigger()
            documents = window.stack.currentWidget()
            wait_for(app, lambda: not documents.busy)
            assert documents.folder.root_path is not None
            assert documents.tabs.isTabEnabled(0) == (documents.inbox is not None) == (role != SHOP_FLOOR_ROLE)
            assert documents.tabs.isTabEnabled(1) == (documents.cleanup is not None) == (role == ADMIN_ROLE)
            action(window, "Company Settings").trigger()
            page = window.stack.currentWidget()
            wait_for(app, lambda: not page.busy)
            assert page.profile.isEnabled() == is_admin
            assert page.has_timeout == page.has_todo == page.has_margins == (role == ADMIN_ROLE)
            assert page.has_quotes == (role != SHOP_FLOOR_ROLE)
            assert page.tabs.count() == {SHOP_FLOOR_ROLE: 1, OFFICE_ROLE: 3, ADMIN_ROLE: 4}[role]
        finally:
            close_when_idle(app, window)


def test_backup_check_at_sign_in_only_warns_setup_admins_and_confirms_local_pause(
    app, workspace, tmp_path, monkeypatch,
):
    server, client = workspace
    status = BackupStatus(local=BackupJob(state="missed", can_retry=True), offsite=BackupJob(state="disabled"))
    checks, retries = [], []

    def check(_self):
        checks.append(status)
        return status

    def retry(_self, destination, attempt, *, confirm_pause):
        retries.append((destination, attempt, confirm_pause))

    monkeypatch.setattr(RemoteBackups, "status", check)
    monkeypatch.setattr(RemoteBackups, "retry", retry)
    for window in (shell(tmp_path, client, server), server_shell(tmp_path, client, ADMIN_ROLE)):
        assert window.backup_status is None and window.backup_notice is None
        close_when_idle(app, window)
    assert not checks
    window = server_shell(tmp_path, client, OFFICE_ROLE, is_admin=True)
    window.resize(1000, 600)
    window.show()
    try:
        panel = window.backup_status
        wait_for(app, window.backup_notice.isVisible)
        assert checks == [status] and not panel.isVisible() and not panel.timer.isActive()
        assert "database_backups" not in window.pages
        window.backup_notice.click()
        page = window.stack.currentWidget()
        wait_for(app, lambda: panel.isVisible() and not panel.busy)
        assert page.tabs.currentWidget() is panel and panel.timer.isActive()
        assert page.minimumSizeHint().width() <= page.width()
        assert "scheduled" in panel.messages["local"].text() and not panel.retries["offsite"].isEnabled()
        asked = []

        def cancel(_dialog, _title, text, _buttons, default):
            asked.append(text)
            return default

        monkeypatch.setattr(QMessageBox, "question", cancel)
        panel.retries["local"].click()
        assert "disconnects everyone" in asked[0] and not retries
        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
        panel.retries["local"].click()
        panel.retries["local"].click()
        wait_for(app, lambda: not panel.busy)
        assert retries == [("local", None, True)]
        assert "Queued" in panel.messages["local"].text() and not panel.retries["local"].isEnabled()
        status = BackupStatus(local=BackupJob(state="running"), offsite=BackupJob(state="disabled"))
        panel.timer.timeout.emit()
        wait_for(app, lambda: not panel.busy)
        assert "Running" in panel.messages["local"].text() and not panel.retries["local"].isEnabled()
        assert not window.backup_notice.isVisible()
        page.tabs.setCurrentWidget(page.snapshot_tab)
        assert not panel.timer.isActive() and page.snapshots is None
        page.tabs.setCurrentWidget(panel)
        wait_for(app, lambda: panel.timer.isActive())
        window.go_back()
        assert not panel.timer.isActive()
        window.navigation.buttons["database_backups"].click()
        wait_for(app, lambda: panel.isVisible() and not panel.busy)
        assert panel.timer.isActive()
    finally:
        close_when_idle(app, window)


def test_admins_hear_at_sign_in_about_newer_desktops_the_server_turned_away(app, workspace, tmp_path, monkeypatch):
    client = workspace[1]
    attempts = [NewerClientAttempt("9.1.0", 2, "operator", 3, "2026-12-30T14:05:00+00:00"),
                NewerClientAttempt("9.0.2", 2, "helper", 1, "2026-12-29T09:00:00+00:00")]
    checks, skipped = [], []

    def listed(_self):
        checks.append(True)
        return attempts

    monkeypatch.setattr(ApiClient, "newer_clients", listed)
    monkeypatch.setattr(ApiClient, "skip_newer_release", lambda _self, release: skipped.append(release))
    server = workspace[0]
    for window in (shell(tmp_path, client, server), server_shell(tmp_path, client, ADMIN_ROLE)):
        assert window.newer_desktops is None
        close_when_idle(app, window)
    assert not checks, "Only setup administrators of a server are told."
    window = server_shell(tmp_path, client, OFFICE_ROLE, is_admin=True)
    try:
        notice = window.newer_desktops
        wait_for(app, notice.isVisible)
        assert "Open ERP 9.1.0 needs a newer server" in notice.summary.text()
        rows = [notice.attempt_list.topLevelItem(row) for row in range(notice.attempt_list.topLevelItemCount())]
        assert [(row.text(0), row.text(1), row.text(2)) for row in rows] == [
            ("9.1.0", "operator", "3"), ("9.0.2", "helper", "1"),
        ]
        notice.plan_button.click()
        assert not notice.isVisible() and not skipped, "Plan Update only closes the message until next sign-in."
        notice.check()
        wait_for(app, notice.isVisible)
        notice.skip_button.click()
        wait_for(app, lambda: not notice.isVisible())
        assert skipped == ["9.1.0"], "Skipping the newest version covers the older ones too."
        attempts = []
        notice.check()
        wait_for(app, lambda: len(checks) == 3 and not any(request.running for request in notice.findChildren(Request)))
        assert not notice.isVisible(), "Nothing to tell: the sign-in stays quiet."
    finally:
        close_when_idle(app, window)


def test_backup_status_failure_at_sign_in_warns_without_offering_a_blind_retry(app, workspace, tmp_path, monkeypatch):
    _, client = workspace

    def unavailable(_self):
        raise ApiError("Cannot reach the server.")

    monkeypatch.setattr(RemoteBackups, "status", unavailable)
    window = server_shell(tmp_path, client, ADMIN_ROLE, is_admin=True)
    window.show()
    try:
        panel = window.backup_status
        wait_for(app, window.backup_notice.isVisible)
        window.backup_notice.click()
        wait_for(app, lambda: panel.isVisible() and not panel.busy)
        assert "Cannot reach the server" in panel.summary.text()
        assert panel.refresh.isEnabled() and not any(button.isEnabled() for button in panel.retries.values())
        monkeypatch.setattr(RemoteBackups, "status", lambda _self: None)
        panel.refresh.click()
        wait_for(app, lambda: not panel.busy)
        assert "Update" in panel.summary.text() and not window.backup_notice.isVisible()
        assert not panel.timer.isActive()
    finally:
        close_when_idle(app, window)


def test_healthy_login_is_quiet_and_offsite_retry_does_not_request_a_local_backup(
    app, workspace, tmp_path, monkeypatch,
):
    _, client = workspace
    status = BackupStatus(local=BackupJob(state="verified"), offsite=BackupJob(state="disabled"))
    monkeypatch.setattr(RemoteBackups, "status", lambda _self: status)
    attempts = []

    def fail(_self, destination, _attempt, *, confirm_pause):
        attempts.append((destination, confirm_pause))
        raise ApiError("Another administrator already retried. Refresh.")

    monkeypatch.setattr(RemoteBackups, "retry", fail)
    window = server_shell(tmp_path, client, ADMIN_ROLE, is_admin=True)
    window.show()
    try:
        assert {"Administration", "IT & Systems"} <= window.navigation.groups.keys()
        panel = window.backup_status
        wait_for(app, lambda: panel.status is status)
        assert not panel.isVisible() and not window.backup_notice.isVisible()
        status = BackupStatus(local=status.local, offsite=BackupJob(state="failed", can_retry=True))
        action(window, "Database & Backups").trigger()
        wait_for(app, lambda: panel.status is status)
        assert panel.isVisible() and "Local backup verified" in panel.summary.text()
        assert not panel.retries["local"].isEnabled()
        panel.retries["offsite"].click()
        wait_for(app, lambda: not panel.busy)
        assert attempts == [("offsite", False)]
        assert "already retried" in panel.summary.text()
        assert not panel.retries["offsite"].isEnabled()
    finally:
        close_when_idle(app, window)


def test_server_health_badge_then_page_signs_out_another_pc(app, workspace, tmp_path, monkeypatch):
    _, client = workspace
    now = datetime.now(timezone.utc)
    health = ServerHealth(checked_at=now, source="Prometheus on this server", alerts=[
        MonitorAlert(name="DiskAlmostFull", severity="critical", summary="Disk nearly full.", since=now),
    ], tiles=[
        HealthTile(key="service", title="Open ERP Service", status="ok", summary="Running."),
        HealthTile(key="disk", title="Disk Space", status="problem", summary="2.0 GB free of 100.0 GB (2%)."),
        HealthTile(key="devices", title="Connected devices", status="info", summary="2 connected."),
    ])
    sessions = [
        UserSessionSummary(session_id="s1", account_id="a1", username="owner", created_at=now.isoformat(),
                           expires_at=now.isoformat(), is_current=True, device="OFFICE-PC",
                           address="192.168.1.20", release="0.5.0", last_seen_at=now.isoformat()),
        UserSessionSummary(session_id="s2", account_id="a2", username="operator", created_at=now.isoformat(),
                           expires_at=now.isoformat(), is_current=False, device="SHOP-PC",
                           address="192.168.1.21", release="0.5.0",
                           last_seen_at=(now - timedelta(minutes=10)).isoformat()),
    ]
    signed_out = []

    def server_health(_self):
        if isinstance(health, Exception):
            raise health
        return health

    def revoke(_self, session_id):
        signed_out.append(session_id)
        sessions.pop()

    monkeypatch.setattr(ApiClient, "server_health", server_health)
    monkeypatch.setattr(ApiClient, "user_sessions", lambda _self: list(sessions))
    monkeypatch.setattr(ApiClient, "revoke_user_session", revoke)
    monkeypatch.setattr(QMessageBox, "question", lambda *_arguments: QMessageBox.StandardButton.Yes)
    window = server_shell(tmp_path, client, ADMIN_ROLE)
    try:
        assert window.health_page is None and "Server Health" not in [
            item.text() for item in window.database_menu.actions()]
        assert not window.open_module("server_health")
    finally:
        close_when_idle(app, window)

    window = server_shell(tmp_path, client, OFFICE_ROLE, is_admin=True)
    try:
        window.resize(1000, 600)
        window.show()
        dialog, item = window.health_page, window.navigation.buttons["server_health"]
        header = window.navigation.groups["IT & Systems"].header
        wait_for(app, lambda: item.badge == "warning")
        assert header.badge == "warning" and not dialog.isVisible() and not dialog.sessions
        assert item.accessibleDescription() == "Server Health: a problem needs fixing."

        action(window, "Server Health").trigger()
        assert window.stack.currentWidget() is dialog and item.active and not dialog.isWindow()
        wait_for(app, lambda: dialog.devices.topLevelItemCount() == 2 and not dialog.busy)
        wait_for(app, lambda: not dialog.update_drawer.busy)
        assert "manually" in dialog.update_drawer.summary.text()  # No updater on a local or older API.
        assert not dialog.update_drawer.check_button.isEnabled() and not dialog.update_drawer.install_button.isEnabled()
        assert dialog.summary.text() == "✕ The server has a problem. 1 check needs a look."
        assert dialog.tiles["disk"].state.text() == "✕ Problem" and dialog.alerts.topLevelItemCount() == 1
        # Alerts and devices are drawers below the tiles; a firing alert blinks until its drawer opens.
        assert "devices" not in dialog.tiles and dialog.device_drawer.summary.text() == "2 connected."
        assert dialog.alert_drawer.summary.text() == "1 firing: DiskAlmostFull" and dialog.blink.isActive()
        dialog.alert_drawer.toggle.click()
        assert dialog.alert_drawer.expanded and not dialog.blink.isActive()
        dialog.alert_drawer.toggle.click()
        assert dialog.blink.isActive()
        assert dialog.timer.isActive() and dialog.minimumSizeHint().width() <= dialog.width()
        window.go_back()
        assert not dialog.isVisible() and not dialog.timer.isActive() and not dialog.blink.isActive()
        assert dialog.watch.isActive()
        window.go_forward()
        wait_for(app, lambda: not dialog.busy and not dialog.update_drawer.busy)
        assert dialog.blink.isActive() and dialog.timer.isActive()
        rows = {row.text(1): row for row in map(dialog.devices.topLevelItem, range(2))}
        current, silent = rows["owner"], rows["operator"]
        assert current.text(0) == "OFFICE-PC (this window)" and silent.text(3).endswith(" - not responding")
        current.setSelected(True)
        assert not dialog.sign_out.isEnabled()
        current.setSelected(False)
        silent.setSelected(True)
        dialog.sign_out.click()
        wait_for(app, lambda: dialog.devices.topLevelItemCount() == 1 and not dialog.busy)
        assert signed_out == ["s2"]

        health = ServerHealth(checked_at=now, source="Open ERP's own checks", alerts=[], tiles=health.tiles[:1])
        dialog.refresh.click()
        wait_for(app, lambda: item.badge == "success" and not dialog.busy)
        assert header.badge is None and dialog.no_alerts.text() == "No alerts firing."
        health = None
        dialog.refresh.click()
        wait_for(app, lambda: item.badge is None and not dialog.busy)
        assert dialog.summary.text() == "Update the Open ERP server to see Server Health."
        health = ApiError("Cannot reach the server. " + "example" * 100)
        dialog.refresh.click()
        wait_for(app, lambda: item.badge == "purchase_stock" and not dialog.busy)
        assert dialog.summary.text().startswith("Could not check the server.") and header.badge == "purchase_stock"
        assert dialog.minimumSizeHint().width() <= dialog.width() and str(health) in dialog.summary.toolTip()
        assert str(health) in dialog.update_drawer.summary.toolTip() and dialog.timer.isActive()
    finally:
        close_when_idle(app, window)


def test_server_health_rechecks_sessions_when_reopened_during_a_refresh(app, workspace, tmp_path, monkeypatch):
    _, client = workspace
    now = datetime.now(timezone.utc)
    health = ServerHealth(checked_at=now, source="Server", tiles=[], alerts=[])
    ready = ServerUpdate(state="ready", message="Compatible.", installed="1.0.0", available="1.0.1",
                         commit="b" * 40, updated_at=now)
    sessions = [UserSessionSummary("s1", "owner", "owner", now.isoformat(), now.isoformat(), True)]
    reading, resume = Event(), Event()

    def devices():
        snapshot = list(sessions)
        reading.set()
        assert resume.wait(10)
        return snapshot

    monkeypatch.setattr(client, "server_health", lambda: health)
    monkeypatch.setattr(client, "user_sessions", devices)
    monkeypatch.setattr(client, "server_update", lambda: ready)
    window = server_shell(tmp_path, client, OFFICE_ROLE, is_admin=True)
    page = window.health_page
    drawer = page.update_drawer
    try:
        window.show()
        window.open_module("server_health")  # Also opens during the initial quiet badge check.
        wait_for(app, reading.is_set)
        window.go_back()
        sessions.append(UserSessionSummary("s2", "other", "other", now.isoformat(), now.isoformat(), False))
        window.go_forward()
        resume.set()
        wait_for(app, lambda: drawer.offer is ready and not page.busy and not drawer.busy)
        assert page.devices.topLevelItemCount() == 2 and not drawer.install_button.isEnabled()
    finally:
        resume.set()
        close_when_idle(app, window)


def test_server_updates_only_check_on_request_then_guard_work_and_close_after_acceptance(
    app, workspace, tmp_path, monkeypatch,
):
    _, client = workspace
    now = datetime.now(timezone.utc)
    health = ServerHealth(checked_at=now, source="Server", tiles=[], alerts=[])
    sessions = [UserSessionSummary("s1", "owner", "owner", now.isoformat(), now.isoformat(), True),
                UserSessionSummary("s2", "other", "other", now.isoformat(), now.isoformat(), False)]
    status = ServerUpdate(state="idle", message="Check for an update.")
    checks, installs, warnings = [], [], []
    waiting = Event()

    def check():
        nonlocal status
        checks.append(True)
        status = ServerUpdate(state="checking", message="Checking...")

    def install(version, commit, *, confirm_pause):
        installs.append((version, commit, confirm_pause))
        if len(installs) == 1:
            raise ApiError("Conflict", status=409, detail="A new session signed in.")
        assert waiting.wait(10)

    monkeypatch.setattr(client, "server_health", lambda: health)
    monkeypatch.setattr(client, "user_sessions", lambda: list(sessions))
    monkeypatch.setattr(client, "server_update", lambda: status)
    monkeypatch.setattr(client, "check_server_update", check)
    monkeypatch.setattr(client, "install_server_update", install)
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    window = server_shell(tmp_path, client, OFFICE_ROLE, is_admin=True)
    dialog, drawer = window.health_page, window.health_page.update_drawer
    drawer.poll.setInterval(100)
    try:
        window.show()
        wait_for(app, lambda: dialog.health is health)
        assert not checks and drawer.offer is None
        window.navigation.buttons["server_health"].click()
        drawer.set_expanded(True, animate=False)
        wait_for(app, lambda: drawer.check_button.isEnabled())
        assert not checks and not drawer.install_button.isEnabled()
        drawer.check_button.click()
        drawer.check_button.click()
        wait_for(app, lambda: drawer.offer is status and not drawer.busy)
        assert checks == [True] and not drawer.check_button.isEnabled()
        status = ServerUpdate(state="ready", message="Compatible.", installed="1.0.0", available="1.0.1",
                              commit="b" * 40, updated_at=now)
        wait_for(app, lambda: drawer.offer is status)
        assert not drawer.install_button.isEnabled() and "Connected devices" in drawer.result.text()
        sessions.pop()
        dialog.refresh.click()
        wait_for(app, lambda: drawer.install_button.isEnabled() and not any(
            request.running for request in window.findChildren(Request)))
        assert checks == [True] and "1.0.0" in drawer.versions.text() and "1.0.1" in drawer.install_button.text()
        drawer.read_status()
        window.go_back()
        wait_for(app, lambda: not drawer.busy)
        assert not drawer.install_button.isEnabled() and not drawer.poll.isActive()
        window.go_forward()
        wait_for(app, lambda: drawer.install_button.isEnabled() and not dialog.busy)
        answers = iter([QMessageBox.StandardButton.No] + [QMessageBox.StandardButton.Yes] * 3)

        def answer(_parent, _title, text, _buttons, default):
            assert "database and documents" in text and "1.0.1" in text and default == QMessageBox.StandardButton.No
            return next(answers)

        monkeypatch.setattr(QMessageBox, "question", answer)
        drawer.install_button.click()
        with monkeypatch.context() as guard:
            guard.setattr(window.stack.currentWidget(), "confirm_close", lambda: False, raising=False)
            drawer.install_button.click()
        assert not installs and window.isVisible()
        drawer.install_button.click()
        wait_for(app, lambda: warnings and drawer.install_button.isEnabled() and not dialog.busy)
        assert warnings == ["A new session signed in."] and window.isEnabled() and window.isVisible()
        drawer.install_button.click()
        wait_for(app, lambda: len(installs) == 2)
        assert window.busy and not window.isEnabled() and not dialog.timer.isActive()
        window.check_session()
        waiting.set()
        wait_for(app, lambda: not window.isVisible())
        assert installs == [("1.0.1", "b" * 40, True)] * 2
        assert not window.session_timer.isActive() and not window.locked
    finally:
        waiting.set()
        close_when_idle(app, window)


def test_it_only_session_uses_shortest_lock_when_older_server_denies_timeout(app, workspace, tmp_path, monkeypatch):
    _, client = workspace

    def denied():
        raise ApiError("No business role.", status=403)

    monkeypatch.setattr(client, "timeout_minutes", denied)
    remote = ServerSession(client, "test", "sqlite", "user1", "technician", True)
    window = MasterQtShell(
        session=WorkspaceSession(client, Access("technician", frozenset()), "Server", server_session=remote),
        settings=QSettings(str(tmp_path / "technician.ini"), QSettings.Format.IniFormat),
    )
    try:
        wait_for(app, lambda: not window.busy)
        assert window.server_timeout_minutes == shell_module.MIN_TIMEOUT_MINUTES
        assert "Cannot read the server timeout" in window.statusBar().currentMessage()
    finally:
        close_when_idle(app, window)


def test_server_session_locks_after_the_shared_idle_timeout(app, workspace, tmp_path, monkeypatch):
    _server, client = workspace
    client.save_timeout_minutes(25)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    window = server_shell(tmp_path, client, ADMIN_ROLE)
    window.show()
    try:
        wait_for(app, lambda: window.server_timeout_minutes == 25)
        # 26 idle minutes is under the 60-minute default, so only the shop's 25-minute setting locks here.
        window.last_activity -= 26 * 60
        window.check_session()
        assert window.locked
        wait_for(app, lambda: not window.isVisible())
        assert warnings == ["Server session locked after inactivity. Sign in again to continue."]
    finally:
        close_when_idle(app, window)


def test_server_admin_changes_the_idle_timeout_and_gets_cleanup_reminders(app, workspace, tmp_path, monkeypatch):
    _server, client = workspace
    admin = server_shell(tmp_path, client, ADMIN_ROLE)
    office = server_shell(tmp_path, client, OFFICE_ROLE, is_admin=True)
    try:
        wait_for(app, lambda: admin.server_timeout_minutes == 60 and not admin.busy)
        action(admin, "Company Settings").trigger()
        page = admin.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        page.minutes.setValue(15)
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert admin.server_timeout_minutes == 15 and client.timeout_minutes() == 15

        checks = []
        for window in (admin, office):
            monkeypatch.setattr(window, "check_folder_cleanup", lambda window=window: checks.append(window))
            window.start_cleanup_reminders()
        assert admin.cleanup_timer.isActive() and not office.cleanup_timer.isActive()
        wait_for(app, lambda: checks)
        assert checks == [admin]
    finally:
        close_when_idle(app, admin)
        close_when_idle(app, office)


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
    window = shell(tmp_path, client, server)
    try:
        action(window, "Company Settings").trigger()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        assert page.days[PO].value() == 14
        page.days[PO].setValue(21)
        page.days[QUOTE].setValue(2)
        page.todo_messages.setPlainText("First\n\n  Second  ")
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert client.todo_settings() == TodoSettings(21, 5, 2, ("First", "Second"))
        page.default_days()
        assert page.days[PO].value() == 14
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
        assert not window.confirm_close()
        page.reload.click()
        assert not page.busy and page.dirty
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        page.reload.click()
        wait_for(app, lambda: not page.busy)
        assert not page.dirty and page.days[PO].value() == 21
    finally:
        close_when_idle(app, window)


def test_recovery_snapshot_is_created_listed_and_restored_to_a_new_database(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, title, text: shown.append((title, text)))
    original = database.get_database_path()
    window = shell(tmp_path, client, server)
    window.resize(1000, 600)
    window.show()
    try:
        window.navigation.buttons["database_backups"].click()
        page = window.stack.currentWidget()
        assert isinstance(page, DatabaseBackupsPage)
        wait_for(app, lambda: not page.busy)
        assert page.location.isReadOnly() and page.location.text() == str(original)
        assert page.minimumSizeHint().width() <= page.width()
        assert not page.restore_button.isEnabled() and "No recovery snapshots" in page.list_notice.text()
        page.create_button.click()
        wait_for(app, lambda: not page.busy)
        snapshot, = RemoteBackups(client).snapshots()
        assert snapshot in page.snapshot_notice.text()
        assert page.snapshots.currentItem().text(1) == snapshot
        stamp = datetime.strptime(snapshot, "%Y%m%d-%H%M%S-%f")
        assert page.snapshots.currentItem().text(0) == f"{stamp:%Y-%m-%d %H:%M:%S}"
        assert page.snapshots.horizontalScrollBar().maximum() == 0
        page.restore_button.click()
        wait_for(app, lambda: not page.busy)
        title, text = shown.pop()
        assert title == "Database Restored"
        # The host names the new database; it sits beside the original.
        restored = original.parent / text.splitlines()[1]
        assert restored.is_file() and restored != original == database.get_database_path()
        assert page.isVisible() and RemoteBackups(client).snapshots() == [snapshot]
    finally:
        close_when_idle(app, window)


def test_snapshot_failure_keeps_the_full_path_available_on_a_compact_screen(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    window = shell(tmp_path, client, server)
    window.resize(1000, 600)
    window.show()
    path = tmp_path.joinpath(*(["workshop"] * 14), "workspace_backups")

    def denied(*, automatic):
        raise ApiError(f"Permission denied: {path}")

    try:
        window.open_module("database_backups")
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        monkeypatch.setattr(page.backups, "snapshot", denied)
        page.create_button.click()
        wait_for(app, lambda: not page.busy)
        assert str(path) in page.snapshot_notice.toolTip()
        assert page.minimumSizeHint().width() <= page.width()
        monkeypatch.setattr(page.backups, "snapshot", lambda *, automatic: None)
        page.create_button.click()
        wait_for(app, lambda: not page.busy)
        assert "did not confirm" in page.snapshot_notice.text() and not page.restore_button.isEnabled()
    finally:
        close_when_idle(app, window)


def test_local_employee_keeps_snapshot_access_but_not_settings(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    access = Access(permissions=frozenset({"part_builder"}))
    window = MasterQtShell(session=WorkspaceSession(client, access, "Test", local_server=server))
    try:
        assert "IT & Systems" not in window.navigation.groups
        action(window, "Database & Backups").trigger()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        assert page.settings is None and page.tabs.count() == 1
        page.create_button.click()
        wait_for(app, lambda: not page.busy)
        assert page.restore_button.isEnabled()

        def unavailable():
            raise ApiError("Snapshot list unavailable")

        monkeypatch.setattr(page.backups, "snapshots", unavailable)
        page.refresh_button.click()
        wait_for(app, lambda: not page.busy)
        assert "Snapshot list unavailable" in page.list_notice.text()
        assert not page.restore_button.isEnabled() and not page.snapshots.topLevelItemCount()
    finally:
        close_when_idle(app, window)


def test_backup_settings_keep_edits_save_retention_and_confirm_cleanup(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    expired = tmp_path / "workspace_backups" / "19990101-000000-000000"
    expired.mkdir(parents=True)
    window = shell(tmp_path, client, server)
    window.resize(1000, 600)
    window.show()
    try:
        action(window, "Database & Backups").trigger()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        assert page.snapshots.topLevelItemCount() == 1
        page.tabs.setCurrentWidget(page.settings)
        wait_for(app, lambda: not page.busy)
        assert page.enabled.isChecked() and page.hours.maximum() == 720
        assert page.settings.horizontalScrollBar().maximum() == 0 and not page.save.isEnabled()
        page.hours.setValue(12)
        page.monthly.setChecked(False)
        window.go_back()
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Cancel)
        assert not window.confirm_close()
        window.go_forward()
        assert page is window.stack.currentWidget() and page.tabs.currentWidget() is page.settings
        page.reload.click()
        assert page.dirty and not page.busy and page.hours.value() == 12
        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.No)
        page.cleanup_button.click()
        assert expired.exists() and page.dirty and not page.busy
        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
        page.cleanup_button.click()
        wait_for(app, lambda: not page.busy)
        assert "Removed 1 old backup" in page.notice.text() and not expired.exists()
        assert not page.dirty
        page.weeks.setValue(7)
        page.weeks.setFocus()
        QTest.keyClick(page.weeks, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: not page.busy)
        assert not page.dirty and page.isVisible()
        page.tabs.setCurrentWidget(page.snapshot_tab)
        wait_for(app, lambda: not page.busy)
        assert not page.snapshots.topLevelItemCount() and not page.restore_button.isEnabled()
    finally:
        close_when_idle(app, window)
    policy = RemoteBackups(client).policy()
    assert (policy.keep_all_hours, policy.keep_weekly_weeks, policy.keep_monthly) == (12, 7, False)


def test_backup_settings_failed_reads_and_writes_do_not_replace_saved_policy(app, workspace, tmp_path, monkeypatch):
    server, client = workspace
    window = shell(tmp_path, client, server)
    try:
        window.navigation.buttons["database_backups"].click()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)

        def unavailable(*_args, **_kwargs):
            raise ApiError("Host unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(page.backups, "policy", unavailable)
            page.tabs.setCurrentWidget(page.settings)
            wait_for(app, lambda: not page.busy)
        assert "Host unavailable" in page.notice.text()
        assert not page.save.isEnabled() and not page.cleanup_button.isEnabled() and not page.enabled.isEnabled()
        page.reload.click()
        wait_for(app, lambda: not page.busy)
        before = page.hours.value()
        page.hours.setValue(12)
        monkeypatch.setattr(page.backups, "save", unavailable)
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert "Host unavailable" in page.notice.text() and page.save.isEnabled()
        assert page.dirty and page.hours.value() == 12
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Discard)
        page.reload.click()
        wait_for(app, lambda: not page.busy)
        assert not page.dirty and page.hours.value() == before
    finally:
        close_when_idle(app, window)


def test_margin_colors_validate_save_and_recolor_open_screens(app, workspace, tmp_path):
    server, client = workspace
    window = shell(tmp_path, client, server)
    try:
        window.open_module("quote_builder")
        quotes = window.pages["quote_builder"]
        wait_for(app, lambda: not quotes.busy)
        action(window, "Company Settings").trigger()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        margins = page.margins
        assert [chip.text() for chip in margins.chips] == ["< 25%", "25-50%", "> 50%"]
        margins.red.setValue(30)
        margins.green.setValue(20)
        assert margins.problem.text() == "Green above must be higher than Red below."
        margins.green.setValue(62.5)
        assert margins.problem.text() == ""
        assert [chip.text() for chip in margins.chips] == ["< 30%", "30-62.5%", "> 62.5%"]
        page.save.click()
        wait_for(app, lambda: not page.busy)
        expected = MarginLimits(Decimal("0.3"), Decimal("0.625"))
        assert client.crystal_ball_margin_limits() == expected
        assert quotes.margin_limits == expected
    finally:
        window.close()