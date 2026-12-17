"""Shared read-only tables and saved-record selection."""

from PySide6.QtCore import QSortFilterProxyModel, Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLineEdit,
    QPushButton, QTableView, QTableWidget, QVBoxLayout, QWidget,
)


class RecordPicker(QDialog):
    def __init__(
        self, parent: QWidget, summaries: list[dict[str, str]], *,
        title: str = "Open Part Build",
        columns: tuple[tuple[str, str], ...] = (
            ("Part #", "part_number"), ("Revision", "revision"), ("Customer", "customer"),
            ("Description", "description"), ("Status", "status"),
        ),
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820, 440)
        self.selected_id: str | None = None
        layout = QVBoxLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search saved records...")
        self.search.setAccessibleName("Search saved records")
        layout.addWidget(self.search)
        model = QStandardItemModel(self)
        model.setHorizontalHeaderLabels([heading for heading, _ in columns])
        for summary in summaries:
            items = [QStandardItem(summary.get(key, "")) for _, key in columns]
            items[0].setData(summary["id"], Qt.ItemDataRole.UserRole)
            model.appendRow(items)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(model)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSectionsMovable(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        self.open_button = QPushButton("Open")
        self.open_button.setEnabled(False)
        self.table.selectionModel().selectionChanged.connect(
            lambda: self.open_button.setEnabled(bool(self.table.selectionModel().selectedRows()))
        )
        self.open_button.clicked.connect(self.open_selected)
        self.table.doubleClicked.connect(self.open_selected)
        buttons.addWidget(self.open_button)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)

    def open_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if rows:
            self.selected_id = rows[0].data(Qt.ItemDataRole.UserRole)
            self.accept()


def table(headers: list[str], *, multiple: bool = False) -> QTableWidget:
    widget = QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setSelectionMode(
        QAbstractItemView.SelectionMode.ExtendedSelection if multiple
        else QAbstractItemView.SelectionMode.SingleSelection
    )
    widget.verticalHeader().hide()
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    widget.setMinimumHeight(100)
    return widget
