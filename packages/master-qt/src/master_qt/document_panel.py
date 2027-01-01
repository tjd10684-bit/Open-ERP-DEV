"""A record's stored files: list, add, open, send back, show in Explorer and remove.

Part Builder shows a build's manufacturing drawings, PO Builder a PO's customer documents, Job Builder a
job's documents and Employee Registry an employee's files. The files live in the workspace's document
folder and are reached only through the Open ERP API, so each one follows its screen's role rules and the
same code serves a local workspace and the shop server. Open downloads a copy (see `opened_files`);
changes saved in it are offered back when the user returns to Open ERP.

Each page supplies a `DocumentSource` that names the record type and the words used for its files, and
places a `DocumentStrip`: one boxed line that slides open to the file list, or a `DocumentFlyout`: a
drawer that slides in over the page from its right edge (Employee Registry).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractButton, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPushButton, QTableWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, ApiError, FileEntry, RecordFolderMove
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError, current_document_root, to_absolute
from qms_common.documents import show_in_file_manager

from . import opened_files
from .opening import open_document
from .requests import RequestOwner, api_context
from .side_flyout import SideFlyout
from .widgets import DisclosureButton, ElidedLabel, IconButton, SlideDrawer, set_notice, table

ROW_HEIGHT = 26
VISIBLE_ROWS = 3
RECYCLED = (
    "They move to the document folder's recycle area, where they are kept for 90 days, and leave this list "
    "on every computer."
)
REMOVE_NOTE = f"{RECYCLED} Original source files are left untouched."
NO_FOLDER = "Set up the document folder (Database > Document Management) to keep {noun}s."
NOT_ON_THIS_COMPUTER = (
    "These {noun}s are kept on the Open ERP server, so there is no folder on this computer to show. "
    "Use Open to work on a copy."
)


@dataclass
class DocumentList:
    """A record's stored files, the status line about them and their folder ("" until one exists)."""

    files: list[FileEntry]
    message: str
    warn: bool = False
    folder: str = ""


@dataclass(frozen=True)
class DocumentSource:
    """Which record folder holds the files, and the words used for them.

    `record_type` is a `qms_common.record_folders` type; `subfolder` is a folder inside the record's
    (Part Builder keeps drawings in DRAWINGS). `unsaved` is the status before the record's first Save
    and `empty` the status when nothing is on file. With `pending`, files added before the first Save
    are held and filed by `file_pending`.
    """

    title: str
    noun: str
    add_label: str
    save_first: str
    record_type: str
    unsaved: str
    empty: str
    remove_question: str
    remove_note: str = REMOVE_NOTE
    subfolder: str = ""
    warn_empty: bool = True
    pending: bool = False
    pending_message: str = ""


@dataclass(frozen=True)
class FolderMoveOffer:
    """A folder check happens after the save; its failure must not look like a failed save."""

    move: RecordFolderMove | None = None
    error: str = ""

    def confirm(self, parent: QWidget, title: str, saved: str) -> RecordFolderMove | None:
        if self.error:
            QMessageBox.warning(parent, title, f"{saved}, but its folder could not be checked for a move:\n{self.error}")
        if self.move is not None and QMessageBox.question(
            parent, title, "This record's folder no longer matches its details.\n\n"
            f"Rename\n{self.move.path}\nto\n{self.move.to}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            return self.move
        return None


def folder_move_offer(client: ApiClient, record_type: str, key: str) -> FolderMoveOffer:
    try:
        return FolderMoveOffer(client.plan_record_folder_move(record_type, key))
    except ApiError as error:
        return FolderMoveOffer(error=str(error))


def inside(path: str, folder: str) -> bool:
    """`path` is directly or deeper inside the document-folder `folder`."""
    return bool(folder) and path.startswith(folder + "/")


def _error_kind(error: ApiError) -> str:
    return error.detail.get("error", "") if isinstance(error.detail, dict) else ""


def list_record_files(client: ApiClient, source: DocumentSource, key: str) -> DocumentList:
    """The files stored for a saved record; never creates its folder. Refusals become the status line."""
    if not key:
        return DocumentList([], source.unsaved)
    try:
        folder = client.record_folder(source.record_type, key)
        if folder is None:
            return DocumentList([], source.empty, source.warn_empty)
        if source.subfolder:
            folder = f"{folder}/{source.subfolder}"
        try:
            entries = client.list_files(folder)
        except ApiError as error:
            if error.status != 404:
                raise
            entries = []
    except ApiError as error:
        if _error_kind(error) == "no_folder":
            return DocumentList([], NO_FOLDER.format(noun=source.noun), True)
        return DocumentList([], f"{source.title} are unavailable: {error}", True)
    files = sorted((entry for entry in entries if not entry.is_folder), key=lambda entry: entry.name.casefold())
    if not files:
        return DocumentList([], source.empty, source.warn_empty, folder)
    return DocumentList(files, f"{len(files)} {source.noun}(s) in {folder}", folder=folder)


def file_documents(
    client: ApiClient, source: DocumentSource, key: str, files: list[Path], *, stored_names: list[str] | None = None,
) -> tuple[list[Path], str]:
    """Add copies of files to the record's folder, making it if needed.

    Append the actual names added or reused to ``stored_names``, even on partial success.
    Returns the files not added and, when there are any, a line per file saying what happened.
    """
    folder = client.record_folder(source.record_type, key, create=True)
    if source.subfolder:
        folder = f"{folder}/{source.subfolder}"
    failed: list[Path] = []
    lines: list[str] = []
    for path in files:
        if path.is_dir():
            failed.append(path)
            lines.append(f"Not added: {path.name} is a folder; add the files inside it.")
            continue
        try:
            saved = client.add_file(f"{folder}/{path.name}", path)
        except ApiError as error:
            failed.append(path)
            lines.append(f"Not added: {path.name}: {error}")
            continue
        name = saved.path.rsplit("/", 1)[-1]
        if stored_names is not None:
            stored_names.append(name)
        lines.append(f"Added: {name}" if saved.changed else f"Already there: {name}")
    return failed, "\n".join(lines) if failed else ""


def delete_documents(client: ApiClient, selected: list[FileEntry]) -> list[str]:
    """Move stored files to the recycle area; returns a line for each file that could not be removed."""
    errors = []
    for entry in selected:
        try:
            client.delete_file(entry.path)
        except ApiError as error:
            errors.append(f"{entry.name}: {error}")
    return errors


def local_record_folder(client: ApiClient, record_type: str, key: str) -> Path:
    """Show the linked folder if accessible here; never create an alternative on this PC."""
    root = local_location(client, "")
    if root is not None:
        folder = client.record_folder(record_type, key, create=True)
        if folder:
            local = to_absolute(root, folder)
            if local.is_dir():
                return local
    raise DocumentStoreError("This workspace's document folder is not available in File Explorer on this PC.")


def local_location(client: ApiClient, path: str) -> Path | None:
    """Where a document-folder path is on this computer, or None when it cannot be reached from here
    (a shop server's files, unless its document folder is shared to this computer)."""
    try:
        with api_context(client):
            root = current_document_root()
    except (DatabaseError, DocumentStoreError, OSError, ValueError):
        return None
    target = root.joinpath(*path.split("/")) if path else root
    return target if target.exists() else None


def modified_text(entry: FileEntry) -> str:
    try:
        return datetime.fromisoformat(entry.modified).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


class DocumentPanel(RequestOwner, QWidget):
    """A record's file list with its actions, kept apart from the page's request so adding a file never
    freezes the record being edited.

    One line holds a caret with the title, a summary and icon buttons; the caret slides the file list
    open below. `DocumentStrip` boxes the panel for a page. Stored files are `FileEntry` rows; files
    held for the first Save are local `Path` rows after them.
    """

    pending_added = Signal()
    # The number of files shown, after every render.
    listed = Signal(int)

    def __init__(self, client: ApiClient | None, source: DocumentSource) -> None:
        super().__init__()
        self.client = client
        self.source = source
        self.key = ""
        self.listing = DocumentList([], "")
        self.pending: list[Path] = []
        self.entries: list[FileEntry | Path] = []
        self.buttons: dict[str, QAbstractButton] = {}
        self._expanded = False
        self._watching_copies = False
        self.setAcceptDrops(True)
        self.status = ElidedLabel()
        self.list = table(["File", "Modified"], multiple=True)
        self.list.doubleClicked.connect(lambda _index: self.open_selected())
        self.list.verticalHeader().setDefaultSectionSize(ROW_HEIGHT)
        self.list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.list.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.list.setMinimumHeight(0)
        self._build()
        if client is not None:
            self.listing = list_record_files(client, source, "")
            self.render()

    def _actions(self) -> tuple[tuple[str, str, Callable[[], None], str], ...]:
        """(glyph, name, action, tooltip) for each file action, in button order."""
        noun = self.source.noun
        return (
            ("ph.file-plus-light", self.source.add_label, self.browse, "Copy files in. You can also drop files here."),
            ("ph.arrow-square-out-light", "Open", self.open_selected,
             f"Open a copy of the selected {noun}(s). Changes you save in it are offered back when you return."),
            ("ph.upload-simple-light", "Send Back Changes", self.send_back,
             f"Send back changes saved in {noun}s opened from this list."),
            ("ph.folder-open-light", "Show in Explorer", self.show_selected,
             "Show the selected file, or the folder, in File Explorer when it is on this computer."),
            ("ph.trash-light", "Remove Selected...", self.remove_selected,
             f"Move the selected {noun}(s) to the recycle area, where they are kept for 90 days."),
        )

    def _add_action(self, control: QAbstractButton, text: str, action: Callable[[], None], detail: str) -> None:
        control.setToolTip(f"{text}: {detail}" if self.client is not None else f"{text}: Requires a connected workspace.")
        control.clicked.connect(lambda checked=False, fn=action: fn())
        control.setEnabled(self.client is not None)
        self.buttons[text] = control

    def _build(self) -> None:
        """One line: the caret and title, the status and icon buttons; the list slides open below."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.toggle = DisclosureButton(self.source.title)
        self.toggle.setToolTip(f"Show or hide the {self.source.noun} list.")
        self.toggle.clicked.connect(lambda: self.set_expanded(not self._expanded))
        head.addWidget(self.toggle)
        head.addWidget(self.status, 1)
        for glyph, text, action, detail in self._actions():
            control = IconButton(glyph, text)
            self._add_action(control, text, action, detail)
            head.addWidget(control)
        layout.addLayout(head)
        # The gap rides inside the drawer so the list slides in from under the header without a jump.
        self.drawer = SlideDrawer(self.list, gap=6)
        self.drawer.animation.valueChanged.connect(self.toggle.set_progress)
        layout.addWidget(self.drawer)

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        if expanded == self._expanded:
            return
        self._expanded = expanded
        if expanded:
            frame = 2 * self.list.frameWidth()
            self.list.setFixedHeight(self.list.horizontalHeader().sizeHint().height() + ROW_HEIGHT * VISIBLE_ROWS + frame)
        self.drawer.set_expanded(expanded, self.isVisible())
        self.render()

    def start(self, action, finished) -> None:
        # Queue behind a running request so a second click is never silently lost.
        self.launch(action, finished, self.failed, queue=True)

    def queue_folder_move(self, action, moved, failed) -> None:
        """Move the record's folder once this panel's queued listing and filing are done.

        Windows refuses to rename a folder while another thread is reading it.
        """
        self.launch(action, moved, failed, queue=True)

    def say(self, text: str, warn: bool) -> None:
        set_notice(self.status, text, warning=warn)

    def failed(self, error: Exception) -> None:
        self.say(str(error), True)

    def render(self) -> None:
        """Show the stored files, then any held for the first Save, and the status message."""
        rows: list[tuple[FileEntry | Path, str]] = [(entry, modified_text(entry)) for entry in self.listing.files]
        rows += [
            (path, "Filed on Save" if path.is_file() else "Missing source - remove or restore") for path in self.pending
        ]
        self.entries = [item for item, _ in rows]
        self.list.setRowCount(len(rows))
        for row, (item, detail) in enumerate(rows):
            self.list.setItem(row, 0, QTableWidgetItem(item.name))
            self.list.setItem(row, 1, QTableWidgetItem(detail))
        message, warn = self.listing.message, self.listing.warn
        if self.pending:
            message, warn = self.source.pending_message.format(count=len(self.pending)), False
            if any(not path.is_file() for path in self.pending):
                message += " A source file is missing; restore it or remove it from this list."
                warn = True
        self.status.setToolTip(message)
        if not self.expanded and self.entries and not warn:
            count = f"{len(self.entries)} file{'s' if len(self.entries) != 1 else ''}"
            if len(self.pending) == len(self.entries):
                count += " to file on Save"
            elif self.pending:
                count += f" ({len(self.pending)} to file on Save)"
            message = f"{count} - " + ", ".join(item.name for item in self.entries)
        self.say(message, warn)
        self.listed.emit(len(self.entries))

    def set_record(self, key: str) -> None:
        """Show another record's files; files held for the previous record are dropped."""
        self.key = key
        self.pending = []
        self.listing = DocumentList([], "")
        self.render()
        self.refresh()

    def refresh(self) -> None:
        client, key, source = self.client, self.key, self.source
        if client is None:
            return
        if not key:
            self.listing = list_record_files(client, source, "")
            self.render()
            return

        def listed(listing: DocumentList) -> None:
            # A listing for a record that is no longer shown must not be acted on.
            if key == self.key:
                self.listing = listing
                self.render()

        self.start(lambda: list_record_files(client, source, key), listed)

    def selected(self) -> list[FileEntry | Path]:
        rows = sorted({index.row() for index in self.list.selectionModel().selectedRows()})
        selected = [self.entries[row] for row in rows if row < len(self.entries)]
        if not selected:
            self.set_expanded(True)
            QMessageBox.information(self, self.source.title, f"Select a {self.source.noun} first.")
        return selected

    def saved(self) -> bool:
        if not self.key:
            QMessageBox.information(self, self.source.title, self.source.save_first)
        return bool(self.key)

    def browse(self) -> None:
        if self.client is None or not (self.source.pending or self.saved()):
            return
        chosen, _filter = QFileDialog.getOpenFileNames(self, f"Add {self.source.title}")
        if chosen:
            self.add([Path(item) for item in chosen])

    def add(self, files: list[Path]) -> None:
        if self.client is None or not files:
            return
        if self.source.pending and (not self.key or self.pending):
            self.hold(files)
        elif self.saved():
            self.file(files)

    def hold(self, files: list[Path]) -> None:
        """Keep files to copy into the folder on Save; folders and missing files are refused."""
        known = {path.resolve() for path in self.pending}
        added, errors = False, []
        for path in files:
            if not path.is_file():
                errors.append(f"{path}: Select an existing file, not a folder.")
            elif path.resolve() not in known:
                self.pending.append(path.resolve())
                known.add(path.resolve())
                added = True
        self.render()
        if added:
            self.pending_added.emit()
        if errors:
            QMessageBox.warning(self, self.source.title, "\n".join(errors))

    def file(self, files: list[Path], *, keep_failed: bool = False) -> None:
        """Copy files into the shown record's folder. With `keep_failed`, files not copied stay held."""
        client, key, source = self.client, self.key, self.source
        if client is None or not key or not files:
            return

        def done(outcome: tuple[list[Path], str]) -> None:
            failed, problems = outcome
            if keep_failed and key == self.key:
                self.pending = [path for path in failed if path not in self.pending] + self.pending
            self.refresh()
            if problems:
                QMessageBox.warning(self, source.title, problems)

        def broken(error: Exception) -> None:
            if keep_failed and key == self.key:
                self.pending = [path for path in files if path not in self.pending] + self.pending
                self.render()
            self.failed(error)

        self.launch(lambda: file_documents(client, source, key, files), done, broken, queue=True)

    def file_pending(self, held: list[Path]) -> None:
        """After the first Save, copy the files held for it into the new record's folder."""
        self.file(held, keep_failed=True)

    def _watch_copies(self) -> opened_files.OpenedFiles:
        copies = opened_files.tracker()
        if not self._watching_copies:
            copies.sent.connect(self._copy_sent)
            self._watching_copies = True
        return copies

    def _copy_sent(self, client: ApiClient, path: str) -> None:
        if client is self.client and inside(path, self.listing.folder):
            self.refresh()

    def open_selected(self) -> None:
        """Open held files where they are, and a downloaded copy of each stored file."""
        selected = self.selected()
        for path in (item for item in selected if isinstance(item, Path)):
            open_document(self, self.source.title, path)
        stored = [item for item in selected if isinstance(item, FileEntry)]
        client, title = self.client, self.source.title
        if not stored or client is None:
            return
        copies = self._watch_copies()
        earlier = [copies.latest(client, entry.path) for entry in stored]
        home = copies.home

        def fetch() -> list[opened_files.OpenedCopy | Exception]:
            results: list[opened_files.OpenedCopy | Exception] = []
            for entry, previous in zip(stored, earlier):
                try:
                    results.append(opened_files.fetch_copy(client, entry.path, previous, home))
                except (ApiError, OSError) as error:
                    results.append(error)
            return results

        def fetched(results: list[opened_files.OpenedCopy | Exception]) -> None:
            problems = []
            for entry, result in zip(stored, results):
                if isinstance(result, Exception):
                    problems.append(f"{entry.name}: {result}")
                else:
                    copies.track(result)
                    open_document(self, title, result.local)
            if problems:
                QMessageBox.critical(self, title, "Could not open:\n\n" + "\n".join(problems))

        self.start(fetch, fetched)

    def send_back(self) -> None:
        """Offer back every copy opened from this record whose changes have not been sent yet."""
        client, folder = self.client, self.listing.folder
        if client is None:
            return
        self._watch_copies().check(
            self, lambda copy: copy.client is client and inside(copy.path, folder), asked=True,
        )

    def show_selected(self) -> None:
        client, key, source = self.client, self.key, self.source
        if client is None:
            return
        rows = {index.row() for index in self.list.selectionModel().selectedRows()}
        target: str | None = None
        if rows and min(rows) < len(self.entries):
            item = self.entries[min(rows)]
            if isinstance(item, Path):
                self.reveal(item)
                return
            target = item.path
        elif not self.saved():
            return

        def locate() -> Path | None:
            if target is not None:
                return local_location(client, target)
            # Never make a folder on a server just to say it cannot be shown here.
            if local_location(client, "") is None:
                return None
            folder = client.record_folder(source.record_type, key, create=True)
            inner = local_location(client, f"{folder}/{source.subfolder}") if source.subfolder else None
            return inner or local_location(client, folder)

        def located(local: Path | None) -> None:
            if local is None:
                QMessageBox.information(self, source.title, NOT_ON_THIS_COMPUTER.format(noun=source.noun))
            else:
                self.reveal(local)

        self.start(locate, located)

    def reveal(self, target: Path) -> None:
        try:
            show_in_file_manager(target)
        except OSError as error:
            QMessageBox.critical(self, self.source.title, str(error))

    def remove_selected(self) -> None:
        selected = self.selected()
        client, source = self.client, self.source
        if not selected or client is None:
            return
        held = [item for item in selected if isinstance(item, Path)]
        stored = [item for item in selected if isinstance(item, FileEntry)]
        if stored:
            title = f"Remove {source.title}"
            names = "\n".join(entry.name for entry in stored)
            if QMessageBox.question(
                self, title, f"{source.remove_question}\n\n{names}\n\n{source.remove_note}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return

        if held:
            self.pending = [path for path in self.pending if path not in held]
            self.render()
        if not stored:
            return

        def removed(errors: list[str]) -> None:
            self.refresh()
            if errors:
                QMessageBox.critical(
                    self, title, f"Could not remove the following {source.noun}(s):\n\n" + "\n".join(errors),
                )

        self.start(lambda: delete_documents(client, stored), removed)

    def dragEnterEvent(self, event) -> None:
        if self.client is not None and event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        files = dropped_files(event)
        if files:
            event.acceptProposedAction()
            self.add(files)


def dropped_files(event) -> list[Path]:
    return [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]


class DocumentStrip(QGroupBox):
    """A page's documents as one boxed line: the title slides the file list open, a summary says what is
    on file and icon buttons add, open, send back, show and remove. `panel` is the `DocumentPanel` doing
    the work.

    Files dropped on the strip are added. Pass `drop_area` (such as the page body) to take files dropped
    anywhere on it too; fields inside it must refuse drops (`setAcceptDrops(False)`) to let them through.
    """

    def __init__(
        self, client: ApiClient | None, source: DocumentSource, *, drop_area: QWidget | None = None,
    ) -> None:
        # Untitled: the strip's title button names the box.
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        self.panel = DocumentPanel(client, source)
        layout.addWidget(self.panel)
        self.setAcceptDrops(True)
        if drop_area is not None and client is not None:
            drop_area.setAcceptDrops(True)
            drop_area.installEventFilter(self)

    def dragEnterEvent(self, event) -> None:
        self.panel.dragEnterEvent(event)

    def dropEvent(self, event) -> None:
        self.panel.dropEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.DragEnter, QEvent.Type.Drop):
            (self.dragEnterEvent if event.type() == QEvent.Type.DragEnter else self.dropEvent)(event)
            if event.isAccepted():
                return True
        return super().eventFilter(watched, event)


class DocumentListPanel(DocumentPanel):
    """The same files and actions laid out to stay open: the status, the list, then labelled buttons.

    For a `DocumentFlyout`, which does the sliding itself.
    """

    def _build(self) -> None:
        self._expanded = True
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self.status)
        layout.addWidget(self.list, 1)
        # Two per row, so the buttons fit a narrow drawer.
        buttons = QGridLayout()
        buttons.setSpacing(6)
        for index, (_glyph, text, action, detail) in enumerate(self._actions()):
            control = QPushButton(text)
            if index == 0:
                control.setObjectName("primaryAction")
            self._add_action(control, text, action, detail)
            buttons.addWidget(control, index // 2, index % 2)
        layout.addLayout(buttons)

    def set_expanded(self, expanded: bool) -> None:
        """Always open; the drawer around it opens and closes."""


class DocumentFlyout(SideFlyout):
    """A record's files in a drawer that slides in over the page from its right edge (see `SideFlyout`).

    The edge tab counts the files on file. Files dropped on the tab, the drawer or `drop_area` are added
    and the drawer opens to show them; fields inside `drop_area` must refuse drops
    (`setAcceptDrops(False)`) to let them through. `panel` is the `DocumentListPanel` doing the work.
    """

    _drop_targets: list[QWidget] = []

    def __init__(
        self, host: QWidget, client: ApiClient | None, source: DocumentSource, *,
        drop_area: QWidget | None = None, width: int = 380,
    ) -> None:
        panel = DocumentListPanel(client, source)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        head = QHBoxLayout()
        title = QLabel(source.title)
        title.setObjectName("panelTitle")
        head.addWidget(title)
        subtitle = ElidedLabel()
        head.addWidget(subtitle, 1)
        close = IconButton("ph.x-light", "Close", f"Hide the {source.noun} drawer (Esc).")
        head.addWidget(close)
        layout.addLayout(head)
        drop = QLabel(
            f"Drop files here, or choose {source.add_label}\nCopies are stored; your originals stay where they are."
        )
        drop.setObjectName("dropHint")
        drop.setAlignment(Qt.AlignmentFlag.AlignCenter)
        drop.setWordWrap(True)
        layout.addWidget(drop)
        layout.addWidget(panel, 1)
        super().__init__(host, body, source.title, "ph.paperclip-light", width=width)
        self.panel = panel
        self.subtitle = subtitle
        close.clicked.connect(lambda: self.set_expanded(False))
        self.panel.listed.connect(self.tab.set_count)
        self.tab.set_count(len(self.panel.entries))
        self.tab.setEnabled(client is not None)
        self._drop_targets: list[QWidget] = []
        if client is not None:
            self._drop_targets = [self, self.tab] + ([drop_area] if drop_area is not None else [])
            for target in self._drop_targets:
                target.setAcceptDrops(True)
                if target is not self:
                    target.installEventFilter(self)

    def set_record(self, key: str, name: str = "") -> None:
        """Show another record's files; `name` labels the drawer."""
        self.subtitle.setText(name)
        self.panel.set_record(key)

    def dragEnterEvent(self, event) -> None:
        self.panel.dragEnterEvent(event)

    def dropEvent(self, event) -> None:
        files = dropped_files(event)
        if files and self.panel.client is not None:
            event.acceptProposedAction()
            self.set_expanded(True)
            self.panel.add(files)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched in self._drop_targets and event.type() in (QEvent.Type.DragEnter, QEvent.Type.Drop):
            (self.dragEnterEvent if event.type() == QEvent.Type.DragEnter else self.dropEvent)(event)
            if event.isAccepted():
                return True
        return super().eventFilter(watched, event)
