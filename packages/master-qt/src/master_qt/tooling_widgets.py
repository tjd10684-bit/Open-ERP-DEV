"""Shared controls for the catalog, assembly and wear editors."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import TypeVar

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QHeaderView, QLineEdit, QMessageBox, QPushButton,
    QScrollArea, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from tooling_library.catalog import catalog_items, natural_key, parse_length
from tooling_library.model import ToolItem, format_money

from .editing import button, confirm_discard, run_editor_request
from .requests import Request
from .widgets import PageLayout, SortItem, hint, table, tree

T = TypeVar("T")
ID = Qt.ItemDataRole.UserRole


def text(value: object) -> str:
    return "" if value is None else str(value)


def length_value(field: QLineEdit, label: str, original: float | None) -> float | None:
    # Only round newly entered lengths; editing a supplier must not change existing geometry.
    return original if field.text() == text(original) else parse_length(field.text(), label)


def confirm(parent: QWidget, title: str, message: str) -> bool:
    return QMessageBox.question(
        parent, title, message, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    ) == QMessageBox.StandardButton.Yes


def choice(names: Sequence[str], value: str, *, editable: bool = False) -> QComboBox:
    combo = QComboBox()
    combo.setEditable(editable)
    combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
    combo.addItems(names)
    if not editable and value not in names:
        combo.addItem(value)
    combo.setCurrentText(value)
    return combo


def tool_table(*columns: tuple[str, int], multiple: bool = False) -> QTableWidget:
    view = table([name for name, _ in columns], multiple=multiple)
    header = view.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    header.setSectionsMovable(True)
    header.setStretchLastSection(True)
    view.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
    for index, (_, width) in enumerate(columns):
        header.resizeSection(index, width)
    return view


def selected_ids(view: QTableWidget) -> list[str]:
    return [index.data(ID) for index in sorted(view.selectionModel().selectedRows(), key=lambda i: i.row())]


def selected_id(view: QTableWidget) -> str:
    ids = selected_ids(view)
    return ids[0] if len(ids) == 1 else ""


def fill_table(
    view: QTableWidget, rows: Iterable[tuple[str, Sequence[object]]], select: Sequence[str] | None = None,
) -> None:
    keep = set(selected_ids(view) if select is None else select)
    with QSignalBlocker(view):
        view.setRowCount(0)
        first = None
        for row, (entity_id, values) in enumerate(rows):
            view.insertRow(row)
            for column, value in enumerate(values):
                cell = QTableWidgetItem(text(value))
                cell.setToolTip(cell.text())
                if column == 0:
                    cell.setData(ID, entity_id)
                view.setItem(row, column, cell)
            if entity_id in keep:
                index = view.model().index(row, 0)
                if first is None:
                    first = index
                flags = QItemSelectionModel.SelectionFlag
                view.selectionModel().select(index, flags.Select | flags.Rows)
        if first is not None:
            view.selectionModel().setCurrentIndex(first, QItemSelectionModel.SelectionFlag.NoUpdate)
            view.scrollTo(first)


class ToolDialog(QDialog):
    """Keep long forms scrollable and leave the user's input in place on API failure."""

    def __init__(self, parent: QWidget, title: str, width: int, height: int) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(width, height)
        self.request: Request | None = None
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        self.body = PageLayout(body)
        self.body.setContentsMargins(2, 2, 2, 2)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self.error = hint()
        self.error.setObjectName("warning")
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.error)
        self.footer = QHBoxLayout()
        layout.addLayout(self.footer)

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def run(self, action: Callable[[], T], finished: Callable[[T], None]) -> None:
        if not self.busy:
            if self.request is not None:
                self.request.deleteLater()
            self.error.clear()
            self.request = run_editor_request(self, action, finished, self.failed)

    def failed(self, error: Exception) -> None:
        self.error.setText(str(error))

    def reject(self) -> None:
        if not self.busy:
            super().reject()

    def add_buttons(self, label: str) -> None:
        self.footer.addStretch(1)
        self.footer.addWidget(button("Cancel", self.reject))
        self.save_button = button(label, self.accept)
        self.save_button.setObjectName("primaryAction")
        self.footer.addWidget(self.save_button)
        for control in self.findChildren(QPushButton):
            control.setAutoDefault(False)


class ToolForm(ToolDialog):
    save_action: Callable | None = None
    saved_id = ""

    def value(self):
        raise NotImplementedError

    def accept(self) -> None:
        if self.busy:
            return
        try:
            record = self.value()
        except ValueError as error:
            self.error.setText(str(error))
            return
        save = self.save_action
        if save is None:
            super().accept()
        else:
            self.saved_id = record.entity_id
            self.run(lambda: save(record), lambda _: QDialog.accept(self))


class ToolEditor(ToolForm):
    """Main editors can be put aside while the user visits another Tooling tab."""

    KEEP = 2
    session_key: str
    target_item = ""

    def finish_editor(self, label: str) -> None:
        self.initial = self.session_draft()
        keep = button("Keep Draft", self.keep_draft)
        keep.setToolTip("Resume on this tab during the current session. Drafts are not saved to the workspace.")
        self.footer.addWidget(keep)
        self.add_buttons(label)
        QShortcut(QKeySequence.StandardKey.Save, self, self.accept)

    def session_draft(self) -> dict:
        raise NotImplementedError

    def session_restore(self, draft: dict) -> None:
        raise NotImplementedError

    def has_unsaved_changes(self) -> bool:
        return self.initial != self.session_draft()

    def keep_draft(self) -> None:
        if not self.busy:
            self.done(self.KEEP)

    def reject(self) -> None:
        if not self.busy and (not self.has_unsaved_changes() or confirm_discard(self, self.windowTitle())):
            super().reject()


class CatalogPicker(QWidget):
    """Pick by catalog ID, even when several products have the same description."""

    picked = Signal(str)

    def __init__(self, items: dict[str, ToolItem]) -> None:
        super().__init__()
        self.items = items
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search description, size, series, supplier or part #")
        self.search.setClearButtonEnabled(True)
        filters.addWidget(self.search, 1)
        self.item_type = QComboBox()
        self.item_type.setAccessibleName("Item type")
        self.item_type.addItem("All types")
        for name in sorted({i.item_type for i in items.values() if i.is_active}, key=natural_key):
            self.item_type.addItem(name, name)
        filters.addWidget(self.item_type)
        layout.addLayout(filters)
        self.view = tree((
            ("description", "Description", 185), ("type", "Type", 105), ("size", "Size", 140),
            ("supplier", "Supplier", 137), ("part", "Supplier part #", 115), ("price", "Unit price", 90),
        ))
        self.view.setMinimumHeight(110)
        self.view.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.view.header().setStretchLastSection(True)
        layout.addWidget(self.view, 1)
        self.search.textChanged.connect(self.render)
        self.item_type.currentIndexChanged.connect(self.render)
        self.view.itemSelectionChanged.connect(self._selected)
        self.render()

    def _selected(self) -> None:
        if self.selected_id:
            self.picked.emit(self.selected_id)

    @property
    def selected_id(self) -> str:
        selected = self.view.selectedItems()
        return selected[0].data(0, ID) if selected else ""

    def render(self) -> None:
        selected = self.selected_id
        with QSignalBlocker(self.view):
            self.view.setSortingEnabled(False)
            self.view.clear()
            for item in catalog_items(self.items.values(), self.search.text(), item_type=self.item_type.currentData()):
                supplier = item.preferred_supplier()
                price = item.unit_price()
                values = {
                    "description": item.label(), "type": item.item_type, "size": item.size_text(),
                    "supplier": supplier.supplier if supplier else "", "part": supplier.supplier_part if supplier else "",
                    "price": format_money(price) if price is not None else "No price",
                }
                row = SortItem(self.view, tuple(values), values, {
                    "description": natural_key(item.label()), "size": item.diameter_in, "price": price,
                })
                row.setData(0, ID, item.entity_id)
                for index, value in enumerate(values.values()):
                    row.setToolTip(index, value)
                if item.entity_id == selected:
                    self.view.setCurrentItem(row)
            self.view.setSortingEnabled(True)
