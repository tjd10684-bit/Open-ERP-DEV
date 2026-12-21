"""Database > Users & Permissions (administrators): employee-number sign-in, roles and per-person changes.

Saved through the local API with `AccessStore`'s rules, including the guard that keeps at least one
administrator while sign-in is on. Changes apply the next time someone opens Open ERP.
"""

from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QListWidget, QMessageBox, QPushButton, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from employee_registry.persistence import Employee
from master_front_end.access import AccessConfig, Role, all_permissions

from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import hint, tree

TITLE = "Users & Permissions"
ROLE_DEFAULT = "Role default"
ALLOW = "Allow"
DENY = "Deny"
NO_ROLE = "(no role - can't sign in)"
INTRO = (
    "Employees sign in with the Employee # set in Employee Registry. Changes apply the next time someone "
    "opens Open ERP. This keeps each person's screens tidy; it is not security - anyone with the database "
    "file can still read it."
)


def one_line_hint(text: str) -> QLabel:
    label = hint(text)
    label.setWordWrap(False)
    return label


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
        self.tabs.addTab(self._build_roles(), "Roles")
        layout.addWidget(self.tabs, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.load_roles()
        self.load_employees()

    # ----- layout -----

    def _permission_tree(self, columns: tuple[tuple[str, str, int], ...], name: str) -> QTreeWidget:
        view = tree(columns)
        view.setAccessibleName(name)
        view.setSortingEnabled(False)  # Keep the sidebar order.
        view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        view.header().setStretchLastSection(False)
        # The labels are long ("Master Schedule - Schedule and Blankets tabs ..."); give them the spare width.
        view.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for key, label in self.permissions:
            item = QTreeWidgetItem([label] + [""] * (len(columns) - 1))
            item.setData(0, Qt.ItemDataRole.UserRole, key)
            item.setToolTip(0, label)
            for column in range(1, len(columns)):
                item.setTextAlignment(column, Qt.AlignmentFlag.AlignCenter)
            view.addTopLevelItem(item)
        return view

    def _build_employees(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        self.employee_tree = tree((("name", "Employee", 160), ("number", "Employee #", 90),
                                   ("role", "Role", 120), ("changes", "Changes", 70)))
        self.employee_tree.setAccessibleName("Employees")
        self.employee_tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.employee_tree.itemSelectionChanged.connect(self.show_employee)
        layout.addWidget(self.employee_tree, 2)
        side = QVBoxLayout()
        role_row = QHBoxLayout()
        role_row.addWidget(QLabel("Role"))
        self.role_combo = QComboBox()
        self.role_combo.setAccessibleName("Employee role")
        self.role_combo.setMinimumWidth(220)
        self.role_combo.currentTextChanged.connect(self.set_employee_role)
        role_row.addWidget(self.role_combo)
        role_row.addStretch(1)
        side.addLayout(role_row)
        self.override_tree = self._permission_tree(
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

    def _build_roles(self) -> QWidget:
        page = QWidget()
        layout = QGridLayout(page)
        self.role_list = QListWidget()
        self.role_list.setAccessibleName("Roles")
        self.role_list.setMaximumWidth(240)
        self.role_list.currentRowChanged.connect(lambda _row: self.show_role())
        layout.addWidget(self.role_list, 0, 0)
        role_buttons = QHBoxLayout()
        for text, action in (("Add...", self.add_role), ("Rename...", self.rename_role), ("Delete", self.delete_role)):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(lambda _checked=False, run=action: run())
            role_buttons.addWidget(control)
        layout.addLayout(role_buttons, 1, 0)
        self.role_tree = self._permission_tree(
            (("permission", "Permission", 380), ("included", "Included", 80)), "Role permissions",
        )
        self.role_tree.itemDoubleClicked.connect(self.toggle_role_permissions)
        layout.addWidget(self.role_tree, 0, 1)
        actions = QHBoxLayout()
        for text, included in (("Include", True), ("Exclude", False)):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(lambda _checked=False, value=included: self.set_role_permissions(value))
            actions.addWidget(control)
        actions.addWidget(one_line_hint("Double-click a row to switch it."))
        actions.addStretch(1)
        layout.addLayout(actions, 1, 1)
        layout.setColumnStretch(1, 1)
        return page

    @staticmethod
    def selected_keys(view: QTreeWidget) -> list[str]:
        return [item.data(0, Qt.ItemDataRole.UserRole) for item in view.selectedItems()]

    def mark_dirty(self) -> None:
        self.dirty = True

    # ----- roles -----

    def selected_role(self) -> Role | None:
        row = self.role_list.currentRow()
        return self.config.roles[row] if 0 <= row < len(self.config.roles) else None

    def load_roles(self, select: str | None = None) -> None:
        current = self.selected_role()
        select = select or (current.role_id if current else None)
        self.config.roles.sort(key=lambda role: role.name.casefold())
        self.role_list.blockSignals(True)
        self.role_list.clear()
        self.role_list.addItems([role.name for role in self.config.roles])
        ids = [role.role_id for role in self.config.roles]
        self.role_list.setCurrentRow(ids.index(select) if select in ids else (0 if ids else -1))
        self.role_list.blockSignals(False)
        self.role_combo.blockSignals(True)
        self.role_combo.clear()
        self.role_combo.addItems([NO_ROLE] + [role.name for role in self.config.roles])
        self.role_combo.blockSignals(False)
        self.show_role()

    def show_role(self) -> None:
        role = self.selected_role()
        for row, (key, _label) in enumerate(self.permissions):
            self.role_tree.topLevelItem(row).setText(
                1, "" if role is None else ("Yes" if key in role.permissions else "-"),
            )

    def set_role_permissions(self, included: bool, keys: list[str] | None = None) -> None:
        role = self.selected_role()
        if role is None:
            return
        for key in keys if keys is not None else self.selected_keys(self.role_tree):
            if included:
                role.permissions.add(key)
            else:
                role.permissions.discard(key)
        self.mark_dirty()
        self.show_role()
        self.load_employees()

    def toggle_role_permissions(self, item: QTreeWidgetItem) -> None:
        role = self.selected_role()
        if role is None:
            return
        keys = self.selected_keys(self.role_tree) or [item.data(0, Qt.ItemDataRole.UserRole)]
        self.set_role_permissions(item.data(0, Qt.ItemDataRole.UserRole) not in role.permissions, keys)

    def ask_role_name(self, title: str, initial: str = "") -> str | None:
        name, accepted = QInputDialog.getText(self, title, "Role name:", text=initial)
        if not accepted:
            return None
        name = name.strip()
        if not name:
            QMessageBox.critical(self, title, "Enter a role name.")
            return None
        if any(role.name.casefold() == name.casefold() and role.name != initial for role in self.config.roles):
            QMessageBox.critical(self, title, f"There is already a role named {name}.")
            return None
        return name

    def add_role(self) -> None:
        name = self.ask_role_name("Add Role")
        if name is None:
            return
        role = Role(name)
        self.config.roles.append(role)
        self.mark_dirty()
        self.load_roles(role.role_id)

    def rename_role(self) -> None:
        role = self.selected_role()
        if role is None:
            return
        name = self.ask_role_name("Rename Role", role.name)
        if name is None:
            return
        role.name = name
        self.mark_dirty()
        self.load_roles(role.role_id)
        self.load_employees()

    def delete_role(self) -> None:
        role = self.selected_role()
        if role is None:
            return
        users = [employee.name for employee in self.employees
                 if self.config.employee_roles.get(employee.entity_id) == role.role_id]
        if users:
            QMessageBox.critical(
                self, "Delete Role", f"{role.name} is still assigned to: {', '.join(users)}.\n\n"
                "Give them another role first.",
            )
            return
        if QMessageBox.question(self, "Delete Role", f"Delete the {role.name} role?") != QMessageBox.StandardButton.Yes:
            return
        self.config.roles.remove(role)
        self.mark_dirty()
        self.load_roles()

    # ----- employees -----

    def selected_employee_id(self) -> str | None:
        items = self.employee_tree.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if items else None

    def load_employees(self) -> None:
        selected = self.selected_employee_id()
        self.employee_tree.blockSignals(True)
        self.employee_tree.setSortingEnabled(False)
        self.employee_tree.clear()
        for employee in self.employees:
            role = self.config.role(self.config.employee_roles.get(employee.entity_id))
            changes = len(self.config.overrides.get(employee.entity_id, {}))
            item = QTreeWidgetItem([
                employee.name, employee.employee_number or "(none)", role.name if role else "-",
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
        for control in (self.role_combo, *self.override_buttons):
            control.setEnabled(employee_id is not None)
        self.role_combo.blockSignals(True)
        if employee_id is None:
            self.role_combo.setCurrentIndex(-1)
            self.role_combo.blockSignals(False)
            for row in range(self.override_tree.topLevelItemCount()):
                self.override_tree.topLevelItem(row).setText(1, "")
                self.override_tree.topLevelItem(row).setText(2, "")
            return
        role = self.config.role(self.config.employee_roles.get(employee_id))
        self.role_combo.setCurrentText(role.name if role else NO_ROLE)
        self.role_combo.blockSignals(False)
        overrides = self.config.overrides.get(employee_id, {})
        effective = self.config.permissions_for(employee_id) or set()
        for row, (key, _label) in enumerate(self.permissions):
            item = self.override_tree.topLevelItem(row)
            item.setText(1, ROLE_DEFAULT if key not in overrides else (ALLOW if overrides[key] else DENY))
            item.setText(2, "Yes" if key in effective else "-")

    def set_employee_role(self, name: str) -> None:
        employee_id = self.selected_employee_id()
        if employee_id is None or not name:
            return
        role = next((role for role in self.config.roles if role.name == name), None)
        if role is None:
            self.config.employee_roles.pop(employee_id, None)
        else:
            self.config.employee_roles[employee_id] = role.role_id
        self.mark_dirty()
        self.load_employees()

    def set_override(self, setting: str) -> None:
        employee_id = self.selected_employee_id()
        keys = self.selected_keys(self.override_tree)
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
