"""Database > Document Folder: set up, locate and open the workspace's document root through the API.

The rules (marker file, standard folders, per-PC location registry) are `qms_common.document_store`'s,
called inside `api_context` so the root belongs to the signed-in workspace. On a server workspace the
server PC sets the folder up (``server_pilot --document-folder``); this PC only finds and opens it.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QWidget,
)

from erp_api.client import ApiClient
from master_front_end.document_folder import suggested_folder
from qms_common.document_store import (
    DocumentRootAlreadyMarked, DocumentRootRegistry, DocumentRootSetting, DocumentRootUnavailable,
    DocumentRootUnmarked, current_document_root, load_root_setting, locate_root_manually, setup_document_root,
)

from .opening import open_local_or_alert
from .requests import RequestOwner, api_context
from .widgets import hint

TITLE = "Document Folder"
INTRO = (
    "Documents stay ordinary files you can open, copy and back up in Explorer. Open ERP saves "
    "links relative to this folder, so they work on every computer, whatever drive letter the "
    "shared drive uses."
)


def root_status(client: ApiClient, registry: DocumentRootRegistry) -> tuple[DocumentRootSetting | None, Path | None]:
    """The workspace's saved root and where it is on this computer (None when not found)."""
    with api_context(client):
        setting = load_root_setting()
        if setting is None:
            return None, None
        try:
            return setting, current_document_root(registry=registry)
        except DocumentRootUnavailable:
            return setting, None


class DocumentFolderDialog(RequestOwner, QDialog):
    """Shows the document root's status on this computer and the actions that apply."""

    def __init__(
        self, parent: QWidget, client: ApiClient, database: str, database_path: Path | None = None,
        registry: DocumentRootRegistry | None = None, *, server: bool = False,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.server = server
        self.registry = registry if registry is not None else DocumentRootRegistry()
        self.setting: DocumentRootSetting | None = None
        self.root_path: Path | None = None
        self.loaded = False
        self.setWindowTitle(TITLE)
        self.setMinimumWidth(620)
        self.setAcceptDrops(True)
        layout = QGridLayout(self)
        layout.setColumnStretch(1, 1)
        layout.addWidget(hint(INTRO), 0, 0, 1, 3)
        layout.addWidget(QLabel("Database"), 1, 0)
        database_label = QLabel(database)
        database_label.setWordWrap(True)
        layout.addWidget(database_label, 1, 1, 1, 2)
        layout.addWidget(QLabel("Status"), 2, 0)
        self.status = QLabel("Checking the document folder...")
        self.status.setWordWrap(True)
        layout.addWidget(self.status, 2, 1, 1, 2)
        self.folder_label = QLabel("Folder")
        self.folder = QLineEdit(str(suggested_folder(database_path)))
        self.folder.setAccessibleName("Document folder")
        self.browse_button = QPushButton("Browse...")
        self.browse_button.clicked.connect(self.browse)
        layout.addWidget(self.folder_label, 3, 0)
        layout.addWidget(self.folder, 3, 1)
        layout.addWidget(self.browse_button, 3, 2)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.setup_button = QPushButton("Set Up Document Folder")
        self.setup_button.clicked.connect(self.set_up)
        self.open_button = QPushButton("Open Folder")
        self.open_button.clicked.connect(self.open_folder)
        self.search_button = QPushButton("Search Again")
        self.search_button.clicked.connect(self.refresh)
        self.locate_button = QPushButton("Locate...")
        self.locate_button.clicked.connect(self.locate)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for control in (self.setup_button, self.open_button, self.search_button, self.locate_button, close):
            control.setAutoDefault(False)
            buttons.addWidget(control)
        layout.addLayout(buttons, 4, 0, 1, 3)
        self._layout_buttons()
        self.refresh()

    # -- status -------------------------------------------------------------------------

    def refresh(self) -> None:
        client, registry = self.client, self.registry
        self.launch(lambda: root_status(client, registry), self.show_status, self._status_failed, freeze=True, queue=True)

    def _status_failed(self, error: Exception) -> None:
        self.loaded, self.setting, self.root_path = False, None, None
        self.status.setText(f"Could not read the database: {error}")
        self._layout_buttons()

    def show_status(self, status: tuple[DocumentRootSetting | None, Path | None]) -> None:
        self.loaded = True
        self.setting, self.root_path = status
        if self.setting is None and self.server:
            self.status.setText(
                "Not set up. The document folder is set up on the server PC "
                "(python -m erp_api.server_pilot --document-folder)."
            )
        elif self.setting is None:
            self.status.setText(
                "Not set up. Choose where this database's documents should be kept. "
                "Use a shared drive if Open ERP is used on more than one computer."
            )
        elif self.root_path is None:
            self.status.setText(
                f"'{self.setting.name}' was not found on this computer. Check that the shared drive "
                "is connected and click Search Again, or use Locate to choose the folder."
            )
        else:
            self.status.setText(f"Found on this computer at:\n{self.root_path}")
        self._layout_buttons()

    def _layout_buttons(self) -> None:
        configured = self.setting is not None
        can_set_up = self.loaded and not configured and not self.server
        for control in (self.folder_label, self.folder, self.browse_button):
            control.setVisible(can_set_up)
        self.setup_button.setVisible(can_set_up)
        self.open_button.setVisible(configured and self.root_path is not None)
        self.search_button.setVisible(configured and self.root_path is None)
        self.locate_button.setVisible(configured)

    # -- actions ------------------------------------------------------------------------

    def dragEnterEvent(self, event) -> None:
        if not self.folder.isVisible():
            return
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        if len(paths) == 1 and paths[0].is_dir():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        self.folder.setText(event.mimeData().urls()[0].toLocalFile())
        event.acceptProposedAction()

    def browse(self) -> None:
        current = Path(self.folder.text().strip() or ".")
        start = current if current.is_dir() else current.parent
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose or Create the Document Folder", str(start) if start.is_dir() else "",
        )
        if chosen:
            self.folder.setText(str(Path(chosen)))

    def set_up(self) -> None:
        text = self.folder.text().strip()
        if not text:
            QMessageBox.warning(self, TITLE, "Choose a folder first.")
            return
        folder = Path(text).expanduser()
        if not folder.is_absolute():
            QMessageBox.warning(self, TITLE, "Enter a full folder path, including the drive.")
            return
        if QMessageBox.question(
            self, "Set Up Document Folder",
            f"Use this as the document folder for this database?\n\n{folder}\n\n"
            "Open ERP will create the folder if needed and add a hidden marker file and the "
            "standard folders (100 CUSTOMERS, 200 MATERIAL CERTS, 300 FINANCE, 800 TEMPLATES, "
            "900 INBOX). Nothing already in the folder is changed.",
        ) != QMessageBox.StandardButton.Yes:
            return
        self._set_up(folder, adopt=False)

    def _set_up(self, folder: Path, *, adopt: bool) -> None:
        client, registry = self.client, self.registry

        def run() -> None:
            with api_context(client):
                setup_document_root(folder, registry=registry, adopt_existing=adopt)

        def failed(error: Exception) -> None:
            if isinstance(error, DocumentRootAlreadyMarked):
                created = f" (created {error.marker.created_at})" if error.marker.created_at else ""
                if QMessageBox.question(
                    self, "Folder Already Marked",
                    f"{folder} is already marked as an Open ERP document folder{created}.\n\n"
                    "Use it for this database as well? Only do this if it was set up for this "
                    "database (for example, before restoring it from a backup).",
                ) == QMessageBox.StandardButton.Yes:
                    self._set_up(folder, adopt=True)
                return
            QMessageBox.critical(self, TITLE, str(error))

        self.launch(run, lambda _result: self.refresh(), failed, freeze=True, queue=True)

    def locate(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Locate the Document Folder")
        if chosen:
            self._locate(Path(chosen), mark=False)

    def _locate(self, folder: Path, *, mark: bool) -> None:
        client, registry, server = self.client, self.registry, self.server

        def run() -> None:
            with api_context(client):
                locate_root_manually(folder, registry=registry, mark_if_unmarked=mark, this_computer_only=server)

        def failed(error: Exception) -> None:
            if isinstance(error, DocumentRootUnmarked):
                if QMessageBox.question(
                    self, "Folder Not Marked",
                    f"{folder} is not marked as this database's document folder.\n\n"
                    "Use it anyway? Choose Yes only if it is the document folder (for example, "
                    "restored from a backup). Links will be looked up inside it.",
                ) == QMessageBox.StandardButton.Yes:
                    self._locate(folder, mark=True)
                return
            QMessageBox.critical(self, TITLE, str(error))

        self.launch(run, lambda _result: self.refresh(), failed, freeze=True, queue=True)

    def open_folder(self) -> None:
        if self.root_path is not None:
            open_local_or_alert(self, TITLE, self.root_path, "the document folder")

    def reject(self) -> None:
        if not self.busy:
            super().reject()
