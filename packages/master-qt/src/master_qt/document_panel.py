"""A record's stored files: list, add, open, show in Explorer and remove.

Part Builder shows a build's manufacturing drawings and PO Builder a PO's customer documents. Each
page supplies a `DocumentSource` that says where the files live and how to talk about them, and places
a `DocumentStrip`: one boxed line that slides open to the file list, or a `DocumentFlyout`: a drawer
that slides in over the page from its right edge (Employee Registry).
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

from erp_api.client import ApiClient
from qms_common.documents import add_documents, describe_added, show_in_file_manager

from .opening import open_document
from .requests import RequestOwner
from .side_flyout import SideFlyout
from .widgets import DisclosureButton, ElidedLabel, IconButton, SlideDrawer, set_notice, table

ROW_HEIGHT = 26
VISIBLE_ROWS = 3


@dataclass
class DocumentList:
    paths: list[Path]
    message: str
    warn: bool = False


@dataclass(frozen=True)
class DocumentSource:
    """Where a record's files live and the words used for them.

    `listing(client, "")` must answer without a request: it is the message shown before the record is
    saved. `folder(client, key)` creates the record's folder if needed and returns where files are added.
    With `pending`, files added before the first Save are held and filed by `file_pending`.
    """

    title: str
    noun: str
    add_label: str
    save_first: str
    listing: Callable[[ApiClient, str], DocumentList]
    folder: Callable[[ApiClient, str], Path]
    remove_question: str
    remove_note: str
    misplaced: str
    pending: bool = False
    pending_message: str = ""


def file_documents(client: ApiClient, source: DocumentSource, key: str, files: list[Path]) -> tuple[list[Path], str]:
    """Copy files into the record's folder; returns the sources not added and a description of the add."""
    folder = source.folder(client, key)
    results = add_documents(folder, files, folder)
    failed = [item.source for item in results if item.result is None]
    return failed, describe_added(results, folder) if failed else ""


def delete_documents(client: ApiClient, source: DocumentSource, key: str, selected: list[Path]) -> list[str]:
    folder = source.folder(client, key)
    errors = []
    for path in selected:
        try:
            if path.parent.resolve() != folder.resolve() or not path.is_file():
                raise OSError(source.misplaced)
            path.unlink()
        except OSError as error:
            errors.append(f"{path.name}: {error}")
    return errors


def modified_text(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        return ""


class DocumentPanel(RequestOwner, QWidget):
    """A record's file list with its actions, kept apart from the page's request so adding a file never
    freezes the record being edited.

    One line holds a caret with the title, a summary and icon buttons; the caret slides the file list
    open below. `DocumentStrip` boxes the panel for a page.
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
        self.paths: list[Path] = []
        self.buttons: dict[str, QAbstractButton] = {}
        self._expanded = False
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
            self.listing = source.listing(client, "")
            self.render()

    def _actions(self) -> tuple[tuple[str, str, Callable[[], None], str], ...]:
        """(glyph, name, action, tooltip) for each file action, in button order."""
        noun = self.source.noun
        return (
            ("ph.file-plus-light", self.source.add_label, self.browse, "Copy files in. You can also drop files here."),
            ("ph.arrow-square-out-light", "Open", self.open_selected, f"Open the selected {noun}(s)."),
            ("ph.folder-open-light", "Show in Explorer", self.show_selected,
             "Show the selected file, or the folder, in File Explorer."),
            ("ph.trash-light", "Remove Selected...", self.remove_selected,
             "Delete the selected stored copies from the shared folder."),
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
        stored = list(self.listing.paths)
        held = [path for path in self.pending if path not in stored]
        rows = [(path, modified_text(path)) for path in stored] + [
            (path, "Filed on Save" if path.is_file() else "Missing source - remove or restore") for path in held
        ]
        self.paths = [path for path, _ in rows]
        self.list.setRowCount(len(rows))
        for row, (path, detail) in enumerate(rows):
            self.list.setItem(row, 0, QTableWidgetItem(path.name))
            self.list.setItem(row, 1, QTableWidgetItem(detail))
        message, warn = self.listing.message, self.listing.warn
        if self.pending:
            message, warn = self.source.pending_message.format(count=len(self.pending)), False
            if any(not path.is_file() for path in self.pending):
                message += " A source file is missing; restore it or remove it from this list."
                warn = True
        self.status.setToolTip(message)
        if not self.expanded and self.paths and not warn:
            count = f"{len(self.paths)} file{'s' if len(self.paths) != 1 else ''}"
            if len(self.pending) == len(self.paths):
                count += " to file on Save"
            elif self.pending:
                count += f" ({len(self.pending)} to file on Save)"
            message = f"{count} - " + ", ".join(path.name for path in self.paths)
        self.say(message, warn)
        self.listed.emit(len(self.paths))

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
            self.listing = source.listing(client, "")
            self.render()
            return

        def listed(listing: DocumentList) -> None:
            # A listing for a record that is no longer shown must not be acted on.
            if key == self.key:
                self.listing = listing
                self.render()

        self.start(lambda: source.listing(client, key), listed)

    def selected(self) -> list[Path]:
        rows = sorted({index.row() for index in self.list.selectionModel().selectedRows()})
        selected = [self.paths[row] for row in rows if row < len(self.paths)]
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

    def open_selected(self) -> None:
        for path in self.selected():
            open_document(self, self.source.title, path)

    def show_selected(self) -> None:
        rows = {index.row() for index in self.list.selectionModel().selectedRows()}
        client, key, source = self.client, self.key, self.source
        if rows and min(rows) < len(self.paths):
            self.reveal(self.paths[min(rows)])
        elif client is not None and self.saved():
            self.start(lambda: source.folder(client, key), self.reveal)

    def reveal(self, target: Path) -> None:
        try:
            show_in_file_manager(target)
        except OSError as error:
            QMessageBox.critical(self, self.source.title, str(error))

    def remove_selected(self) -> None:
        selected = self.selected()
        client, key, source = self.client, self.key, self.source
        if not selected or client is None:
            return
        held = [path for path in selected if path in self.pending]
        stored = [path for path in selected if path not in held]
        if stored:
            title = f"Remove {source.title}"
            names = "\n".join(path.name for path in stored)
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

        self.start(lambda: delete_documents(client, source, key, stored), removed)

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
    on file and icon buttons add, open, show and remove. `panel` is the `DocumentPanel` doing the work.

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
        self.tab.set_count(len(self.panel.paths))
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
