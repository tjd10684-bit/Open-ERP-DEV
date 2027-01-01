import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from employee_registry.persistence import Employee, EmployeeStore
from erp_api.access import (
    ADMIN_ROLE, FULL_ACCESS, ROLE_TEMPLATES, SHOP_FLOOR_ROLE, Access, AccessStore, role_template, sign_in,
)
from erp_api.access_client import RemoteAccessStore
from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer
from master_qt.connection import WorkspaceSession
from master_qt.requests import Request
from master_qt.shell import SETUP_ADMIN_ONLY, MasterQtShell
from master_qt.users_permissions import ALLOW, DENY, NO_ROLE, ROLE_DEFAULT, UsersPermissionsPage
from qms_common import database


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    path = database.create_database_file(tmp_path / "workspace.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    people = {
        "ann": EmployeeStore.save(Employee(name="Ann Admin", employee_number="100")),
        "sam": EmployeeStore.save(Employee(name="Sam Shop", employee_number="200")),
    }
    with LocalApiServer() as server:
        yield server, ApiClient(server.base_url, server.token), people, path


def wait_for(app, condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        # processEvents can run slow timers left by earlier tests, so look again before giving up.
        if time.monotonic() > deadline and not condition():
            pytest.fail("The workspace request did not finish")
        time.sleep(0.01)
    app.processEvents()


@pytest.fixture
def window(app, workspace, tmp_path):
    server, client, _people, _path = workspace
    shell = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Test", local_server=server),
        settings=QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat),
    )
    shell.resize(1000, 600)
    shell.show()
    yield shell
    wait_for(app, lambda: not any(request.running for request in shell.findChildren(Request)))
    shell.close()


def page_for(app, client) -> UsersPermissionsPage:
    page = UsersPermissionsPage(client)
    wait_for(app, lambda: not page.busy)
    return page


def select_employee(page: UsersPermissionsPage, name: str) -> None:
    page.employee_tree.setCurrentItem(page.employee_tree.findItems(name, Qt.MatchFlag.MatchExactly, 0)[0])


def select_permissions(view, *keys: str) -> None:
    view.clearSelection()
    for row in range(view.topLevelItemCount()):
        item = view.topLevelItem(row)
        item.setSelected(item.data(0, Qt.ItemDataRole.UserRole) in keys)


def row(view, key: str) -> list[str]:
    item = next(view.topLevelItem(index) for index in range(view.topLevelItemCount())
                if view.topLevelItem(index).data(0, Qt.ItemDataRole.UserRole) == key)
    return [item.text(column) for column in range(view.columnCount())]


def test_database_menu_turns_on_sign_in_with_roles_and_personal_changes(app, workspace, window):
    _server, _client, people, path = workspace
    action = next(item for item in window.database_menu.actions() if item.text() == "Users && Permissions")
    action.trigger()
    page = window.stack.currentWidget()
    assert isinstance(page, UsersPermissionsPage)
    wait_for(app, lambda: not page.busy)
    assert not page.dirty and not page.save.isEnabled()
    assert [page.employee_tree.topLevelItem(i).text(0) for i in range(2)] == ["Ann Admin", "Sam Shop"]
    select_employee(page, "Ann Admin")
    assert page.role_checks.checked_ids() == [] and page.employee_tree.currentItem().text(2) == NO_ROLE
    page.role_checks.set_checked([ADMIN_ROLE])
    select_employee(page, "Sam Shop")
    # Ticking a box as a person would: Sam gets everything Shop Floor and Quality allow together.
    for role_id in (SHOP_FLOOR_ROLE, "quality"):
        box = next(page.role_checks.item(i) for i in range(page.role_checks.count())
                   if page.role_checks.item(i).data(Qt.ItemDataRole.UserRole) == role_id)
        box.setCheckState(Qt.CheckState.Checked)
    assert sorted(page.role_checks.checked_ids()) == ["quality", SHOP_FLOOR_ROLE]
    assert page.employee_tree.currentItem().text(2) == "Quality, Shop Floor"
    assert row(page.override_tree, "metrology_library")[1:] == [ROLE_DEFAULT, "Yes"]
    select_permissions(page.override_tree, "time_tracker")
    page.set_override(DENY)
    select_permissions(page.override_tree, "invoicing")
    page.set_override(ALLOW)
    assert row(page.override_tree, "time_tracker")[1:] == [DENY, "-"]
    assert row(page.override_tree, "invoicing")[1:] == [ALLOW, "Yes"]
    assert row(page.override_tree, "master_schedule")[1:] == [ROLE_DEFAULT, "Yes"]
    assert page.employee_tree.currentItem().text(3) == "2"
    page.enabled.setChecked(True)
    page.role_checks.setFocus()
    QTest.keyClick(page.role_checks, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    wait_for(app, lambda: not page.busy)
    assert page.isVisible() and not page.dirty and not page.save.isEnabled()
    assert "Changes apply the next time" in page.notice.text()
    saved = AccessStore.load()
    assert saved.enabled and saved.employee_roles == {
        people["ann"]: {ADMIN_ROLE}, people["sam"]: {SHOP_FLOOR_ROLE, "quality"},
    }
    sam = sign_in(path, "200")
    assert sam.module_allowed("invoicing") and not sam.module_allowed("time_tracker")
    assert sam.module_allowed("metrology_library") and sam.module_allowed("job_traveler")


def test_navigation_keeps_unsaved_roles_and_reload_asks_before_replacing_them(app, window, monkeypatch):
    window.navigation.buttons["users_permissions"].click()
    page = window.stack.currentWidget()
    wait_for(app, lambda: not page.busy)
    assert page.employee_tree.horizontalScrollBar().maximum() == 0
    for index in (0, 1):
        page.tabs.setCurrentIndex(index)
        app.processEvents()
        assert page.minimumSizeHint().width() <= page.width()
        assert page.minimumSizeHint().height() <= page.height()
    editor = page.roles_editor
    editor.load_roles("quality")
    editor.set_role_permissions(False, ["metrology_library"])
    window.go_back()
    assert window.active_module_id == "part_builder"
    wait_for(app, lambda: not any(request.running for request in window.findChildren(Request)))
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Cancel)
    assert not window.confirm_close()
    window.go_forward()
    assert window.stack.currentWidget() is page and page.tabs.currentWidget() is editor
    page.reload.click()
    assert page.dirty and not page.busy and "metrology_library" not in editor.selected_role().permissions
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Discard)
    page.reload.click()
    wait_for(app, lambda: not page.busy)
    assert not page.dirty and editor.selected_role().role_id == "quality"
    assert "metrology_library" in editor.selected_role().permissions
    editor.set_role_permissions(False, ["metrology_library"])
    page.save.click()
    wait_for(app, lambda: not page.busy)
    assert "metrology_library" not in AccessStore.load().role("quality").permissions
    window.go_back()
    EmployeeStore.save(Employee(name="Pat Parts", employee_number="300"))
    window.go_forward()
    wait_for(app, lambda: not page.busy)
    assert page.employee_tree.topLevelItemCount() == 3 and not page.dirty


def test_failed_first_load_keeps_the_editor_disabled_until_reload(app, workspace, monkeypatch):
    _server, client, _people, _path = workspace

    def unavailable():
        raise ApiError("Employees unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(client, "employees", unavailable)
        page = page_for(app, client)
    try:
        assert "Employees unavailable" in page.notice.text()
        assert not page.tabs.isEnabled() and not page.enabled.isEnabled() and not page.save.isEnabled()
        page.reload.click()
        wait_for(app, lambda: not page.busy)
        assert page.tabs.isEnabled() and page.enabled.isEnabled() and not page.dirty
        assert page.employee_tree.topLevelItemCount() == 2
    finally:
        page.close()


def test_sign_in_without_an_administrator_is_refused_and_nothing_is_saved(app, workspace):
    _server, client, _people, _path = workspace
    page = page_for(app, client)
    try:
        page.enabled.setChecked(True)
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert page.dirty and page.enabled.isChecked() and page.save.isEnabled()
        assert "Users & Permissions access" in page.notice.text()
        assert not AccessStore.load().enabled
        select_employee(page, "Ann Admin")
        page.role_checks.set_checked([ADMIN_ROLE])
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert not page.dirty and AccessStore.load().enabled
    finally:
        page.close()


def test_roles_are_added_renamed_switched_and_only_deleted_when_unused(app, workspace, monkeypatch):
    _server, client, people, _path = workspace
    page = page_for(app, client)
    editor = page.roles_editor
    templates = len(ROLE_TEMPLATES)
    names = iter(["Inspectors", "office", "QC"])
    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kwargs: (next(names), True))
    messages = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: messages.append(text))
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    try:
        editor.add_role()
        assert editor.selected_role().name == "Inspectors" and editor.role_list.count() == templates + 1
        assert page.dirty
        editor.rename_role()
        assert messages == ["There is already a role named office."]
        editor.rename_role()
        assert editor.selected_role().name == "QC"
        listed = [editor.role_list.item(i).text() for i in range(editor.role_list.count())]
        assert "QC" in listed and listed == sorted(listed, key=str.casefold)

        select_permissions(editor.role_tree, "inspection_front_end", "metrology_library")
        editor.set_role_permissions(True)
        assert row(editor.role_tree, "metrology_library")[1] == "Yes"
        select_permissions(editor.role_tree, "metrology_library")
        editor.toggle_role_permissions(editor.role_tree.selectedItems()[0])
        assert editor.selected_role().permissions == {"inspection_front_end"}

        page.config.employee_roles[people["sam"]] = {editor.selected_role().role_id}
        editor.delete_role()
        assert "QC is still assigned to: Sam Shop." in messages[-1] and editor.role_list.count() == templates + 1
        page.config.employee_roles.pop(people["sam"])
        editor.delete_role()
        assert {role.role_id for role in page.config.roles} == {template.role_id for template in ROLE_TEMPLATES}
        assert not page.dirty and not page.save.isEnabled()
    finally:
        page.close()


def test_roles_start_from_a_template_and_show_up_for_each_employee(app, workspace, monkeypatch):
    _server, client, people, _path = workspace
    store = RemoteAccessStore(client)
    config = store.load()
    config.roles = [role for role in config.roles if role.role_id != "hr"]
    store.save(config)
    page = page_for(app, client)
    editor = page.roles_editor
    picks = iter([("Quality", True), ("Human Resources", True)])
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_args, **_kwargs: next(picks))
    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kwargs: ("Night Quality", True))
    try:
        # Quality is taken, so the copy needs its own name; it starts with the template's permissions.
        editor.add_from_template()
        night = editor.selected_role()
        assert night.name == "Night Quality" and night.role_id != "quality"
        assert night.permissions == role_template("quality").permissions
        # A removed template comes back as itself.
        editor.add_from_template()
        assert editor.selected_role().role_id == "hr" and editor.selected_role().name == "Human Resources"
        assert page.dirty

        select_employee(page, "Sam Shop")
        page.role_checks.set_checked(["hr", night.role_id])
        assert page.employee_tree.currentItem().text(2) == "Human Resources, Night Quality"
        assert row(page.override_tree, "employee_registry")[2] == "Yes"
        assert row(page.override_tree, "metrology_library")[2] == "Yes"
        assert page.config.employee_roles[people["sam"]] == {"hr", night.role_id}
    finally:
        page.close()


def test_local_non_administrator_cannot_open_permissions_directly(app, workspace, tmp_path):
    server, client, _people, _path = workspace
    window = MasterQtShell(
        session=WorkspaceSession(client, Access(permissions=frozenset({"part_builder"})), "Test", local_server=server),
        settings=QSettings(str(tmp_path / "restricted.ini"), QSettings.Format.IniFormat),
    )
    try:
        assert "users_permissions" not in window.navigation.buttons
        assert not window.open_module("users_permissions")
        assert window.active_module_id == "part_builder" and not window.back_history
    finally:
        wait_for(app, lambda: not any(request.running for request in window.findChildren(Request)))
        window.close()


def test_private_server_workspace_offers_server_accounts_instead_of_users_and_permissions(app, workspace, tmp_path):
    _server, client, _people, _path = workspace
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Server"),
        settings=QSettings(str(tmp_path / "server.ini"), QSettings.Format.IniFormat),
    )
    try:
        items = {item.text(): item for item in window.database_menu.actions()}
        assert "Users && Permissions" not in items
        assert not window.open_module("users_permissions")
        # Accounts belong to the server's setup administrators, not the Admin business role.
        action = items["Server Accounts..."]
        assert not action.isEnabled() and action.toolTip() == SETUP_ADMIN_ONLY
    finally:
        wait_for(app, lambda: not any(request.running for request in window.findChildren(Request)))
        window.close()
