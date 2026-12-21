"""Qt Time Tracker: a Sunday-first month calendar with weekly totals and Clock-style manual time entry."""

from __future__ import annotations

import calendar
from dataclasses import asdict, replace
from datetime import date, datetime

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QComboBox, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSplitter,
    QTabWidget, QTextEdit, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from employee_registry.persistence import Employee
from erp_api.client import ApiClient, RemoteEmployeeStore, RemoteSessionStore
from master_front_end.access import Access
from time_tracker.persistence import WorkSession, daily_minutes, hours_text, parse_timestamp, validate_session

from .requests import RequestOwner
from .date_field import DateField
from .time_widgets import MonthGrid, TimePicker, week_text
from .widgets import bold, hint, tree

WEEK_HINT = (
    "Weekly totals: Sunday-Saturday, including adjacent-month days. Week 1 is the week containing "
    "January 1. Overnight hours count on the actual days worked."
)
YEAR_LIMIT = "Calendar supports years 2 through 9998."


class TimeTrackerPage(RequestOwner, QWidget):
    """Monthly work calendar and manual session editor; non-admin access is own-employee only."""

    session_key = "time_tracker.session"
    session_module_id = "time_tracker"

    def __init__(
        self, client: ApiClient | None, access: Access | None = None, *,
        employee_id: str = "", employee_store=None, session_store=None,
    ) -> None:
        super().__init__()
        self.client = client
        self.access = access
        self.locked_employee_id = access.own_time_only if access is not None else employee_id
        self.employee_store = employee_store if employee_store is not None else (
            RemoteEmployeeStore(client) if client else None
        )
        self.session_store = session_store if session_store is not None else (
            RemoteSessionStore(client) if client else None
        )
        self.employee_id = self.locked_employee_id
        self.employees: dict[str, Employee] = {}
        self.selected_day = date.today()
        self.sessions: list[WorkSession] = []
        self.totals: dict[date, int] = {}
        self.weeks: list[list[date]] = []
        self.loaded_key: tuple[str, int, int] | None = None
        self.current = WorkSession(employee_id=self.employee_id)
        self._baseline: WorkSession | None = None
        self._reload_pending = False
        self._building = False
        self._saved_snapshot: dict = {}

        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(QLabel("Employee"))
        self.employee_box = QComboBox()
        self.employee_box.currentIndexChanged.connect(self._change_employee)
        header.addWidget(self.employee_box)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh_employees)
        header.addWidget(self.refresh_button)
        self.status = hint()
        header.addWidget(self.status, 1)
        layout.addLayout(header)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        calendar_tab = QWidget()
        calendar_layout = QVBoxLayout(calendar_tab)
        nav = QHBoxLayout()
        self.previous_button = QPushButton("<")
        self.previous_button.setAccessibleName("Previous month")
        self.previous_button.setFixedWidth(40)
        self.previous_button.clicked.connect(lambda: self._move_month(-1))
        self.month_label = bold(QLabel(), 14)
        self.month_label.setObjectName("calendarMonth")
        self.month_label.setMinimumWidth(170)
        self.month_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.next_button = QPushButton(">")
        self.next_button.setAccessibleName("Next month")
        self.next_button.setFixedWidth(40)
        self.next_button.clicked.connect(lambda: self._move_month(1))
        self.today_button = QPushButton("Today")
        self.today_button.clicked.connect(lambda: self._select_day(date.today()))
        self.month_total = QLabel()
        for widget in (self.previous_button, self.month_label, self.next_button, self.today_button):
            nav.addWidget(widget)
        nav.addStretch(1)
        nav.addWidget(self.month_total)
        calendar_layout.addLayout(nav)
        self.grid = MonthGrid()
        self.grid.day_requested.connect(self._select_day)
        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 6, 0, 0)
        self.day_total = bold(QLabel())
        lower_layout.addWidget(self.day_total)
        session_actions = QHBoxLayout()
        self.new_button = QPushButton("New Session")
        self.new_button.clicked.connect(self.new_session)
        self.open_button = QPushButton("Open Selected")
        self.open_button.clicked.connect(self.open_session)
        self.delete_button = QPushButton("Delete Selected")
        self.delete_button.clicked.connect(self.delete_session)
        for button in (self.new_button, self.open_button, self.delete_button):
            session_actions.addWidget(button)
        session_actions.addStretch(1)
        lower_layout.addLayout(session_actions)
        self.sessions_view = tree((
            ("start", "Start", 170), ("end", "End", 170),
            ("day_hours", "Hours this day", 125), ("notes", "Notes", 230),
        ))
        self.sessions_view.setMinimumHeight(70)
        self.sessions_view.itemDoubleClicked.connect(lambda *_: self.open_session())
        lower_layout.addWidget(self.sessions_view, 1)
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self.grid)
        self.splitter.addWidget(lower)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        calendar_layout.addWidget(self.splitter, 1)
        calendar_layout.addWidget(hint(WEEK_HINT))
        self.tabs.addTab(calendar_tab, "Calendar")

        entry = QScrollArea()
        entry.setWidgetResizable(True)
        entry.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        entry.setWidget(body)
        editor_layout = QVBoxLayout(body)
        editor_layout.addWidget(hint("Enter one work session. Add another for each return to work."))
        boxes = QHBoxLayout()
        self.start_date, self.start_picker, self.start_now = self._time_box(boxes, "Start", "09", "AM")
        self.end_date, self.end_picker, self.end_now = self._time_box(boxes, "End", "05", "PM")
        editor_layout.addLayout(boxes)
        editor_layout.addWidget(hint(
            "Overnight? Set the end date to the following day. Times use local clock hours; "
            "no automatic daylight-saving adjustment."
        ))
        editor_layout.addWidget(QLabel("Notes (optional)"))
        self.notes = QTextEdit()
        self.notes.setMinimumHeight(80)
        self.notes.setMaximumHeight(140)
        self.notes.textChanged.connect(self._mark_dirty)
        editor_layout.addWidget(self.notes)
        editor_actions = QHBoxLayout()
        self.save_session_button = QPushButton("Save Session")
        self.save_session_button.setShortcut(QKeySequence.StandardKey.Save)
        self.save_session_button.setToolTip("Save (Ctrl+S)")
        self.save_session_button.clicked.connect(self.save_session)
        self.cancel_button = QPushButton("Cancel / Calendar")
        self.cancel_button.clicked.connect(self.cancel_edit)
        editor_actions.addWidget(self.save_session_button)
        editor_actions.addWidget(self.cancel_button)
        editor_actions.addStretch(1)
        editor_layout.addLayout(editor_actions)
        editor_layout.addStretch(1)
        self.tabs.addTab(entry, "Session Entry")
        self._use()
        self._show_month()
        self._update_controls()
        self.refresh_employees()

    def _time_box(
        self, layout: QHBoxLayout, title: str, hour: str, period: str,
    ) -> tuple[QLineEdit, TimePicker, QPushButton]:
        box = QGroupBox(title)
        box_layout = QVBoxLayout(box)
        top = QHBoxLayout()
        column = QVBoxLayout()
        column.addWidget(QLabel("Date (YYYY-MM-DD)"))
        date_field = DateField()
        date_field.setMaximumWidth(170)
        date_field.setAccessibleName(f"{title} date")
        date_field.textChanged.connect(self._mark_dirty)
        column.addWidget(date_field)
        top.addLayout(column)
        top.addStretch(1)
        now = QPushButton("Set Current Time")
        top.addWidget(now, 0, Qt.AlignmentFlag.AlignTop)
        box_layout.addLayout(top)
        picker = TimePicker(hour, "00", period, label=f"{title} time")
        picker.changed.connect(self._mark_dirty)
        box_layout.addWidget(picker)
        now.clicked.connect(lambda: self._set_now(date_field, picker))
        layout.addWidget(box, 1)
        return date_field, picker, now

    def _set_now(self, date_field: QLineEdit, picker: TimePicker) -> None:
        now = datetime.now().replace(second=0, microsecond=0)
        date_field.setText(now.date().isoformat())
        picker.set_time(now.isoformat(timespec="minutes"))

    def _snapshot(self) -> dict:
        return {
            "employee_id": self.employee_id, "start_date": self.start_date.text(),
            "end_date": self.end_date.text(), "start_time": self.start_picker.snapshot(),
            "end_time": self.end_picker.snapshot(), "notes": self.notes.toPlainText(),
        }

    def has_unsaved_changes(self) -> bool:
        return self._snapshot() != self._saved_snapshot

    def _mark_dirty(self, *_args) -> None:
        if not self._building:
            self.status.setText("Unsaved session changes.")

    def _update_controls(self) -> None:
        enabled = self.session_store is not None and not self.busy
        for button in (
            self.refresh_button, self.new_button, self.open_button, self.delete_button,
            self.save_session_button, self.cancel_button,
        ):
            button.setEnabled(enabled)
        self.employee_box.setEnabled(enabled and not self.locked_employee_id)

    def _run(self, action, finished, *, editor=False, failure_title: str = "") -> None:
        """Run one request at a time; controls follow its life, and a queued month reload runs after it."""
        if self.busy:
            return

        def done(result) -> None:
            self._update_controls()
            finished(result)
            self._run_pending_reload()

        def failed(error: Exception) -> None:
            self.status.setText(str(error))
            self._update_controls()
            if failure_title:
                QMessageBox.warning(self, failure_title, str(error))
            self._run_pending_reload()

        self.launch(action, done, failed, freeze=editor)
        self._update_controls()

    def _run_pending_reload(self) -> None:
        if self._reload_pending and not self.busy:
            self._load_month()

    def refresh_employees(self) -> None:
        if self.employee_store is None:
            self.status.setText("Connect to a workspace to view time sessions.")
            return
        if self.busy:
            return

        def loaded(employees) -> None:
            self.employees = {item.entity_id: item for item in employees}
            if self.locked_employee_id:
                employees = [item for item in employees if item.entity_id == self.locked_employee_id]
            self.employee_box.blockSignals(True)
            self.employee_box.clear()
            for employee in employees:
                label = f"{employee.name} - {employee.employee_number or employee.entity_id}"
                if not employee.active:
                    label += " (inactive)"
                self.employee_box.addItem(label, employee.entity_id)
            index = self.employee_box.findData(self.employee_id)
            if index < 0 and employees and not self.locked_employee_id and not self.has_unsaved_changes():
                index = 0
                self.employee_id = employees[0].entity_id
                self._use()
            if index >= 0:
                self.employee_box.setCurrentIndex(index)
            self.employee_box.blockSignals(False)
            if self.locked_employee_id and not employees:
                self.status.setText("The signed-in employee is not in this workspace.")
            else:
                self._load_month()

        self._run(lambda: self.employee_store.list_employees(include_inactive=True), loaded)

    def _confirm_discard(self) -> bool:
        if not self.has_unsaved_changes():
            return True
        return QMessageBox.question(
            self, "Time Tracker", "Discard unsaved session changes?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _change_employee(self, index: int) -> None:
        identity = self.employee_box.itemData(index)
        if not identity or identity == self.employee_id:
            return
        if not self._confirm_discard():
            self.employee_box.blockSignals(True)
            old_index = self.employee_box.findData(self.employee_id)
            self.employee_box.setCurrentIndex(old_index)
            self.employee_box.blockSignals(False)
            return
        self.employee_id = identity
        self._use()
        self._load_month()

    def _month_key(self) -> tuple[str, int, int]:
        return self.employee_id, self.selected_day.year, self.selected_day.month

    def _move_month(self, delta: int) -> None:
        year, month = divmod(self.selected_day.year * 12 + self.selected_day.month - 1 + delta, 12)
        if not 2 <= year <= 9998:
            self.status.setText(YEAR_LIMIT)
            return
        self._select_day(date(year, month + 1, 1))

    def _select_day(self, day: date) -> None:
        if not 2 <= day.year <= 9998:
            self.status.setText(YEAR_LIMIT)
            return
        if day == self.selected_day:
            self._show_month()
            return
        if not self._confirm_discard():
            return
        self.selected_day = day
        self._use()
        self.tabs.setCurrentIndex(0)
        if self.loaded_key == self._month_key():
            self._show_month()
        else:
            self._load_month()

    def _load_month(self) -> None:
        """Reload the shown month; a request already running queues this one instead of dropping it."""
        if self.busy:
            self._reload_pending = True
            return
        self._reload_pending = False
        key = self._month_key()
        if self.loaded_key != key:
            self.sessions, self.totals, self.loaded_key = [], {}, None
        self._show_month()
        if self.session_store is None or not self.employee_id:
            self.loaded_key = key
            return
        first, last = self.weeks[0][0], self.weeks[-1][-1]

        def loaded(sessions) -> None:
            if key != self._month_key():
                self._load_month()
                return
            self.sessions = sessions
            self.totals = daily_minutes(sessions, first, last)
            self.loaded_key = key
            self._show_month()
            self.status.setText(f"{len(sessions)} session(s) in {self.selected_day:%B %Y}.")

        self._run(lambda: self.session_store.list_sessions(key[0], first, last), loaded)

    def _show_month(self) -> None:
        first = self.selected_day.replace(day=1)
        self.weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(first.year, first.month)
        self.month_label.setText(f"{first:%B %Y}")
        self.grid.show_month(first, self.selected_day, self.totals)
        monthly = sum(minutes for day, minutes in self.totals.items() if day.month == first.month)
        self.month_total.setText(f"Month: {hours_text(monthly)}")
        self._show_day()

    def _show_day(self) -> None:
        day = self.selected_day
        self.day_total.setText(
            f"{day:%A, %B %d, %Y} - {week_text(day, day.year)} - {hours_text(self.totals.get(day, 0))}"
        )
        self.sessions_view.clear()
        for session in self.sessions:
            duration = daily_minutes([session], day, day).get(day, 0)
            if duration:
                row = QTreeWidgetItem([
                    datetime.fromisoformat(session.start).strftime("%Y-%m-%d %I:%M %p"),
                    datetime.fromisoformat(session.end).strftime("%Y-%m-%d %I:%M %p"),
                    hours_text(duration), session.notes.replace("\n", " "),
                ])
                row.setData(0, Qt.ItemDataRole.UserRole, session.entity_id)
                self.sessions_view.addTopLevelItem(row)

    def _use(self, session: WorkSession | None = None) -> None:
        self._baseline = replace(session) if session is not None else None
        if session is None:
            session = WorkSession(
                employee_id=self.employee_id,
                start=f"{self.selected_day.isoformat()}T09:00",
                end=f"{self.selected_day.isoformat()}T17:00",
            )
        self.employee_id = session.employee_id
        if not self.locked_employee_id:
            index = self.employee_box.findData(self.employee_id)
            if index >= 0:
                self.employee_box.blockSignals(True)
                self.employee_box.setCurrentIndex(index)
                self.employee_box.blockSignals(False)
        self.current = session
        self._building = True
        self.start_date.setText(session.start[:10])
        self.end_date.setText(session.end[:10])
        self.start_picker.set_time(session.start)
        self.end_picker.set_time(session.end)
        self.notes.setPlainText(session.notes)
        self._building = False
        self._saved_snapshot = self._snapshot()

    def new_session(self) -> None:
        if not self._confirm_discard():
            return
        if not self.employee_id:
            self.status.setText("Add an employee in Employee Registry, then Refresh.")
            return
        self._use()
        self.tabs.setCurrentIndex(1)

    def open_session(self) -> None:
        row = self.sessions_view.currentItem()
        if row is None:
            self.status.setText("Select a session first.")
            return
        if not self._confirm_discard():
            return
        identity = row.data(0, Qt.ItemDataRole.UserRole)

        def loaded(session) -> None:
            if session is None:
                self.status.setText("This session no longer exists. Refresh the calendar.")
            elif self.locked_employee_id and session.employee_id != self.locked_employee_id:
                self.status.setText("This session belongs to another employee.")
            else:
                self.employee_id = session.employee_id
                self._use(session)
                self.tabs.setCurrentIndex(1)

        self._run(lambda: self.session_store.load(identity), loaded, failure_title="Time Tracker")

    def _session_from_form(self) -> WorkSession:
        if not self.employee_id:
            raise ValueError("Select an employee.")
        session = WorkSession(
            entity_id=self.current.entity_id, employee_id=self.employee_id,
            start=f"{self.start_date.text().strip()}T{self.start_picker.time_text()}",
            end=f"{self.end_date.text().strip()}T{self.end_picker.time_text()}",
            notes=self.notes.toPlainText().strip(),
        )
        validate_session(session)
        return session

    def save_session(self) -> None:
        if self.session_store is None or self.busy:
            return
        try:
            session = self._session_from_form()
        except ValueError as error:
            self.status.setText(str(error))
            QMessageBox.warning(self, "Save Session", str(error))
            return

        def saved(_result=None) -> None:
            self.selected_day = parse_timestamp(session.start).date()
            self._use(session)
            self._load_month()
            self.tabs.setCurrentIndex(0)

        baseline = self._baseline
        self._run(
            lambda: self.session_store.save_checked(session, baseline),
            saved, editor=True, failure_title="Save Session",
        )

    def cancel_edit(self) -> None:
        if self._confirm_discard():
            self._use()
            self.tabs.setCurrentIndex(0)

    def delete_session(self) -> None:
        row = self.sessions_view.currentItem()
        if row is None:
            self.status.setText("Select a session first.")
            return
        if not self._confirm_discard():
            return
        if QMessageBox.question(
            self, "Delete Session",
            "Permanently delete this entire session? Overnight sessions will be removed from both days.",
        ) != QMessageBox.StandardButton.Yes:
            return
        identity = row.data(0, Qt.ItemDataRole.UserRole)

        def deleted(_result=None) -> None:
            self._use()
            self._load_month()

        self._run(lambda: self.session_store.delete(identity), deleted, editor=True, failure_title="Delete Session")

    def confirm_close(self) -> bool:
        return not self.busy and self._confirm_discard()

    def session_title(self) -> str:
        return f"Work session - {self.start_date.text()}"

    def session_save(self) -> None:
        self.save_session()

    def session_draft(self) -> dict:
        return {
            "entity_id": self.current.entity_id,
            "baseline": asdict(self._baseline) if self._baseline is not None else None,
            "fields": self._snapshot(),
        }

    def session_restore(self, draft: dict) -> None:
        fields = draft["fields"]
        if self.locked_employee_id and fields["employee_id"] != self.locked_employee_id:
            raise ValueError("This draft is another employee's time. An administrator can reopen it.")
        if "baseline" not in draft:
            raise ValueError("This draft lacks the original work session needed for safe conflict checks.")
        baseline = WorkSession(**draft["baseline"]) if draft["baseline"] is not None else None
        if baseline is not None and baseline.entity_id != draft["entity_id"]:
            raise ValueError("The work session draft has inconsistent original record identifiers.")
        self.employee_id = fields["employee_id"]
        self.current = WorkSession(entity_id=draft["entity_id"], employee_id=self.employee_id)
        self._baseline = baseline
        if not self.locked_employee_id:
            index = self.employee_box.findData(self.employee_id)
            if index >= 0:
                self.employee_box.blockSignals(True)
                self.employee_box.setCurrentIndex(index)
                self.employee_box.blockSignals(False)
        self._building = True
        self.start_date.setText(fields["start_date"])
        self.end_date.setText(fields["end_date"])
        self.start_picker.restore(fields["start_time"])
        self.end_picker.restore(fields["end_time"])
        self.notes.setPlainText(fields["notes"])
        self._building = False
        self._saved_snapshot = {}
        self.status.setText("Restored unsaved session draft.")
        self._load_month()
        self.tabs.setCurrentIndex(1)
