import os
import time
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from erp_api.client import ApiError
from master_front_end.access import Access, FULL_ACCESS
from master_front_end.workspace_connection import ServerProfiles
from master_qt.connection import (
    WorkspaceDialog, WorkspaceSession, connect_local, connect_private_server,
)
from master_qt.shell import MasterQtShell
from qms_common import database
from qms_common.database import DatabaseRegistry, create_database_file


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_private_connection_reuses_verified_profiles_and_business_access(tmp_path, monkeypatch):
    client = Mock(base_url="https://shop.example")
    client.health.return_value = {"status": "ok", "api_version": "1"}
    client.workspace.return_value = {
        "workspace_id": "c5525fbf-6977-43a8-8465-22dba79477da", "backend": "postgresql", "api_version": "1",
    }
    client.current_user.return_value = {"id": "user1", "username": "operator", "is_admin": False, "role": "shop_floor"}
    monkeypatch.setattr("erp_api.client.ApiClient.for_server", lambda url: client)
    profiles = ServerProfiles(tmp_path / "servers.json")
    session = connect_private_server(profiles, client.base_url, "operator", "test-password")
    assert session.access.module_allowed("master_schedule")
    assert not session.access.module_allowed("part_builder")
    assert profiles.load() == {client.base_url: client.workspace.return_value["workspace_id"]}
    session.close()
    client.logout.assert_called_once()
    client.logout.reset_mock()
    client.current_user.return_value["role"] = None
    with pytest.raises(ValueError, match="no business role"):
        connect_private_server(profiles, client.base_url, "operator", "test-password")
    client.logout.assert_called_once()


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
    monkeypatch.setattr("master_front_end.__main__._start_local_api", startup)
    session = connect_local(path, "42", DatabaseRegistry(tmp_path / "databases.json"))
    startup.assert_called_once_with(path)
    begin.assert_called_once_with(path)
    assert session.client is client and session.local_server is server
    session.close()
    server.stop.assert_called_once()
    end.assert_called_once()
    assert database._database_path is None


def test_chooser_failed_sign_in_clears_password_and_keeps_dialog_open(app, monkeypatch):
    parent = MasterQtShell()
    dialog = WorkspaceDialog(parent)
    monkeypatch.setattr("master_qt.connection.connect_private_server",
                        Mock(side_effect=ApiError("Sign-in refused")))
    try:
        dialog.tabs.setCurrentIndex(1)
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
        assert dialog.open_button.isEnabled()
        assert dialog.session is None
    finally:
        dialog.close()
        parent.close()


def test_expired_server_session_closes_shell(app, monkeypatch):
    client = Mock()
    remote = Mock()
    remote.account_id = "user1"
    remote.username = "operator"
    remote.is_admin = False
    remote.role = "office"
    window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "test", server_session=remote))
    window.show()
    monkeypatch.setattr("master_qt.shell.QMessageBox.warning", Mock())
    try:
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
