import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from employee_registry.persistence import Employee, EmployeeStore
from erp_api.access_client import RemoteAccessStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from erp_api.access import ADMIN_ROLE, ROLE_TEMPLATES, SHOP_FLOOR_ROLE, FULL_ACCESS, AccessStore, role_template, sign_in
from master_qt import shell as shell_module
from master_qt.connection import WorkspaceSession
from master_qt.shell import SETUP_ADMIN_ONLY, MasterQtShell
from master_qt.users_permissions import ALLOW, DENY, NO_ROLE, ROLE_DEFAULT, UsersPermissionsDialog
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


@pytest.fixture
def messages(monkeypatch):
    shown = []
    for kind in ("information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda _parent, title, text, *_args, kind=kind: shown.append((kind, text)))
    return shown


def wait_for(app, condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        # processEvents can run slow timers left by earlier tests, so look again before giving up.
        if time.monotonic() > deadline and not condition():
            pytest.fail("The workspace request did not finish")
        time.sleep(0.01)
    app.processEvents()


def dialog_for(client) -> UsersPermissionsDialog:
    store = RemoteAccessStore(client)
    return UsersPermissionsDialog(None, store, store.load(), client.employees())


def select_employee(dialog: UsersPermissionsDialog, name: str) -> None:
    dialog.employee_tree.setCurrentItem(dialog.employee_tree.findItems(name, Qt.MatchFlag.MatchExactly, 0)[0])


def select_permissions(view, *keys: str) -> None:
    view.clearSelection()
    for row in range(view.topLevelItemCount()):
        item = view.topLevelItem(row)
        item.setSelected(item.data(0, Qt.ItemDataRole.UserRole) in keys)


def row(view, key: str) -> list[str]:
    item = next(view.topLevelItem(index) for index in range(view.topLevelItemCount())
                if view.topLevelItem(index).data(0, Qt.ItemDataRole.UserRole) == key)
    return [item.text(column) for column in range(view.columnCount())]


def test_database_menu_turns_on_sign_in_with_roles_and_personal_changes(app, workspace, tmp_path, messages, monkeypatch):
    server, client, people, path = workspace
    opened = []

    class Edited(UsersPermissionsDialog):
        def exec(self):
            opened.append(self)
            assert [self.employee_tree.topLevelItem(i).text(0) for i in range(2)] == ["Ann Admin", "Sam Shop"]
            select_employee(self, "Ann Admin")
            assert self.role_checks.checked_ids() == [] and self.employee_tree.currentItem().text(2) == NO_ROLE
            self.role_checks.set_checked([ADMIN_ROLE])
            select_employee(self, "Sam Shop")
            # Ticking a box as a person would: Sam gets everything Shop Floor and Quality allow together.
            for role_id in (SHOP_FLOOR_ROLE, "quality"):
                box = next(self.role_checks.item(i) for i in range(self.role_checks.count())
                           if self.role_checks.item(i).data(Qt.ItemDataRole.UserRole) == role_id)
                box.setCheckState(Qt.CheckState.Checked)
            assert sorted(self.role_checks.checked_ids()) == ["quality", SHOP_FLOOR_ROLE]
            assert self.employee_tree.currentItem().text(2) == "Quality, Shop Floor"
            assert row(self.override_tree, "metrology_library")[1:] == [ROLE_DEFAULT, "Yes"]
            select_permissions(self.override_tree, "time_tracker")
            self.set_override(DENY)
            select_permissions(self.override_tree, "invoicing")
            self.set_override(ALLOW)
            assert row(self.override_tree, "time_tracker")[1:] == [DENY, "-"]
            assert row(self.override_tree, "invoicing")[1:] == [ALLOW, "Yes"]
            assert row(self.override_tree, "master_schedule")[1:] == [ROLE_DEFAULT, "Yes"]
            assert self.employee_tree.findItems("Sam Shop", Qt.MatchFlag.MatchExactly, 0)[0].text(3) == "2"
            self.enabled.setChecked(True)
            self.accept()
            wait_for(app, lambda: not self.busy)
            return 1

    monkeypatch.setattr(shell_module, "UsersPermissionsDialog", Edited)
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Test", local_server=server),
        settings=QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat),
    )
    try:
        action = next(item for item in window.database_menu.actions() if item.text() == "Users && Permissions...")
        action.trigger()
        wait_for(app, lambda: opened and not opened[0].isVisible() and not window.busy)
    finally:
        window.close()
    assert messages == [("information", "Saved. Changes apply the next time someone opens Open ERP.")]
    saved = AccessStore.load()
    assert saved.enabled and saved.employee_roles == {
        people["ann"]: {ADMIN_ROLE}, people["sam"]: {SHOP_FLOOR_ROLE, "quality"},
    }
    sam = sign_in(path, "200")
    assert sam.module_allowed("invoicing") and not sam.module_allowed("time_tracker")
    assert sam.module_allowed("metrology_library") and sam.module_allowed("job_traveler")


def test_sign_in_without_an_administrator_is_refused_and_nothing_is_saved(app, workspace, messages):
    _server, client, _people, _path = workspace
    dialog = dialog_for(client)
    try:
        dialog.show()
        dialog.enabled.setChecked(True)
        dialog.accept()
        wait_for(app, lambda: not dialog.busy)
        assert dialog.isVisible() and messages[0][0] == "critical"
        assert "Users & Permissions access" in messages[0][1]
        assert not AccessStore.load().enabled
    finally:
        dialog.dirty = False
        dialog.close()


def test_roles_are_added_renamed_switched_and_only_deleted_when_unused(app, workspace, messages, monkeypatch):
    _server, client, people, _path = workspace
    dialog = dialog_for(client)
    editor = dialog.roles_editor
    templates = len(ROLE_TEMPLATES)
    names = iter(["Inspectors", "office", "QC"])
    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kwargs: (next(names), True))
    answers = []
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: answers.pop(0))
    try:
        editor.add_role()
        assert editor.selected_role().name == "Inspectors" and editor.role_list.count() == templates + 1
        assert dialog.dirty
        editor.rename_role()
        assert messages == [("critical", "There is already a role named office.")]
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

        dialog.config.employee_roles[people["sam"]] = {editor.selected_role().role_id}
        editor.delete_role()
        assert "QC is still assigned to: Sam Shop." in messages[-1][1] and editor.role_list.count() == templates + 1
        dialog.config.employee_roles.pop(people["sam"])
        answers.append(QMessageBox.StandardButton.Yes)
        editor.delete_role()
        assert {role.role_id for role in dialog.config.roles} == {template.role_id for template in ROLE_TEMPLATES}

        # Unsaved changes are only dropped after the user agrees.
        dialog.show()
        answers.append(QMessageBox.StandardButton.No)
        dialog.reject()
        assert dialog.isVisible()
        answers.append(QMessageBox.StandardButton.Yes)
        dialog.reject()
        assert not dialog.isVisible()
    finally:
        dialog.dirty = False
        dialog.close()


def test_roles_start_from_a_template_and_show_up_for_each_employee(app, workspace, monkeypatch):
    _server, client, people, _path = workspace
    store = RemoteAccessStore(client)
    config = store.load()
    config.roles = [role for role in config.roles if role.role_id != "hr"]
    dialog = UsersPermissionsDialog(None, store, config, client.employees())
    editor = dialog.roles_editor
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
        assert dialog.dirty

        select_employee(dialog, "Sam Shop")
        dialog.role_checks.set_checked(["hr", night.role_id])
        assert dialog.employee_tree.currentItem().text(2) == "Human Resources, Night Quality"
        assert row(dialog.override_tree, "employee_registry")[2] == "Yes"
        assert row(dialog.override_tree, "metrology_library")[2] == "Yes"
        assert dialog.config.employee_roles[people["sam"]] == {"hr", night.role_id}
    finally:
        dialog.dirty = False
        dialog.close()


def test_private_server_workspace_offers_server_accounts_instead_of_users_and_permissions(app, workspace, tmp_path):
    _server, client, _people, _path = workspace
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Server"),
        settings=QSettings(str(tmp_path / "server.ini"), QSettings.Format.IniFormat),
    )
    try:
        items = {item.text(): item for item in window.database_menu.actions()}
        assert "Users && Permissions..." not in items
        # Accounts belong to the server's setup administrators, not the Admin business role.
        action = items["Server Accounts..."]
        assert not action.isEnabled() and action.toolTip() == SETUP_ADMIN_ONLY
    finally:
        window.close()
