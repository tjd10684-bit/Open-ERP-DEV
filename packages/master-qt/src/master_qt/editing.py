"""Common Qt editor actions. Keep workspace calls off the event loop."""

from collections.abc import Callable
from typing import TypeVar

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QComboBox, QCompleter, QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QMessageBox,
    QPushButton, QScrollArea, QWidget,
)

from erp_api.client import ApiClient, RemoteCustomerStore
from .date_field import DateField
from .requests import RequestOwner
from .widgets import warning_label

T = TypeVar("T")


def button(text: str, action: Callable[[], None]) -> QPushButton:
    control = QPushButton(text)
    control.clicked.connect(lambda: action())
    return control


def registry_search(placeholder: str) -> QLineEdit:
    search = QLineEdit()
    search.setAccessibleName("Search")
    search.setPlaceholderText(placeholder)
    search.setMinimumWidth(210)
    search.setClearButtonEnabled(True)
    return search


def registry_combo(name: str, width: int = 12) -> QComboBox:
    combo = QComboBox()
    combo.setAccessibleName(name)
    combo.setMinimumContentsLength(width)
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    return combo


def confirm_discard(parent: QWidget, title: str) -> bool:
    return QMessageBox.warning(
        parent, title, "Discard unsaved changes? Cancel to keep editing and save them first.",
        QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel,
    ) == QMessageBox.StandardButton.Discard


class ValidatedDialog(QDialog):
    """A form dialog whose OK runs ``value()``; a ValueError is shown in ``error`` and keeps it open.

    ``result`` holds the accepted value (None until then) and replaces QDialog.result().
    """

    def __init__(self, parent: QWidget, title: str, *, min_width: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        if min_width:
            self.setMinimumWidth(min_width)
        self.result = None
        self.error = warning_label()

    def value(self):
        raise NotImplementedError

    def accept(self) -> None:
        try:
            self.result = self.value()
        except ValueError as error:
            self.error.setText(str(error))
            return
        super().accept()


def edit_fields(
    parent: QWidget, title: str, fields: dict[str, str], *, date_fields: frozenset[str] | set[str] = frozenset(),
) -> list[str] | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    form = QFormLayout(dialog)
    controls = []
    for name, value in fields.items():
        field = DateField(value) if name in date_fields else QLineEdit(value)
        form.addRow(name, field)
        controls.append(field)
    add_buttons(dialog, form)
    if dialog.exec():
        return [
            control.iso_text() if isinstance(control, DateField) else control.text().strip()
            for control in controls
        ]
    return None


def add_buttons(dialog: QDialog, form: QFormLayout) -> None:
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)


class RefreshCombo(RequestOwner, QComboBox):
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
        self._opening = False

    def showPopup(self) -> None:
        if self.load is None:
            super().showPopup()
            return
        self._opening = True
        self.refresh()

    def refresh(self) -> None:
        if self.load is not None:
            self.launch(self.load, self._ready, self._failed)

    def _ready(self, records) -> None:
        self.apply(records)
        if self._opening and self.isVisible() and self.hasFocus():
            super().showPopup()
        self._opening = False

    def _failed(self, error: Exception) -> None:
        self._opening = False
        self.failed(str(error))


class SupplierCompleter(QCompleter):
    def pathFromIndex(self, index) -> str:
        return index.data(Qt.ItemDataRole.UserRole)


class SupplierCombo(RefreshCombo):
    """Suggest active suppliers by name or code without replacing typed or historical names."""

    def __init__(self, store: RemoteCustomerStore | None, failed: Callable[[str], None]) -> None:
        super().__init__(
            (lambda: store.list_summaries(suppliers_only=True, active_only=True)) if store else None,
            self._choices, failed, editable=True,
        )
        self.setCompleter(None)
        self.lineEdit().setPlaceholderText("Supplier name or contact code")
        self.names = QStandardItemModel(self)
        completer = SupplierCompleter(self.names, self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.lineEdit().setCompleter(completer)

    def _choices(self, rows: list[dict[str, str]]) -> None:
        current = self.currentText()
        with QSignalBlocker(self):
            self.clear()
            self.names.clear()
            for row in rows:
                name, code = row["name"], row["customer_code"]
                self.addItem(name)
                label = QStandardItem(f"{name}  |  {code}" if code else name)
                label.setData(name, Qt.ItemDataRole.UserRole)
                self.names.appendRow(label)
            self.setCurrentIndex(self.findText(current))
            self.setEditText(current)


class BuilderPage(RequestOwner, QScrollArea):
    """Common draft lifetime and API requests for workspace editors."""

    changed = Signal()

    def __init__(self, client: ApiClient | None) -> None:
        super().__init__()
        self.client = client
        self.dirty = False
        self.is_new = True

    def mark_dirty(self) -> None:
        self.dirty = True
        self.notice.setText("Unsaved changes.")

    def confirm_close(self) -> bool:
        return not self.busy and (not self.dirty or confirm_discard(self, "Unsaved Changes"))

    def run(self, action: Callable[[], T], finished: Callable[[T], None]) -> None:
        if self.client:
            self.launch(action, finished, self.failed, freeze=True)

    def failed(self, error: Exception) -> None:
        self.notice.setText(str(error))
