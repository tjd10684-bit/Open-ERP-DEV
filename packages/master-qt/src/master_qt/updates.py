"""Help > Check for Updates and the daily start-up check, with the shared release checks and verified downloads.

Only the windows are Qt: finding the release, checking its SHA-256 and installing measurement modules reuse
`master_front_end.updates` and `master_front_end.module_updates`, so both clients accept the same releases.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import logging
import os
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from urllib.error import URLError

from PySide6.QtCore import QObject, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from master_front_end import __version__
from master_front_end.module_updates import ModuleUpdate, ModuleUpdates, download_package
from master_front_end.updates import (
    REPOSITORY_URL, DownloadCancelled, Release, download_installer, fetch_latest_release, last_attempt,
    save_attempt, version_key,
)
from qms_common.database import get_config_dir
from qms_common.measurement_modules import current_manager

logger = logging.getLogger(__name__)
_NETWORK_ERRORS = (OSError, URLError, HTTPException, ValueError)
STARTUP_DELAY_MS = 2500
POLL_MS = 150


def _ask(parent: QWidget | None, title: str, text: str) -> bool:
    buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    return QMessageBox.question(parent, title, text, buttons) == QMessageBox.StandardButton.Yes


def _input_grabbed() -> bool:
    """A dialog, unsaved-work prompt or open list is waiting for the user; do not interrupt it."""
    app = QApplication.instance()
    return app.activeModalWidget() is not None or app.activePopupWidget() is not None


class DownloadDialog(QDialog):
    """Modal progress window; the download thread only touches a queue, never Qt."""

    def __init__(
        self, parent: QWidget | None, heading: str, total: int,
        download: Callable[[Callable[[int, int], None], Event], Path],
        on_success: Callable[[Path], None], on_failure: Callable[[Exception | None], None],
        *, title: str = "Downloading Open ERP Update",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.on_success = on_success
        self.on_failure = on_failure
        self.cancel_event = Event()
        self.events: Queue[tuple[str, object]] = Queue()
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(heading))
        self.progress = QProgressBar()
        self.progress.setRange(0, max(total, 1))
        self.progress.setMinimumWidth(360)
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        self.status = QLabel("Connecting...")
        layout.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.cancel_download)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)
        self.finished_download = False
        Thread(target=self._work, args=(download,), name="OpenERP-update-download", daemon=True).start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.timer.start(100)
        self.show()

    def _work(self, download: Callable[[Callable[[int, int], None], Event], Path]) -> None:
        try:
            path = download(lambda done, total: self.events.put(("progress", (done, total))), self.cancel_event)
        except DownloadCancelled:
            self.events.put(("cancelled", None))
        except _NETWORK_ERRORS as error:
            self.events.put(("failed", error))
        else:
            self.events.put(("done", path))

    def cancel_download(self) -> None:
        self.cancel_event.set()
        self.status.setText("Canceling...")
        self.cancel_button.setEnabled(False)

    def reject(self) -> None:
        # Esc and the title-bar close cancel the download; the window closes once the worker stops.
        if self.finished_download:
            super().reject()
        else:
            self.cancel_download()

    def closeEvent(self, event) -> None:
        if self.finished_download:
            super().closeEvent(event)
            return
        event.ignore()
        self.cancel_download()

    def _poll(self) -> None:
        while True:
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                return
            if kind == "progress":
                done, total = value  # type: ignore[misc]
                self.progress.setValue(min(done, self.progress.maximum()))
                self.status.setText(f"{done / 1048576:.1f} of {total / 1048576:.1f} MB")
                continue
            self.timer.stop()
            self.finished_download = True
            self.accept()
            if kind == "done":
                self.on_success(value)  # type: ignore[arg-type]
            else:
                self.on_failure(value if kind == "failed" else None)  # type: ignore[arg-type]
            return


class QtModuleUpdates(ModuleUpdates):
    """The shared module scan and verified install, with Qt prompts."""

    def offer(self, parent: QWidget, available: Iterable[ModuleUpdate]) -> None:
        """Ask about each update in turn; nothing is downloaded or installed without a yes."""
        queue = [update for update in available if update.module_id not in self._active]

        def next_update() -> None:
            if not queue:
                return
            update = queue.pop(0)
            if not _ask(
                parent, "Measurement Module Update",
                f"{update.name} {update.version} is available.\nYou have {update.installed_version}.\n"
                f"Publisher: {update.publisher}\n\nUpdate now?\n\n"
                "Open ERP will download and verify the package, then replace the module. Its settings and "
                "device links are kept. Capture from its devices pauses for a few seconds.",
            ):
                next_update()
                return
            self._active.add(update.module_id)
            DownloadDialog(
                parent, f"Downloading {update.name} {update.version}...", update.package_size,
                lambda progress, cancel: download_package(update, progress, cancel),
                lambda package: self._install(parent, update, package, next_update),
                lambda error: self._failed(parent, update, error, next_update),
                title="Downloading Module Update",
            )

        next_update()

    def _failed(
        self, parent: QWidget, update: ModuleUpdate, error: Exception | None, proceed: Callable[[], None],
    ) -> None:
        self._active.discard(update.module_id)
        if error is not None:
            logger.warning("Update of module %s to %s failed: %s", update.module_id, update.version, error)
            QMessageBox.critical(
                parent, "Measurement Module Update",
                f"{update.name} could not be updated:\n{error}\n\nYou can also download it from:\n{update.url}",
            )
        proceed()

    def _install(self, parent: QWidget, update: ModuleUpdate, package: Path, proceed: Callable[[], None]) -> None:
        manager = current_manager(create=False)
        if manager is None:
            package.unlink(missing_ok=True)
            self._failed(parent, update, ValueError("Measurement modules are not running."), proceed)
            return
        self._await(parent, update, package, manager.install_package(package), proceed)

    def _await(
        self, parent: QWidget, update: ModuleUpdate, package: Path, future: Future, proceed: Callable[[], None],
    ) -> None:
        if not future.done():
            QTimer.singleShot(200, lambda: self._await(parent, update, package, future, proceed))
            return
        package.unlink(missing_ok=True)
        try:
            future.result()
        except Exception as error:  # noqa: BLE001 - every install failure is reported to the operator.
            self._failed(parent, update, error, proceed)
            return
        self._active.discard(update.module_id)
        logger.info("Updated measurement module %s to %s", update.module_id, update.version)
        QMessageBox.information(
            parent, "Measurement Module Update", f"{update.name} was updated to {update.version}.",
        )
        proceed()


class UpdateChecker(QObject):
    """At most one automatic check a day (shared with Tk); Help > Check for Updates always checks.

    `confirm_close` asks about unsaved work without closing; `finish_close` closes the window after
    Setup starts. Without them an update only offers the download page.
    """

    def __init__(
        self, window: QWidget, confirm_close: Callable[[], bool] | None = None,
        finish_close: Callable[[], None] | None = None, module_updates: ModuleUpdates | None = None,
    ) -> None:
        # No QObject parent: the window refuses to close while its own requests run, but a check must not.
        super().__init__()
        self.window = window
        self._confirm_close = confirm_close
        self._finish_close = finish_close
        self._modules = module_updates
        self._module_scan = None
        self._results: Queue[Release | Exception | None] = Queue()
        self.running = False
        self._manual = False
        self._stopped = False
        self.installing = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._poll)
        self.startup_timer = QTimer(self)
        self.startup_timer.setSingleShot(True)
        self.startup_timer.timeout.connect(self.check)

    def schedule_startup(self) -> None:
        self.startup_timer.start(STARTUP_DELAY_MS)

    def check(self, *, manual: bool = False) -> None:
        if self._stopped:
            return
        if self.running:
            self._manual = self._manual or manual
            return
        now = datetime.now(timezone.utc)
        try:
            path = get_config_dir() / "update-check.json"
        except OSError as error:
            logger.warning("Could not access update-check settings: %s", error)
            if manual:
                QMessageBox.warning(self.window, "Check for Updates",
                                    f"Could not access update-check settings:\n{error}")
            return
        previous = last_attempt(path)
        if not manual and previous is not None and timedelta(0) <= now - previous < timedelta(days=1):
            return
        self.startup_timer.stop()
        try:
            save_attempt(path, now)
        except OSError as error:
            logger.warning("Could not save update-check state %s: %s", path, error)
        self._manual = manual
        self.running = True
        Thread(target=self._fetch, name="OpenERP-update-check", daemon=True).start()
        self.timer.start(POLL_MS)

    def _fetch(self) -> None:
        try:
            outcome: Release | Exception | None = fetch_latest_release()
        except _NETWORK_ERRORS as error:
            outcome = error
        if self._modules is not None:
            try:
                self._module_scan = self._modules.scan()
            except Exception:  # noqa: BLE001 - a daemon thread must not die and leave checks stuck.
                logger.exception("Measurement module update check failed")
        self._results.put(outcome)

    def _poll(self) -> None:
        if self._stopped:
            return
        if _input_grabbed():
            self.timer.start(POLL_MS)
            return
        try:
            result = self._results.get_nowait()
        except Empty:
            self.timer.start(POLL_MS)
            return
        self.running = False
        scan, self._module_scan = self._module_scan, None
        pending = scan.updates if scan is not None else ()
        modules_note = scan.note if scan is not None else ""
        if isinstance(result, Exception):
            logger.warning("Update check failed: %s", result)
            if self._manual:
                QMessageBox.warning(
                    self.window, "Check for Updates", f"Could not check for updates:\n{result}\n\n"
                    "Check your internet connection and try again later. You can also visit:\n"
                    f"{REPOSITORY_URL}/releases",
                )
        elif result is None:
            logger.info("No published Open ERP release is available in the downloads repository.")
            if self._manual and not pending:
                QMessageBox.information(self.window, "Check for Updates",
                                        "No installer release has been published yet." + modules_note)
        elif version_key(result.version) > version_key(__version__):
            self._offer_update(result)
        elif self._manual and not pending:
            QMessageBox.information(
                self.window, "Check for Updates",
                f"You are up to date.\nInstalled: {__version__}\nLatest published: {result.version}" + modules_note,
            )
        # An Open ERP update that is installing closes the app, so module updates wait for the next check.
        if pending and isinstance(self._modules, QtModuleUpdates) and not self.installing:
            self._modules.offer(self.window, pending)

    def _offer_update(self, release: Release) -> None:
        if self.installing:
            return
        heading = f"Open ERP {release.version} has been released.\nYou are running {__version__}.\n\n"
        automatic = release.can_install and self._confirm_close is not None and self._finish_close is not None
        if not automatic:
            if _ask(
                self.window, "Open ERP Update Available",
                heading + "Open the download page now?\n\n"
                "Download and run the Setup installer when you are ready. "
                "Save your work before installing. Your database, documents and settings are kept.",
            ):
                self._open_download_page(release)
            return
        if _ask(
            self.window, "Open ERP Update Available",
            heading + "Update now?\n\n"
            "Open ERP will download and verify the installer, close (asking about any unsaved work), "
            "then start Setup. Your database, documents and settings are kept.",
        ):
            self.installing = True
            DownloadDialog(
                self.window, f"Downloading Open ERP {release.version}...", release.installer_size,
                lambda progress, cancel: download_installer(release, progress, cancel),
                lambda installer: self._downloaded(release, installer),
                lambda error: self._download_failed(release, error),
            )

    def _downloaded(self, release: Release, installer: Path) -> None:
        if self._stopped:
            self.installing = False
            return
        if not self._confirm_close():  # type: ignore[misc]
            self.installing = False
            QMessageBox.information(
                self.window, "Open ERP Update",
                "The update was not installed because Open ERP stayed open.\n"
                "Use Help > Check for Updates... when you are ready.",
            )
            return
        try:
            os.startfile(str(installer))  # noqa: S606 - verified installer from the approved release.
        except OSError as error:
            self.installing = False
            logger.warning("Could not start update installer %s: %s", installer, error)
            QMessageBox.critical(
                self.window, "Open ERP Update",
                f"Could not start the installer:\n{error}\n\nIt was saved to:\n{installer}",
            )
            return
        logger.info("Started Open ERP %s installer %s", release.version, installer)
        self._finish_close()  # type: ignore[misc]

    def _download_failed(self, release: Release, error: Exception | None) -> None:
        self.installing = False
        if error is None:
            return
        logger.warning("Update download failed: %s", error)
        if _ask(self.window, "Open ERP Update",
                f"The update could not be downloaded:\n{error}\n\nOpen the download page instead?"):
            self._open_download_page(release)

    def _open_download_page(self, release: Release) -> None:
        if not QDesktopServices.openUrl(QUrl(release.url)):
            logger.warning("Browser did not open update download page %s", release.url)
            QMessageBox.critical(self.window, "Update Download", f"Could not open your browser.\nVisit:\n{release.url}")

    def stop(self) -> None:
        self._stopped = True
        self.timer.stop()
        self.startup_timer.stop()
