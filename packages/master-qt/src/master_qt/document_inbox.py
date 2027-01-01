"""Document Management > Document Inbox: file loose documents into contact, part, PO and job folders."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFileDialog, QGridLayout, QGroupBox, QHeaderView, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, ApiError, FileEntry, SavedFile
from qms_common.document_records import INBOX_TYPES, record_choices
from qms_common.document_store import INBOX_FOLDER, RECYCLE_DAYS, DocumentStoreError
from qms_common.documents import size_text

from . import opened_files
from .document_panel import local_location, modified_text
from .flow_layout import flow_row
from .opening import open_local_or_alert
from .requests import RequestOwner, api_context
from .widgets import hint, set_notice, tree

TITLE = "Document Inbox"


class DocumentInbox(RequestOwner, QWidget):
    """Lists 900 INBOX and copies the selected files into a chosen record's folder."""

    title_changed = Signal(str)

    def __init__(self, client: ApiClient, *, local: bool = False, writable: bool = True) -> None:
        super().__init__()
        self.client = client
        self.choices: list[tuple[str, str]] = []
        self.setAcceptDrops(writable)
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setHorizontalSpacing(14)
        layout.setColumnStretch(0, 3)
        layout.setColumnStretch(1, 2)
        layout.setRowStretch(0, 1)

        files = QGroupBox("Inbox")
        files_layout = QVBoxLayout(files)
        files_layout.setContentsMargins(12, 20, 12, 12)
        files_layout.addWidget(hint(
            "Drop files here or use Add Files. Open views a private copy." if writable else
            "View only. Open views a private copy."
        ))
        self.files = tree((("file", "File", 330), ("modified", "Modified", 130), ("size", "Size", 70)))
        self.files.setAccessibleName("Inbox files")
        self.files.header().setMinimumSectionSize(70)
        self.files.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.files.itemDoubleClicked.connect(lambda *_args: self.open_selected())
        files_layout.addWidget(self.files, 1)
        add = QPushButton("Add Files...", clicked=self.browse_files)
        add.setEnabled(writable)
        open_folder = QPushButton("Open Inbox Folder", clicked=self.open_folder)
        if not local:
            open_folder.setEnabled(False)
            open_folder.setToolTip("This inbox is on the server. Use Open to view a copy.")
        files_layout.addWidget(flow_row(
            add, QPushButton("Open", clicked=self.open_selected), open_folder,
            QPushButton("Refresh", clicked=self.refresh),
        ))
        layout.addWidget(files, 0, 0)

        target = QGroupBox("File To")
        target_layout = QVBoxLayout(target)
        target_layout.setContentsMargins(12, 20, 12, 12)
        self.kind = QComboBox()
        self.kind.setAccessibleName("Record type")
        self.kind.addItems(list(INBOX_TYPES))
        self.kind.currentTextChanged.connect(lambda _text: self.load_records())
        target_layout.addWidget(self.kind)
        self.search = QLineEdit()
        self.search.setAccessibleName("Search records")
        self.search.setPlaceholderText("Search records...")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter_records)
        target_layout.addWidget(self.search)
        self.records = QListWidget()
        self.records.setAccessibleName("Records")
        target_layout.addWidget(self.records, 1)
        self.file_button = QPushButton("File Selected", objectName="primaryAction", clicked=self.file_selected)
        self.file_button.setEnabled(writable)
        self.file_button.setToolTip(
            "Copy to the record's folder. Drawings, programs and inspection spreadsheets go to their usual "
            "subfolders when available. You'll be asked before any inbox originals are removed."
        )
        self.records.itemDoubleClicked.connect(lambda _item: self.file_button.click())
        target_layout.addWidget(self.file_button, 0, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(target, 0, 1)

        self.status = hint()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status, 1, 0, 1, 2)

    def refresh(self) -> None:
        if self.busy:
            return
        set_notice(self.status, "")
        self.refresh_files()
        self.load_records()

    # -- inbox files --------------------------------------------------------------------

    def failed(self, error: Exception) -> None:
        set_notice(self.status, str(error), warning=True)
        QMessageBox.critical(self, TITLE, str(error))

    def refresh_files(self) -> None:
        self.files.clear()
        self.title_changed.emit(TITLE)
        self.launch(self.client.inbox_files, self.show_files,
                    lambda error: set_notice(self.status, f"Could not load the inbox: {error}", warning=True),
                    freeze=True, queue=True)

    def show_files(self, entries: list[FileEntry]) -> None:
        self.files.setSortingEnabled(False)
        self.files.clear()
        for entry in entries:
            item = QTreeWidgetItem([
                entry.path.removeprefix(f"{INBOX_FOLDER}/"), modified_text(entry), size_text(entry.size),
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, entry)
            item.setToolTip(0, item.text(0))
            item.setTextAlignment(2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.files.addTopLevelItem(item)
        self.files.setSortingEnabled(True)
        self.title_changed.emit(f"{TITLE} ({len(entries)})")

    def collect(self, paths: list[Path]) -> None:
        client = self.client

        def upload() -> list[str]:
            problems = []
            for path in paths:
                if path.is_dir():
                    problems.append(f"{path.name} is a folder; add the files inside it.")
                    continue
                try:
                    client.add_to_inbox(path)
                except (ApiError, DocumentStoreError) as error:
                    problems.append(f"Not added: {path.name}: {error}")
            return problems

        def collected(problems: list[str]) -> None:
            if problems:
                QMessageBox.warning(self, TITLE, "\n".join(problems))
            set_notice(self.status, f"Collected {len(paths) - len(problems)} file(s) in the inbox.")
            self.refresh_files()

        self.launch(upload, collected, self.failed, freeze=True, queue=True)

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

    def selected_files(self) -> list[FileEntry]:
        return [item.data(0, Qt.ItemDataRole.UserRole) for item in self.files.selectedItems()]

    def open_selected(self) -> None:
        client = self.client
        for entry in self.selected_files():
            self.launch(
                lambda item=entry: opened_files.viewing_copy(client, item.path, expected_sha256=item.sha256),
                lambda copy: open_local_or_alert(self, TITLE, copy.local, "the viewing copy"),
                self.failed, freeze=True, queue=True,
            )

    def open_folder(self) -> None:
        def located(path: Path | None) -> None:
            if path is None:
                QMessageBox.information(self, TITLE, "The inbox folder is not available on this computer.")
            else:
                open_local_or_alert(self, TITLE, path, "the inbox folder")

        self.launch(lambda: local_location(self.client, INBOX_FOLDER), located, self.failed, freeze=True)

    # -- records ------------------------------------------------------------------------

    def load_records(self) -> None:
        client, kind = self.client, self.kind.currentText()
        self.choices = []
        self.records.clear()

        def load() -> list[tuple[str, str]]:
            with api_context(client):
                return record_choices(kind)

        def failed(error: Exception) -> None:
            if kind == self.kind.currentText():
                QMessageBox.critical(self, TITLE, f"Could not load records:\n{error}")

        def loaded(choices: list[tuple[str, str]]) -> None:
            if kind == self.kind.currentText():
                self.choices = choices
                self.filter_records()

        self.launch(load, loaded, failed, queue=True)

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
        client = self.client
        record_type = INBOX_TYPES[self.kind.currentText()]
        record_id, label = record.data(Qt.ItemDataRole.UserRole), record.text()

        def file() -> tuple[list[tuple[FileEntry, SavedFile]], str]:
            filed = []
            lines = []
            for entry in files:
                try:
                    saved = client.file_from_inbox(entry, record_type, record_id)
                except ApiError as error:
                    lines.append(f"Not added: {entry.path}: {error}")
                    continue
                filed.append((entry, saved))
                lines.append(f"Added: {saved.path}" if saved.changed else f"Already there: {saved.path}")
            return filed, "\n".join(lines)

        def finished(result: tuple[list[tuple[FileEntry, SavedFile]], str]) -> None:
            filed, summary = result
            set_notice(self.status, f"Filed {len(filed)} file(s) to {label}")
            if len(filed) != len(files):
                QMessageBox.warning(self, TITLE, summary)
            if filed and QMessageBox.question(
                self, TITLE, f"{summary}\n\nRemove the successfully filed file(s) from the inbox? "
                f"They will be kept in the recycle area for {RECYCLE_DAYS} days.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                self.recycle(filed)
            else:
                self.refresh_files()

        self.launch(file, finished, self.failed, freeze=True, queue=True)

    def recycle(self, filed: list[tuple[FileEntry, SavedFile]]) -> None:
        client = self.client

        def remove() -> list[str]:
            problems = []
            for entry, saved in filed:
                try:
                    client.recycle_inbox_file(entry, saved)
                except ApiError as error:
                    problems.append(f"Could not remove {entry.path}: {error}")
            return problems

        def removed(problems: list[str]) -> None:
            if problems:
                QMessageBox.warning(self, TITLE, "\n".join(problems))
            self.refresh_files()

        self.launch(remove, removed, self.failed, freeze=True)
