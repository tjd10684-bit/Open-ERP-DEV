"""Qt Employee Registry backed exclusively by the connected workspace API."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QScrollArea, QSplitter, QTextEdit, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteEmployeeRegistryStore
from employee_registry.folders import ensure_employee_folder
from employee_registry.persistence import EMPLOYMENT_TYPES, PAY_BASES, Employee
from master_front_end.access import Access
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError, current_document_root, list_documents
from qms_common.record_folders import EMPLOYEE, locate_record_folder

from .date_field import DateField
from .document_panel import DocumentFlyout, DocumentList, DocumentSource
from .editing import confirm_discard
from .requests import RequestOwner, api_context
from .side_flyout import TAB_WIDTH
from .toggle_switch import ToggleSwitch
from .widgets import ElidedLabel, hint, set_style_property, tree


def list_employee_files(client: ApiClient, entity_id: str) -> DocumentList:
    """Files stored directly in a saved employee's folder; creates nothing."""
    if not entity_id:
        return DocumentList([], "Save the employee to keep files here.")
    try:
        with api_context(client):
            # The folder is found by its tag, so files stay with the employee after a name change.
            folder = locate_record_folder(current_document_root(), EMPLOYEE, entity_id)
    except (DocumentStoreError, DatabaseError, OSError):
        return DocumentList([], "Set up the document folder (Database > Document Folder...) to keep files.", True)
    files = list_documents(folder, recursive=False) if folder is not None else []
    if files:
        return DocumentList(files, f"{len(files)} file(s) in {folder}")
    return DocumentList([], "No files yet. Drop files here or choose Add Files...")


def employee_folder(client: ApiClient, entity_id: str) -> Path:
    employee = client.employee(entity_id)
    if employee is None:
        raise DocumentStoreError("This employee is no longer in the workspace.")
    with api_context(client):
        return ensure_employee_folder(current_document_root(), employee)


EMPLOYEE_FILES = DocumentSource(
    title="Employee Files", noun="file", add_label="Add Files...", save_first="Save the employee first.",
    listing=list_employee_files, folder=employee_folder,
    remove_question="Permanently delete these stored file copies from this employee?",
    remove_note=(
        "This cannot be undone and affects the shared document folder on all computers. "
        "Original source files are left untouched."
    ),
    misplaced="The selected file is no longer in this employee's folder.",
)

# Spoken names; the boxes show shorter labels ("Cell" under Work or Personal).
_NAMES = {
    "name": "Name", "employee_number": "Employee number", "employment_type": "Employment type",
    "job_title": "Job title", "department": "Department", "hire_date": "Hire date", "end_date": "End date",
    "work_phone": "Work phone", "work_cell_phone": "Work cell", "work_email": "Work email",
    "cell_phone": "Personal cell", "email": "Personal email", "mailing_address": "Mailing address",
    "emergency_contact_name": "Emergency contact", "emergency_contact_relationship": "Emergency contact relationship",
    "emergency_contact_phone": "Emergency contact phone", "pay_rate": "Pay amount", "pay_basis": "Pay basis",
    "notes": "General notes",
}
_CHOICES = {"employment_type": EMPLOYMENT_TYPES, "pay_basis": PAY_BASES}
_DATES = {"hire_date", "end_date"}
_LONG_FIELDS = {"mailing_address": 52, "notes": None}


def _box(title: str) -> tuple[QGroupBox, QGridLayout]:
    box = QGroupBox(title)
    grid = QGridLayout(box)
    grid.setContentsMargins(12, 16, 12, 10)
    grid.setHorizontalSpacing(14)
    grid.setVerticalSpacing(6)
    return box, grid


class EmployeeRegistryPage(RequestOwner, QWidget):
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
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        actions.addWidget(self.refresh_button)
        self.show_inactive = ToggleSwitch("Show inactive")
        self.show_inactive.toggled.connect(self.refresh)
        actions.addWidget(self.show_inactive)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.notice = hint("Pay and employee files are shared with people who can access this workspace.")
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

        self.fields: dict[str, QLineEdit | QTextEdit | QComboBox] = {}
        self._building = True
        body = QWidget()
        form = QVBoxLayout(body)
        form.setContentsMargins(4, 0, 6, 4)
        form.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(12)
        self.title = QLabel()
        self.title.setObjectName("recordTitle")
        # A long name is cut off rather than widening the page.
        self.title.setMinimumWidth(1)
        head.addWidget(self.title)
        self.status_badge = QLabel()
        self.status_badge.setObjectName("statusBadge")
        head.addWidget(self.status_badge)
        self.meta = ElidedLabel()
        head.addWidget(self.meta, 1)
        self.active = ToggleSwitch("Active")
        self.active.setToolTip("Mark inactive instead of deleting to preserve historical references.")
        self.active.toggled.connect(self._mark_dirty)
        head.addWidget(self.active)
        form.addLayout(head)

        employee_box, grid = _box("Employee")
        self._pair(grid, 0, 0, "Name *", "name", span=3)
        for row, pairs in enumerate((
            (("Employee #", "employee_number"), ("Employment type", "employment_type")),
            (("Job title", "job_title"), ("Department", "department")),
            (("Hire date", "hire_date"), ("End date", "end_date")),
        ), start=1):
            for column, (label, key) in zip((0, 2), pairs):
                self._pair(grid, row, column, label, key)
        form.addWidget(employee_box)

        contact_box, grid = _box("Contact")
        for column, text in ((0, "Work (printed on quotes)"), (2, "Personal")):
            heading = QLabel(text)
            heading.setObjectName("sectionTitle")
            grid.addWidget(heading, 0, column, 1, 2)
        for row, pairs in enumerate((
            (("Phone", "work_phone"), ("Cell", "cell_phone")),
            (("Cell", "work_cell_phone"), ("Email", "email")),
            (("Email", "work_email"), ("Mailing address", "mailing_address")),
        ), start=1):
            for column, (label, key) in zip((0, 2), pairs):
                self._pair(grid, row, column, label, key, top=any(name in _LONG_FIELDS for _, name in pairs))
        form.addWidget(contact_box)

        side_by_side = QHBoxLayout()
        side_by_side.setSpacing(10)
        emergency_box, grid = _box("Emergency Contact")
        for row, (label, key) in enumerate((
            ("Name", "emergency_contact_name"), ("Relationship", "emergency_contact_relationship"),
            ("Phone", "emergency_contact_phone"),
        )):
            self._pair(grid, row, 0, label, key)
        side_by_side.addWidget(emergency_box, 1)
        pay_box, grid = _box("Pay (optional)")
        self._pair(grid, 0, 0, "Amount", "pay_rate")
        self._pair(grid, 1, 0, "Basis", "pay_basis")
        grid.addWidget(hint("No payroll calculations are performed."), 2, 0, 1, 2)
        grid.setRowStretch(3, 1)
        side_by_side.addWidget(pay_box, 1)
        form.addLayout(side_by_side)

        notes_box = QGroupBox("Notes")
        notes = QVBoxLayout(notes_box)
        notes.setContentsMargins(12, 16, 12, 10)
        notes.addWidget(self._field("notes"))
        form.addWidget(notes_box, 1)
        for key in ("name", "employee_number", "job_title", "department"):
            self.fields[key].textChanged.connect(self._update_header)
        self.active.toggled.connect(self._update_header)
        self._building = False

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        editor = QWidget()
        editor_layout = QHBoxLayout(editor)
        # Room for the Files tab on the right edge, so it never covers a field.
        editor_layout.setContentsMargins(0, 0, TAB_WIDTH + 2, 0)
        editor_layout.addWidget(scroll)
        self.files = DocumentFlyout(editor, client, EMPLOYEE_FILES, drop_area=body)
        splitter.addWidget(editor)
        splitter.setStretchFactor(1, 1)
        self._use(self.employee)
        self._update_controls()
        self.refresh()

    def _field(self, key: str) -> QLineEdit | QTextEdit | QComboBox:
        if key in _CHOICES:
            field = QComboBox()
            field.addItems(_CHOICES[key])
            field.currentTextChanged.connect(self._mark_dirty)
        elif key in _LONG_FIELDS:
            field = QTextEdit()
            field.setAcceptRichText(False)
            if _LONG_FIELDS[key]:
                field.setMaximumHeight(_LONG_FIELDS[key])
            else:
                field.setMinimumHeight(60)
            # Files dropped on the page belong in the Files drawer, not in the text.
            field.viewport().setAcceptDrops(False)
            field.textChanged.connect(self._mark_dirty)
        else:
            field = DateField() if key in _DATES else QLineEdit()
            field.textChanged.connect(self._mark_dirty)
        field.setAccessibleName(_NAMES[key])
        field.setAcceptDrops(False)
        self.fields[key] = field
        return field

    def _pair(
        self, grid: QGridLayout, row: int, column: int, label: str, key: str, *, span: int = 1, top: bool = False,
    ) -> None:
        """Add a caption and its field; `top` keeps them at the top of a row made taller by a long field."""
        field = self._field(key)
        caption = QLabel(label)
        caption.setBuddy(field)
        if top or key in _LONG_FIELDS:
            # Line the caption up with the field's first line of text.
            caption.setContentsMargins(0, 5, 0, 0)
            grid.addWidget(caption, row, column, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(field, row, column + 1, 1, span, Qt.AlignmentFlag.AlignTop)
        else:
            grid.addWidget(caption, row, column)
            grid.addWidget(field, row, column + 1, 1, span)
        grid.setColumnStretch(column + 1, 1)

    def _update_header(self, *_args) -> None:
        name = self.fields["name"].text().strip()
        self.title.setText(name or "New employee")
        number = self.fields["employee_number"].text().strip()
        parts = (f"#{number}" if number else "", self.fields["job_title"].text().strip(),
                 self.fields["department"].text().strip())
        self.meta.setText(" · ".join(part for part in parts if part))
        active = self.active.isChecked()
        self.status_badge.setText("Active" if active else "Inactive")
        set_style_property(self.status_badge, "active", active)
        self.files.subtitle.setText(name)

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
        for button in (self.new_button, self.save_button, self.open_button, self.refresh_button):
            button.setEnabled(enabled)
        self.show_inactive.setEnabled(enabled)

    def _run(self, action, finished, *, editor=False) -> None:
        if self.store is not None and self.launch(action, finished, self._failed, freeze=editor):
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
        # Only a saved employee has a folder; a new one's files wait for its first Save.
        self.files.set_record(employee.entity_id if employee.updated_at else "", employee.name)
        self._update_header()
        # Loading finishes a request, so the toolbar can be used again.
        self._update_controls()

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

        self.launch(lambda: save_action(False), completed, failed, freeze=True)
        self._update_controls()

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
