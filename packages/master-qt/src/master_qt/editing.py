"""Common Qt editor actions. Keep workspace calls off the event loop."""

from collections.abc import Callable
from typing import TypeVar

from PySide6.QtCore import QDate, Signal
from PySide6.QtWidgets import (
    QCalendarWidget, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QMessageBox,
    QPushButton, QScrollArea, QWidget,
)

from erp_api.client import ApiClient
from part_builder.part_model import PartBuild
from .requests import Request
from .widgets import RecordPicker

T = TypeVar("T")


def button(text: str, action: Callable[[], None]) -> QPushButton:
    control = QPushButton(text)
    control.clicked.connect(lambda: action())
    return control


def confirm_discard(parent: QWidget, title: str) -> bool:
    return QMessageBox.warning(
        parent, title, "Discard unsaved changes? Cancel to keep editing and save them first.",
        QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel,
    ) == QMessageBox.StandardButton.Discard


def edit_fields(parent: QWidget, title: str, fields: dict[str, str]) -> list[str] | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    form = QFormLayout(dialog)
    controls = []
    for name, value in fields.items():
        field = QLineEdit(value)
        form.addRow(name, field)
        controls.append(field)
    add_buttons(dialog, form)
    if dialog.exec():
        return [control.text().strip() for control in controls]
    return None


def add_buttons(dialog: QDialog, form: QFormLayout) -> None:
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)


def choose_iso_date(parent: QWidget, title: str, field: QLineEdit) -> None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    form = QFormLayout(dialog)
    calendar = QCalendarWidget()
    current = QDate.fromString(field.text(), "yyyy-MM-dd")
    if current.isValid():
        calendar.setSelectedDate(current)
    form.addRow(calendar)
    add_buttons(dialog, form)
    if dialog.exec():
        field.setText(calendar.selectedDate().toString("yyyy-MM-dd"))
    dialog.deleteLater()


def run_editor_request(
    parent: QWidget, action: Callable[[], T], finished: Callable[[T], None], failed: Callable[[Exception], None],
) -> Request[T]:
    """Freeze the editor, not navigation, while its current draft is being read or written."""
    parent.setEnabled(False)

    def done(result: T) -> None:
        parent.setEnabled(True)
        finished(result)

    def error(exc: Exception) -> None:
        parent.setEnabled(True)
        failed(exc)

    return Request(parent, action, done, error)


class RefreshCombo(QComboBox):
    """Obtain fresh workspace choices before opening the popup, without blocking Qt."""

    def __init__(self, load: Callable | None, apply: Callable, failed: Callable[[str], None], *, editable: bool) -> None:
        super().__init__()
        self.setEditable(editable)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(15)
        self.load = load
        self.apply = apply
        self.failed = failed
        self.request: Request | None = None
        self._opening = False

    def showPopup(self) -> None:
        if self.load is None:
            super().showPopup()
            return
        self._opening = True
        self.refresh()

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def refresh(self) -> None:
        if self.load is not None and not self.busy:
            if self.request is not None:
                self.request.deleteLater()
            self.request = Request(self, self.load, self._ready, self._failed)

    def _ready(self, records) -> None:
        self.apply(records)
        if self._opening and self.isVisible() and self.hasFocus():
            super().showPopup()
        self._opening = False

    def _failed(self, error: Exception) -> None:
        self._opening = False
        self.failed(str(error))


class BuilderPage(QScrollArea):
    """Common draft lifetime and API-backed part selection for workspace editors."""

    changed = Signal()

    def __init__(self, client: ApiClient | None) -> None:
        super().__init__()
        self.client = client
        self.request: Request | None = None
        self.dirty = False
        self.is_new = True

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def mark_dirty(self) -> None:
        self.dirty = True
        self.notice.setText("Unsaved changes.")

    def confirm_close(self) -> bool:
        return not self.busy and (not self.dirty or confirm_discard(self, "Unsaved Changes"))

    def run(self, action: Callable[[], T], finished: Callable[[T], None]) -> None:
        if self.client and not self.busy:
            if self.request is not None:
                self.request.deleteLater()
            self.request = run_editor_request(self, action, finished, self.failed)

    def failed(self, error: Exception) -> None:
        self.notice.setText(str(error))

    def pick_part(self, selected: Callable[[PartBuild], None]) -> None:
        client = self.client
        if not client:
            return

        def load(key: str) -> PartBuild:
            part = client.part_build(key)
            if part is None or part.is_obsolete:
                raise ValueError("This part is missing or obsolete. Choose another part.")
            return part

        def choose(rows):
            picker = RecordPicker(self, rows, title="Load Part Build")
            if picker.exec() and picker.selected_id:
                key = picker.selected_id
                self.run(lambda: load(key), selected)
            picker.deleteLater()

        self.run(lambda: client.part_build_summaries(include_obsolete=False), choose)
