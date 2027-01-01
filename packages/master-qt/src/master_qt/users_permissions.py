"""Database > Users & Permissions (administrators): employee-number sign-in, roles and per-person changes.

A person can have several roles and gets everything any of them allows.

Saved through the local API with `AccessStore`'s rules, including the guard that keeps at least one
administrator while sign-in is on. Changes apply the next time someone opens Open ERP.
"""

from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QHBoxLayout, QHeaderView, QLabel, QPushButton, QTabWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from employee_registry.persistence import Employee
from erp_api.access import AccessConfig, all_permissions
from erp_api.access_client import RemoteAccessStore
from erp_api.client import ApiClient

from .editing import confirm_discard
from .requests import RequestOwner
from .roles_editor import RoleChecklist, RolesEditor, permission_tree, selected_keys
from .toggle_switch import ToggleSwitch
from .widgets import hint, set_notice, tree

TITLE = "Users & Permissions"
ROLE_DEFAULT = "Role default"
ALLOW = "Allow"
DENY = "Deny"
NO_ROLE = "-"
INTRO = (
    "Employees sign in with the Employee # set in Employee Registry. Changes apply the next time someone "
    "opens Open ERP. This keeps each person's screens tidy; it is not security - anyone with the database "
    "file can still read it."
)


class UsersPermissionsPage(RequestOwner, QWidget):
    def __init__(self, client: ApiClient) -> None:
        super().__init__()
        self.store = RemoteAccessStore(client)
        self.config = AccessConfig()
        self.original: AccessConfig | None = None
        self.employees: list[Employee] = []
        self.permissions = all_permissions()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        layout.addWidget(QLabel(TITLE, objectName="pageTitle"))
        toolbar = QHBoxLayout()
        self.save = QPushButton("Save Changes", objectName="primaryAction", clicked=self.save_changes)
        self.save.setEnabled(False)
        QShortcut(QKeySequence.StandardKey.Save, self, self.save.click,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.reload = QPushButton("Reload", clicked=self.refresh)
        self.notice = hint()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        toolbar.addWidget(self.save)
        toolbar.addWidget(self.reload)
        toolbar.addWidget(self.notice, 1)
        layout.addLayout(toolbar)
        self.enabled = ToggleSwitch("Require an employee number when opening this database")
        self.enabled.setEnabled(False)
        self.enabled.toggled.connect(self.changed)
        layout.addWidget(self.enabled)
        layout.addWidget(hint(INTRO))
        self.tabs = QTabWidget()
        self.tabs.setEnabled(False)
        self.tabs.addTab(self._build_employees(), "Employees")
        self.roles_editor = RolesEditor(self.config.roles, self.role_holders)
        self.roles_editor.changed.connect(self.roles_changed)
        self.tabs.addTab(self.roles_editor, "Roles")
        layout.addWidget(self.tabs, 1)
        self.refresh()

    # ----- layout -----

    def _build_employees(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        self.employee_tree = tree((("name", "Employee", 160), ("number", "Employee #", 90),
                                   ("roles", "Roles", 140), ("changes", "Changes", 70)))
        self.employee_tree.setAccessibleName("Employees")
        for column in (0, 2):
            self.employee_tree.header().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self.employee_tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.employee_tree.itemSelectionChanged.connect(self.show_employee)
        layout.addWidget(self.employee_tree, 1)
        side = QVBoxLayout()
        side.addWidget(hint("Roles (tick each one; they get everything the ticked roles allow)"))
        self.role_checks = RoleChecklist("Employee roles")
        self.role_checks.setMaximumHeight(120)
        self.role_checks.toggled.connect(self.set_employee_roles)
        side.addWidget(self.role_checks, 1)
        self.override_tree = permission_tree(
            self.permissions,
            (("permission", "Permission", 300), ("setting", "Setting", 100), ("result", "Result", 70)),
            "Employee permissions",
        )
        side.addWidget(self.override_tree, 2)
        actions = QHBoxLayout()
        self.override_buttons = []
        for text in (ROLE_DEFAULT, ALLOW, DENY):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(lambda _checked=False, value=text: self.set_override(value))
            actions.addWidget(control)
            self.override_buttons.append(control)
        actions.addWidget(hint("Allow/Deny affect only this person."), 1)
        side.addLayout(actions)
        layout.addLayout(side, 1)
        return page

    @property
    def dirty(self) -> bool:
        return self.original is not None and self.config != self.original

    def changed(self) -> None:
        self.config.enabled = self.enabled.isChecked()
        self.save.setEnabled(self.dirty)
        set_notice(self.notice, "Unsaved changes." if self.dirty else "")

    def refresh(self) -> None:
        if not self.confirm_close():
            return
        set_notice(self.notice, "Loading users and permissions...")

        def loaded(result: tuple[AccessConfig, list[Employee]]) -> None:
            selected = self.roles_editor.selected_role()
            self.config, self.employees = result
            self.roles_editor.roles = self.config.roles
            self.roles_editor.load_roles(selected.role_id if selected else None)
            self.original = deepcopy(self.config)
            self.enabled.setChecked(self.config.enabled)
            self.load_employees()
            self.enabled.setEnabled(True)
            self.tabs.setEnabled(True)
            self.changed()

        def failed(error: Exception) -> None:
            set_notice(self.notice, f"Could not load users and permissions: {error} Use Reload to retry.", warning=True)

        store = self.store
        self.launch(lambda: (store.load(), store.client.employees()), loaded, failed, freeze=True)

    # ----- roles -----

    def role_holders(self, role_id: str) -> list[str]:
        return [employee.name for employee in self.employees
                if role_id in self.config.employee_roles.get(employee.entity_id, set())]

    def roles_changed(self) -> None:
        self.changed()
        self.load_employees()

    # ----- employees -----

    def selected_employee_id(self) -> str | None:
        items = self.employee_tree.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if items else None

    def role_names(self, employee_id: str) -> str:
        return ", ".join(role.name for role in self.config.roles_for(employee_id)) or NO_ROLE

    def load_employees(self) -> None:
        selected = self.selected_employee_id()
        self.employee_tree.blockSignals(True)
        self.employee_tree.setSortingEnabled(False)
        self.employee_tree.clear()
        for employee in self.employees:
            changes = len(self.config.overrides.get(employee.entity_id, {}))
            item = QTreeWidgetItem([
                employee.name, employee.employee_number or "(none)", self.role_names(employee.entity_id),
                str(changes) if changes else "",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, employee.entity_id)
            for column in (0, 1, 2):
                item.setToolTip(column, item.text(column))
            self.employee_tree.addTopLevelItem(item)
            if employee.entity_id == selected:
                self.employee_tree.setCurrentItem(item)
        self.employee_tree.setSortingEnabled(True)
        if self.selected_employee_id() is None and self.employee_tree.topLevelItemCount():
            self.employee_tree.setCurrentItem(self.employee_tree.topLevelItem(0))
        self.employee_tree.blockSignals(False)
        self.show_employee()

    def show_employee(self) -> None:
        employee_id = self.selected_employee_id()
        for control in (self.role_checks, *self.override_buttons):
            control.setEnabled(employee_id is not None)
        held = self.config.employee_roles.get(employee_id, set()) if employee_id is not None else set()
        self.role_checks.fill(((role.role_id, role.name) for role in self.config.roles), held)
        self.show_permissions(employee_id)

    def show_permissions(self, employee_id: str | None) -> None:
        overrides = self.config.overrides.get(employee_id, {}) if employee_id is not None else {}
        effective = (self.config.permissions_for(employee_id) or set()) if employee_id is not None else set()
        for row, (key, _label) in enumerate(self.permissions):
            item = self.override_tree.topLevelItem(row)
            if employee_id is None:
                item.setText(1, "")
                item.setText(2, "")
                continue
            item.setText(1, ROLE_DEFAULT if key not in overrides else (ALLOW if overrides[key] else DENY))
            item.setText(2, "Yes" if key in effective else "-")

    def set_employee_roles(self) -> None:
        employee_id = self.selected_employee_id()
        if employee_id is None:
            return
        role_ids = set(self.role_checks.checked_ids())
        if role_ids:
            self.config.employee_roles[employee_id] = role_ids
        else:
            self.config.employee_roles.pop(employee_id, None)
        self.changed()
        # Only this row and the permissions change; refilling the checklist would delete the box just clicked.
        item = self.employee_tree.selectedItems()[0]
        item.setText(2, self.role_names(employee_id))
        item.setToolTip(2, item.text(2))
        self.show_permissions(employee_id)

    def set_override(self, setting: str) -> None:
        employee_id = self.selected_employee_id()
        keys = selected_keys(self.override_tree)
        if employee_id is None or not keys:
            return
        overrides = self.config.overrides.setdefault(employee_id, {})
        for key in keys:
            if setting == ROLE_DEFAULT:
                overrides.pop(key, None)
            else:
                overrides[key] = setting == ALLOW
        if not overrides:
            self.config.overrides.pop(employee_id, None)
        self.changed()
        self.load_employees()

    # ----- save / close -----

    def save_changes(self) -> None:
        if self.busy or not self.dirty:
            return
        config, store = deepcopy(self.config), self.store
        set_notice(self.notice, "Saving users and permissions...")

        def saved(_result: None) -> None:
            self.original = config
            self.save.setEnabled(False)
            set_notice(self.notice, "Saved. Changes apply the next time someone opens Open ERP.")

        self.launch(lambda: store.save(config), saved,
                    lambda error: set_notice(self.notice, f"Not saved: {error}", warning=True), freeze=True)

    def confirm_close(self) -> bool:
        return not self.busy and (not self.dirty or confirm_discard(self, TITLE))
