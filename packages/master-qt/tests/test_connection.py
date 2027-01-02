import gc
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import replace
from unittest.mock import ANY, Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QWidget

from erp_api.client import ApiError, IncompatibleServerError
from erp_api.access import Access, FULL_ACCESS, role_template
from erp_api.compatibility import CLIENT_TOO_OLD, CONTRACT, FIRST_CONTRACT, SERVER_TOO_OLD, ServerContract
from erp_api.connection_code import (
    MISMATCH, NOT_A_CODE, ConnectionCheckFailed, ConnectionCode, authority_fingerprint, single_certificate,
)
from master_front_end.updates import Release
from master_front_end.workspace_connection import ServerProfiles, WorkspaceMismatch
from master_qt.app_settings import app_settings
from master_qt.connection import (
    StaleCopyDialog, WorkspaceDialog, WorkspaceSession, connect_local, connect_private_server,
)
from master_qt.connection_code_dialog import ConnectionCodeDialog
from master_qt.shell import MasterQtShell
from master_qt.troubleshooting import OpeningProgress, TroubleshootingDialog
from master_qt.updates import InstallState
from master_qt import __main__ as qt_main, quality_builder
from qms_common import database, sync_guard
from qms_common.database import DatabaseRegistry, create_database_file
from qms_common.session_core import DraftStore

from erp_api_testkit import make_certificates


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def collect_dialogs_on_gui_thread(app):
    yield
    gc.collect()
    app.processEvents()


@pytest.fixture
def chooser_settings(tmp_path, monkeypatch):
    registry = DatabaseRegistry(tmp_path / "databases.json")
    example = tmp_path / "example" / "Example.sqlite3"
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr("master_qt.connection.DatabaseRegistry", lambda: registry)
    monkeypatch.setattr("master_qt.connection.ServerProfiles", lambda: ServerProfiles(tmp_path / "servers.json"))
    monkeypatch.setattr("master_qt.connection.example_database_path", lambda: example)
    return registry, example


@pytest.fixture
def launcher(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["open-erp-qt"])
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(qt_main, "setup_logging", Mock())
    monkeypatch.setattr(qt_main, "apply_window_icon", Mock())
    application = Mock()
    application.exec.return_value = 0
    monkeypatch.setattr(qt_main, "QApplication", lambda *_args: application)
    wheel_guard = Mock()
    monkeypatch.setattr(qt_main, "install_wheel_guard", wheel_guard)
    reporter = Mock()
    monkeypatch.setattr(qt_main, "ErrorReporter", lambda _app: reporter)
    return application, wheel_guard, reporter


def wait_for(app, done, message):
    deadline = time.monotonic() + 30
    while not done():
        app.processEvents()
        if time.monotonic() > deadline and not done():
            pytest.fail(message)
        time.sleep(0.01)
    app.processEvents()


def wait_for_request(app, dialog):
    wait_for(app, lambda: not dialog.busy, "Workspace request did not finish")


def test_shared_helpers_and_qt_screens_do_not_import_extracted_tk_views():
    script = """
import sys
import master_front_end.workspace_startup
import invoicing.payment_documents
import master_schedule.calendar_model, master_schedule.quote_helpers, master_schedule.board_model
assert "tkinter" not in sys.modules
import master_qt.connection, master_qt.invoice_builder, master_qt.master_schedule, master_qt.kanban_board
for module in (
    "master_front_end.__main__", "invoicing.payment_gui",
    "master_schedule.calendar_view", "master_schedule.quotes_view", "master_schedule.board_view",
):
    assert module not in sys.modules, module
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=30)


def test_private_connection_reuses_verified_profiles_and_business_access(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", tmp_path / "local" / "shop.sqlite3")
    client = Mock(base_url="https://shop.example")
    client.health.return_value = {"status": "ok", "api_version": "1"}
    client.workspace.return_value = {
        "workspace_id": "c5525fbf-6977-43a8-8465-22dba79477da", "backend": "postgresql", "api_version": "1",
    }
    client.current_user.return_value = {
        "id": "user1", "username": "operator", "is_admin": False,
        "roles": [{"role_id": "shop_floor", "name": "Shop Floor"}],
        "permissions": sorted(role_template("shop_floor").permissions),
    }
    monkeypatch.setattr("erp_api.client.ApiClient.for_server", lambda url, **_: client)
    profiles = ServerProfiles(tmp_path / "servers.json")
    session = connect_private_server(profiles, client.base_url, "operator", "test-password")
    assert session.access.module_allowed("master_schedule")
    assert not session.access.module_allowed("part_builder")
    assert profiles.load() == {client.base_url: client.workspace.return_value["workspace_id"]}
    # Unsaved work is kept on this PC per server workspace and account, not beside the local database.
    assert DraftStore().folder == (
        tmp_path / "settings" / "Open ERP" / "Server drafts" / "c5525fbf-6977-43a8-8465-22dba79477da" / "user1"
    )
    session.close()
    client.logout.assert_called_once()
    assert DraftStore().folder == tmp_path / "local" / "shop_drafts"
    client.logout.reset_mock()
    client.current_user.return_value.update(roles=[], permissions=[])
    with pytest.raises(ValueError, match="no business role"):
        connect_private_server(profiles, client.base_url, "operator", "test-password")
    client.logout.assert_called_once()


def test_private_connection_checks_compatibility_and_reports_a_newer_desktop_only_with_the_password(
        tmp_path, monkeypatch):
    client = Mock(base_url="https://shop.example")
    monkeypatch.setattr("erp_api.client.ApiClient.for_server", lambda url, **_: client)
    profiles = ServerProfiles(tmp_path / "servers.json")
    client.check_compatibility.side_effect = IncompatibleServerError(CLIENT_TOO_OLD, FIRST_CONTRACT)
    with pytest.raises(IncompatibleServerError, match="too old for the server"):
        connect_private_server(profiles, client.base_url, "operator", "test-password")
    client.login.assert_not_called()

    # Too new: the server checks the password, notes the version for its administrators and refuses.
    refusal = IncompatibleServerError(SERVER_TOO_OLD, FIRST_CONTRACT)
    client.check_compatibility.side_effect = refusal
    client.login.side_effect = IncompatibleServerError(SERVER_TOO_OLD, FIRST_CONTRACT)
    with pytest.raises(IncompatibleServerError, match="newer than the server") as raised:
        connect_private_server(profiles, client.base_url, "operator", "test-password")
    assert raised.value is refusal
    client.login.assert_called_once_with("operator", "test-password")
    client.logout.assert_not_called()
    # A server from before the check signs in instead; the session is closed at once.
    client.login.side_effect = None
    with pytest.raises(IncompatibleServerError, match="newer than the server"):
        connect_private_server(profiles, client.base_url, "operator", "test-password")
    client.logout.assert_called_once()
    client.login.side_effect = ApiError("The Open ERP API rejected this credential or token.", status=401)
    with pytest.raises(ApiError, match="rejected this credential"):
        connect_private_server(profiles, client.base_url, "operator", "wrong-password")
    client.workspace.assert_not_called()
    assert profiles.servers() == []


def test_local_connection_checks_access_and_uses_existing_startup(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "workspace.sqlite3")
    monkeypatch.setattr(database, "_database_path", None)
    monkeypatch.setattr("master_qt.connection.sign_in", Mock(return_value=FULL_ACCESS))
    monkeypatch.setattr("master_qt.connection.sync_guard.check_stale", lambda path: None)
    monkeypatch.setattr("master_qt.connection.sync_guard.open_elsewhere", lambda path: None)
    begin = Mock()
    end = Mock()
    monkeypatch.setattr("master_qt.connection.sync_guard.begin_session", begin)
    monkeypatch.setattr("master_qt.connection.sync_guard.end_session", end)
    client = Mock()
    client.workspace.return_value = {"workspace_id": "c5525fbf-6977-43a8-8465-22dba79477da"}
    server = Mock()
    startup = Mock(return_value=(server, client))
    monkeypatch.setattr("master_qt.connection.start_local_api", startup)
    session = connect_local(path, "42", DatabaseRegistry(tmp_path / "databases.json"))
    startup.assert_called_once_with(path, progress=ANY)
    begin.assert_called_once_with(path)
    assert session.client is client and session.local_server is server
    session.close()
    server.stop.assert_called_once()
    end.assert_called_once()
    assert database._database_path is None


def test_local_connection_waits_for_a_slow_synced_file_instead_of_refusing_it(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from qms_common import database_picker

    path = create_database_file(tmp_path / "workspace.sqlite3")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE filler (value TEXT)")
        connection.executemany("INSERT INTO filler VALUES (?)", [("x" * 50,)] * 2000)
    clock = iter(range(0, 10**9, 60))
    # Each SQLite progress callback sees another minute pass, like a Google Drive file still downloading.
    monkeypatch.setattr(database_picker, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert database_picker.check_database(path) == ("Not checked", "interrupted")
    monkeypatch.setattr(database, "_database_path", None)
    monkeypatch.setattr("master_qt.connection.sign_in", Mock(return_value=FULL_ACCESS))
    monkeypatch.setattr("master_qt.connection.sync_guard.check_stale", lambda path: None)
    monkeypatch.setattr("master_qt.connection.sync_guard.open_elsewhere", lambda path: None)
    monkeypatch.setattr("master_qt.connection.sync_guard.begin_session", Mock())
    monkeypatch.setattr("master_qt.connection.sync_guard.end_session", Mock())
    client = Mock()
    client.workspace.return_value = {"workspace_id": "c5525fbf-6977-43a8-8465-22dba79477da"}
    monkeypatch.setattr("master_qt.connection.start_local_api", Mock(return_value=(Mock(), client)))
    session = connect_local(path, "42", DatabaseRegistry(tmp_path / "databases.json"))
    assert session.client is client
    session.close()


def test_lock_retry_then_api_retry_rechecks_sync_before_preparing(tmp_path, monkeypatch, chooser_settings):
    from master_front_end.workspace_startup import LocalApiStartupError
    from master_qt.connection import SyncConfirmationRequired
    from qms_common import database_picker

    registry, _ = chooser_settings
    path = create_database_file(tmp_path / "shop.sqlite3")
    monkeypatch.setattr(database, "_database_path", None)
    monkeypatch.setattr("master_qt.connection.RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(database_picker, "connect_existing",
                        lambda path, mode, timeout: database.connect_existing(path, mode=mode, timeout=0))
    stale = sync_guard.StaleCopy(sync_guard.SaveStamp(2, "", "Other PC"), None)
    monkeypatch.setattr(sync_guard, "check_stale", Mock(side_effect=[None, stale]))
    start = Mock(side_effect=LocalApiStartupError("startup timeout"))
    monkeypatch.setattr("master_qt.connection.start_local_api", start)
    progress = OpeningProgress()
    wait = progress.wait_for_retry
    with closing(sqlite3.connect(path)) as lock:
        lock.execute("BEGIN EXCLUSIVE")

        def release_lock(*args):
            lock.rollback()
            wait(*args)

        monkeypatch.setattr(progress, "wait_for_retry", release_lock)
        with pytest.raises(SyncConfirmationRequired) as warning:
            connect_local(path, "", registry, progress=progress)
    assert warning.value.stale == stale and database._database_path is None
    start.assert_called_once()
    text, _ = progress.snapshot()
    assert "Database locked" in text and "Local API unavailable" in text


def test_retired_workspace_never_offers_retry_or_open_anyway(app, tmp_path, chooser_settings):
    registry, _ = chooser_settings
    path = tmp_path / "Shop.sqlite3"
    registry.remember(path)
    database.retirement_marker(path).write_text("{}")
    dialog = WorkspaceDialog(None)
    try:
        dialog.connect()
        wait_for_request(app, dialog)
        assert "Retired" in dialog.status.text() and "Private Server" in dialog.status.text()
        assert dialog.session is None and "Retry " not in dialog.opening.snapshot()[0]
        assert not path.exists() and not sync_guard.in_use_path(path).exists()
    finally:
        dialog.close()


def test_missing_file_retries_are_bounded_and_cancelable(app, monkeypatch, tmp_path, chooser_settings):
    registry, _ = chooser_settings
    registry.remember(tmp_path / "missing.sqlite3")
    dialog = WorkspaceDialog(None)
    try:
        monkeypatch.setattr("master_qt.connection.RETRY_DELAYS", (0, 0, 0))
        dialog.connect()
        wait_for_request(app, dialog)
        assert dialog.opening.snapshot()[0].count("Retry ") == 3
        assert "File unavailable" in dialog.status.text() and dialog.session is None
        monkeypatch.setattr("master_qt.connection.RETRY_DELAYS", (60,))
        dialog.connect()
        deadline = time.monotonic() + 5
        while "Retry 1" not in dialog.steps.toPlainText():
            app.processEvents()
            if time.monotonic() > deadline and "Retry 1" not in dialog.steps.toPlainText():
                pytest.fail(dialog.steps.toPlainText())
            time.sleep(0.01)
        dialog.copy_progress.click()
        assert "Retry 1" in app.clipboard().text() and "missing.sqlite3" not in app.clipboard().text()
        dialog.cancel.click()
        wait_for_request(app, dialog)
        assert "canceled" in dialog.status.text() and dialog.open_button.isEnabled()
    finally:
        dialog.close()


def test_corrupt_file_is_not_retried_and_diagnostics_exclude_private_details(
        app, monkeypatch, tmp_path, chooser_settings):
    registry, _ = chooser_settings
    path = tmp_path / "private-name.sqlite3"
    path.write_bytes(b"not SQLite" * 100)
    registry.remember(path)
    dialog = WorkspaceDialog(None)
    dialog.employee.setText("private-employee")
    monkeypatch.setattr("master_qt.connection.RETRY_DELAYS", (0, 0))
    try:
        dialog.connect()
        wait_for_request(app, dialog)
        assert "Corrupt" in dialog.status.text() and "Retry" not in dialog.opening.snapshot()[0]
        troubleshooting = TroubleshootingDialog(dialog, path, dialog.opening, retry=True)
        details = troubleshooting.panel
        details.file_button.click()
        wait_for_request(app, details)
        monkeypatch.setattr("master_qt.troubleshooting.updates.fetch_latest_release",
                            Mock(side_effect=TimeoutError("private-url")))
        details.update_button.click()
        wait_for_request(app, details)
        details.copy_report()
        text = QApplication.clipboard().text()
        assert "SQLite quick check: Corrupt" in text and "TimeoutError" in text and "private-" not in text
        assert "Elapsed:" in text and "Cloud sync not confirmed" in text
        assert path.read_bytes() == b"not SQLite" * 100
        troubleshooting.close()
    finally:
        dialog.close()


def test_stale_copy_requires_confirmation_and_rechecks_changing_warnings(app, monkeypatch, chooser_settings, tmp_path):
    registry, _example = chooser_settings
    path = create_database_file(tmp_path / "workspace.sqlite3")
    registry.remember(path)
    stamp = sync_guard.SaveStamp(1, "2026-01-01", "Other PC")
    stale1 = sync_guard.StaleCopy(stamp, None)
    stale2 = sync_guard.StaleCopy(sync_guard.SaveStamp(2, "2026-01-02", "Other PC"), None)
    marker1 = sync_guard.InUseMarker("PC1", "operator", "2026-01-01", 1)
    marker2 = sync_guard.InUseMarker("PC2", "operator", "2026-01-01", 2)
    monkeypatch.setattr("master_qt.connection.sign_in", lambda *_args: FULL_ACCESS)
    monkeypatch.setattr(sync_guard, "check_stale", Mock(side_effect=[stale1, stale2, stale2, stale2, stale2]))
    monkeypatch.setattr(sync_guard, "open_elsewhere", Mock(side_effect=[marker1, marker2, marker2]))
    begin = Mock()
    monkeypatch.setattr(sync_guard, "begin_session", begin)
    monkeypatch.setattr(sync_guard, "end_session", Mock())
    server, client = Mock(), Mock()
    client.workspace.return_value = {"workspace_id": "c5525fbf-6977-43a8-8465-22dba79477da"}
    monkeypatch.setattr("master_qt.connection.start_local_api", Mock(return_value=(server, client)))
    stale_prompts, marker_prompts = [], []

    def approve_stale(dialog):
        assert not dialog.open_button.isEnabled()
        dialog._finish("open")
        assert dialog.choice == "exit"
        dialog.confirmation.setText("open")
        assert dialog.open_button.isEnabled()
        stale_prompts.append(dialog.windowTitle())
        dialog._finish("open")
        return dialog.DialogCode.Accepted

    monkeypatch.setattr(StaleCopyDialog, "exec", approve_stale)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: marker_prompts.append(args[2]) or QMessageBox.StandardButton.Yes)
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        dialog.connect()
        wait_for_request(app, dialog)
        assert len(stale_prompts) == 2 and len(marker_prompts) == 2
        assert "PC1" in marker_prompts[0] and "PC2" in marker_prompts[1]
        assert dialog.session is not None
        begin.assert_called_once_with(path, adopt=True)
    finally:
        if dialog.session is not None:
            dialog.session.close()
        dialog.close()
        parent.close()


def test_stale_retry_and_in_use_rejection_do_not_open(app, monkeypatch, chooser_settings, tmp_path):
    registry, _example = chooser_settings
    path = create_database_file(tmp_path / "workspace.sqlite3")
    registry.remember(path)
    stale = sync_guard.StaleCopy(sync_guard.SaveStamp(1, "", "Other PC"), None)
    marker = sync_guard.InUseMarker("Other PC", "", "", 1)
    monkeypatch.setattr("master_qt.connection.sign_in", lambda *_args: FULL_ACCESS)
    check = Mock(side_effect=[stale, None])
    monkeypatch.setattr(sync_guard, "check_stale", check)
    monkeypatch.setattr(sync_guard, "open_elsewhere", lambda _path: marker)
    start = Mock()
    monkeypatch.setattr("master_qt.connection.start_local_api", start)
    monkeypatch.setattr(StaleCopyDialog, "exec", lambda dialog: dialog._finish("retry"))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        dialog.connect()
        wait_for_request(app, dialog)
        assert check.call_count == 2 and dialog.session is None
        assert "not opened" in dialog.status.text()
        start.assert_not_called()
    finally:
        dialog.close()
        parent.close()


def test_chooser_failed_sign_in_clears_password_and_keeps_dialog_open(app, monkeypatch, chooser_settings, tmp_path):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    parent = MasterQtShell()
    dialog = WorkspaceDialog(parent)
    monkeypatch.setattr("master_qt.connection.connect_private_server",
                        Mock(side_effect=ApiError("Sign-in refused")))
    try:
        dialog.tabs.setCurrentIndex(1)
        assert dialog.recover_button.isHidden() and dialog.open_existing.isHidden()
        dialog.password.setText("test-password")
        dialog.connect()
        assert not dialog.password.text()
        deadline = time.monotonic() + 5
        while dialog.request.running:
            app.processEvents()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        app.processEvents()
        assert "Sign-in refused" in dialog.status.text()
        assert dialog.reset_workspace_button.isHidden()
        assert dialog.open_button.isEnabled()
        assert dialog.session is None
    finally:
        dialog.close()
        parent.close()


def test_modal_chooser_can_update_without_signing_in_when_the_server_is_offline(
        app, monkeypatch, chooser_settings, launcher, tmp_path):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    dialog = WorkspaceDialog(None)
    monkeypatch.setattr(qt_main, "MasterQtShell", Mock())
    monkeypatch.setattr(qt_main, "workspace_chooser", lambda _preview: dialog)
    dialog.tabs.setCurrentIndex(1)
    dialog.url.addItem("https://shop.example")
    client = Mock()
    client.compatibility.side_effect = ApiError("Server offline")
    server = Mock(return_value=client)
    monkeypatch.setattr("master_qt.connection.ApiClient.for_server", server)
    monkeypatch.setattr(dialog.profiles, "authority", lambda _url: "shop CA")
    matching = Release("98.0.0", "page", "installer", 10, "sums", CONTRACT)
    published = [replace(matching, version="99.0.0", contract=CONTRACT + 1), matching]
    monkeypatch.setattr("master_qt.updates.fetch_releases", lambda: published)
    monkeypatch.setattr("master_qt.updates.STARTUP_DELAY_MS", 0)
    download = Mock(return_value=tmp_path / "verified.exe")
    monkeypatch.setattr("master_qt.updates.download_installer", download)
    process = Mock()
    process.startDetached.return_value = True
    monkeypatch.setattr("master_qt.updates.QProcess", lambda: process)
    asked = []

    def approve(parent, _title, text, *_args):
        asked.append((parent, QApplication.activeModalWidget(), text))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", approve)
    watchdog = QTimer(dialog)
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(dialog.reject)
    watchdog.start(10_000)
    assert qt_main.main() == 0
    watchdog.stop()
    launcher[0].exec.assert_not_called()
    assert len(asked) == 1 and asked[0][:2] == (dialog, dialog)
    assert "98.0.0" in asked[0][2] and "not the source files" in asked[0][2]
    server.assert_called_once_with("https://shop.example", authority="shop CA", timeout=ANY)
    client.login.assert_not_called()
    download.assert_called_once_with(matching, ANY, ANY)
    process.startDetached.assert_called_once()
    assert dialog.session is None and not dialog.isVisible()


def test_manual_update_on_chooser_waits_for_failed_login_and_child_dialog(
        app, monkeypatch, chooser_settings, tmp_path):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    dialog = WorkspaceDialog(None)
    dialog.tabs.setCurrentIndex(1)
    dialog.url.setEditText("https://shop.example")
    client = Mock()
    client.compatibility.return_value = ServerContract(CONTRACT + 1, CONTRACT)
    monkeypatch.setattr("master_qt.connection.ApiClient.for_server", lambda *_args, **_kwargs: client)
    release = Release("99.0.0", "page", contract=CONTRACT + 1)
    fetch = Mock(return_value=[release])
    monkeypatch.setattr("master_qt.updates.fetch_releases", fetch)
    answer = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", answer)
    finish_login = threading.Event()

    def login(*_args):
        finish_login.wait(10)
        raise ApiError("Sign-in refused")

    monkeypatch.setattr("master_qt.connection.connect_private_server", login)
    child = QDialog(dialog)
    dialog.open()
    try:
        # An automatic check skips an unsaved URL. The button should use it, reusing the release list.
        dialog.check_updates()
        dialog.updates.click()
        dialog.connect()
        checker = dialog.update_checker
        wait_for(app, lambda: not checker._results.empty(), "No update result during sign-in")
        assert dialog.busy and not dialog.updates.isEnabled()
        checker._poll()
        answer.assert_not_called()
        child.open()
        finish_login.set()
        wait_for_request(app, dialog)
        assert "Sign-in refused" in dialog.status.text()
        checker._poll()
        answer.assert_not_called()
        child.reject()
        wait_for(app, lambda: not checker.running, "Update prompt did not resume after sign-in failed")
        assert answer.call_count == 1 and "99.0.0" in answer.call_args.args[2]
        dialog.check_updates()
        assert not checker.running and fetch.call_count == 1
        dialog.updates.click()
        assert checker.running
        wait_for(app, lambda: not checker.running, "Manual update check did not finish")
        assert fetch.call_count == answer.call_count == 2
        assert dialog.session is None and dialog.isVisible()
    finally:
        finish_login.set()
        wait_for_request(app, dialog)
        child.close()
        dialog.close()


def test_chooser_installs_the_version_that_works_with_a_server_that_refused_this_copy(
        app, monkeypatch, chooser_settings, tmp_path):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    monkeypatch.setattr("master_qt.connection.connect_private_server",
                        Mock(side_effect=IncompatibleServerError(SERVER_TOO_OLD, FIRST_CONTRACT)))
    url = "https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.0.1"
    matching = Release("0.0.1", url, installer_url=f"{url}/setup.exe", installer_size=10, checksums_url=f"{url}/sums")
    monkeypatch.setattr("master_qt.connection.fetch_releases", lambda: [replace(matching, version="99.0.0"), matching])
    installer = tmp_path / "OpenERP-Setup-0.0.1.exe"
    monkeypatch.setattr("master_qt.updates.download_installer", lambda release, _progress, _cancel: installer)
    process = Mock()
    process.startDetached.return_value = True
    monkeypatch.setattr("master_qt.updates.QProcess", lambda: process)
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda _parent, title, text, *_args: asked.append((title, text))
                        or QMessageBox.StandardButton.Yes)
    dialog = WorkspaceDialog(None)
    dialog.show()
    try:
        dialog.tabs.setCurrentIndex(1)
        dialog.connect()
        wait_for_request(app, dialog)
        assert asked[0][0] == "Install the Open ERP Version That Matches the Server"
        assert "Open ERP 0.0.1 is the newest version that works with it." in asked[0][1]
        deadline = time.monotonic() + 10
        while not process.startDetached.called:
            app.processEvents()
            assert time.monotonic() < deadline, "Setup was not started"
            time.sleep(0.01)
        process.setProgram.assert_called_once_with(str(installer))
        assert not dialog.isVisible() and dialog.session is None
        assert app_settings().value("updates/target") == "0.0.1"
        assert app_settings().value("updates/outcome") == InstallState.STARTED.value
    finally:
        dialog.close()


@pytest.fixture(scope="module")
def shop_authority(tmp_path_factory):
    return make_certificates(tmp_path_factory.mktemp("tls")).authority.read_text(encoding="ascii")


def test_workspace_mismatch_can_be_reset_without_losing_the_server_certificate(
    app, monkeypatch, chooser_settings, tmp_path, shop_authority,
):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    profiles = ServerProfiles(tmp_path / "servers.json")
    shop = "https://shop.example:8443"
    old_id, new_id = "207237cc-f7c4-4328-b2c5-e30f744e400a", "87d24060-9330-4eb1-8263-2aec4d5948eb"
    profiles.remember(shop, old_id)
    profiles.trust(shop, shop_authority)
    saved_certificates = profiles.authorities_path.read_bytes()
    client = Mock(base_url=shop)
    client.health.return_value = {"status": "ok", "api_version": "1"}
    client.workspace.return_value = {"workspace_id": new_id, "backend": "postgresql", "api_version": "1"}
    client.current_user.return_value = {
        "id": "user1", "username": "operator", "is_admin": True, "roles": [], "permissions": [],
    }
    server = Mock(return_value=client)
    monkeypatch.setattr("erp_api.client.ApiClient.for_server", server)
    question = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", question)
    dialog = WorkspaceDialog(None)
    try:
        dialog.tabs.setCurrentIndex(1)
        assert dialog.reset_workspace_button.isHidden()
        dialog.username.setText("operator")
        dialog.password.setText("test-password")
        dialog.open_button.click()
        wait_for_request(app, dialog)
        assert dialog.session is None and "Reset Workspace" in dialog.status.text()
        client.logout.assert_called_once()
        assert not dialog.reset_workspace_button.isHidden()
        dialog.reset_workspace_button.click()
        assert shop in question.call_args.args[2] and question.call_args.args[-1] == QMessageBox.StandardButton.No
        assert profiles.load() == {shop: old_id}

        question.return_value = QMessageBox.StandardButton.Yes
        dialog.reset_workspace_button.click()
        assert profiles.load() == {} and profiles.authorities_path.read_bytes() == saved_certificates
        assert dialog.reset_workspace_button.isHidden() and dialog.url.currentText() == shop
        assert dialog.username.text() == "operator" and not dialog.password.text()
        assert client.login.call_count == 1
        dialog.password.setText("test-password")
        dialog.open_button.click()
        wait_for_request(app, dialog)
        assert dialog.session is not None, dialog.status.text()
        assert profiles.load() == {shop: new_id}
        assert server.call_args.kwargs["authority"] == single_certificate(shop_authority)
    finally:
        if dialog.session is not None:
            dialog.session.close()
        dialog.close()


def test_reset_is_limited_to_the_mismatched_profile_and_keeps_a_manually_trusted_url_for_sign_in(
    app, monkeypatch, chooser_settings, tmp_path,
):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    profiles = ServerProfiles(tmp_path / "servers.json")
    shop, other = "https://shop.example", "https://other.example"
    saved_id = "207237cc-f7c4-4328-b2c5-e30f744e400a"
    profiles.remember(shop, saved_id)
    profiles.remember(other, "c5525fbf-6977-43a8-8465-22dba79477da")
    dialog = WorkspaceDialog(None)
    try:
        dialog.tabs.setCurrentIndex(1)
        dialog._server_failed(WorkspaceMismatch(shop, saved_id))
        dialog.url.setCurrentText(other)
        assert dialog.reset_workspace_button.isHidden()
        dialog.url.setCurrentText(shop)
        assert dialog.reset_workspace_button.isHidden()
        dialog._server_failed(WorkspaceMismatch(shop, saved_id))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        dialog.reset_workspace_button.click()
        assert profiles.servers() == [other]
        assert dialog.url.currentText() == shop and not dialog.forget_button.isEnabled()
    finally:
        dialog.close()


def test_forget_server_requires_confirmation_and_only_removes_that_server(
    app, monkeypatch, chooser_settings, tmp_path, shop_authority,
):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    profiles = ServerProfiles(tmp_path / "servers.json")
    shop, other = "https://shop.example:8443", "https://other.example"
    profiles.remember(other, "c5525fbf-6977-43a8-8465-22dba79477da")
    profiles.remember(shop, "207237cc-f7c4-4328-b2c5-e30f744e400a")
    profiles.trust(shop, shop_authority)
    profiles.trust(other, shop_authority)
    question = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", question)
    dialog = WorkspaceDialog(None)
    try:
        dialog.tabs.setCurrentIndex(1)
        dialog.url.setCurrentText(shop)
        dialog.username.setText("operator")
        dialog.password.setText("test-password")
        dialog.forget_button.click()
        assert shop in question.call_args.args[2] and question.call_args.args[-1] == QMessageBox.StandardButton.No
        assert shop in profiles.load() and profiles.authority(shop)
        assert dialog.url.currentText() == shop and dialog.password.text()

        question.return_value = QMessageBox.StandardButton.Yes
        dialog.forget_button.click()
        assert list(profiles.load()) == [other] and list(profiles.authorities()) == [other]
        assert dialog.url.count() == 1 and dialog.url.itemText(0) == other
        assert not dialog.url.currentText() and not dialog.username.text() and not dialog.password.text()
        assert not dialog.forget_button.isEnabled() and "Connection Code" in dialog.status.text()
    finally:
        dialog.close()


def test_forget_server_ignores_unsaved_addresses_and_keeps_workspace_on_certificate_error(
    app, monkeypatch, chooser_settings, tmp_path,
):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    shop = "https://shop.example"
    profiles = ServerProfiles(tmp_path / "servers.json")
    profiles.remember(shop, "c5525fbf-6977-43a8-8465-22dba79477da")
    dialog = WorkspaceDialog(None)
    try:
        dialog.tabs.setCurrentIndex(1)
        dialog.url.setEditText("https://another.example")
        assert not dialog.forget_button.isEnabled()
        dialog.url.setEditText(shop + "/")
        assert dialog.forget_button.isEnabled()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        profiles.authorities_path.write_text("invalid JSON", encoding="utf-8")
        dialog.forget_button.click()
        assert "Could not read the saved server certificates" in dialog.status.text()
        assert dialog.url.currentText() == shop + "/" and dialog.forget_button.isEnabled()
        assert shop in profiles.load()
    finally:
        dialog.close()


def test_connection_code_adds_the_server_once_its_certificate_checks_out(
    app, monkeypatch, chooser_settings, tmp_path, shop_authority,
):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    code = ConnectionCode("https://192.168.1.50:8443", authority_fingerprint(shop_authority))
    answers = [ConnectionCheckFailed("certificate", MISMATCH), shop_authority]
    checked = []

    def fetch(sent):
        checked.append(sent)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def paste_and_check(wizard):
        marks = lambda: [label.text()[0] for label in wizard.steps]
        wizard.code.setText(code.server)
        wizard.check()
        assert marks() == ["✗", "○", "○", "○"] and wizard.status.text() == NOT_A_CODE and not wizard.busy
        wizard.code.setText(str(code).replace("ca-sha256=", "ca-sha256=\n"))  # As an email may wrap it.
        wizard.check()
        wait_for_request(app, wizard)
        assert marks() == ["✓", "✓", "✗", "○"] and wizard.status.text() == MISMATCH
        assert wizard.server is None and wizard.continue_button.isHidden()
        wizard.check()
        wait_for_request(app, wizard)
        assert marks() == ["✓"] * 4 and f"now recognizes {code.server}" in wizard.status.text()
        assert wizard.check_button.isHidden() and not wizard.continue_button.isHidden()
        wizard.continue_button.click()
        return wizard.result()

    monkeypatch.setattr("master_qt.connection_code_dialog.fetch_authority", fetch)
    monkeypatch.setattr(ConnectionCodeDialog, "exec", paste_and_check)
    dialog = WorkspaceDialog(None)
    try:
        assert dialog.code_button.isHidden()
        dialog.tabs.setCurrentIndex(1)
        assert not dialog.code_button.isHidden()
        dialog.username.setText("someone else")
        dialog.code_button.click()
        assert checked == [code, code]
        assert ServerProfiles(tmp_path / "servers.json").authority(code.server) == single_certificate(shop_authority)
        assert dialog.url.currentText() == code.server and not dialog.username.text()
        assert "Sign in with the username and password" in dialog.status.text()
        assert dialog.forget_button.isEnabled()
        reopened = WorkspaceDialog(None)
        assert [reopened.url.itemText(row) for row in range(reopened.url.count())] == [code.server]
        reopened.close()
    finally:
        dialog.close()


def test_cancelling_a_connection_code_check_saves_nothing(app, monkeypatch, tmp_path, shop_authority):
    release = threading.Event()
    monkeypatch.setattr("master_qt.connection_code_dialog.fetch_authority",
                        lambda code: release.wait(5) and shop_authority)
    profiles = ServerProfiles(tmp_path / "servers.json")
    wizard = ConnectionCodeDialog(None, profiles)
    wizard.code.setText(str(ConnectionCode("https://192.168.1.50:8443", authority_fingerprint(shop_authority))))
    wizard.check()
    assert wizard.busy
    wizard.reject()
    release.set()
    wait_for_request(app, wizard)
    assert wizard.server is None and profiles.servers() == []


def test_chooser_creates_local_workspace_without_overwriting(app, monkeypatch, chooser_settings, tmp_path):
    registry, _example = chooser_settings
    registry.remember(tmp_path / "existing.sqlite3")
    path = tmp_path / "new.sqlite3"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(path), ""))
    session = Mock()
    connect = Mock(return_value=session)
    monkeypatch.setattr("master_qt.connection.connect_local", connect)
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        create = dialog.open_existing.menu().actions()[0]
        assert create.text() == "Create Local Workspace..."
        create.trigger()
        assert not dialog.recover_button.isEnabled() and not dialog.open_existing.isEnabled()
        wait_for_request(app, dialog)
        assert path.is_file()
        assert registry.load()["default"] == str(path.resolve())
        connect.assert_called_once_with(path.resolve(), "", registry, accepted_stale=None, accepted_marker=None,
                                        progress=dialog.opening)
        assert dialog.session is session
        dialog.session = None
        dialog.create_local()
        assert "already exists" in dialog.status.text()
        assert connect.call_count == 1
    finally:
        dialog.close()
        parent.close()


def test_chooser_lists_short_names_and_removes_a_workspace_without_deleting_it(
    app, monkeypatch, chooser_settings, tmp_path,
):
    registry, _example = chooser_settings
    drive = create_database_file(tmp_path / "drive" / "TD MANUFACTURING.sqlite3")
    backup = create_database_file(tmp_path / "backup" / "TD MANUFACTURING.sqlite3")
    training = create_database_file(tmp_path / "Shop Training.sqlite3")
    for path in (training, backup, drive):
        registry.remember(path)
    found = tmp_path / "found.sqlite3"
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (found.as_posix(), ""))
    parent = QWidget()
    dialog = WorkspaceDialog(parent)

    def names():
        return [dialog.workspaces.item(row).text() for row in range(dialog.workspaces.count())]

    try:
        assert names() == ["TD MANUFACTURING (drive)", "TD MANUFACTURING (backup)", "Shop Training"]
        assert dialog.selected_path() == drive and dialog.location.text() == str(drive)
        assert dialog.workspaces.item(2).toolTip() == str(training)
        dialog.remove_workspace(dialog.workspaces.item(1))
        assert backup.is_file() and str(backup) not in registry.load()["databases"]
        assert names() == ["TD MANUFACTURING", "Shop Training"]
        assert "file itself was not changed" in dialog.status.text()
        dialog.open_existing.click()
        assert names()[0] == "found" and dialog.selected_path() == found.resolve()
    finally:
        dialog.close()
        parent.close()


def test_chooser_creates_and_opens_local_workspace_through_api(app, monkeypatch, chooser_settings, tmp_path):
    registry, _example = chooser_settings
    registry.remember(tmp_path / "existing.sqlite3")
    path = tmp_path / "new.sqlite3"
    monkeypatch.setattr(database, "_database_path", None)
    monkeypatch.setattr("master_front_end.workspace_startup.refresh_cpi", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("master_front_end.workspace_startup.refresh_example_dates", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(path), ""))
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        dialog.create_local()
        wait_for_request(app, dialog)
        assert dialog.session is not None, dialog.status.text()
        assert dialog.session.client.health()["status"] == "ok"
        assert dialog.session.client.workspace()["backend"] == "sqlite"
        report, can_cancel = dialog.session.opening.snapshot()
        assert "Done: Preparing database tables" in report and not can_cancel
    finally:
        if dialog.session is not None:
            dialog.session.close()
        dialog.close()
        parent.close()


def test_workspace_preparation_failure_returns_to_chooser(app, monkeypatch, chooser_settings, tmp_path):
    registry, _example = chooser_settings
    path = create_database_file(tmp_path / "broken-preparation.sqlite3")
    registry.remember(path)
    monkeypatch.setattr(database, "_database_path", None)
    start = Mock(side_effect=TimeoutError("slow preparation"))
    monkeypatch.setattr("master_qt.connection.start_local_api", start)
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        dialog.connect()
        wait_for_request(app, dialog)
        assert "slow preparation" in dialog.status.text() and "Recover Database" not in dialog.status.text()
        assert "Troubleshoot" in dialog.status.text()
        start.assert_called_once()
        assert dialog.session is None and dialog.tabs.isEnabled() and dialog.open_button.isEnabled()
        assert database._database_path is None
    finally:
        dialog.close()
        parent.close()


def test_first_run_and_example_replacement_require_confirmation(app, monkeypatch, chooser_settings):
    registry, example = chooser_settings
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        wait_for_request(app, dialog)
        assert example.is_file() and registry.load()["default"] == str(example.resolve())
        assert dialog.selected_path() == example.resolve()
        with closing(sqlite3.connect(example)) as connection:
            connection.execute("CREATE TABLE user_changes (value TEXT)")
            connection.execute("INSERT INTO user_changes VALUES ('keep')")
            connection.commit()
        session = Mock()
        monkeypatch.setattr("master_qt.connection.connect_local", Mock(return_value=session))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
        dialog.open_example()
        with closing(sqlite3.connect(example)) as connection:
            assert connection.execute("SELECT value FROM user_changes").fetchone()[0] == "keep"
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
        dialog.open_example()
        wait_for_request(app, dialog)
        with closing(sqlite3.connect(example)) as connection:
            assert connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='user_changes'"
            ).fetchone() is None
        assert dialog.session is session
    finally:
        dialog.close()
        parent.close()


def test_first_run_keeps_existing_example(app, chooser_settings):
    registry, example = chooser_settings
    create_database_file(example)
    with closing(sqlite3.connect(example)) as connection:
        connection.execute("CREATE TABLE user_changes (value TEXT)")
        connection.execute("INSERT INTO user_changes VALUES ('keep')")
        connection.commit()
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        wait_for_request(app, dialog)
        with closing(sqlite3.connect(example)) as connection:
            assert connection.execute("SELECT value FROM user_changes").fetchone()[0] == "keep"
        assert registry.load()["default"] == str(example.resolve())
    finally:
        dialog.close()
        parent.close()


def test_first_run_creation_failure_is_visible_and_retryable(app, monkeypatch, chooser_settings):
    monkeypatch.setattr("master_qt.connection.create_example_database", Mock(side_effect=OSError("disk unavailable")))
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        wait_for_request(app, dialog)
        assert "disk unavailable" in dialog.status.text()
        assert dialog.open_button.isEnabled() and dialog.tabs.isEnabled()
        assert not chooser_settings[0].load()["databases"]
    finally:
        dialog.close()
        parent.close()


def test_chooser_recovers_sqlite_to_new_file_without_overwriting(app, monkeypatch, chooser_settings, tmp_path):
    registry, _example = chooser_settings
    registry.remember(tmp_path / "existing.sqlite3")
    backup = create_database_file(tmp_path / "backup.sqlite3")
    with closing(sqlite3.connect(backup)) as connection:
        connection.execute("CREATE TABLE user_data (value TEXT)")
        connection.execute("INSERT INTO user_data VALUES ('preserved')")
        connection.commit()
    target = tmp_path / "recovered.sqlite3"
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(backup), ""))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(target), ""))
    notices = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))
    session = Mock()
    monkeypatch.setattr("master_qt.connection.connect_local", Mock(return_value=session))
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        dialog.recover()
        wait_for_request(app, dialog)
        assert target.is_file() and backup.is_file() and dialog.session is session
        assert registry.load()["default"] == str(target.resolve())
        assert "original files were preserved" in notices[0]
        with closing(sqlite3.connect(target)) as connection:
            assert connection.execute("SELECT value FROM user_data").fetchone()[0] == "preserved"
        dialog.session = None
        dialog.recover()
        wait_for_request(app, dialog)
        assert "already exists" in dialog.status.text()
        assert backup.is_file() and target.is_file() and dialog.session is None
    finally:
        dialog.close()
        parent.close()


def test_chooser_recovery_reports_old_snapshot_missing_exports(app, monkeypatch, chooser_settings, tmp_path):
    registry, _example = chooser_settings
    registry.remember(tmp_path / "existing.sqlite3")
    folder = tmp_path / "snapshot"
    folder.mkdir()
    target = tmp_path / "recovered.sqlite3"
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(folder))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(target), ""))
    monkeypatch.setattr("master_qt.connection.missing_known_module_exports", lambda _folder: ["finance.json"])
    restore = Mock(side_effect=lambda path, _folder: create_database_file(path))
    monkeypatch.setattr("master_qt.connection.restore_database_from_exports", restore)
    notices = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))
    monkeypatch.setattr("master_qt.connection.connect_local", Mock(return_value=Mock()))
    parent = QWidget()
    dialog = WorkspaceDialog(parent)
    try:
        dialog.recover()
        wait_for_request(app, dialog)
        restore.assert_called_once_with(target, folder)
        assert "finance.json" in notices[0]
    finally:
        dialog.close()
        parent.close()


def test_unexpected_error_is_logged_and_shown_on_gui_thread(app, monkeypatch, tmp_path):
    log = Mock()
    shown = []
    monkeypatch.setattr(qt_main, "log_exception", log)
    monkeypatch.setattr(qt_main, "log_path", lambda: tmp_path / "open-erp.log")
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: shown.append((args, threading.current_thread())))
    reporter = qt_main.ErrorReporter(app)
    error = RuntimeError("Unexpected problem")
    worker = threading.Thread(target=lambda: reporter.report(type(error), error, None))
    worker.start()
    worker.join()
    app.processEvents()
    log.assert_called_once_with("Unhandled error in the Open ERP window", RuntimeError, error, None)
    assert "Unexpected problem" in shown[0][0][2]
    assert str(tmp_path / "open-erp.log") in shown[0][0][2]
    assert shown[0][1] is threading.current_thread()


def test_main_starts_measurements_after_connect_and_reports_startup_failure(monkeypatch, launcher):
    application, wheel_guard, reporter = launcher
    session = Mock()
    session.access = FULL_ACCESS
    session.local_server = None
    chooser = Mock()
    chooser.exec.return_value = qt_main.QDialog.DialogCode.Accepted
    chooser.session = session
    monkeypatch.setattr(qt_main, "WorkspaceDialog", lambda _preview: chooser)
    preview, window = Mock(), Mock()
    shell = Mock(side_effect=[preview, window])
    monkeypatch.setattr(qt_main, "MasterQtShell", shell)
    start = Mock()
    monkeypatch.setattr(quality_builder, "start_measurement_helpers", start)
    stop = Mock()
    monkeypatch.setattr(qt_main, "stop_measurement_modules", stop)
    assert qt_main.main() == 0
    wheel_guard.assert_called_once_with(application)
    chooser.update_checker.schedule_startup.assert_called_once_with()
    window.update_checker.schedule_startup.assert_called_once_with(chooser.update_checker)
    start.assert_called_once_with()
    stop.assert_called_once_with()
    session.close.assert_called_once_with()
    window.show.assert_called_once_with()
    # Drafts, the To Do list and folder cleanup reminders start on server workspaces too.
    window.start_cleanup_reminders.assert_called_once_with()
    log = Mock()
    monkeypatch.setattr(qt_main, "log_exception", log)
    shell.side_effect = RuntimeError("Cannot create window")
    assert qt_main.main() == 1
    assert log.call_count == 1
    reporter.show_error.assert_called_once_with("Cannot create window")
    monkeypatch.setattr(sys, "argv", ["open-erp-qt", "--layout"])
    shell.side_effect = [preview]
    assert qt_main.main() == 0
    chooser.update_checker.schedule_startup.assert_called_once()
    preview.update_checker.schedule_startup.assert_not_called()


def test_startup_chooser_is_its_own_window_with_the_shell_theme(app, chooser_settings, tmp_path):
    chooser_settings[0].remember(tmp_path / "existing.sqlite3")
    preview = MasterQtShell()
    chooser = qt_main.workspace_chooser(preview)
    try:
        chooser.show()
        app.processEvents()
        # Windows gives no taskbar button to a window owned by another, even a hidden one.
        assert chooser.windowHandle().transientParent() is None
        assert chooser.styleSheet() == preview.styleSheet() and "#splitButton" in chooser.styleSheet()
    finally:
        chooser.close()
        preview.close()


def test_expired_server_session_closes_shell(app, monkeypatch):
    client = Mock()
    client.timeout_minutes.return_value = 25
    remote = Mock()
    remote.account_id = "user1"
    remote.username = "operator"
    remote.is_admin = False
    remote.roles = (("office", "Office"),)
    remote.permissions = role_template("office").permissions
    window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "test", server_session=remote))
    window.show()
    monkeypatch.setattr("master_qt.shell.QMessageBox.warning", Mock())
    try:
        deadline = time.monotonic() + 10
        # The shell reads the server's idle timeout first; a locked window waits for that request to close.
        while window.server_timeout_minutes != 25 and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert window.server_timeout_minutes == 25
        window.lock_session(ApiError("Session expired"))
        assert window.locked
        assert not window.isVisible()
        assert not window.session_timer.isActive()
    finally:
        window.close()


def test_shell_uses_session_permissions_even_without_explicit_access(app):
    session = WorkspaceSession(Mock(), Access(permissions=frozenset({"master_schedule"})), "Shop floor")
    window = MasterQtShell(session=session)
    try:
        assert list(window.modules) == ["master_schedule", "shop_board"]
        assert not window.open_module("part_builder")
    finally:
        window.close()
