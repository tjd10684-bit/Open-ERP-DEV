"""Database > Unsaved Drafts: work kept as draft files when a session ended, reopened in its module."""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QMessageBox, QPushButton, QTreeWidgetItem, QVBoxLayout, QWidget

from qms_common.session_core import DraftRecord, DraftStore

from .widgets import hint, tree

COLUMNS = (("module", "Module", 150), ("title", "Screen", 260), ("saved", "Timed Out", 150), ("computer", "Computer", 120))


class RestoreResult(Enum):
    DEFERRED = auto()


class DraftsDialog(QDialog):
    def __init__(
        self, parent: QWidget, restore: Callable[[DraftRecord], bool | RestoreResult], module_label: Callable[[str], str],
        store: DraftStore | None = None,
    ) -> None:
        super().__init__(parent)
        self.restore = restore
        self.module_label = module_label
        self.store = store or DraftStore()
        self.records: list[DraftRecord] = []
        self.setWindowTitle("Unsaved Drafts")
        self.resize(720, 400)
        layout = QVBoxLayout(self)
        layout.addWidget(hint(
            "These screens had unsaved work that could not be saved when a session timed out. "
            "Open one to finish it in its module, then Save."
        ))
        self.table = tree(COLUMNS)
        self.table.setAccessibleName("Unsaved drafts")
        self.table.itemSelectionChanged.connect(self.show_reason)
        self.table.itemDoubleClicked.connect(lambda *_args: self.open_selected())
        layout.addWidget(self.table, 1)
        self.reason = hint()
        layout.addWidget(self.reason)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.open_button = QPushButton("Open")
        self.open_button.clicked.connect(self.open_selected)
        self.delete_button = QPushButton("Delete Draft")
        self.delete_button.clicked.connect(self.delete_selected)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for control in (self.open_button, self.delete_button, close):
            control.setAutoDefault(False)
            buttons.addWidget(control)
        layout.addLayout(buttons)
        self.refresh()

    def refresh(self) -> None:
        self.records = self.store.list()
        self.table.clear()
        for index, record in enumerate(self.records):
            item = QTreeWidgetItem([
                self.module_label(record.module_id), record.title, record.created_at,
                record.computer + (f" ({record.user})" if record.user else ""),
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, index)
            self.table.addTopLevelItem(item)
        if self.records:
            self.table.setCurrentItem(self.table.topLevelItem(0))
        self.show_reason()

    def selected(self) -> DraftRecord | None:
        items = self.table.selectedItems()
        return self.records[items[0].data(0, Qt.ItemDataRole.UserRole)] if items else None

    def show_reason(self) -> None:
        record = self.selected()
        self.reason.setText(f"Why it wasn't saved:\n{record.reason}" if record and record.reason else "")
        self.open_button.setEnabled(record is not None)
        self.delete_button.setEnabled(record is not None)

    def open_selected(self) -> None:
        record = self.selected()
        if record is None:
            return
        result = self.restore(record)
        if result is RestoreResult.DEFERRED:
            self.accept()
        elif result:
            self.store.delete(record)
            self.accept()

    def delete_selected(self) -> None:
        record = self.selected()
        if record is None:
            return
        if QMessageBox.question(
            self, "Delete Draft", f"Delete the draft of {record.title}? Its unsaved work will be lost.",
        ) == QMessageBox.StandardButton.Yes:
            self.store.delete(record)
            self.refresh()
