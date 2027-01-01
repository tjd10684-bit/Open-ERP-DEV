"""The workspace's shared company settings, with one save across all accessible tabs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TypeVar

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from erp_api.access import ADMIN_PERMISSION, CHANGES_PERMISSION, PRICES_PERMISSION, Access
from erp_api.client import ApiClient
from qms_common.company_profile import CompanyProfile
from qms_common.database import DatabaseError
from qms_common.session_core import MAX_TIMEOUT_MINUTES, MIN_TIMEOUT_MINUTES
from qms_common.todo_settings import DEFAULT_DAYS, INVOICE, MAX_DAYS, MIN_DAYS, PO, QUOTE, TodoSettings
from quote_builder.margin import MarginLimits

from . import company_profile
from .margin_colors import MarginColorsForm
from .quote_dialogs import rounding_increment
from .quote_preview import QuotePreview
from .requests import RequestOwner
from .widgets import hint, warning_label

T = TypeVar("T")


@dataclass(frozen=True)
class QuoteDefaults:
    increment: float
    messages: tuple[str, ...]


@dataclass(frozen=True)
class Settings:
    """Each field corresponds to one API write. None means unavailable, never an editable default."""

    profile: CompanyProfile | None = None
    todo: TodoSettings | None = None
    quotes: QuoteDefaults | None = None
    margins: MarginLimits | None = None
    minutes: int | None = None

    def differences(self, other: Settings) -> list[str]:
        return [label for label, value, previous in (
            ("Company Profile", self.profile, other.profile),
            ("To Do", self.todo, other.todo),
            ("Quote Builder", self.quotes, other.quotes),
            ("Margin Colors", self.margins, other.margins),
            ("Session Timeout", self.minutes, other.minutes),
        ) if value != previous]


def _lines(editor: QPlainTextEdit) -> tuple[str, ...]:
    return tuple(line.strip() for line in editor.toPlainText().splitlines() if line.strip())


class CompanySettingsPage(RequestOwner, QWidget):
    margins_saved = Signal(object)
    rounding_saved = Signal(float)
    timeout_saved = Signal(int)

    def __init__(self, client: ApiClient, access: Access, *, server: bool, setup_admin: bool) -> None:
        super().__init__()
        self.client = client
        self.original = Settings()
        self.dirty = False
        self.preview: QuotePreview | None = None
        self.edit_profile = not server or setup_admin
        self.edit_business = not server or (access.allows(CHANGES_PERMISSION) and access.allows(PRICES_PERMISSION))
        admin = access.allows(ADMIN_PERMISSION)
        # The existing server reads for reminders and margin limits belong to Schedule and Quotes.
        self.has_todo = admin and (not server or access.module_allowed("master_schedule"))
        self.has_quotes = access.module_allowed("quote_builder") and (not server or access.allows(PRICES_PERMISSION))
        self.has_margins = admin and (not server or self.has_quotes)
        # The local Database menu also offered Session Timeout to non-administrators.
        self.has_timeout = not server or admin

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        layout.addWidget(QLabel("Company Settings", objectName="pageTitle"))
        toolbar = QHBoxLayout()
        self.save = QPushButton("Save Changes", objectName="primaryAction")
        self.save.setEnabled(False)
        self.save.clicked.connect(self.save_changes)
        QShortcut(QKeySequence.StandardKey.Save, self, self.save.click,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.reload = QPushButton("Reload", clicked=self.refresh)
        self.preview_button = QPushButton("Preview Quote", clicked=self.show_preview)
        self.preview_button.setEnabled(False)
        for button in (self.save, self.reload, self.preview_button):
            toolbar.addWidget(button)
        toolbar.addStretch()
        layout.addLayout(toolbar)
        self.notice = hint()
        self.problem = warning_label()
        self.problem.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        layout.addWidget(self.problem)
        self.tabs = QTabWidget()
        self.tabs.setEnabled(False)
        layout.addWidget(self.tabs, 1)
        profile = self._tab("Company Profile")
        if not self.edit_profile:
            profile.addWidget(hint("Read only. A server setup administrator can change the company profile."))
        self.profile = company_profile.CompanyProfileForm()
        profile.addWidget(self.profile)
        profile.addStretch()

        if self.has_quotes or self.has_todo:
            messages = self._tab("Messages")
            if self.has_quotes:
                self.quote_messages = QPlainTextEdit()
                self.quote_box = self._messages(
                    messages, "Quote closing messages", self.quote_messages,
                    "One per line. Each quote PDF uses one at random. Click a line to preview it. Clear for none.",
                )
                self.quote_messages.cursorPositionChanged.connect(self.update_preview)
            if self.has_todo:
                self.todo_messages = QPlainTextEdit()
                self.todo_box = self._messages(
                    messages, "To Do all-clear messages", self.todo_messages,
                    "One per line. One is picked at random when nothing needs attention. Clear for none.",
                )
                defaults = QPushButton("Use Defaults")
                defaults.clicked.connect(lambda: self.todo_messages.setPlainText("\n".join(TodoSettings().messages)))
                self.todo_box.layout().addWidget(defaults, 0, Qt.AlignmentFlag.AlignLeft)
        if self.has_quotes or self.has_todo or self.has_margins:
            self.defaults_index = self.tabs.count()
            defaults_tab = self._tab("Business Defaults")
            if self.has_quotes:
                self.pricing = QGroupBox("Quote Builder")
                pricing = QFormLayout(self.pricing)
                pricing.setContentsMargins(12, 18, 12, 12)
                self.rounding = QLineEdit()
                self.rounding.textChanged.connect(self.changed)
                self.rounding.setMaximumWidth(140)
                pricing.addRow("Price Each rounding increment ($)", self.rounding)
                pricing.addRow(hint("Prices round up to a multiple of this amount, for example 0.25 or 0.50. "
                                    "Existing quote lines keep their prices."))
                defaults_tab.addWidget(self.pricing)
            if self.has_margins:
                self.margins = MarginColorsForm()
                self.margins.red.valueChanged.connect(self.changed)
                self.margins.green.valueChanged.connect(self.changed)
                defaults_tab.addWidget(self.margins)
            if self.has_todo:
                self.reminders = QGroupBox("To Do reminders")
                reminders = QFormLayout(self.reminders)
                reminders.setContentsMargins(12, 18, 12, 12)
                reminders.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
                reminders.addRow(hint("Days ahead to show. Overdue items always appear."))
                self.days: dict[str, QSpinBox] = {}
                for key, label in ((PO, "Purchase orders"), (INVOICE, "Invoices (payment due)"),
                                   (QUOTE, "Quotes (reminder date)")):
                    box = QSpinBox()
                    box.setRange(MIN_DAYS, MAX_DAYS)
                    box.setAccessibleName(label)
                    box.valueChanged.connect(self.changed)
                    reminders.addRow(label, box)
                    self.days[key] = box
                reminders.addRow("", QPushButton("Use Defaults", clicked=self.default_days))
                defaults_tab.addWidget(self.reminders)
            defaults_tab.addStretch()
        if self.has_timeout:
            security = self._tab("Security")
            timeout = QGroupBox("Session Timeout")
            form = QFormLayout(timeout)
            form.setContentsMargins(12, 18, 12, 12)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
            self.minutes = QSpinBox()
            self.minutes.setRange(MIN_TIMEOUT_MINUTES, MAX_TIMEOUT_MINUTES)
            self.minutes.setAccessibleName("Idle minutes")
            self.minutes.valueChanged.connect(self.changed)
            form.addRow("Minutes without keyboard or mouse activity", self.minutes)
            form.addRow(hint(f"Choose {MIN_TIMEOUT_MINUTES}-{MAX_TIMEOUT_MINUTES} minutes. "
                             "This computer uses the new limit immediately after saving. Other computers "
                             "use it at their next sign-in."))
            security.addWidget(timeout)
            security.addStretch()
        if not self.edit_business and self.tabs.count() > 1:
            layout.addWidget(hint("Your server role can view but not change business settings."))

        self.profile.changed.connect(self.changed)
        self.refresh()

    def _tab(self, title: str) -> QVBoxLayout:
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 10, 8, 0)
        layout.setSpacing(12)
        scroll.setWidget(body)
        self.tabs.addTab(scroll, title)
        return layout

    def _messages(self, layout: QVBoxLayout, title: str, editor: QPlainTextEdit, description: str) -> QGroupBox:
        box = QGroupBox(title)
        group = QVBoxLayout(box)
        group.setContentsMargins(12, 16, 12, 8)
        group.addWidget(hint(description))
        editor.setAccessibleName(title)
        editor.setMinimumHeight(100)
        editor.textChanged.connect(self.changed)
        group.addWidget(editor, 1)
        layout.addWidget(box, 1)
        return box

    def default_days(self) -> None:
        for key, box in self.days.items():
            box.setValue(DEFAULT_DAYS[key])

    def _load(self) -> tuple[Settings, list[str]]:
        problems = []

        def read(label: str, fetch: Callable[[], T]) -> T | None:
            try:
                return fetch()
            except (DatabaseError, OSError, ValueError) as error:
                problems.append(f"Could not load {label}: {error}")
                return None

        def quotes() -> QuoteDefaults:
            values = self.client.quote_settings()
            return QuoteDefaults(rounding_increment(values["rounding_increment"]), values["closing_messages"])

        return Settings(
            read("Company Profile", self.client.company_profile),
            read("To Do", self.client.todo_settings) if self.has_todo else None,
            read("Quote Builder", quotes) if self.has_quotes else None,
            read("Margin Colors", self.client.crystal_ball_margin_limits) if self.has_margins else None,
            read("Session Timeout", self.client.timeout_minutes) if self.has_timeout else None,
        ), problems

    def refresh(self) -> None:
        if self.busy or not self.confirm_close():
            return
        self.notice.setText("Loading company settings...")

        def failed(error: Exception) -> None:
            self.notice.setText("Could not load company settings. Use Reload to try again.")
            self.problem.setText(str(error))
            self.problem.show()

        self.launch(self._load, self._loaded, failed, freeze=True)

    def _loaded(self, result: tuple[Settings, list[str]]) -> None:
        values, problems = result
        self.tabs.setEnabled(True)
        self.original = Settings()
        self.problem.setText("\n".join(problems))
        self.problem.setVisible(bool(problems))
        self.profile.setEnabled(self.edit_profile and values.profile is not None)
        self.preview_button.setEnabled(values.profile is not None)
        if values.profile is not None:
            self.profile.set_profile(values.profile)
        elif self.preview:
            self.preview.close()
        if self.has_quotes:
            for box in (self.quote_box, self.pricing):
                box.setEnabled(self.edit_business and values.quotes is not None)
            if values.quotes is not None:
                self.rounding.setText(str(values.quotes.increment))
                self.quote_messages.setPlainText("\n".join(values.quotes.messages))
        if self.has_todo:
            for box in (self.todo_box, self.reminders):
                box.setEnabled(self.edit_business and values.todo is not None)
            if values.todo is not None:
                for key, days in self.days.items():
                    days.setValue(values.todo.days(key))
                self.todo_messages.setPlainText("\n".join(values.todo.messages))
        if self.has_margins:
            self.margins.setEnabled(self.edit_business and values.margins is not None)
            if values.margins is not None:
                self.margins.set_limits(values.margins)
        if self.has_timeout:
            self.minutes.setEnabled(self.edit_business and values.minutes is not None)
            if values.minutes is not None:
                self.minutes.setValue(values.minutes)
        # Compare with what the editors display (notably, plain text normalizes CRLF to LF).
        self.original = replace(values, profile=self.profile.profile()) if values.profile is not None else values
        self.changed()

    def _values(self) -> Settings:
        old = self.original
        return Settings(
            self.profile.profile() if self.edit_profile and old.profile else old.profile,
            TodoSettings(self.days[PO].value(), self.days[INVOICE].value(), self.days[QUOTE].value(),
                         _lines(self.todo_messages)) if self.edit_business and old.todo else old.todo,
            QuoteDefaults(rounding_increment(self.rounding.text()), _lines(self.quote_messages))
            if self.edit_business and old.quotes else old.quotes,
            self.margins.limits() if self.edit_business and old.margins else old.margins,
            self.minutes.value() if self.edit_business and old.minutes is not None else old.minutes,
        )

    def changed(self) -> None:
        self.update_preview()
        try:
            pending = self._values().differences(self.original)
        except ValueError as error:
            self.notice.setText(f"Unsaved changes in Business Defaults: {error}")
            self.dirty = True
        else:
            self.notice.setText("Unsaved changes: " + ", ".join(pending) if pending else
                                "Settings are shared by everyone using this workspace.")
            self.dirty = bool(pending)
        self.save.setEnabled(self.dirty)

    def confirm_close(self) -> bool:
        return not self.dirty or QMessageBox.question(
            self, "Company Settings", "Discard unsaved changes to company settings?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Discard

    def save_changes(self) -> None:
        if self.busy:
            return
        try:
            new = self._values()
        except ValueError as error:
            self.tabs.setCurrentIndex(self.defaults_index)
            self.notice.setText(f"Not saved: {error}")
            return
        old = saved = self.original
        self.notice.setText("Saving company settings...")

        def write() -> None:
            # The existing endpoints commit separately. Keep the acknowledged values for a partial retry.
            nonlocal saved
            if new.profile is not None and new.profile != old.profile:
                self.client.save_company_profile(new.profile)
                saved = replace(saved, profile=new.profile)
            if new.todo is not None and new.todo != old.todo:
                self.client.save_todo_settings(new.todo)
                saved = replace(saved, todo=new.todo)
            if new.quotes is not None and new.quotes != old.quotes:
                self.client.save_quote_settings(new.quotes.increment, "\n".join(new.quotes.messages))
                saved = replace(saved, quotes=new.quotes)
            if new.margins is not None and new.margins != old.margins:
                self.client.save_margin_limits(new.margins)
                saved = replace(saved, margins=new.margins)
            if new.minutes is not None and new.minutes != old.minutes:
                self.client.save_timeout_minutes(new.minutes)
                saved = replace(saved, minutes=new.minutes)

        def finish(error: Exception | None) -> None:
            self.original = saved
            self.changed()
            if saved.profile is not None and saved.profile != old.profile:
                if not company_profile.apply_window_icon(saved.profile.application_icon):
                    QMessageBox.warning(self, "Company Profile", "The profile was saved, but its window icon "
                                        "could not be applied. Check the application log and reopen Open ERP.")
            if saved.quotes is not None and saved.quotes != old.quotes:
                self.rounding_saved.emit(saved.quotes.increment)
            if saved.margins is not None and saved.margins != old.margins:
                self.margins_saved.emit(saved.margins)
            if saved.minutes is not None and saved.minutes != old.minutes:
                self.timeout_saved.emit(saved.minutes)
            done = ", ".join(saved.differences(old))
            if error is not None:
                prefix = f"Saved: {done}\n" if done else ""
                QMessageBox.critical(self, "Company Settings",
                                     f"{prefix}Not saved: {', '.join(new.differences(saved))}\n{error}")
            else:
                self.notice.setText(f"Saved: {done}")

        self.launch(write, finish, finish, freeze=True)

    def show_preview(self) -> None:
        if self.preview is None:
            self.preview = QuotePreview(self)
        self.update_preview()
        if self.preview.isMinimized():
            self.preview.showNormal()
        else:
            self.preview.show()
        self.preview.raise_()
        self.preview.activateWindow()

    def update_preview(self) -> None:
        if self.preview is None:
            return
        message = ""
        if self.original.quotes is not None:
            message = self.quote_messages.textCursor().block().text().strip()
            if not message:
                message = next(iter(_lines(self.quote_messages)), "")
        self.preview.page.set_sample(self.profile.profile(), message)

    def hideEvent(self, event) -> None:
        if self.preview is not None:
            self.preview.close()
        super().hideEvent(event)
