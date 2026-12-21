"""The To Do window (what needs attention soon) and administrators' To Do Settings, through the API.

The summary is Tk's `master_front_end.todo_summary.build_summary`, so both clients list the same items.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QPushButton, QSpinBox, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from master_front_end.todo_summary import (
    COLUMNS, DEFAULT_DAYS, INVOICE, MAX_DAYS, MIN_DAYS, PO, QUOTE, SOON_DAYS, TodoSettings, TodoSummary,
    build_summary, pick_message, set_skipped_today, skipped_today, write_pdf,
)

from .opening import open_document
from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import bold, colors_for, hint, tree, warning_label

TITLE = "To Do"
# kind ("po", "invoice" or "quote") and record id -> shows that record in its builder
OpenRecord = Callable[[str, str], None]


def load_todo(
    client: ApiClient, *, include_billing: bool, only_salesperson: str | None = None, today: date | None = None,
) -> tuple[TodoSettings, TodoSummary]:
    settings = client.todo_settings()
    rows = [row for row in client.master_schedule_rows() if not row.is_component_job]
    quotes = client.sent_quote_follow_ups() if include_billing else []
    summary = build_summary(rows, quotes, settings, today or date.today(), include_billing=include_billing,
                            only_salesperson=only_salesperson)
    return settings, summary


def print_todo(client: ApiClient, summary: TodoSummary, message: str) -> Path:
    stamp = datetime.now().strftime("%Y-%m-%d %H%M%S")
    path = Path(tempfile.gettempdir()) / f"Open ERP To Do {stamp}.pdf"
    return write_pdf(summary, path, client.company_profile().name, message)


class TodoWindow(RequestOwner, QDialog):
    """Not modal: move it or use the main window, and it stays open until closed."""

    def __init__(
        self, parent: QWidget, client: ApiClient, *, include_billing: bool, open_record: OpenRecord | None,
        only_salesperson: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.include_billing = include_billing
        self.open_record = open_record
        self.only_salesperson = only_salesperson
        self.summary: TodoSummary | None = None
        self.message = ""
        self.setWindowTitle(TITLE)
        self.setModal(False)
        self.resize(960, 680)
        self.setMinimumSize(820, 520)
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.date_label = bold(QLabel(TITLE), 13)
        header.addWidget(self.date_label)
        header.addStretch(1)
        legend = hint(f"Red = overdue   Amber = due within {SOON_DAYS} days")
        legend.setWordWrap(False)
        header.addWidget(legend)
        layout.addLayout(header)
        self.message_label = bold(QLabel(), 12)
        self.message_label.hide()
        layout.addWidget(self.message_label)
        self.error = warning_label()
        self.error.hide()
        layout.addWidget(self.error)
        self.boxes: dict[str, QGroupBox] = {}
        self.trees: dict[str, QTreeWidget] = {}
        self.empty: dict[str, QLabel] = {}
        self.sections = QVBoxLayout()
        for key in (PO, INVOICE, QUOTE) if include_billing else (PO,):
            self._build_section(key)
        layout.addLayout(self.sections, 1)
        buttons = QHBoxLayout()
        self.skip = ToggleSwitch("Don't show again today")
        self.skip.setChecked(skipped_today())
        self.skip.toggled.connect(self._skip_changed)
        buttons.addWidget(self.skip)
        buttons.addStretch(1)
        self.open_button = QPushButton("Open...")
        self.open_button.clicked.connect(lambda: self.open_selected())
        self.open_button.setVisible(open_record is not None)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.print_button = QPushButton("Print...")
        self.print_button.clicked.connect(self.print_summary)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        for control in (self.open_button, self.refresh_button, self.print_button, close):
            control.setAutoDefault(False)
            buttons.addWidget(control)
        layout.addLayout(buttons)
        self.refresh()

    def _build_section(self, key: str) -> None:
        box = QGroupBox()
        box_layout = QVBoxLayout(box)
        columns = tuple((f"c{index}", heading, width) for index, (heading, width, _anchor, _field) in enumerate(COLUMNS[key]))
        view = tree(columns)
        view.setSortingEnabled(False)  # Keep the summary's due-date order.
        view.setAccessibleName(f"To Do {key}")
        view.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        view.itemSelectionChanged.connect(lambda current=key: self._select_only(current))
        view.itemActivated.connect(lambda *_args, current=key: self.open_selected(current))
        box_layout.addWidget(view)
        empty = hint("Nothing to do here.")
        empty.hide()
        box_layout.addWidget(empty)
        self.sections.addWidget(box)
        self.boxes[key], self.trees[key], self.empty[key] = box, view, empty

    def _select_only(self, key: str) -> None:
        if not self.trees[key].selectedItems():
            return
        for other, view in self.trees.items():
            if other != key and view.selectedItems():
                view.blockSignals(True)
                view.clearSelection()
                view.blockSignals(False)

    def refresh(self) -> None:
        client, include_billing, only = self.client, self.include_billing, self.only_salesperson
        self.refresh_button.setEnabled(False)
        self.launch(
            lambda: load_todo(client, include_billing=include_billing, only_salesperson=only),
            self.show_summary, self._load_failed,
        )

    def _load_failed(self, error: Exception) -> None:
        self.refresh_button.setEnabled(True)
        self.summary = None
        self.date_label.setText(TITLE)
        self.error.setText(f"Could not load the To Do list: {error}")
        self.error.show()

    def show_summary(self, loaded: tuple[TodoSettings, TodoSummary]) -> None:
        settings, summary = loaded
        self.refresh_button.setEnabled(True)
        self.error.hide()
        self.summary = summary
        today = summary.today
        self.date_label.setText(f"To Do - {today.strftime('%A, %B')} {today.day}, {today.year}")
        self.message = pick_message(settings) if summary.is_empty and settings.messages else ""
        self.message_label.setText(self.message)
        self.message_label.setVisible(bool(self.message))
        colors = colors_for(self)
        for section in summary.sections:
            view = self.trees[section.key]
            view.clear()
            self.boxes[section.key].setTitle(f"{section.heading}  -  {section.hint}")
            for item in section.items:
                row = QTreeWidgetItem(list(item.values(section.key, today)))
                row.setData(0, Qt.ItemDataRole.UserRole, item.record_id)
                days = item.days_left(today)
                color = colors["warning"] if days < 0 else colors["purchase_stock"] if days <= SOON_DAYS else ""
                for column, (_heading, _width, anchor, _field) in enumerate(COLUMNS[section.key]):
                    if anchor == "center":
                        row.setTextAlignment(column, Qt.AlignmentFlag.AlignCenter)
                    if color:
                        row.setForeground(column, QColor(color))
                view.addTopLevelItem(row)
            # An empty section shrinks to one line so the sections with items get the room.
            view.setVisible(bool(section.items))
            self.empty[section.key].setVisible(not section.items)
            self.sections.setStretchFactor(self.boxes[section.key], 1 if section.items else 0)

    def selected(self) -> tuple[str, str] | None:
        for key, view in self.trees.items():
            items = view.selectedItems()
            if items:
                return key, items[0].data(0, Qt.ItemDataRole.UserRole)
        return None

    def open_selected(self, key: str | None = None) -> None:
        if self.open_record is None:
            return
        chosen = self.selected()
        if chosen is None:
            if key is None:
                QMessageBox.information(self, TITLE, "Select an item first.")
            return
        try:
            self.open_record(*chosen)
        except (PermissionError, ValueError, RuntimeError) as error:
            QMessageBox.critical(self, TITLE, f"Could not open it:\n{error}")
            return
        # Leave this window open but let the record show: it comes back from the To Do button.
        main = self.parentWidget()
        if main is not None:
            main.raise_()
            main.activateWindow()

    def print_summary(self) -> None:
        if self.summary is None:
            QMessageBox.information(self, TITLE, "There is nothing to print yet.")
            return
        client, summary, message = self.client, self.summary, self.message
        self.launch(
            lambda: print_todo(client, summary, message),
            lambda path: open_document(self, "Print To Do", path, "the printout"),
            lambda error: QMessageBox.critical(self, "Print To Do", f"Could not make the printout:\n{error}"),
            queue=True,
        )

    def _skip_changed(self, skip: bool) -> None:
        try:
            set_skipped_today(skip)
        except OSError as error:
            QMessageBox.critical(self, TITLE, f"Could not remember this choice:\n{error}")

    def bring_forward(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.refresh()


class TodoSettingsDialog(RequestOwner, QDialog):
    """Administrators: how many days ahead each section looks, and the all-clear messages."""

    def __init__(self, parent: QWidget, client: ApiClient, settings: TodoSettings) -> None:
        super().__init__(parent)
        self.client = client
        self.saved = False
        self.setWindowTitle("To Do Settings")
        layout = QGridLayout(self)
        layout.addWidget(QLabel("Show items that are due within this many days (overdue items always show)."),
                         0, 0, 1, 2)
        self.days: dict[str, QSpinBox] = {}
        labels = {PO: "Purchase orders", INVOICE: "Invoices (payment due)", QUOTE: "Quotes (reminder date)"}
        for row, key in enumerate((PO, INVOICE, QUOTE), start=1):
            layout.addWidget(QLabel(labels[key]), row, 0)
            box = QSpinBox()
            box.setAccessibleName(labels[key])
            box.setRange(MIN_DAYS, MAX_DAYS)
            box.setValue(settings.days(key))
            layout.addWidget(box, row, 1, Qt.AlignmentFlag.AlignLeft)
            self.days[key] = box
        intro = QLabel("All-clear messages, one per line. One is picked at random when nothing needs attention. "
                       "Clear all lines for no message.")
        intro.setWordWrap(True)
        layout.addWidget(intro, 4, 0, 1, 2)
        self.messages = QPlainTextEdit("\n".join(settings.messages))
        self.messages.setAccessibleName("All-clear messages")
        self.messages.setMinimumSize(460, 160)
        layout.addWidget(self.messages, 5, 0, 1, 2)
        self.error = warning_label()
        layout.addWidget(self.error, 6, 0, 1, 2)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        defaults = buttons.addButton("Use Defaults", QDialogButtonBox.ButtonRole.ResetRole)
        defaults.clicked.connect(self.use_defaults)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons, 7, 0, 1, 2)

    def use_defaults(self) -> None:
        for key, box in self.days.items():
            box.setValue(DEFAULT_DAYS[key])
        self.messages.setPlainText("\n".join(TodoSettings().messages))

    def settings(self) -> TodoSettings:
        lines = tuple(line.strip() for line in self.messages.toPlainText().splitlines() if line.strip())
        return TodoSettings(self.days[PO].value(), self.days[INVOICE].value(), self.days[QUOTE].value(), lines)

    def accept(self) -> None:
        if self.busy:
            return
        settings = self.settings()

        def saved(_result: None) -> None:
            self.saved = True
            QDialog.accept(self)

        self.error.clear()
        self.launch(
            lambda: self.client.save_todo_settings(settings), saved,
            lambda error: self.error.setText(f"Could not save the settings:\n{error}"), freeze=True,
        )

    def reject(self) -> None:
        if not self.busy:
            super().reject()
