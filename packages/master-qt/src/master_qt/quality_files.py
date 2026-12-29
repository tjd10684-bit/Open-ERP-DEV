"""Quality Builder's shared workspace browser and private copies for rendering drawings and images."""

from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QListWidget, QListWidgetItem, QPushButton,
    QStyle, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, ApiError, FileEntry
from inspection_front_end.modules.characteristic_images import IMAGE_EXTENSIONS
from inspection_front_end.modules.excel_storage import InspectionPlan
from qms_common.document_store import is_root_relative

from . import opened_files
from .requests import RequestOwner
from .widgets import ElidedLabel, hint


def document_key(job_key: str, link: str) -> str:
    """A job's workbook-relative link as a document key. Older absolute links are left recognizable."""
    if not is_root_relative(link):
        return link
    return posixpath.normpath(posixpath.join(posixpath.dirname(job_key), link.replace("\\", "/")))


class PlanCopies(RequestOwner, QObject):
    """One set of viewing copies shared by Plan, Inspection and In Process, never written to a workbook."""

    ready = Signal()

    def __init__(self, parent: QWidget, client: ApiClient) -> None:
        super().__init__(parent)
        self.client = client
        self._files: dict[str, Path | str | None] = {}

    def path(self, key: str) -> Path | None:
        result = self._files.get(key)
        return result if isinstance(result, Path) else None

    def loading(self, key: str) -> bool:
        return key in self._files and self._files[key] is None

    def problem(self, key: str) -> str:
        if not key:
            return ""
        if self.loading(key):
            return f"Loading {PurePosixPath(key).name}..."
        result = self._files.get(key, f"Missing: {PurePosixPath(key).name}")
        return result if isinstance(result, str) else ""

    def remember(self, key: str, path: Path) -> None:
        self._files[key] = path
        self.ready.emit()

    def load(self, plan: InspectionPlan, workbook: str = "", *, refresh: bool = False) -> None:
        if refresh:
            self._files = {}
        files, client = self._files, self.client
        links = [plan.inspection_pdf, *(item.image for item in plan.characteristics)]
        keys = dict.fromkeys(document_key(workbook, link) for link in links if link)
        missing = [key for key in keys if key not in files]
        if not missing:
            return
        files.update(dict.fromkeys(missing))

        def download() -> dict[str, Path | str]:
            copies: dict[str, Path | str] = {}
            for key in missing:
                path = PurePosixPath(key)
                if (PureWindowsPath(key).anchor or ".." in path.parts or ":" in key
                        or path.suffix.lower() not in IMAGE_EXTENSIONS | {".pdf"}):
                    copies[key] = f"Choose a drawing or image inside the document folder: {path.name}"
                    continue
                try:
                    copies[key] = opened_files.read_only_copy(client, key).local
                except (ApiError, OSError) as error:
                    copies[key] = str(error)
            return copies

        def loaded(copies: dict[str, Path | str]) -> None:
            if files is self._files:  # A different plan may have opened during the downloads.
                for key, result in copies.items():
                    if files[key] is None:  # A picker or Send Back may already have supplied a newer copy.
                        files[key] = result
                self.ready.emit()

        self.launch(download, loaded, lambda error: loaded({key: str(error) for key in missing}), queue=True)


class InspectionBrowser(RequestOwner, QDialog):
    """Choose a workbook or PDF in the workspace. A PDF can also be uploaded from this PC."""

    def __init__(
        self, parent: QWidget, client: ApiClient, folder: str = "", *,
        title: str = "Select Existing PO Inspection", pdf: bool = False,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.folder = ""
        self.selected: str | None = None
        self.upload: Path | None = None
        self.suffix = ".pdf" if pdf else ".xlsx"
        self.setWindowTitle(title)
        self.resize(560, 420)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.up_button = QPushButton("Up")
        self.up_button.clicked.connect(lambda: self.show_folder(posixpath.dirname(self.folder)))
        self.location = ElidedLabel()
        self.location.setAccessibleName("Folder")
        top.addWidget(self.up_button)
        top.addWidget(self.location, 1)
        layout.addLayout(top)
        self.entries = QListWidget()
        self.entries.setAccessibleName("Folders and inspection files")
        self.entries.itemActivated.connect(self._choose)
        self.entries.currentItemChanged.connect(self._update_buttons)
        layout.addWidget(self.entries, 1)
        self.status = hint("")
        layout.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel)
        self.open_button = buttons.button(QDialogButtonBox.StandardButton.Open)
        if pdf:
            buttons.addButton("Upload PDF...", QDialogButtonBox.ButtonRole.ActionRole).clicked.connect(self._upload)
        buttons.accepted.connect(lambda: self._choose(self.entries.currentItem()))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.show_folder(folder)

    def show_folder(self, folder: str) -> None:
        if self.busy:
            return
        client = self.client
        self.folder = folder
        self.location.setText(folder or "Document folder")
        self.entries.clear()
        self.up_button.setEnabled(False)
        self.open_button.setEnabled(False)
        self.status.setText("Loading...")
        self.launch(lambda: client.list_files(folder), self._listed, self._failed)

    def _listed(self, entries: list[FileEntry]) -> None:
        style = self.style()
        for entry in entries:
            if not entry.is_folder and (not entry.name.lower().endswith(self.suffix) or entry.name.startswith("~$")):
                continue
            icon = style.standardIcon(
                QStyle.StandardPixmap.SP_DirIcon if entry.is_folder else QStyle.StandardPixmap.SP_FileIcon
            )
            item = QListWidgetItem(icon, entry.name)
            item.setData(Qt.ItemDataRole.UserRole, (entry.path, entry.is_folder))
            self.entries.addItem(item)
        self.up_button.setEnabled(bool(self.folder))
        self.status.setText("" if self.entries.count() else f"No folders or {self.suffix} files here.")
        self._update_buttons()

    def _failed(self, error: Exception) -> None:
        self.up_button.setEnabled(bool(self.folder))
        self.status.setText(str(error))
        self._update_buttons()

    def _update_buttons(self, *_args) -> None:
        self.open_button.setEnabled(not self.busy and self.entries.currentItem() is not None)

    def _choose(self, item: QListWidgetItem | None) -> None:
        if item is None or self.busy:
            return
        path, is_folder = item.data(Qt.ItemDataRole.UserRole)
        if is_folder:
            self.show_folder(path)
            return
        self.selected = path
        self.accept()

    def _upload(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Upload Inspection PDF", "", "PDF Files (*.pdf)")
        if path:
            self.upload = Path(path)
            self.accept()
