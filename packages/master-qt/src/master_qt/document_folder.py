"""The Document Management page's shared folder status and setup controls.

The rules (marker file, standard folders, per-PC location registry) are `qms_common.document_store`'s,
called inside `api_context` so the root belongs to the signed-in workspace. On a server workspace the
server PC sets the folder up (``server_pilot --document-folder``); this PC only finds and opens it.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
)

from erp_api.client import ApiClient
from master_front_end.document_folder import suggested_folder
from qms_common.document_store import (
    DocumentRootAlreadyMarked, DocumentRootRegistry, DocumentRootSetting, DocumentRootUnavailable,
    DocumentRootUnmarked, locate_document_root, locate_root_manually, setup_document_root,
)

from .opening import open_local_or_alert
from .requests import RequestOwner, api_context
from .widgets import ElidedLabel, set_notice, set_style_property

TITLE = "Document Folder"
INTRO = (
    "Documents stay ordinary files you can open, copy and back up in Explorer. Open ERP saves "
    "links relative to this folder, so they work on every computer, whatever drive letter the "
    "shared drive uses."
)


def root_status(client: ApiClient, registry: DocumentRootRegistry) -> tuple[DocumentRootSetting | None, Path | None]:
    """The workspace's saved root and where it is on this computer (None when not found)."""
    setting = client.document_root_setting()
    if setting is None:
        return None, None
    try:
        return setting, locate_document_root(setting.root_id, setting.name, registry=registry)
    except DocumentRootUnavailable:
        return setting, None


class DocumentFolderBar(RequestOwner, QGroupBox):
    """Shows the document root's status on this computer and the actions that apply."""

    checked = Signal(bool)

    def __init__(
        self, client: ApiClient, database: str, database_path: Path | None = None,
        registry: DocumentRootRegistry | None = None, *, server: bool = False,
    ) -> None:
        super().__init__()
        self.client = client
        self.server = server
        self.registry = registry if registry is not None else DocumentRootRegistry()
        self.setting: DocumentRootSetting | None = None
        self.root_path: Path | None = None
        self.loaded = False
        self.setAcceptDrops(True)
        layout = QGridLayout(self)
        layout.setContentsMargins(14, 18, 14, 10)
        layout.setColumnStretch(0, 1)
        heading = QHBoxLayout()
        title = QLabel(TITLE, objectName="panelTitle")
        title.setToolTip(f"Database: {database}\n\n{INTRO}")
        heading.addWidget(title)
        self.badge = QLabel("Checking...", objectName="statusBadge")
        heading.addWidget(self.badge)
        heading.addStretch()
        self.open_button = QPushButton("Open Folder", clicked=self.open_folder)
        self.search_button = QPushButton("Search Again", clicked=self.refresh)
        self.locate_button = QPushButton("Locate...", clicked=self.locate)
        for control in (self.open_button, self.search_button, self.locate_button):
            heading.addWidget(control)
        layout.addLayout(heading, 0, 0, 1, 3)
        self.status = ElidedLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status, 1, 0, 1, 3)
        self.database = ElidedLabel(f"Database: {database}")
        layout.addWidget(self.database, 2, 0, 1, 3)
        self.folder = QLineEdit(str(suggested_folder(database_path)))
        self.folder.setAccessibleName("Document folder")
        self.browse_button = QPushButton("Browse...", clicked=self.browse)
        self.setup_button = QPushButton("Set Up Document Folder", objectName="primaryAction", clicked=self.set_up)
        layout.addWidget(self.folder, 3, 0)
        layout.addWidget(self.browse_button, 3, 1)
        layout.addWidget(self.setup_button, 3, 2)
        self._layout_buttons()

    # -- status -------------------------------------------------------------------------

    def refresh(self) -> None:
        client, registry = self.client, self.registry
        self.launch(lambda: root_status(client, registry), self.show_status, self._status_failed, freeze=True, queue=True)

    def _status_failed(self, error: Exception) -> None:
        self.loaded, self.setting, self.root_path = False, None, None
        self.badge.setText("Unavailable")
        set_style_property(self.badge, "active", False)
        set_notice(self.status, f"Could not check the document folder: {error}", warning=True)
        self._layout_buttons()
        # Server file operations do not depend on this PC's ability to locate the root.
        self.checked.emit(self.server)

    def show_status(self, status: tuple[DocumentRootSetting | None, Path | None]) -> None:
        self.loaded = True
        self.setting, self.root_path = status
        if self.setting is None:
            badge = "Not set up"
            message = ("Set up the document folder on the server PC (python -m erp_api.server_pilot --document-folder)."
                       if self.server else "Choose or drop a folder here for this database's documents.")
        elif self.root_path is None:
            badge = "On server" if self.server else "Not found"
            message = f"'{self.setting.name}' was not found on this computer. " + (
                "You can still work with files on the server." if self.server else "Reconnect the drive or use Locate."
            )
        else:
            badge = "Connected"
            message = str(self.root_path)
        available = self.setting is not None and (self.server or self.root_path is not None)
        self.badge.setText(badge)
        set_style_property(self.badge, "active", available)
        set_notice(self.status, message, warning=not available)
        self._layout_buttons()
        self.checked.emit(available)

    def _layout_buttons(self) -> None:
        configured = self.setting is not None
        can_set_up = self.loaded and not configured and not self.server
        for control in (self.database, self.folder, self.browse_button, self.setup_button):
            control.setVisible(can_set_up)
        self.open_button.setVisible(configured and self.root_path is not None)
        self.search_button.setVisible(not can_set_up and self.root_path is None)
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
