"""Database > Server Accounts: who can sign in to a server workspace, with which role, and who is signed in now.

For setup administrators. An owner-level administrator (a setup administrator who also has the Admin role)
can also give roles, link employees and reset the passwords of people with a role; the server asks for
their own password each time and records every change in the audit history. Everything else about an
account (creating it, turning it on or off, other password resets) works for any setup administrator.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QTabWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from employee_registry.persistence import Employee
from erp_api.client import AccountSummary, ApiClient, ApiError, AuthAuditEntry, UserSessionSummary
from erp_api.connection_code import ConnectionCheckFailed, ConnectionCode, connection_code_for

from .connection_code_dialog import ShareConnectionCodeDialog
from .editing import ValidatedDialog, add_buttons
from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import hint, set_notice, tree

TITLE = "Server Accounts"
MIN_PASSWORD = 12
ROLES: dict[str | None, str] = {None: "No role", "shop_floor": "Shop Floor", "office": "Office", "admin": "Admin"}
ROLE_HELP = (
    "Shop Floor: production screens without prices, costs or contact details. Office: business screens "
    "without Administration. Admin: all business screens and Administration. No role: only setup "
    "administrators can sign in, for IT & Systems only."
)
OWNER_ONLY = "Only a setup administrator who also has the Admin role can do this."
INTRO = (
    "Accounts sign in to this server with a username and password. A setup administrator can make backups, "
    "change server settings and manage accounts; a role decides which business screens someone can use."
)
ACTIONS = {
    "account.create": "Created account", "account.create_first_admin": "Created the first administrator",
    "account.enable": "Turned account on", "account.disable": "Turned account off",
    "account.reset_password": "Reset password", "account.recover_admin": "Recovered administrator",
    "account.role.shop_floor": "Role: Shop Floor", "account.role.office": "Role: Office",
    "account.role.admin": "Role: Admin", "account.role.none": "Removed role",
    "account.employee.link": "Linked to employee", "account.employee.unlink": "Removed employee link",
    "session.revoke": "Signed out a session",
    "setup.backup_retry.request": "Requested a backup retry",
    "setup.newer_client.skip": "Skipped newer desktop version",
}


def message(error: Exception) -> str:
    """The server's own explanation when it gives one."""
    # A connection check explains itself; its 401 means an older server, not an ended session.
    if isinstance(error, ApiError) and not isinstance(error, ConnectionCheckFailed):
        if error.status == 401:
            return "Your server session ended. Sign in again."
        if isinstance(error.detail, str) and error.detail:
            return error.detail
        if isinstance(error.detail, dict) and isinstance(error.detail.get("message"), str):
            return error.detail["message"]
    return str(error)


def when(value: str) -> str:
    """A server UTC time as this PC's local time."""
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def employee_label(employee: Employee) -> str:
    return f"{employee.name} (#{employee.employee_number})" if employee.employee_number else employee.name


def password_field(name: str) -> QLineEdit:
    field = QLineEdit()
    field.setEchoMode(QLineEdit.EchoMode.Password)
    field.setAccessibleName(name)
    return field


def checked_password(password: QLineEdit, again: QLineEdit) -> str:
    value = password.text()
    if len(value) < MIN_PASSWORD:
        raise ValueError(f"Passwords need at least {MIN_PASSWORD} characters.")
    if value != again.text():
        raise ValueError("The two passwords don't match.")
    return value


def own_password(field: QLineEdit) -> str:
    if not field.text():
        raise ValueError("Enter your own password to confirm this change.")
    return field.text()


def role_combo(selected: str | None = None) -> QComboBox:
    combo = QComboBox()
    combo.setAccessibleName("Role")
    for key, label in ROLES.items():
        combo.addItem(label, key)
    combo.setCurrentIndex(max(0, combo.findData(selected)))
    return combo


def employee_combo(employees: list[Employee], selected: str | None = None) -> QComboBox:
    combo = QComboBox()
    combo.setAccessibleName("Employee")
    combo.addItem("No employee", None)
    for employee in sorted(employees, key=lambda item: item.name.casefold()):
        combo.addItem(employee_label(employee), employee.entity_id)
    combo.setCurrentIndex(max(0, combo.findData(selected)))
    return combo


class NewAccountDialog(ValidatedDialog):
    """Username and password; owner-level administrators can also give a role and link an employee."""

    def __init__(self, parent: QWidget, *, owner: bool, employees: list[Employee]) -> None:
        super().__init__(parent, "New Server Account", min_width=460)
        form = QFormLayout(self)
        self.username = QLineEdit()
        self.username.setAccessibleName("Username")
        form.addRow("Username", self.username)
        self.password = password_field("Password")
        self.again = password_field("Password again")
        form.addRow("Password", self.password)
        form.addRow("Password again", self.again)
        form.addRow(hint(f"At least {MIN_PASSWORD} characters. Give it to the person yourself."))
        self.setup_admin = ToggleSwitch("Setup administrator (backups, server settings, accounts)")
        form.addRow(self.setup_admin)
        self.owner = owner
        if owner:
            self.role = role_combo()
            form.addRow("Role", self.role)
            form.addRow(hint(ROLE_HELP))
            self.employee = employee_combo(employees)
            form.addRow("Employee", self.employee)
            form.addRow(hint("Time Tracker shows a person only their own linked employee's time."))
            self.confirm = password_field("Your password")
            form.addRow("Your password", self.confirm)
            form.addRow(hint("Needed only when you give a role."))
        else:
            form.addRow(hint("Ask a setup administrator who also has the Admin role to give this account a role."))
        form.addRow(self.error)
        add_buttons(self, form)

    def value(self) -> dict:
        username = self.username.text().strip()
        if not username or any(character.isspace() for character in username):
            raise ValueError("Enter a username without spaces.")
        details = {"username": username, "password": checked_password(self.password, self.again),
                   "is_admin": self.setup_admin.isChecked(), "role": None, "employee_id": None,
                   "confirm_password": None}
        if self.owner:
            details["role"] = self.role.currentData()
            details["employee_id"] = self.employee.currentData()
            if details["role"] is not None:
                details["confirm_password"] = own_password(self.confirm)
        return details


class ResetPasswordDialog(ValidatedDialog):
    def __init__(self, parent: QWidget, account: AccountSummary) -> None:
        super().__init__(parent, "Reset Password", min_width=440)
        self.needs_confirm = account.role is not None
        form = QFormLayout(self)
        form.addRow(hint(f"New password for {account.username}. They are signed out everywhere."))
        self.password = password_field("New password")
        self.again = password_field("New password again")
        form.addRow("New password", self.password)
        form.addRow("Again", self.again)
        if self.needs_confirm:
            self.confirm = password_field("Your password")
            form.addRow("Your password", self.confirm)
            form.addRow(hint(f"{account.username} has the {ROLES[account.role]} role, so confirm with your own password."))
        form.addRow(self.error)
        add_buttons(self, form)

    def value(self) -> tuple[str, str | None]:
        password = checked_password(self.password, self.again)
        return password, own_password(self.confirm) if self.needs_confirm else None


class RoleDialog(ValidatedDialog):
    """Giving a role also sets a fresh password, so whoever created the account can't keep using it."""

    def __init__(self, parent: QWidget, account: AccountSummary) -> None:
        super().__init__(parent, "Change Role", min_width=480)
        form = QFormLayout(self)
        form.addRow(hint(f"{account.username} now has: {ROLES[account.role]}."))
        self.role = role_combo(account.role)
        form.addRow("New role", self.role)
        form.addRow(hint(ROLE_HELP))
        self.password = password_field("New password for this person")
        self.again = password_field("New password again")
        form.addRow("Their new password", self.password)
        form.addRow("Again", self.again)
        form.addRow(hint(
            "Giving a role also sets a new password, so only the person you give it to can use the account. "
            "They are signed out everywhere."
        ))
        self.confirm = password_field("Your password")
        form.addRow("Your password", self.confirm)
        form.addRow(self.error)
        add_buttons(self, form)
        self.role.currentIndexChanged.connect(self._role_changed)
        self._role_changed()

    def _role_changed(self, _index: int = 0) -> None:
        giving = self.role.currentData() is not None
        for field in (self.password, self.again):
            field.setEnabled(giving)

    def value(self) -> tuple[str | None, str | None, str]:
        role = self.role.currentData()
        password = checked_password(self.password, self.again) if role is not None else None
        return role, password, own_password(self.confirm)


class EmployeeDialog(ValidatedDialog):
    def __init__(self, parent: QWidget, account: AccountSummary, employees: list[Employee]) -> None:
        super().__init__(parent, "Link Employee", min_width=440)
        form = QFormLayout(self)
        form.addRow(hint(
            f"Which employee is {account.username}? Time Tracker shows them only that employee's time. "
            "They sign in again to pick up the change."
        ))
        self.employee = employee_combo(employees, account.employee_id)
        form.addRow("Employee", self.employee)
        self.confirm = password_field("Your password")
        form.addRow("Your password", self.confirm)
        form.addRow(self.error)
        add_buttons(self, form)

    def value(self) -> tuple[str | None, str]:
        return self.employee.currentData(), own_password(self.confirm)


class ServerAccountsDialog(RequestOwner, QDialog):
    """Accounts, signed-in sessions and the account audit history of the connected server.

    ``account_id`` is the signed-in account; ``owner`` says it may give roles and link employees.
    """

    def __init__(self, parent: QWidget | None, client: ApiClient, *, account_id: str, owner: bool) -> None:
        super().__init__(parent)
        self.client = client
        self.account_id = account_id
        self.owner = owner
        self.accounts: list[AccountSummary] = []
        self.sessions: list[UserSessionSummary] = []
        self.employees: list[Employee] = []
        self.setWindowTitle(TITLE)
        self.resize(900, 540)
        self.setMinimumSize(760, 440)
        layout = QVBoxLayout(self)
        layout.addWidget(hint(INTRO))
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_accounts(), "Accounts")
        self.tabs.addTab(self._build_sessions(), "Signed In Now")
        self.tabs.addTab(self._build_history(), "History")
        layout.addWidget(self.tabs, 1)
        self.status = hint()
        layout.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    # ----- layout -----

    def _button(self, row: QHBoxLayout, text: str, slot: Callable[[], None], tip: str) -> QPushButton:
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.setToolTip(tip)
        button.setProperty("defaultTip", tip)
        button.clicked.connect(lambda _checked=False: slot())
        row.addWidget(button)
        return button

    def _build_accounts(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.account_list = tree((
            ("username", "Username", 150), ("setup", "Setup admin", 90), ("role", "Role", 100),
            ("employee", "Employee", 190), ("status", "Status", 70),
        ))
        self.account_list.setAccessibleName("Server accounts")
        self.account_list.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.account_list, 1)
        if not self.owner:
            layout.addWidget(hint(OWNER_ONLY.replace("do this", "give roles, link employees or reset a role holder's password")))
        row = QHBoxLayout()
        self.new_button = self._button(row, "New Account...", self.new_account, "Create a sign-in for someone.")
        self.reset_button = self._button(row, "Reset Password...", self.reset_password,
                                         "Set a new password; they are signed out everywhere.")
        self.active_button = self._button(row, "Turn Off", self.toggle_active,
                                          "Turn an account off (it can't sign in) or back on.")
        self.role_button = self._button(row, "Change Role...", self.change_role, "Give, change or remove a role.")
        self.employee_button = self._button(row, "Link Employee...", self.link_employee,
                                            "Choose which employee this account is.")
        row.addStretch(1)
        self.code_button = self._button(row, "Connection Code...", self.show_connection_code,
                                        "The code a new PC uses to find this server and recognize its certificate.")
        self._button(row, "Refresh", self.refresh, "Load the accounts again.")
        layout.addLayout(row)
        return page

    def _build_sessions(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(hint("Everyone signed in to this server right now. Signing someone out ends that sign-in only."))
        self.session_list = tree((
            ("username", "Username", 150), ("started", "Signed in", 140), ("expires", "Ends", 140),
            ("current", "", 120),
        ))
        self.session_list.setAccessibleName("Signed-in sessions")
        self.session_list.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.session_list, 1)
        row = QHBoxLayout()
        self.revoke_button = self._button(row, "Sign Out Selected...", self.revoke_session,
                                          "End that sign-in now; they can sign in again.")
        row.addStretch(1)
        self._button(row, "Refresh", self.refresh, "Load the list again.")
        layout.addLayout(row)
        return page

    def _build_history(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(hint("The latest 100 account, session and server changes, newest first."))
        self.history_list = tree((
            ("when", "When", 130), ("who", "Who", 120), ("what", "What", 220), ("target", "Account or record", 250),
        ))
        self.history_list.setAccessibleName("Account history")
        self.history_list.setSortingEnabled(False)
        layout.addWidget(self.history_list, 1)
        return page

    # ----- loading -----

    def _run(self, action: Callable[[], object], done: Callable[[object], None], working: str) -> None:
        if self.launch(action, done, self._failed):
            set_notice(self.status, working)
            self._update_buttons()

    def _failed(self, error: Exception) -> None:
        set_notice(self.status, message(error), warning=True)
        self._update_buttons()

    def refresh(self) -> None:
        client, owner = self.client, self.owner

        def load() -> tuple:
            employees = client.employees() if owner else []
            return client.user_accounts(), client.user_sessions(), client.auth_audit_history(), employees

        self._run(load, self._loaded, "Loading accounts...")

    def _loaded(self, loaded: tuple) -> None:
        self.accounts, self.sessions, history, self.employees = loaded
        self._fill_accounts()
        self._fill_sessions()
        self._fill_history(history)
        set_notice(self.status, f"{len(self.accounts)} accounts, {len(self.sessions)} signed in now.")
        self._update_buttons()

    def _fill_accounts(self) -> None:
        selected = self.selected_account()
        self.account_list.clear()
        for account in self.accounts:
            employee = account.employee_name or ("(employee removed)" if account.employee_id else "")
            if account.employee_name and account.employee_number:
                employee += f" (#{account.employee_number})"
            username = account.username + (" (you)" if account.account_id == self.account_id else "")
            item = QTreeWidgetItem([
                username, "Yes" if account.is_admin else "", ROLES[account.role], employee,
                "On" if account.active else "Off",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, account.account_id)
            self.account_list.addTopLevelItem(item)
            if selected is not None and account.account_id == selected.account_id:
                self.account_list.setCurrentItem(item)
        self.account_list.sortItems(0, Qt.SortOrder.AscendingOrder)

    def _fill_sessions(self) -> None:
        self.session_list.clear()
        for item in self.sessions:
            row = QTreeWidgetItem([item.username, when(item.created_at), when(item.expires_at),
                                   "This window" if item.is_current else ""])
            row.setData(0, Qt.ItemDataRole.UserRole, item.session_id)
            self.session_list.addTopLevelItem(row)

    def _fill_history(self, history: list[AuthAuditEntry]) -> None:
        names = {account.account_id: account.username for account in self.accounts}
        names.update({item.session_id: f"{item.username}'s sign-in" for item in self.sessions})
        self.history_list.clear()
        for entry in history:
            who = "Server PC" if entry.actor_id is None else entry.actor_name
            self.history_list.addTopLevelItem(QTreeWidgetItem([
                when(entry.occurred_at), who, ACTIONS.get(entry.action, entry.action),
                names.get(entry.target_id, entry.target_id),
            ]))

    # ----- selection -----

    def selected_account(self) -> AccountSummary | None:
        item = self.account_list.currentItem() if hasattr(self, "account_list") else None
        if item is None or not item.isSelected():
            return None
        key = item.data(0, Qt.ItemDataRole.UserRole)
        return next((account for account in self.accounts if account.account_id == key), None)

    def selected_session(self) -> UserSessionSummary | None:
        item = self.session_list.currentItem()
        if item is None or not item.isSelected():
            return None
        key = item.data(0, Qt.ItemDataRole.UserRole)
        return next((session for session in self.sessions if session.session_id == key), None)

    def _update_buttons(self) -> None:
        idle = not self.busy
        account = self.selected_account()
        own = account is not None and account.account_id == self.account_id
        other = account is not None and not own
        self.new_button.setEnabled(idle)
        self.code_button.setEnabled(idle)
        self.active_button.setText("Turn On" if account is not None and not account.active else "Turn Off")
        self.active_button.setEnabled(idle and other)
        self.reset_button.setEnabled(idle and other and (account.role is None or self.owner))
        self.role_button.setEnabled(idle and other and self.owner)
        self.employee_button.setEnabled(idle and account is not None and self.owner)
        session = self.selected_session()
        self.revoke_button.setEnabled(idle and session is not None and not session.is_current)
        # Say why a button is greyed out for this selection, or else what it does.
        own_tip = "Change your own account on the server PC (python -m erp_api.auth_admin)."
        role_holder = account is not None and account.role is not None and not self.owner
        reasons = {
            self.reset_button: own_tip if own else OWNER_ONLY if role_holder else "",
            self.active_button: own_tip if own else "",
            self.role_button: OWNER_ONLY if not self.owner else own_tip if own else "",
            self.employee_button: OWNER_ONLY if not self.owner else "",
            self.revoke_button: "Use Sign Out in the main window for this sign-in."
            if session is not None and session.is_current else "",
        }
        for button, reason in reasons.items():
            button.setToolTip(reason or button.property("defaultTip"))

    # ----- changes -----

    def show_connection_code(self) -> None:
        client = self.client

        def show(code: ConnectionCode) -> None:
            set_notice(self.status, "Connection code checked. It works for every new PC.")
            self._update_buttons()
            dialog = ShareConnectionCodeDialog(self, code)
            dialog.exec()
            dialog.deleteLater()

        # Checked the way a new PC will check it, so a code that fails here is never sent out.
        self._run(lambda: connection_code_for(client), show, "Making and checking the connection code...")

    def _change(self, action: Callable[[], str | None], done_text: str, working: str) -> None:
        """Run ``action``, then reload everything. A text it returns is shown as a warning instead of ``done_text``."""
        client, owner = self.client, self.owner

        def change_and_reload() -> tuple:
            warning = action()
            employees = client.employees() if owner else []
            return warning, (client.user_accounts(), client.user_sessions(), client.auth_audit_history(), employees)

        def done(result: tuple) -> None:
            warning, loaded = result
            self._loaded(loaded)
            set_notice(self.status, warning or done_text, warning=bool(warning))

        self._run(change_and_reload, done, working)

    def new_account(self) -> None:
        dialog = NewAccountDialog(self, owner=self.owner, employees=self.employees)
        if not dialog.exec():
            return
        details = dialog.result
        client = self.client

        def create() -> str | None:
            account = client.create_user_account(details["username"], details["password"], is_admin=details["is_admin"],
                                                 employee_id=details["employee_id"])
            if details["role"] is None:
                return None
            try:
                client.set_user_role(account.account_id, details["role"], password=details["password"],
                                     confirm_password=details["confirm_password"])
            except ApiError as error:
                # The account exists; say so instead of reporting the whole thing as failed.
                return (f"{account.username} was created without a role: {message(error)} "
                        "Select it and choose Change Role... to try again.")
            return None

        role = ROLES[details["role"]]
        self._change(create, f"Created {details['username']}" + (f" with the {role} role." if details["role"] else "."),
                     "Creating the account...")

    def reset_password(self) -> None:
        account = self.selected_account()
        if account is None:
            return
        dialog = ResetPasswordDialog(self, account)
        if not dialog.exec():
            return
        password, confirm = dialog.result
        self._change(lambda: self.client.reset_user_password(account.account_id, password, confirm_password=confirm),
                     f"New password set for {account.username}. Give it to them yourself.", "Resetting the password...")

    def toggle_active(self) -> None:
        account = self.selected_account()
        if account is None:
            return
        verb = "Turn off" if account.active else "Turn on"
        detail = (" They are signed out everywhere and can't sign in until it is turned back on."
                  if account.active else " They can sign in again.")
        if QMessageBox.question(
            self, TITLE, f"{verb} {account.username}?{detail}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self._change(lambda: self.client.set_user_active(account.account_id, not account.active),
                     f"{account.username} is turned {'off' if account.active else 'on'}.", "Saving...")

    def change_role(self) -> None:
        account = self.selected_account()
        if account is None:
            return
        dialog = RoleDialog(self, account)
        if not dialog.exec():
            return
        role, password, confirm = dialog.result
        self._change(
            lambda: self.client.set_user_role(account.account_id, role, password=password, confirm_password=confirm),
            f"{account.username} now has: {ROLES[role]}." + (" Give them their new password." if role else ""),
            "Saving the role...",
        )

    def link_employee(self) -> None:
        account = self.selected_account()
        if account is None:
            return
        dialog = EmployeeDialog(self, account, self.employees)
        if not dialog.exec():
            return
        employee_id, confirm = dialog.result
        own = account.account_id == self.account_id

        def link() -> None:
            self.client.set_user_employee(account.account_id, employee_id, confirm_password=confirm)

        self._change(
            link, f"Saved {account.username}'s employee link." + (" Sign in again to use it." if own else ""),
            "Saving the employee link...",
        )

    def revoke_session(self) -> None:
        session = self.selected_session()
        if session is None or session.is_current:
            return
        if QMessageBox.question(
            self, TITLE, f"Sign out {session.username} now? Unsaved work on their PC may be lost.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self._change(lambda: self.client.revoke_user_session(session.session_id),
                     f"Signed out {session.username}.", "Signing out...")

    def reject(self) -> None:
        if not self.busy:
            super().reject()
