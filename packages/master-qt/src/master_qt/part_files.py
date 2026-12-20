"""Manufacturing drawings, the part folder and folder moves for Part Builder."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QMessageBox, QPushButton, QTableWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from part_builder.folders import (
    customer_drawings, ensure_part_build_folder_by_id, part_build_target,
)
from part_builder.part_model import PartBuild
from qms_common.database import DatabaseError
from qms_common.document_store import (
    DRAWINGS_FOLDER, DocumentStoreError, current_document_root,
)
from qms_common.documents import add_documents, describe_added, show_in_file_manager
from qms_common.record_folders import PART_BUILD, move_record_folder, planned_move

from .opening import open_document
from .requests import RequestOwner, api_context
from .widgets import hint, set_notice, table

NO_ROOT = "Set up the document folder (Database > Document Folder...) to keep drawings."
_TITLE = "Manufacturing Drawings"


@dataclass
class DrawingList:
    paths: list[Path]
    message: str
    warn: bool = False


def list_drawings(client: ApiClient, build_id: str) -> DrawingList:
    if not build_id:
        return DrawingList([], "Save the part build, then drop or add the clean manufacturing drawing(s).")
    try:
        with api_context(client):
            drawings = customer_drawings(current_document_root(), build_id)
    except (DocumentStoreError, DatabaseError, OSError):
        return DrawingList([], NO_ROOT)
    if drawings:
        return DrawingList(drawings, f"{len(drawings)} clean drawing(s) in {drawings[0].parent}")
    return DrawingList([], "No manufacturing drawing on file - drop the clean drawing(s) here.", True)


def drawings_folder(client: ApiClient, build_id: str) -> Path:
    with api_context(client):
        return ensure_part_build_folder_by_id(current_document_root(), build_id) / DRAWINGS_FOLDER


def add_drawings(client: ApiClient, build_id: str, files: list[Path]) -> str:
    """Copy files into the DRAWINGS folder; the text lists any that were not added, else is empty."""
    folder = drawings_folder(client, build_id)
    results = add_documents(folder.parent, files, folder)
    return describe_added(results, folder.parent) if any(item.result is None for item in results) else ""


def remove_drawings(client: ApiClient, build_id: str, selected: list[Path]) -> list[str]:
    folder = drawings_folder(client, build_id)
    errors = []
    for path in selected:
        try:
            if path.parent.resolve() != folder.resolve() or not path.is_file():
                raise OSError("The selected drawing is no longer a file in this part's DRAWINGS folder.")
            path.unlink()
        except OSError as error:
            errors.append(f"{path.name}: {error}")
    return errors


def part_folder(client: ApiClient, build_id: str) -> Path:
    with api_context(client):
        return ensure_part_build_folder_by_id(current_document_root(), build_id)


def drawings_to_copy(client: ApiClient, source_id: str, candidate: PartBuild) -> list[Path]:
    """The original build's drawings, checked before saving so Save As never half-copies."""
    with api_context(client):
        root = current_document_root()
        drawings = customer_drawings(root, source_id) or []
        if not drawings:
            raise ValueError(
                "No manufacturing drawings are on file for the original build. "
                "Uncheck Copy manufacturing drawings to save without them."
            )
        part_build_target(root, candidate)
    return drawings


def copy_drawings(client: ApiClient, build_id: str, drawings: list[Path]) -> str:
    """Copy into the new build's folder; any failure is returned as text, never raised."""
    try:
        folder = part_folder(client, build_id)
        results = add_documents(folder, drawings, folder / DRAWINGS_FOLDER)
        if any(item.error for item in results):
            raise DocumentStoreError(describe_added(results, folder))
    except (RuntimeError, OSError, ValueError) as error:
        return str(error)
    return ""


def planned_folder_move(client: ApiClient, build: PartBuild) -> tuple[Path, PurePosixPath] | None:
    """Where the saved part's folder would move to, or None when there is nothing to offer."""
    try:
        with api_context(client):
            root = current_document_root()
            return planned_move(root, PART_BUILD, build.entity_id, part_build_target(root, build))
    except (DocumentStoreError, DatabaseError, ValueError, OSError):
        return None


def move_part_folder(client: ApiClient, build: PartBuild) -> Path:
    with api_context(client):
        root = current_document_root()
        return move_record_folder(root, PART_BUILD, build.entity_id, part_build_target(root, build))


class DrawingsPanel(RequestOwner, QWidget):
    """The Manufacturing Drawings list and its buttons, kept apart from the page's request so adding
    a drawing never freezes the build being edited."""

    def __init__(self, client: ApiClient | None) -> None:
        super().__init__()
        self.client = client
        self.build_id = ""
        self.paths: list[Path] = []
        self.buttons: dict[str, QPushButton] = {}
        self.setAcceptDrops(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.list = table(["File", "Modified"], multiple=True)
        self.list.setMaximumHeight(130)
        self.list.doubleClicked.connect(lambda _index: self.open_selected())
        row.addWidget(self.list, 1)
        column = QVBoxLayout()
        for text, action in (
            ("Add Drawings...", self.browse), ("Open", self.open_selected),
            ("Show in Explorer", self.show_selected), ("Remove Selected...", self.remove_selected),
        ):
            control = QPushButton(text)
            control.setEnabled(False)
            control.setToolTip("Requires a connected workspace; not yet migrated.")
            control.clicked.connect(lambda checked=False, fn=action: fn())
            self.buttons[text] = control
            column.addWidget(control)
        row.addLayout(column)
        layout.addLayout(row)
        self.status = hint("")
        layout.addWidget(self.status)
        if client is not None:
            for control in self.buttons.values():
                control.setEnabled(True)
                control.setToolTip("")
            self.show_status(DrawingList([], "Save the part build, then drop or add the clean manufacturing drawing(s)."))

    def start(self, action, finished) -> None:
        # Queue behind a running request so a second click is never silently lost.
        self.launch(action, finished, self.failed, queue=True)

    def say(self, text: str, warn: bool) -> None:
        set_notice(self.status, text, warning=warn)

    def failed(self, error: Exception) -> None:
        self.say(str(error), True)

    def show_status(self, drawings: DrawingList) -> None:
        self.paths = drawings.paths
        self.list.setRowCount(len(drawings.paths))
        for row, path in enumerate(drawings.paths):
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            except OSError:
                modified = ""
            self.list.setItem(row, 0, QTableWidgetItem(path.name))
            self.list.setItem(row, 1, QTableWidgetItem(modified))
        self.say(drawings.message, drawings.warn)

    def set_build(self, build_id: str) -> None:
        self.build_id = build_id
        self.show_status(DrawingList([], ""))
        self.refresh()

    def refresh(self) -> None:
        client, build_id = self.client, self.build_id
        if client is None:
            return
        if not build_id:
            self.show_status(list_drawings(client, ""))
            return

        def listed(drawings: DrawingList) -> None:
            # A listing for a build that is no longer shown must not be acted on.
            if build_id == self.build_id:
                self.show_status(drawings)

        self.start(lambda: list_drawings(client, build_id), listed)

    def selected(self) -> list[Path]:
        rows = sorted({index.row() for index in self.list.selectionModel().selectedRows()})
        selected = [self.paths[row] for row in rows if row < len(self.paths)]
        if not selected:
            QMessageBox.information(self, _TITLE, "Select a drawing first.")
        return selected

    def saved(self) -> bool:
        if not self.build_id:
            QMessageBox.information(self, _TITLE, "Save the part build first.")
        return bool(self.build_id)

    def browse(self) -> None:
        if self.saved():
            chosen, _filter = QFileDialog.getOpenFileNames(self, "Add Manufacturing Drawings")
            if chosen:
                self.add([Path(item) for item in chosen])

    def add(self, files: list[Path]) -> None:
        client, build_id = self.client, self.build_id
        if client is None or not self.saved():
            return

        def added(problems: str) -> None:
            self.refresh()
            if problems:
                QMessageBox.warning(self, _TITLE, problems)

        self.start(lambda: add_drawings(client, build_id, files), added)

    def open_selected(self) -> None:
        for path in self.selected():
            open_document(self, _TITLE, path)

    def show_selected(self) -> None:
        rows = {index.row() for index in self.list.selectionModel().selectedRows()}
        client, build_id = self.client, self.build_id
        if rows:
            self.reveal(self.paths[min(rows)])
        elif client is not None and self.saved():
            self.start(lambda: drawings_folder(client, build_id), self.reveal)

    def reveal(self, target: Path) -> None:
        try:
            show_in_file_manager(target)
        except OSError as error:
            QMessageBox.critical(self, _TITLE, str(error))

    def remove_selected(self) -> None:
        selected = self.selected()
        client, build_id = self.client, self.build_id
        if not selected or client is None:
            return
        names = "\n".join(path.name for path in selected)
        if QMessageBox.question(
            self, "Remove Manufacturing Drawings",
            f"Permanently delete these stored drawing copies from this part revision?\n\n{names}\n\n"
            "This cannot be undone and affects the shared document folder on all computers. "
            "Original source files and Inspection Plan working copies are left untouched.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return

        def removed(errors: list[str]) -> None:
            self.refresh()
            if errors:
                QMessageBox.critical(
                    self, "Remove Manufacturing Drawings",
                    "Could not remove the following drawing(s):\n\n" + "\n".join(errors),
                )

        self.start(lambda: remove_drawings(client, build_id, selected), removed)

    def dragEnterEvent(self, event) -> None:
        if self.client is not None and event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        files = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        if files:
            event.acceptProposedAction()
            self.add(files)
