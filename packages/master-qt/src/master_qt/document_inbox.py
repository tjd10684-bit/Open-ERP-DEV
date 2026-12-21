"""Database > Document Inbox: file loose documents from 900 INBOX into customer, part, PO and job folders.

Record lists and record folders come from Tk's `master_front_end.document_inbox` helpers, called inside
`api_context` so they read the signed-in workspace; files are copied on this computer.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from master_front_end.document_inbox import PART_BUILD, RECORD_KINDS, record_choices, record_folder_resolver
from qms_common.document_store import DocumentStoreError, copy_into_folder, ensure_folder, inbox_folder, list_documents
from qms_common.documents import add_documents, describe_added, size_text

from .opening import open_document, open_local_or_alert
from .requests import RequestOwner, api_context
from .widgets import hint, tree

TITLE = "Document Inbox"


class DocumentInboxDialog(RequestOwner, QDialog):
    """Lists 900 INBOX and copies the selected files into a chosen record's folder."""

    def __init__(self, parent: QWidget, client: ApiClient, root: Path) -> None:
        super().__init__(parent)
        self.client = client
        self.root = Path(root)
        self.inbox = ensure_folder(self.root, inbox_folder())
        self.choices: list[tuple[str, str]] = []
        self.setWindowTitle(TITLE)
        self.resize(1040, 520)
        self.setMinimumSize(760, 360)
        self.setAcceptDrops(True)
        layout = QGridLayout(self)
        layout.setColumnStretch(0, 3)
        layout.setColumnStretch(1, 2)
        layout.setRowStretch(1, 1)
        layout.addWidget(hint(
            "Drop files here to collect them in the inbox, then choose a record and File Selected. "
            "Files are copied into the record's folder (drawings to DRAWINGS, programs to PROGRAMS, "
            "spreadsheets to INSPECTION PLAN where those exist)."
        ), 0, 0, 1, 2)

        files = QGroupBox("Inbox")
        files_layout = QVBoxLayout(files)
        self.files = tree((("file", "File", 330), ("modified", "Modified", 130), ("size", "Size", 70)))
        self.files.setAccessibleName("Inbox files")
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.files.itemDoubleClicked.connect(lambda *_args: self.open_selected())
        files_layout.addWidget(self.files, 1)
        file_buttons = QHBoxLayout()
        for text, action in (
            ("Add Files...", self.browse_files), ("Open", self.open_selected),
            ("Open Inbox Folder", lambda: open_local_or_alert(self, TITLE, self.inbox, "the inbox folder")),
            ("Refresh", self.refresh_files),
        ):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(lambda _checked=False, run=action: run())
            file_buttons.addWidget(control)
        file_buttons.addStretch(1)
        files_layout.addLayout(file_buttons)
        layout.addWidget(files, 1, 0)

        target = QGroupBox("File To")
        target_layout = QGridLayout(target)
        target_layout.addWidget(QLabel("Record"), 0, 0)
        self.kind = QComboBox()
        self.kind.setAccessibleName("Record type")
        self.kind.addItems(RECORD_KINDS)
        self.kind.setCurrentText(PART_BUILD)
        self.kind.currentTextChanged.connect(lambda _text: self.load_records())
        target_layout.addWidget(self.kind, 0, 1)
        target_layout.addWidget(QLabel("Search"), 1, 0)
        self.search = QLineEdit()
        self.search.setAccessibleName("Search records")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter_records)
        target_layout.addWidget(self.search, 1, 1)
        self.records = QListWidget()
        self.records.setAccessibleName("Records")
        self.records.itemDoubleClicked.connect(lambda _item: self.file_selected())
        target_layout.addWidget(self.records, 2, 0, 1, 2)
        target_layout.setRowStretch(2, 1)
        self.file_button = QPushButton("File Selected")
        self.file_button.setAutoDefault(False)
        self.file_button.clicked.connect(self.file_selected)
        target_layout.addWidget(self.file_button, 3, 1, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(target, 1, 1)

        bottom = QHBoxLayout()
        self.status = hint()
        bottom.addWidget(self.status, 1)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        layout.addLayout(bottom, 2, 0, 1, 2)
        self.refresh_files()
        self.load_records()

    # -- inbox files --------------------------------------------------------------------

    def refresh_files(self) -> None:
        self.files.setSortingEnabled(False)
        self.files.clear()
        for path in list_documents(self.inbox):
            try:
                stat = path.stat()
            except OSError:
                continue
            item = QTreeWidgetItem([
                path.relative_to(self.inbox).as_posix(),
                datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"), size_text(stat.st_size),
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, str(path))
            item.setTextAlignment(2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.files.addTopLevelItem(item)
        self.files.setSortingEnabled(True)

    def collect(self, paths: list[Path]) -> None:
        problems: list[str] = []
        for path in paths:
            if Path(path).is_dir():
                problems.append(f"{Path(path).name} is a folder; add the files inside it.")
                continue
            try:
                copy_into_folder(path, self.inbox)
            except DocumentStoreError as error:
                problems.append(str(error))
        self.refresh_files()
        if problems:
            QMessageBox.warning(self, TITLE, "\n".join(problems))

    def dragEnterEvent(self, event) -> None:
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        self.collect([Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()])
        event.acceptProposedAction()

    def browse_files(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileNames(self, "Add Files to Inbox")
        if chosen:
            self.collect([Path(item) for item in chosen])

    def selected_files(self) -> list[Path]:
        return [Path(item.data(0, Qt.ItemDataRole.UserRole)) for item in self.files.selectedItems()]

    def open_selected(self) -> None:
        for path in self.selected_files():
            open_document(self, TITLE, path)

    # -- records ------------------------------------------------------------------------

    def load_records(self) -> None:
        client, kind = self.client, self.kind.currentText()

        def load() -> list[tuple[str, str]]:
            with api_context(client):
                return record_choices(kind)

        def failed(error: Exception) -> None:
            self.choices = []
            self.filter_records()
            QMessageBox.critical(self, TITLE, f"Could not load records:\n{error}")

        self.launch(load, self.show_records, failed, queue=True)

    def show_records(self, choices: list[tuple[str, str]]) -> None:
        self.choices = choices
        self.filter_records()

    def filter_records(self) -> None:
        words = self.search.text().casefold().split()
        self.records.clear()
        for record_id, label in self.choices:
            if all(word in label.casefold() for word in words):
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, record_id)
                self.records.addItem(item)

    # -- filing -------------------------------------------------------------------------

    def file_selected(self) -> None:
        files = self.selected_files()
        record = self.records.currentItem()
        if not files:
            QMessageBox.information(self, TITLE, "Select the inbox files to file.")
            return
        if record is None:
            QMessageBox.information(self, TITLE, "Select the record to file them to.")
            return
        client, root, kind, record_id = self.client, self.root, self.kind.currentText(), record.data(Qt.ItemDataRole.UserRole)

        def file() -> tuple[Path, list]:
            with api_context(client):
                folder = record_folder_resolver(kind, record_id)(root)
            return folder, add_documents(folder, files)

        self.launch(file, self.filed, lambda error: QMessageBox.critical(self, TITLE, str(error)), freeze=True, queue=True)

    def filed(self, outcome: tuple[Path, list]) -> None:
        folder, results = outcome
        summary = describe_added(results, folder)
        filed = [item.source for item in results if item.result is not None]
        if len(filed) != len(results):
            QMessageBox.warning(self, TITLE, summary)
        if filed and QMessageBox.question(
            self, TITLE, f"{summary}\n\nin {folder}\n\nRemove the filed file(s) from the inbox?",
        ) == QMessageBox.StandardButton.Yes:
            for path in filed:
                try:
                    path.unlink()
                except OSError as error:
                    QMessageBox.critical(self, TITLE, f"Could not remove {path.name}: {error}")
        self.status.setText(f"Filed {len(filed)} file(s) to {folder}")
        self.refresh_files()

    def reject(self) -> None:
        if not self.busy:
            super().reject()
