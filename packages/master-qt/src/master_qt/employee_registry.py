"""Qt Employee Registry backed exclusively by the connected workspace API."""

from __future__ import annotations

from dataclasses import asdict

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QSplitter, QTextEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteEmployeeRegistryStore
from employee_registry.persistence import EMPLOYMENT_TYPES, PAY_BASES, Employee
from master_front_end.access import Access
from qms_common.document_store import sanitize_component

from .editing import confirm_discard, run_editor_request
from .requests import Request
from .widgets import hint, tree


_TEXT_FIELDS = {
    "name": "Name *", "employee_number": "Employee #", "job_title": "Job title",
    "department": "Department", "cell_phone": "Personal cell", "email": "Personal email",
    "mailing_address": "Mailing address", "work_phone": "Work phone",
    "work_cell_phone": "Work cell (printed on quotes)", "work_email": "Work email (printed on quotes)",
    "hire_date": "Hire date (YYYY-MM-DD)", "end_date": "End date (YYYY-MM-DD)",
    "emergency_contact_name": "Emergency contact", "emergency_contact_relationship": "Relationship",
    "emergency_contact_phone": "Emergency phone", "pay_rate": "Pay amount (optional)",
}
_LONG_FIELDS = {"mailing_address", "notes"}


class EmployeeRegistryPage(QWidget):
    """Employee profiles, drafts, stale-edit recovery and API-workspace document folders."""

    session_key = "employee_registry.employee"
    session_module_id = "employee_registry"

    def __init__(
        self, client: ApiClient | None, access: Access | None = None, *, store=None,
    ) -> None:
        super().__init__()
        self.client = client
        self.access = access
        self.store = store if store is not None else (RemoteEmployeeRegistryStore(client) if client else None)
        self.employee = Employee()
        self.request: Request | None = None
        self.dirty = False
        self._building = False
        layout = QVBoxLayout(self)
        actions = QHBoxLayout()
        self.new_button = QPushButton("New Employee")
        self.new_button.clicked.connect(self.new_employee)
        actions.addWidget(self.new_button)
        self.save_button = QPushButton("Save")
        self.save_button.clicked.connect(self.save)
        actions.addWidget(self.save_button)
        self.open_button = QPushButton("Open Selected")
        self.open_button.clicked.connect(self.open_selected)
        actions.addWidget(self.open_button)
        self.documents_button = QPushButton("Documents...")
        self.documents_button.clicked.connect(self.open_documents)
        actions.addWidget(self.documents_button)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        actions.addWidget(self.refresh_button)
        self.show_inactive = QCheckBox("Show inactive")
        self.show_inactive.toggled.connect(self.refresh)
        actions.addWidget(self.show_inactive)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.notice = hint("Pay and employee documents are shared with people who can access this workspace.")
        layout.addWidget(self.notice)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(splitter, 1)
        self.records = tree((
            ("employee_number", "Employee #", 100), ("name", "Employee", 160),
            ("job_title", "Job title", 130), ("department", "Department", 120),
            ("work_email", "Work email", 180), ("status", "Status", 80),
        ))
        self.records.itemDoubleClicked.connect(lambda *_: self.open_selected())
        splitter.addWidget(self.records)
        editor = QWidget()
        form = QFormLayout(editor)
        self.fields: dict[str, QLineEdit | QTextEdit | QComboBox] = {}
        self._building = True
        for key, label in _TEXT_FIELDS.items():
            if key in _LONG_FIELDS:
                field = QTextEdit()
                field.setMaximumHeight(78)
                field.textChanged.connect(self._mark_dirty)
            else:
                field = QLineEdit()
                field.textChanged.connect(self._mark_dirty)
            self.fields[key] = field
            form.addRow(label, field)
        for key, label, values in (
            ("employment_type", "Employment type", EMPLOYMENT_TYPES),
            ("pay_basis", "Pay basis", PAY_BASES),
        ):
            field = QComboBox()
            field.addItems(values)
            field.currentTextChanged.connect(self._mark_dirty)
            self.fields[key] = field
            form.addRow(label, field)
        self.fields["notes"] = QTextEdit()
        self.fields["notes"].textChanged.connect(self._mark_dirty)
        form.addRow("General notes", self.fields["notes"])
        self.active = QCheckBox("Active")
        self.active.toggled.connect(self._mark_dirty)
        form.addRow("", self.active)
        form.addRow(hint(
            "Mark inactive instead of deleting to preserve historical references. Pay amounts are "
            "optional; no payroll calculations are performed."
        ))
        self._building = False
        splitter.addWidget(editor)
        splitter.setStretchFactor(1, 1)
        self._use(self.employee)
        self._update_controls()
        self.refresh()

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def _value(self, key: str) -> str:
        field = self.fields[key]
        return field.toPlainText() if isinstance(field, QTextEdit) else field.currentText() if isinstance(
            field, QComboBox
        ) else field.text()

    def _set_value(self, key: str, value: str) -> None:
        field = self.fields[key]
        if isinstance(field, QTextEdit):
            field.setPlainText(value)
        elif isinstance(field, QComboBox):
            field.setCurrentText(value)
        else:
            field.setText(value)

    def _snapshot(self) -> dict:
        return {key: self._value(key) for key in self.fields} | {"active": self.active.isChecked()}

    def _mark_dirty(self, *_args) -> None:
        if not self._building:
            self.dirty = True
            self.notice.setText("Unsaved changes.")

    def _update_controls(self) -> None:
        enabled = self.store is not None and not self.busy
        for button in (
            self.new_button, self.save_button, self.open_button, self.documents_button, self.refresh_button,
        ):
            button.setEnabled(enabled)
        self.show_inactive.setEnabled(enabled)

    def _run(self, action, finished, *, editor=False) -> None:
        if self.store is None or self.busy:
            return
        if editor:
            self.request = run_editor_request(self, action, finished, self._failed)
        else:
            self.request = Request(self, action, finished, self._failed)
        self._update_controls()

    def _failed(self, error: Exception) -> None:
        self.notice.setText(str(error))
        self._update_controls()

    def refresh(self, *_args) -> None:
        if self.store is None or self.busy:
            return

        def loaded(employees) -> None:
            self.records.clear()
            for employee in employees:
                row = QTreeWidgetItem([
                    employee.employee_number, employee.name, employee.job_title, employee.department,
                    employee.work_email, "Active" if employee.active else "Inactive",
                ])
                row.setData(0, Qt.ItemDataRole.UserRole, employee.entity_id)
                self.records.addTopLevelItem(row)
            self.records.sortItems(1, Qt.SortOrder.AscendingOrder)
            self.notice.setText(f"{len(employees)} employee record(s).")
            self._update_controls()

        self._run(lambda: self.store.list_employees(include_inactive=self.show_inactive.isChecked()), loaded)

    def _use(self, employee: Employee) -> None:
        self.employee = employee
        self._building = True
        values = asdict(employee)
        for key in self.fields:
            self._set_value(key, str(values.get(key, "")))
        self.active.setChecked(employee.active)
        self._building = False
        self.dirty = False
        self._saved_snapshot = self._snapshot()
        self.notice.setText(employee.name or "New employee.")

    def _confirm_discard(self) -> bool:
        return not self.dirty or confirm_discard(self, "Unsaved Employee")

    def new_employee(self) -> None:
        if self._confirm_discard():
            self._use(Employee())

    def open_selected(self) -> None:
        row = self.records.currentItem()
        if row is None:
            self.notice.setText("Select an employee first.")
            return
        if not self._confirm_discard():
            return
        identity = row.data(0, Qt.ItemDataRole.UserRole)

        def loaded(employee) -> None:
            if employee is None:
                self.notice.setText("This employee no longer exists. Refresh the list.")
            else:
                self._use(employee)

        self._run(lambda: self.store.load(identity), loaded)

    def _employee_from_form(self) -> Employee:
        values = self._snapshot()
        return Employee(
            entity_id=self.employee.entity_id, updated_at=self.employee.updated_at, **values,
        )

    def save(self) -> None:
        if self.store is None or self.busy:
            return
        employee = self._employee_from_form()

        def saved(_result=None) -> None:
            self._use(employee)
            self.refresh()

        def save_action(overwrite=False):
            return self.store.save(employee, overwrite=overwrite)

        def completed(_result) -> None:
            saved()

        def failed(error: Exception) -> None:
            self.setEnabled(True)
            from qms_common.database import StaleRecordError

            if isinstance(error, StaleRecordError):
                box = QMessageBox(self)
                box.setWindowTitle("Save Employee")
                box.setText(
                    f"{error}\n\nYes - save yours and replace their changes.\n"
                    "No - discard your edits and load their version.\nCancel - keep editing."
                )
                replace = box.addButton("Replace", QMessageBox.ButtonRole.YesRole)
                reload_button = box.addButton("Load Their Version", QMessageBox.ButtonRole.NoRole)
                box.addButton(QMessageBox.StandardButton.Cancel)
                box.exec()
                if box.clickedButton() is replace:
                    self._run(lambda: save_action(True), completed, editor=True)
                elif box.clickedButton() is reload_button:
                    self._run(lambda: self.store.load(employee.entity_id), lambda latest: (
                        self._use(latest) if latest is not None else self._failed(
                            ValueError("This employee no longer exists. Refresh the list.")
                        )
                    ))
                return
            self.notice.setText(str(error))
            self._update_controls()

        self.request = run_editor_request(self, lambda: save_action(False), completed, failed)
        self._update_controls()

    def open_documents(self) -> None:
        if self.client is None or self.store is None:
            self.notice.setText("Connect to a workspace to open employee documents.")
            return
        if not self.employee.entity_id or not self.employee.name.strip():
            self.notice.setText("Save the employee before opening documents.")
            return

        identity = self.employee.entity_id

        def locate_folder():
            saved = self.store.load(identity)
            if saved is None:
                raise ValueError("This employee is no longer in the workspace.")
            return saved, self.client.document_root()

        def open_folder(result) -> None:
            from pathlib import Path
            from PySide6.QtGui import QDesktopServices
            from PySide6.QtCore import QUrl

            saved, root = result
            folder = Path(root) / "500 EMPLOYEES" / (
                f"{sanitize_component(saved.name)} - {saved.entity_id}"
            )
            folder.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                self.notice.setText(f"Could not open {folder}.")
            else:
                self.notice.setText("Employee documents folder opened.")

        self._run(locate_folder, open_folder)

    def has_unsaved_changes(self) -> bool:
        return self.dirty or self._snapshot() != self._saved_snapshot

    def confirm_close(self) -> bool:
        return not self.busy and self._confirm_discard()

    def session_title(self) -> str:
        return f"Employee - {self.fields['name'].text().strip() or 'new employee'}"

    def session_save(self) -> None:
        self.save()

    def session_draft(self) -> dict:
        return {"entity_id": self.employee.entity_id, "updated_at": self.employee.updated_at,
                "fields": self._snapshot()}

    def session_restore(self, draft: dict) -> None:
        self._use(Employee(entity_id=draft["entity_id"], updated_at=str(draft.get("updated_at", ""))))
        self._building = True
        for key, value in draft.get("fields", {}).items():
            if key in self.fields:
                self._set_value(key, str(value))
        self.active.setChecked(bool(draft.get("fields", {}).get("active", True)))
        self._building = False
        self.dirty = True
        self.notice.setText("Restored unsaved employee draft.")
