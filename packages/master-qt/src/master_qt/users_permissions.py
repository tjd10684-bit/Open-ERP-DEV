"""Database > Users & Permissions (administrators): employee-number sign-in, roles and per-person changes.

A person can have several roles and gets everything any of them allows.

Saved through the local API with `AccessStore`'s rules, including the guard that keeps at least one
administrator while sign-in is on. Changes apply the next time someone opens Open ERP.
"""

from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHBoxLayout, QMessageBox, QPushButton, QTabWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from employee_registry.persistence import Employee
from erp_api.access import AccessConfig, Role, all_permissions

from .requests import RequestOwner
from .roles_editor import RoleChecklist, RolesEditor, one_line_hint, permission_tree, selected_keys
from .toggle_switch import ToggleSwitch
from .widgets import hint, tree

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


class UsersPermissionsDialog(RequestOwner, QDialog):
    def __init__(self, parent: QWidget | None, store, config: AccessConfig, employees: list[Employee]) -> None:
        super().__init__(parent)
        self.store = store
        self.config = config
        self.employees = employees
        self.permissions = all_permissions()
        self.dirty = False
        self.setWindowTitle(TITLE)
        self.resize(980, 620)
        self.setMinimumSize(860, 520)
        layout = QVBoxLayout(self)
        self.enabled = ToggleSwitch("Require an employee number when opening this database")
        self.enabled.setChecked(config.enabled)
        self.enabled.toggled.connect(lambda _checked: self.mark_dirty())
        layout.addWidget(self.enabled)
        layout.addWidget(hint(INTRO))
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_employees(), "Employees")
        self.roles_editor = RolesEditor(config.roles, self.role_holders)
        self.roles_editor.changed.connect(self.roles_changed)
        self.tabs.addTab(self.roles_editor, "Roles")
        layout.addWidget(self.tabs, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.load_employees()

    # ----- layout -----

    def _build_employees(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        self.employee_tree = tree((("name", "Employee", 160), ("number", "Employee #", 90),
                                   ("roles", "Roles", 140), ("changes", "Changes", 70)))
        self.employee_tree.setAccessibleName("Employees")
        self.employee_tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.employee_tree.itemSelectionChanged.connect(self.show_employee)
        layout.addWidget(self.employee_tree, 2)
        side = QVBoxLayout()
        side.addWidget(one_line_hint("Roles (tick each one; they get everything the ticked roles allow)"))
        self.role_checks = RoleChecklist("Employee roles")
        self.role_checks.setMaximumHeight(120)
        self.role_checks.toggled.connect(self.set_employee_roles)
        side.addWidget(self.role_checks)
        self.override_tree = permission_tree(
            self.permissions,
            (("permission", "Permission", 300), ("setting", "Setting", 100), ("result", "Result", 70)),
            "Employee permissions",
        )
        side.addWidget(self.override_tree, 1)
        actions = QHBoxLayout()
        self.override_buttons = []
        for text in (ROLE_DEFAULT, ALLOW, DENY):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(lambda _checked=False, value=text: self.set_override(value))
            actions.addWidget(control)
            self.override_buttons.append(control)
        actions.addWidget(one_line_hint("Allow/Deny affect only this person."))
        actions.addStretch(1)
        side.addLayout(actions)
        layout.addLayout(side, 3)
        return page

    def mark_dirty(self) -> None:
        self.dirty = True

    # ----- roles -----

    def role_holders(self, role_id: str) -> list[str]:
        return [employee.name for employee in self.employees
                if role_id in self.config.employee_roles.get(employee.entity_id, set())]

    def roles_changed(self) -> None:
        self.mark_dirty()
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
        self.mark_dirty()
        # Only this row and the permissions change; refilling the checklist would delete the box just clicked.
        self.employee_tree.selectedItems()[0].setText(2, self.role_names(employee_id))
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
        self.mark_dirty()
        self.load_employees()

    # ----- save / close -----

    def accept(self) -> None:
        if self.busy:
            return
        self.config.enabled = self.enabled.isChecked()
        config, store = deepcopy(self.config), self.store

        def saved(_result: None) -> None:
            self.dirty = False
            QMessageBox.information(self, TITLE, "Saved. Changes apply the next time someone opens Open ERP.")
            QDialog.accept(self)

        self.launch(lambda: store.save(config), saved, lambda error: QMessageBox.critical(self, TITLE, str(error)),
                    freeze=True)

    def reject(self) -> None:
        if self.busy:
            return
        if self.dirty and QMessageBox.question(
            self, TITLE, "Close without saving your changes?",
        ) != QMessageBox.StandardButton.Yes:
            return
        super().reject()
