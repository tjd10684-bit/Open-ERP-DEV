"""Users & Permissions and Server Access against a real server-mode API on a throwaway workspace."""

import os
import time
from dataclasses import replace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QMessageBox
from PIL import Image

from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts
from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError
from erp_api.connection_code import ConnectionCode
from master_front_end import __version__
from master_front_end.workspace_connection import ServerProfiles
from master_qt import server_accounts
from master_qt.connection import connect_private_server
from master_qt.server_accounts import OWNER_ONLY, ServerAccountsPage
from master_qt.shell import MasterQtShell
from qms_common import database

from erp_api_testkit import NEW_PASSWORD, OPERATOR_PASSWORD, OWNER_PASSWORD, serving


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def server(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "server.sqlite3"))
    owner = accounts.create_first_admin("owner", OWNER_PASSWORD)
    accounts.set_account_roles("owner", ["admin"], password=OWNER_PASSWORD)
    worker = Employee(name="Morgan Lee", employee_number="415")
    EmployeeStore.save(worker)
    with serving(create_app(None)) as url:
        client = ApiClient(url)
        client.login("owner", OWNER_PASSWORD)
        yield url, client, owner.account_id, worker


def role_ids(client: ApiClient) -> list[str]:
    return [role["role_id"] for role in client.current_user()["roles"]]


def wait_idle(app, dialog) -> None:
    deadline = time.monotonic() + 30
    while dialog.busy:
        app.processEvents()
        if time.monotonic() > deadline and dialog.busy:
            pytest.fail("The accounts request did not finish")
        time.sleep(0.01)
    app.processEvents()


def rows(dialog) -> dict[str, list[str]]:
    view = dialog.account_list
    return {
        view.topLevelItem(index).text(0): [view.topLevelItem(index).text(column) for column in range(1, 5)]
        for index in range(view.topLevelItemCount())
    }


def select(dialog, username: str) -> None:
    view = dialog.account_list
    item = next(view.topLevelItem(i) for i in range(view.topLevelItemCount()) if view.topLevelItem(i).text(0) == username)
    view.setCurrentItem(item)
    item.setSelected(True)


def answer(dialog_class, monkeypatch, *fills):
    """Each ``exec`` of ``dialog_class`` runs the next fill, then OK; a fill the dialog refuses must be followed by another."""
    pending = list(fills)

    def exec_(dialog):
        while pending:
            pending.pop(0)(dialog)
            dialog.accept()
            if dialog.result is not None:
                return QDialog.DialogCode.Accepted
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(dialog_class, "exec", exec_)


def test_owner_creates_an_account_with_a_role_and_employee_then_changes_it(app, server, monkeypatch):
    url, client, owner_id, worker = server
    dialog = ServerAccountsPage(client, account_id=owner_id, owner=True, technical=False)
    refused = []
    try:
        wait_idle(app, dialog)
        assert rows(dialog) == {"owner (you)": ["Yes", "Admin", "", "On"]}
        select(dialog, "owner (you)")
        assert not dialog.reset_button.isEnabled() and not dialog.role_button.isEnabled()
        assert dialog.employee_button.isEnabled() and "server PC" in dialog.role_button.toolTip()

        def mismatched(new):
            new.username.setText("operator")
            new.password.setText(OPERATOR_PASSWORD)
            new.again.setText("something else entirely")
            new.roles.set_checked(["office"])

        def fixed(new):
            refused.append(new.error.text())
            new.again.setText(OPERATOR_PASSWORD)
            new.employee.setCurrentIndex(new.employee.findData(worker.entity_id))
            new.confirm.setText(OWNER_PASSWORD)

        answer(server_accounts.NewAccountDialog, monkeypatch, mismatched, fixed)
        dialog.new_account()
        wait_idle(app, dialog)
        assert refused == ["The two passwords don't match."]
        assert rows(dialog)["operator"] == ["", "Office", "Morgan Lee (#415)", "On"]
        assert dialog.status.text() == "Created operator with: Office."
        person = ApiClient(url)
        person.login("operator", OPERATOR_PASSWORD)
        assert role_ids(person) == ["office"] and person.current_user()["employee_name"] == "Morgan Lee"

        # A wrong own password changes nothing and says why.
        select(dialog, "operator")
        assert dialog.role_button.isEnabled() and dialog.reset_button.isEnabled()

        def demote(role_dialog, confirm):
            role_dialog.roles.set_checked(["shop_floor", "quality"])
            role_dialog.password.setText(NEW_PASSWORD)
            role_dialog.again.setText(NEW_PASSWORD)
            role_dialog.confirm.setText(confirm)

        answer(server_accounts.RolesDialog, monkeypatch, lambda d: demote(d, "not the owner's password"))
        dialog.change_roles()
        wait_idle(app, dialog)
        assert "not your password" in dialog.status.text() and dialog.status.objectName() == "warning"
        assert rows(dialog)["operator"][1] == "Office"
        select(dialog, "operator")
        answer(server_accounts.RolesDialog, monkeypatch, lambda d: demote(d, OWNER_PASSWORD))
        dialog.change_roles()
        wait_idle(app, dialog)
        assert rows(dialog)["operator"][1] == "Quality, Shop Floor"
        assert dialog.status.text() == "operator now has: Quality, Shop Floor. Give them their new password."
        replaced = ApiClient(url)
        replaced.login("operator", NEW_PASSWORD)
        assert role_ids(replaced) == ["quality", "shop_floor"]

        select(dialog, "operator")
        monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
        dialog.toggle_active()
        wait_idle(app, dialog)
        assert rows(dialog)["operator"][3] == "Off"
        access = ServerAccountsPage(client, account_id=owner_id, owner=True, technical=True)
        try:
            wait_idle(app, access)
            history = [access.history_list.topLevelItem(i).text(2) for i in range(4)]
            assert history == ["Turned account off", "Roles: Quality, Shop Floor", "Roles: Office", "Created account"]
            assert access.history_list.topLevelItem(0).text(3) == "operator"
        finally:
            access.close()
    finally:
        dialog.close()


def test_owner_edits_roles_in_administration_and_keeps_changes_across_server_access(
    app, server, tmp_path, monkeypatch,
):
    url, client, _owner_id, _worker = server
    client.create_user_account("inspector", OPERATOR_PASSWORD, is_admin=False)
    accounts.set_account_roles("inspector", ["quality"], password=NEW_PASSWORD)
    person = ApiClient(url)
    person.login("inspector", NEW_PASSWORD)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(ApiClient, "for_server", lambda origin, *, authority, release: ApiClient(url, release=release))
    session = connect_private_server(
        ServerProfiles(tmp_path / "servers.json"), "https://shop.example", "owner", OWNER_PASSWORD,
    )
    window = MasterQtShell(session=session)
    window.resize(1000, 600)
    window.show()
    replies = iter(["Night Inspection", "not the owner's password", OWNER_PASSWORD])
    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kwargs: (next(replies), True))
    try:
        assert [s.release for s in session.client.user_sessions() if s.is_current] == [__version__]
        window.navigation.groups["Administration"].buttons["users_permissions"].click()
        page = window.stack.currentWidget()
        wait_idle(app, page)
        assert isinstance(page, ServerAccountsPage) and page.owner and not page.isWindow()
        assert [page.tabs.tabText(i) for i in range(page.tabs.count())] == ["Accounts", "Roles"]
        assert page.minimumSizeHint().width() <= page.width() and page.minimumSizeHint().height() <= page.height()
        assert page.account_list.horizontalScrollBar().maximum() == 0
        select(page, "inspector")
        assert page.role_button.isEnabled()
        page.tabs.setCurrentIndex(1)
        editor = page.roles_editor
        editor.load_roles("quality")
        editor.set_role_permissions(False, ["metrology_library"])
        editor.add_role()
        editor.set_role_permissions(True, ["inspection_front_end"])
        assert page.dirty and not page.role_button.isEnabled()
        window.navigation.groups["IT & Systems"].buttons["server_access"].click()
        access = window.stack.currentWidget()
        wait_idle(app, access)
        assert [access.tabs.tabText(i) for i in range(access.tabs.count())] == [
            "Signed In Now", "History", "Connection Code",
        ]
        assert not access.isWindow() and access.minimumSizeHint().width() <= access.width()
        access.tabs.setCurrentIndex(1)
        app.processEvents()
        assert access.history_list.horizontalScrollBar().maximum() == 0
        window.go_back()
        assert window.stack.currentWidget() is page and page.dirty and page.tabs.currentIndex() == 1
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Cancel)
        page.reload.click()
        assert not page.busy and page.dirty and not window.confirm_close()
        editor.role_tree.setFocus()
        QTest.keyClick(editor.role_tree, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        wait_idle(app, page)
        assert "not your password" in page.status.text() and page.dirty and person.current_user()
        page.save.click()
        wait_idle(app, page)
        assert not page.dirty and page.status.text().startswith("Saved the roles.")
        saved = {role.name: role for role in client.server_roles()}
        assert saved["Night Inspection"].permissions == {"inspection_front_end"}
        assert "metrology_library" not in saved["Quality"].permissions
        with pytest.raises(ApiError):
            person.current_user()
        person.login("inspector", NEW_PASSWORD)
        assert "metrology_library" not in person.current_user()["permissions"]
    finally:
        window.close()
        session.close()


def test_role_save_keeps_conflicting_edits_and_distinguishes_a_failed_reload(app, server, monkeypatch):
    _url, client, owner_id, _worker = server
    page = ServerAccountsPage(client, account_id=owner_id, owner=True, technical=False)
    monkeypatch.setattr(QInputDialog, "getText", lambda *_args: (OWNER_PASSWORD, True))
    try:
        wait_idle(app, page)
        editor = page.roles_editor
        editor.load_roles("quality")
        editor.set_role_permissions(False, ["metrology_library"])
        newer = [replace(role, name="Quality Team") if role.role_id == "quality" else role
                 for role in client.server_roles()]
        client.save_server_roles(newer, confirm_password=OWNER_PASSWORD)
        page.save.click()
        wait_idle(app, page)
        assert page.dirty and "server roles changed" in page.status.text()
        assert set(client.server_roles()) == set(newer)

        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Discard)
        page.reload.click()
        wait_idle(app, page)
        assert not page.dirty and editor.selected_role().name == "Quality Team"
        editor.set_role_permissions(False, ["metrology_library"])

        def offline():
            raise ApiError("The server is offline.")

        with monkeypatch.context() as lost_connection:
            lost_connection.setattr(client, "user_accounts", offline)
            page.save.click()
            wait_idle(app, page)
        assert not page.dirty and not page.save.isEnabled()
        assert "Saved the roles." in page.status.text() and "Reload failed" in page.status.text()
        assert page.status.objectName() == "warning"
        page.reload.click()
        wait_idle(app, page)
        assert page.tabs.isEnabled() and "metrology_library" not in editor.selected_role().permissions
    finally:
        page.close()


def test_it_only_sign_in_opens_server_access_without_business_modules(app, server, tmp_path, monkeypatch):
    url, owner, _owner_id, _worker = server
    owner.create_user_account("technician", OPERATOR_PASSWORD, is_admin=True)
    owner.save_timeout_minutes(17)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(ApiClient, "for_server", lambda *args, **kwargs: ApiClient(url))
    session = connect_private_server(
        ServerProfiles(tmp_path / "servers.json"), "https://shop.example", "technician", OPERATOR_PASSWORD,
    )
    window = MasterQtShell(session=session)
    try:
        window.resize(1000, 600)
        window.show()
        wait_idle(app, window)
        wait_idle(app, window.newer_desktops)
        assert window.server_timeout_minutes == 17
        assert list(window.navigation.groups) == ["IT & Systems"]
        assert window.navigation.groups["IT & Systems"].expanded
        assert window.stack.currentWidget() is not None and not window.modules
        assert not window.open_module("finance") and not window.open_module("employee_registry")
        assert not window.open_module("document_management")
        assert not window.back_action.isEnabled() and window.todo_action is None
        home = window.stack.currentWidget()
        assert not window.open_module("users_permissions")
        window.navigation.buttons["server_access"].click()
        access = window.stack.currentWidget()
        wait_idle(app, access)
        assert not access.owner and set(rows(access)) == {"owner", "technician (you)"}
        assert access.tabs.tabText(0) == "Accounts" and not hasattr(access, "roles_editor")
        assert access.minimumSizeHint().width() <= access.width() and access.minimumSizeHint().height() <= access.height()
        window.go_back()
        assert window.stack.currentWidget() is home
        window.navigation.buttons["database_backups"].click()
        backups = window.stack.currentWidget()
        assert backups.snapshots is None  # Never list or restore server files on the desktop.
        assert backups.location.isReadOnly() and backups.location.text() == session.label
        if session.server_session.backend == "postgresql":
            assert backups.settings is None and backups.tabs.currentWidget() is window.backup_status
            wait_idle(app, window.backup_status)
        else:
            assert window.backup_status is None
            backups.tabs.setCurrentWidget(backups.settings)
            wait_idle(app, backups)
            assert backups.policy is not None and backups.cleanup_button.isEnabled()
        backups.tabs.setCurrentWidget(backups.snapshot_tab)
        backups.create_button.click()
        wait_idle(app, backups)
        assert backups.snapshot_notice.text().startswith("Snapshot saved:")
        window.go_back()
        assert window.stack.currentWidget() is home
        window.navigation.buttons["company_settings"].click()
        settings = window.stack.currentWidget()
        wait_idle(app, settings)
        assert settings.tabs.count() == 1 and settings.profile.isEnabled()
        assert not settings.problem.text()
        settings.profile.name.setText("Training shop")
        settings.save.click()
        wait_idle(app, settings)
        assert owner.company_profile().name == "Training shop" and owner.timeout_minutes() == 17
        window.go_back()
        assert window.stack.currentWidget() is home
    finally:
        window.close()
        session.close()


def test_setup_only_administrator_manages_sign_ins_but_cannot_hand_out_access(app, server, monkeypatch):
    url, owner_client, _owner_id, _worker = server
    helper = owner_client.create_user_account("helper", OPERATOR_PASSWORD, is_admin=True)
    owner_client.create_user_account("office", OPERATOR_PASSWORD, is_admin=False)
    accounts.set_account_roles("office", ["office"], password=NEW_PASSWORD)
    client = ApiClient(url)
    client.login("helper", OPERATOR_PASSWORD)
    dialog = ServerAccountsPage(client, account_id=helper.account_id, owner=False, technical=True)
    try:
        wait_idle(app, dialog)
        assert set(rows(dialog)) == {"helper (you)", "office", "owner"}
        select(dialog, "office")
        assert not dialog.role_button.isEnabled() and not dialog.employee_button.isEnabled()
        assert not dialog.reset_button.isEnabled() and dialog.reset_button.toolTip() == OWNER_ONLY
        assert dialog.active_button.isEnabled()

        def plain(new):
            assert not hasattr(new, "roles")
            new.username.setText("visitor")
            new.password.setText(OPERATOR_PASSWORD)
            new.again.setText(OPERATOR_PASSWORD)

        answer(server_accounts.NewAccountDialog, monkeypatch, plain)
        dialog.new_account()
        wait_idle(app, dialog)
        assert rows(dialog)["visitor"] == ["", "No role", "", "On"]
        select(dialog, "visitor")
        assert dialog.reset_button.isEnabled() and dialog.reset_button.toolTip() != OWNER_ONLY

        dialog.tabs.setCurrentIndex(1)
        sessions = dialog.session_list
        assert sessions.topLevelItemCount() == 2
        current = next(sessions.topLevelItem(i) for i in range(2) if sessions.topLevelItem(i).text(3))
        sessions.setCurrentItem(current)
        current.setSelected(True)
        assert not dialog.revoke_button.isEnabled()
    finally:
        dialog.close()


def scanned(label):
    """What a camera reads from a label's QR image."""
    zxingcpp = pytest.importorskip("zxingcpp")
    image = label.pixmap().toImage().convertToFormat(QImage.Format.Format_Grayscale8)
    picture = Image.frombuffer(
        "L", (image.width(), image.height()), bytes(image.constBits()), "raw", "L", image.bytesPerLine(), 1,
    )
    return [result.text for result in zxingcpp.read_barcodes(picture)]


def test_connection_code_is_checked_before_an_administrator_can_send_it(app, server, monkeypatch):
    _url, client, owner_id, _worker = server
    page = ServerAccountsPage(client, account_id=owner_id, owner=True, technical=True)
    panel = page.code_panel
    try:
        wait_idle(app, page)
        page.tabs.setCurrentWidget(panel)
        # The test server speaks plain HTTP, which a connection code can't describe.
        panel.check_button.click()
        wait_idle(app, page)
        assert page.status.text() == "Connection codes are only for shop servers." and not panel.copy_button.isEnabled()
        assert panel.qr.isHidden()
        code = ConnectionCode("https://192.168.1.50:8443", "ab" * 32)
        with monkeypatch.context() as checked:
            checked.setattr(server_accounts, "connection_code_for", lambda client: code)
            panel.check_button.click()
            wait_idle(app, page)
            # The phone app scans the same code an administrator would copy.
            assert not panel.qr.isHidden() and scanned(panel.qr) == [str(code)]
            panel.copy_button.click()
            assert panel.code.toPlainText() == QApplication.clipboard().text() == str(code)
            assert panel.status.text() == "Copied. Paste it into an email or message."
        panel.check_button.click()
        wait_idle(app, page)
        assert not panel.code.toPlainText() and not panel.copy_button.isEnabled() and not panel.status.text()
        assert panel.qr.isHidden()
        monkeypatch.setattr(server_accounts, "connection_code_for", lambda client: code)
        panel.check_button.click()
        wait_idle(app, page)
        page.reload.click()
        wait_idle(app, page)
        assert not panel.code.toPlainText() and not panel.copy_button.isEnabled()
    finally:
        page.close()
