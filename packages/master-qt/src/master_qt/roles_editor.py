"""Business roles: the role list and what each role includes, and a checklist for giving roles to someone.

Users & Permissions (this PC's database) and Server Accounts > Edit Roles (a shop server) both use it, so
both offer the same starting templates (``erp_api.access.ROLE_TEMPLATES``) and the same editing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.access import ROLE_TEMPLATES, Role, all_permissions, role_template

from .widgets import hint, tree

CUSTOM_ROLE = "A role made for this shop."
CHANGED_TEMPLATE = "Changed from the template."


def one_line_hint(text: str) -> QLabel:
    label = hint(text)
    label.setWordWrap(False)
    return label


def permission_tree(permissions: list[tuple[str, str]], columns: tuple[tuple[str, str, int], ...],
                    name: str) -> QTreeWidget:
    """One row per permission, in sidebar order; the key is in column 0's UserRole."""
    view = tree(columns)
    view.setAccessibleName(name)
    view.setSortingEnabled(False)
    view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    view.header().setStretchLastSection(False)
    # The labels are long ("Master Schedule - Schedule and Blankets tabs ..."); give them the spare width.
    view.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for key, label in permissions:
        item = QTreeWidgetItem([label] + [""] * (len(columns) - 1))
        item.setData(0, Qt.ItemDataRole.UserRole, key)
        item.setToolTip(0, label)
        for column in range(1, len(columns)):
            item.setTextAlignment(column, Qt.AlignmentFlag.AlignCenter)
        view.addTopLevelItem(item)
    return view


def selected_keys(view: QTreeWidget) -> list[str]:
    return [item.data(0, Qt.ItemDataRole.UserRole) for item in view.selectedItems()]


def role_summary(role: Role) -> str:
    """What a role is for: its template's description, or that it was made for this shop."""
    template = role_template(role.role_id)
    if template is None:
        return CUSTOM_ROLE
    if role.permissions != set(template.permissions):
        return f"{template.description} {CHANGED_TEMPLATE}"
    return template.description


class RoleChecklist(QListWidget):
    """Tick the roles someone has; they get everything any ticked role allows."""

    toggled = Signal()

    def __init__(self, name: str = "Roles") -> None:
        super().__init__()
        self.setAccessibleName(name)
        self._filling = False
        self.itemChanged.connect(self._item_changed)

    def _item_changed(self, _item: QListWidgetItem) -> None:
        if not self._filling:
            self.toggled.emit()

    def fill(self, roles: Iterable[tuple[str, str]], checked: Iterable[str] = ()) -> None:
        """``roles`` are (role id, name) pairs, listed by name."""
        ticked = set(checked)
        self._filling = True
        try:
            self.clear()
            for role_id, name in sorted(roles, key=lambda pair: pair[1].casefold()):
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole, role_id)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if role_id in ticked else Qt.CheckState.Unchecked)
                self.addItem(item)
        finally:
            self._filling = False

    def checked_ids(self) -> list[str]:
        return [self.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.count())
                if self.item(row).checkState() == Qt.CheckState.Checked]

    def set_checked(self, role_ids: Iterable[str]) -> None:
        """Tick exactly these roles, as a person clicking them would (one ``toggled``)."""
        wanted = set(role_ids)
        self._filling = True
        try:
            for row in range(self.count()):
                item = self.item(row)
                item.setCheckState(Qt.CheckState.Checked if item.data(Qt.ItemDataRole.UserRole) in wanted
                                   else Qt.CheckState.Unchecked)
        finally:
            self._filling = False
        self.toggled.emit()


class RolesEditor(QWidget):
    """The role list and what the selected role includes; it edits ``roles`` in place.

    ``holders(role_id)`` names whoever still has a role, so it is never deleted from under them.
    ``changed`` fires after every edit.
    """

    changed = Signal()

    def __init__(self, roles: list[Role], holders: Callable[[str], list[str]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.roles = roles
        self.holders = holders
        self.permissions = all_permissions()
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.role_list = QListWidget()
        self.role_list.setAccessibleName("Roles")
        self.role_list.setMaximumWidth(260)
        self.role_list.currentRowChanged.connect(lambda _row: self.show_role())
        layout.addWidget(self.role_list, 0, 0)
        self.summary = hint()
        self.summary.setMaximumWidth(260)
        layout.addWidget(self.summary, 1, 0)
        buttons = QVBoxLayout()
        for row in ((("Add...", self.add_role), ("From Template...", self.add_from_template)),
                    (("Rename...", self.rename_role), ("Delete", self.delete_role))):
            line = QHBoxLayout()
            for text, action in row:
                line.addWidget(self._button(text, action))
            line.addStretch(1)
            buttons.addLayout(line)
        layout.addLayout(buttons, 2, 0)
        self.role_tree = permission_tree(
            self.permissions, (("permission", "Permission", 380), ("included", "Included", 80)), "Role permissions",
        )
        self.role_tree.itemDoubleClicked.connect(self.toggle_role_permissions)
        layout.addWidget(self.role_tree, 0, 1, 2, 1)
        actions = QHBoxLayout()
        for text, included in (("Include", True), ("Exclude", False)):
            actions.addWidget(self._button(text, lambda value=included: self.set_role_permissions(value)))
        actions.addWidget(one_line_hint("Double-click a row to switch it."))
        actions.addStretch(1)
        layout.addLayout(actions, 2, 1, Qt.AlignmentFlag.AlignTop)
        layout.setColumnStretch(1, 1)
        self.load_roles()

    @staticmethod
    def _button(text: str, action: Callable[[], None]) -> QPushButton:
        control = QPushButton(text)
        control.setAutoDefault(False)
        control.clicked.connect(lambda _checked=False: action())
        return control

    def _changed(self, select: str | None = None) -> None:
        self.load_roles(select)
        self.changed.emit()

    def selected_role(self) -> Role | None:
        row = self.role_list.currentRow()
        return self.roles[row] if 0 <= row < len(self.roles) else None

    def load_roles(self, select: str | None = None) -> None:
        current = self.selected_role()
        select = select or (current.role_id if current else None)
        self.roles.sort(key=lambda role: role.name.casefold())
        self.role_list.blockSignals(True)
        self.role_list.clear()
        self.role_list.addItems([role.name for role in self.roles])
        ids = [role.role_id for role in self.roles]
        self.role_list.setCurrentRow(ids.index(select) if select in ids else (0 if ids else -1))
        self.role_list.blockSignals(False)
        self.show_role()

    def show_role(self) -> None:
        role = self.selected_role()
        self.summary.setText("" if role is None else role_summary(role))
        for row, (key, _label) in enumerate(self.permissions):
            self.role_tree.topLevelItem(row).setText(
                1, "" if role is None else ("Yes" if key in role.permissions else "-"),
            )

    def set_role_permissions(self, included: bool, keys: list[str] | None = None) -> None:
        role = self.selected_role()
        if role is None:
            return
        for key in keys if keys is not None else selected_keys(self.role_tree):
            if included:
                role.permissions.add(key)
            else:
                role.permissions.discard(key)
        self.show_role()
        self.changed.emit()

    def toggle_role_permissions(self, item: QTreeWidgetItem) -> None:
        role = self.selected_role()
        if role is None:
            return
        keys = selected_keys(self.role_tree) or [item.data(0, Qt.ItemDataRole.UserRole)]
        self.set_role_permissions(item.data(0, Qt.ItemDataRole.UserRole) not in role.permissions, keys)

    def ask_role_name(self, title: str, initial: str = "", *, renaming: Role | None = None) -> str | None:
        name, accepted = QInputDialog.getText(self, title, "Role name:", text=initial)
        if not accepted:
            return None
        name = name.strip()
        if not name:
            QMessageBox.critical(self, title, "Enter a role name.")
            return None
        if len(name) > 100:
            QMessageBox.critical(self, title, "Keep role names to 100 characters or fewer.")
            return None
        if any(role.name.casefold() == name.casefold() and role is not renaming for role in self.roles):
            QMessageBox.critical(self, title, f"There is already a role named {name}.")
            return None
        return name

    def add_role(self) -> None:
        name = self.ask_role_name("Add Role")
        if name is None:
            return
        role = Role(name)
        self.roles.append(role)
        self._changed(role.role_id)

    def add_from_template(self) -> None:
        """A new role that starts with a template's permissions; edit it like any other role."""
        names = [template.name for template in ROLE_TEMPLATES]
        choice, accepted = QInputDialog.getItem(self, "Add from Template", "Start from:", names, 0, False)
        if not accepted or choice not in names:
            return
        template = ROLE_TEMPLATES[names.index(choice)]
        name = template.name
        if any(role.name.casefold() == name.casefold() for role in self.roles):
            name = self.ask_role_name("Add from Template", f"{template.name} 2")
            if name is None:
                return
        role = Role(name, set(template.permissions))
        # Keeping the template's id lets the role show the template's description.
        if all(existing.role_id != template.role_id for existing in self.roles):
            role.role_id = template.role_id
        self.roles.append(role)
        self._changed(role.role_id)

    def rename_role(self) -> None:
        role = self.selected_role()
        if role is None:
            return
        name = self.ask_role_name("Rename Role", role.name, renaming=role)
        if name is None:
            return
        role.name = name
        self._changed(role.role_id)

    def delete_role(self) -> None:
        role = self.selected_role()
        if role is None:
            return
        users = self.holders(role.role_id)
        if users:
            QMessageBox.critical(
                self, "Delete Role", f"{role.name} is still assigned to: {', '.join(users)}.\n\n"
                "Take the role away from them first.",
            )
            return
        if QMessageBox.question(self, "Delete Role", f"Delete the {role.name} role?") != QMessageBox.StandardButton.Yes:
            return
        self.roles.remove(role)
        self._changed()
