"""Copies of stored files opened on this computer, and sending the changes in them back.

Open downloads a copy of a document-folder file into a private folder (`opened_files_home()`, one
subfolder per copy so two copies of one name never collide) and opens it in its app. When the user comes
back to Open ERP, copies saved since are offered back. Send Back replaces the stored file unless someone
changed it after the copy was made; then the copy can be added beside it as a new file, so nobody's work
is overwritten.

Each copy's folder holds a small marker saying which stored version it started from. Copies that are
unchanged (or discarded), closed and older than a day are tidied away; changed ones stay until sent.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from erp_api.client import ApiClient, ApiError, FileChangedError, SavedFile
from qms_common.document_store import file_sha256, workspace_file_key
from qms_common.documents import ASSISTANT_OPENABLE_EXTENSIONS

from .requests import RequestOwner

logger = logging.getLogger(__name__)

OPENED_FILES_ENV = "OPEN_ERP_OPENED_FILES"
MARKER = "open-erp-copy.json"
TIDY_AFTER = 24 * 60 * 60
TITLE = "Send Back Changes"
SEND, LATER, DISCARD, ADD_NEW = "Send Back", "Not Now", "Discard My Changes", "Add As New File"
CLOSE_ANYWAY, CANCEL = "Close Anyway", "Cancel"
NOTHING_TO_SEND = "No opened copies have changes to send back. Open a file, then change and save it in its app first."

Stamp = tuple[int, int]


def opened_files_home() -> Path:
    """``%LOCALAPPDATA%\\Open ERP\\Opened files``; OPEN_ERP_OPENED_FILES moves it (the tests do)."""
    override = os.environ.get(OPENED_FILES_ENV, "").strip()
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA", "").strip()
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "Open ERP" / "Opened files"


def stamp_of(path: Path) -> Stamp | None:
    """(modified time, size): a cheap sign that a file was saved, checked before hashing it."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


@dataclass(eq=False)
class OpenedCopy:
    """A downloaded copy. `path` is the stored file, `local` the copy here, `sha256` the stored version
    the copy last matched and `stamp` the copy's (modified time, size) at that moment."""

    client: ApiClient
    path: str
    local: Path
    sha256: str
    stamp: Stamp | None
    # The copy's stamp when the user answered Not Now; not offered again until it changes.
    dismissed: Stamp | None = None

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name

    def touched(self, include_dismissed: bool = False) -> bool:
        """The copy looks saved since it last matched (and, unless included, since Not Now)."""
        now = stamp_of(self.local)
        return now is not None and now != self.stamp and (include_dismissed or now != self.dismissed)


def measure(copy: OpenedCopy) -> tuple[Stamp | None, str]:
    """The copy's stamp and sha256, the stamp taken first so a save during hashing is noticed later."""
    stamp = stamp_of(copy.local)
    try:
        return stamp, file_sha256(copy.local)
    except OSError:
        return None, ""


def write_marker(copy: OpenedCopy, *, discarded: bool = False) -> None:
    marker = {"path": copy.path, "name": copy.local.name, "sha256": copy.sha256, "discarded": discarded}
    try:
        (copy.local.parent / MARKER).write_text(json.dumps(marker), encoding="utf-8")
    except OSError as error:
        logger.warning("Could not record the opened copy %s: %s", copy.local, error)


def download_copy(client: ApiClient, path: str, home: Path | None = None) -> OpenedCopy:
    """Download a stored file into a new private folder and record which version it is."""
    folder = (home or opened_files_home()) / uuid4().hex[:12]
    try:
        folder.mkdir(parents=True)
    except OSError as error:
        raise ApiError(f"Could not make a folder for the copy in {folder.parent}: {error}") from error
    local = folder / PurePosixPath(path).name
    try:
        sha256 = client.download_file(path, local)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    copy = OpenedCopy(client, path, local, sha256, stamp_of(local))
    write_marker(copy)
    return copy


def read_only_copy(client: ApiClient, path: str, home: Path | None = None) -> OpenedCopy:
    """Download a stored file that is only read, such as a registered certificate. Nothing is offered
    back: the copy is marked discarded, so it is tidied once closed."""
    copy = download_copy(client, path, home)
    write_marker(copy, discarded=True)
    return copy


def viewing_copy(client: ApiClient, link: str, *, expected_sha256: str | None = None) -> OpenedCopy:
    """Open a loose document or a user-entered link, never an executable or shortcut."""
    key = workspace_file_key(link)
    if PurePosixPath(key).suffix.lower() not in ASSISTANT_OPENABLE_EXTENSIONS:
        raise ApiError("This file type cannot be opened as a document.")
    copy = read_only_copy(client, key)
    if expected_sha256 is not None and copy.sha256 != expected_sha256:
        remove_copy(copy.local.parent)
        raise ApiError(f"{copy.name} has changed. Refresh before opening it.")
    return copy


def fetch_copy(client: ApiClient, path: str, previous: OpenedCopy | None, home: Path | None = None) -> OpenedCopy:
    """The copy to open: the earlier one while it holds unsent changes or still matches the stored file,
    otherwise a fresh download."""
    if previous is not None and previous.local.is_file():
        if previous.touched(include_dismissed=True) or client.file_info(path).sha256 == previous.sha256:
            return previous
    return download_copy(client, path, home)


def remove_copy(folder: Path) -> bool:
    """Delete a copy's folder, the marker last. False, leaving the rest, if a file is still open."""
    try:
        for item in sorted(folder.iterdir(), key=lambda item: item.name == MARKER):
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        folder.rmdir()
    except OSError:
        return False
    return True


def tidy(home: Path, keep: set[Path], *, now: float | None = None, age: float = TIDY_AFTER) -> list[Path]:
    """Remove copies that are unchanged or discarded, closed and older than `age` seconds.

    Copies with unsent changes and the folders in `keep` (tracked by this program) are left alone.
    Returns the folders removed.
    """
    now = time.time() if now is None else now
    try:
        folders = [folder for folder in home.iterdir() if folder.is_dir() and folder not in keep]
    except OSError:
        return []
    removed = []
    for folder in folders:
        marker = folder / MARKER
        try:
            try:
                info = json.loads(marker.read_text(encoding="utf-8"))
                since = marker.stat().st_mtime
            except (OSError, ValueError):
                # A download that never finished: nothing in it can be someone's work.
                info, since = None, folder.stat().st_mtime
            if now - since < age:
                continue
            if isinstance(info, dict) and not info.get("discarded"):
                local = folder / str(info.get("name", ""))
                if local.is_file() and file_sha256(local) != info.get("sha256"):
                    continue
        except OSError:
            continue
        if remove_copy(folder):
            removed.append(folder)
    return removed


def choose_button(parent: QWidget | None, title: str, text: str, choices: tuple[str, ...], *, escape: str) -> str:
    """Ask with one button per choice, the first being the default. Escape or closing answers `escape`."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    buttons = {box.addButton(choice, QMessageBox.ButtonRole.ActionRole): choice for choice in choices}
    box.setDefaultButton(next(iter(buttons)))
    box.setEscapeButton(next(button for button, choice in buttons.items() if choice == escape))
    box.exec()
    return buttons.get(box.clickedButton(), escape)


def _offer_text(copy: OpenedCopy) -> str:
    return (
        f"{copy.name} was changed on this computer after it was opened from Open ERP.\n\n"
        f"Send the changes back so everyone sees them?\n\nStored file: {copy.path}\nYour copy: {copy.local}"
    )


def _conflict_text(copy: OpenedCopy, error: Exception) -> str:
    if isinstance(error, FileChangedError):
        happened = "was changed in Open ERP by someone else after you opened it"
    else:
        happened = "was removed from Open ERP after you opened it"
    return (
        f"{copy.name} {happened}, so your changes were not sent back.\n\n"
        "Add your copy as a new file beside it? Nothing is overwritten."
    )


class OpenedFiles(RequestOwner, QObject):
    """The copies opened by this program, checked each time the user comes back to Open ERP.

    Use `tracker()` for the program's one instance.
    """

    # (client, stored path) after a send-back changed or added a file, so its list can refresh.
    sent = Signal(object, str)

    def __init__(self, home: Path | None = None) -> None:
        super().__init__()
        self.home = home or opened_files_home()
        self.copies: list[OpenedCopy] = []
        self._offering = False
        app = QApplication.instance()
        if app is not None:
            app.applicationStateChanged.connect(self._state_changed)
        home_folder = self.home
        self.launch(lambda: tidy(home_folder, set()), lambda _removed: None, self._tidy_failed, queue=True)

    def _tidy_failed(self, error: Exception) -> None:
        logger.warning("Could not tidy the opened copies in %s: %s", self.home, error)

    def _state_changed(self, state: Qt.ApplicationState) -> None:
        if state == Qt.ApplicationState.ApplicationActive and self.copies:
            self.check(QApplication.activeWindow())

    def latest(self, client: ApiClient, path: str) -> OpenedCopy | None:
        """The newest copy of a stored file opened through `client` that is still on this computer."""
        for copy in reversed(self.copies):
            if copy.client is client and copy.path == path and copy.local.is_file():
                return copy
        return None

    def track(self, copy: OpenedCopy) -> None:
        if copy not in self.copies:
            self.copies.append(copy)

    def forget(self, client: ApiClient) -> None:
        """Stop tracking a closed workspace's copies; their files stay for `tidy`."""
        self.copies = [copy for copy in self.copies if copy.client is not client]

    def discard(self, copy: OpenedCopy) -> None:
        """Drop a copy's changes: removed now, or tidied once its app lets go of it."""
        if copy in self.copies:
            self.copies.remove(copy)
        write_marker(copy, discarded=True)
        remove_copy(copy.local.parent)

    def check(
        self, parent: QWidget | None = None, wanted: Callable[[OpenedCopy], bool] | None = None, *,
        asked: bool = False,
    ) -> None:
        """Offer back the copies changed since they were opened or last sent.

        `asked` is the Send Back Changes button: copies are sent without a question (including ones
        answered Not Now) and the user is told what was sent, or that nothing had changed.
        """
        if self._offering:
            return
        candidates = [copy for copy in self.copies if (wanted is None or wanted(copy)) and copy.touched(asked)]
        if not candidates:
            if asked:
                QMessageBox.information(parent, TITLE, NOTHING_TO_SEND)
            return
        self._offering = True

        def measured(results: list[tuple[OpenedCopy, Stamp | None, str]]) -> None:
            changed = []
            for copy, stamp, sha256 in results:
                if stamp is None:
                    continue
                if sha256 == copy.sha256:
                    # Saved without changes: nothing to offer.
                    copy.stamp = stamp
                else:
                    changed.append((copy, stamp))
            if not changed and asked:
                QMessageBox.information(parent, TITLE, NOTHING_TO_SEND)
            self._offer(parent, changed, asked, [])

        def failed(error: Exception) -> None:
            self._offering = False
            QMessageBox.warning(parent, TITLE, f"Could not check the opened copies:\n{error}")

        self.launch(lambda: [(copy, *measure(copy)) for copy in candidates], measured, failed, queue=True)

    def _offer(
        self, parent: QWidget | None, queue: list[tuple[OpenedCopy, Stamp]], asked: bool, sent: list[str],
    ) -> None:
        """Ask about each changed copy in turn; a send finishes before the next question."""
        while queue:
            copy, stamp = queue.pop(0)
            if copy not in self.copies:
                continue
            answer = SEND if asked else choose_button(
                parent, TITLE, _offer_text(copy), (SEND, LATER, DISCARD), escape=LATER,
            )
            if answer == SEND:
                self._send(parent, copy, stamp, lambda: self._offer(parent, queue, asked, sent), sent)
                return
            if answer == DISCARD:
                self.discard(copy)
            else:
                copy.dismissed = stamp
        self._offering = False
        if asked and sent:
            QMessageBox.information(parent, TITLE, "Sent back:\n\n" + "\n".join(sent))

    def _send(
        self, parent: QWidget | None, copy: OpenedCopy, stamp: Stamp, then: Callable[[], None], sent: list[str],
    ) -> None:
        client = copy.client

        def matched(saved: SavedFile, note: str = "") -> None:
            copy.path, copy.sha256, copy.stamp, copy.dismissed = saved.path, saved.sha256, stamp, None
            write_marker(copy)
            sent.append(copy.name + note)
            self.sent.emit(client, saved.path)
            then()

        def kept(error: Exception) -> None:
            QMessageBox.warning(
                parent, TITLE,
                f"{copy.name} was not sent back:\n{error}\n\nYour copy is kept; use Send Back Changes to try again.",
            )
            copy.dismissed = stamp
            then()

        def refused(error: Exception) -> None:
            if not isinstance(error, FileChangedError) and not (isinstance(error, ApiError) and error.status == 404):
                kept(error)
                return
            if choose_button(parent, TITLE, _conflict_text(copy, error), (ADD_NEW, LATER), escape=LATER) != ADD_NEW:
                copy.dismissed = stamp
                then()
                return
            self.launch(
                lambda: client.add_file(copy.path, copy.local),
                lambda saved: matched(saved, " (added as a new file)"), kept, queue=True,
            )

        self.launch(lambda: client.replace_file(copy.path, copy.local, copy.sha256), matched, refused, queue=True)

    def unsent(self, client: ApiClient) -> list[OpenedCopy]:
        """A workspace's copies holding changes not sent back. Hashes them, so it is for closing time."""
        changed = []
        for copy in self.copies:
            if copy.client is not client or not copy.touched(include_dismissed=True):
                continue
            stamp, sha256 = measure(copy)
            if stamp is None:
                continue
            if sha256 == copy.sha256:
                copy.stamp = stamp
            else:
                changed.append(copy)
        return changed

    def confirm_close(self, parent: QWidget | None, client: ApiClient) -> bool:
        """True when the workspace may close: no unsent changes, or the user chose to close anyway."""
        if self._offering:
            QMessageBox.information(parent, TITLE, "Wait for the opened copies to finish sending back, then close.")
            return False
        changed = self.unsent(client)
        if not changed:
            return True
        names = "\n".join(copy.name for copy in changed)
        answer = choose_button(
            parent, "Unsent Changes",
            f"Changes saved in these opened files have not been sent back to Open ERP:\n\n{names}\n\n"
            f"Send them back before closing? If you close anyway, your copies stay in:\n{self.home}",
            (SEND, CLOSE_ANYWAY, CANCEL), escape=CANCEL,
        )
        if answer == SEND:
            self.check(parent, lambda copy: copy in changed, asked=True)
        return answer == CLOSE_ANYWAY


_tracker: OpenedFiles | None = None


def tracker() -> OpenedFiles:
    """The program's opened copies, made on first use."""
    global _tracker
    if _tracker is None:
        _tracker = OpenedFiles()
    return _tracker


def existing_tracker() -> OpenedFiles | None:
    """The opened copies if anything was opened or sent back yet; never makes the tracker."""
    return _tracker
