"""Help > Check for Updates and the daily start-up check, with the shared release checks and verified downloads.

Only the windows are Qt: finding the release, checking its SHA-256 and installing measurement modules reuse
`master_front_end.updates` and `master_front_end.module_updates`, so both clients accept the same releases.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from enum import Enum
from http.client import HTTPException, IncompleteRead
import logging
from pathlib import Path
from queue import Empty, Queue
from socket import gaierror
from threading import Event, Thread
from urllib.error import HTTPError, URLError

from PySide6.QtCore import QObject, QProcess, QSettings, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from erp_api.client import ApiError
from erp_api.compatibility import CLIENT_TOO_OLD, CONTRACT, ServerContract, mismatch
from master_front_end import __version__
from master_front_end.diagnostics import is_packaged
from master_front_end.module_updates import ModuleScan, ModuleUpdate, ModuleUpdates, download_package
from master_front_end.updates import (
    REPOSITORY_URL, DownloadCancelled, IncompleteDownload, Release, download_installer, fetch_latest_release,
    fetch_releases, last_attempt, newest_for_server, newest_release, save_attempt, version_key,
)
from qms_common.database import get_config_dir
from qms_common.measurement_modules import current_manager

from .app_settings import app_settings

logger = logging.getLogger("open_erp.updates")
_NETWORK_ERRORS = (OSError, URLError, HTTPException, ValueError)
STARTUP_DELAY_MS = 2500
POLL_MS = 150
DOWNLOAD_RETRIES = (3, 10, 20)
PageResult = Callable[[str, bool, Release | None], None]


class InstallState(Enum):
    DOWNLOADING = "Download started"
    VERIFIED = "Download verified"
    POSTPONED = "Postponed before Setup"
    BLOCKED = "Setup could not start"
    STARTED = "Setup started"
    CONFIRMED = "Installation confirmed"
    UNCONFIRMED = "Previous version still running"
    CANCELED = "Download canceled"
    FAILED = "Download or verification failed"


def _record_install(version: str, outcome: InstallState) -> None:
    logger.info("Open ERP %s: %s", version, outcome.value)
    settings = app_settings()
    settings.setValue("updates/target", version)
    settings.setValue("updates/from", __version__)
    settings.setValue("updates/outcome", outcome.value)
    settings.setValue("updates/time", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        logger.warning("Could not save the update result for the next launch.")


def check_previous_install(parent: QWidget) -> None:
    if not is_packaged():
        return
    settings = app_settings()
    previous = settings.value("updates/outcome")
    if previous not in (InstallState.STARTED.value, InstallState.UNCONFIRMED.value):
        return
    target = settings.value("updates/target", "", type=str)
    try:
        running, wanted = version_key(__version__), version_key(target)
    except ValueError as error:
        logger.warning("Cannot verify previous update: %s", error)
        return
    try:
        # Setup may have been the older version that matches the server; only that exact version confirms it.
        downgrade = version_key(settings.value("updates/from", "", type=str)) > wanted
    except ValueError:
        downgrade = False  # Recorded before downgrades were offered.
    installed = running == wanted or (running > wanted and not downgrade)
    if installed:
        _record_install(target, InstallState.CONFIRMED)
        return
    if previous == InstallState.UNCONFIRMED.value:
        return
    _record_install(target, InstallState.UNCONFIRMED)
    QMessageBox.warning(
        parent, "Open ERP Update",
        f"Setup for {target} started, but this copy is still {__version__}. "
        "If Setup is still running, let it finish before reopening. Otherwise use Check for Updates... "
        "to retry or Troubleshoot... to open the download page.",
    )


def _interrupted(error: Exception) -> bool:
    if isinstance(error, HTTPError):
        return error.code in (408, 500, 502, 503, 504)
    if isinstance(error, URLError):
        return isinstance(error.reason, (ConnectionError, TimeoutError, gaierror))
    return isinstance(error, (TimeoutError, ConnectionError, IncompleteRead, IncompleteDownload))


def _ask(parent: QWidget | None, title: str, text: str) -> bool:
    buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    return QMessageBox.question(parent, title, text, buttons) == QMessageBox.StandardButton.Yes


def _input_grabbed(owner: QWidget) -> bool:
    """The chooser itself runs modally. Don't interrupt a different dialog or an open list."""
    app = QApplication.instance()
    return app.activeModalWidget() not in (None, owner) or app.activePopupWidget() is not None


def _begin_check(path: Path, now: datetime, manual: bool) -> bool:
    """Record an attempt before going online, unless today's automatic check already ran."""
    previous = last_attempt(path)
    if not manual and previous is not None and timedelta(0) <= now - previous < timedelta(days=1):
        return False
    try:
        save_attempt(path, now)
    except OSError as error:
        logger.warning("Could not save update-check state %s: %s", path, error)
    return True


class DownloadDialog(QDialog):
    """Modal progress window; the download thread only touches a queue, never Qt."""

    def __init__(
        self, parent: QWidget | None, heading: str, total: int,
        download: Callable[[Callable[[int, int], None], Event], Path],
        on_success: Callable[[Path], None], on_failure: Callable[[Exception | None], None],
        *, title: str = "Downloading Open ERP Update", retries: tuple[int, ...] = (),
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.on_success = on_success
        self.on_failure = on_failure
        self.retries = retries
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
        def progress(done: int, total: int) -> None:
            self.events.put(("progress", (done, total)))

        for attempt in range(len(self.retries) + 1):
            try:
                path = download(progress, self.cancel_event)
            except DownloadCancelled:
                break
            except _NETWORK_ERRORS as error:
                if self.cancel_event.is_set():
                    break
                if attempt == len(self.retries) or not _interrupted(error):
                    self.events.put(("failed", error))
                    return
                delay = self.retries[attempt]
                logger.warning("Update interrupted: %s; retry %d in %ds", error, attempt + 1, delay)
                self.events.put(("retry", f"Interrupted. Retry {attempt + 1} of {len(self.retries)} in {delay}s..."))
                if self.cancel_event.wait(delay):
                    break
            else:
                self.events.put(("done", path))
                return
        self.events.put(("cancelled", None))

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
            if kind == "retry":
                self.progress.setValue(0)
                self.status.setText(str(value))
                continue
            if kind == "progress":
                done, total = value  # type: ignore[misc]
                self.progress.setValue(min(done, self.progress.maximum()))
                self.status.setText(f"{done / 1048576:.1f} of {total / 1048576:.1f} MB")
                continue
            self.timer.stop()
            self.finished_download = True
            self.accept()
            if kind == "done" and not self.cancel_event.is_set():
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
    Setup starts. Without them an update only offers the download page. `server` (signed in to a
    server) returns the server's contract numbers; only releases that server accepts are offered.
    """

    def __init__(
        self, window: QWidget, confirm_close: Callable[[], bool] | None = None,
        finish_close: Callable[[], bool | None] | None = None, module_updates: ModuleUpdates | None = None,
        server: Callable[[], ServerContract] | None = None,
        *, can_prompt: Callable[[], bool] | None = None, startup_check: Callable[[], None] | None = None,
    ) -> None:
        # No QObject parent: the window refuses to close while its own requests run, but a check must not.
        super().__init__()
        self.window = window
        self._confirm_close = confirm_close
        self._finish_close = finish_close
        self._modules = module_updates
        self._server = server
        self._can_prompt = can_prompt
        self._catalogue: Future[list[Release]] | None = None
        self._reuse_catalogue = False
        self._unconfirmed_server = False
        self._modules_only = False
        self._module_scan: ModuleScan | None = None
        self._held: Release | None = None
        self._results: Queue[Release | Exception | None] = Queue()
        self.running = False
        self._manual = False
        self._page_result: PageResult | None = None
        self._stopped = False
        self.installing = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._poll)
        self.startup_timer = QTimer(self)
        self.startup_timer.setSingleShot(True)
        self.startup_timer.timeout.connect(startup_check or self.check)

    def schedule_startup(self, previous: UpdateChecker | None = None) -> None:
        # The user can switch servers or sign in while the chooser checks. Only share the public
        # list; select the release again using the new workspace's compatibility and close guards.
        if previous is not None and previous._catalogue is not None:
            self._catalogue = previous._catalogue
            self._reuse_catalogue = True
            self._manual = (previous.running or previous._reuse_catalogue) and previous._manual
        self.startup_timer.start(STARTUP_DELAY_MS)

    def check(
        self, *, manual: bool = False, before_sign_in: Callable[[], ServerContract | None] | None = None,
        page_result: PageResult | None = None,
    ) -> None:
        """Before sign-in, ask the selected server on the worker; None means keep this desktop's contract."""
        if self._stopped or self.installing:
            return
        if page_result is not None:
            # A manual check can join a startup check (even a module-only one) already in flight.
            self._page_result = page_result
            manual = True
        if self.running:
            self._manual = self._manual or manual
            return
        now = datetime.now(timezone.utc)
        try:
            folder = get_config_dir()
        except OSError as error:
            logger.warning("Could not access update-check settings: %s", error)
            text = f"Could not access update-check settings:\n{error}"
            report, self._page_result = self._page_result, None
            if report:
                report(text, True, None)
            elif manual:
                QMessageBox.warning(self.window, "Check for Updates", text)
            return
        # Measurement helpers only exist after sign-in. Checking the app on the chooser must
        # not consume their daily check, even if the user cancels and signs in later that day.
        inherited, self._reuse_catalogue = self._reuse_catalogue, False
        check_app = inherited or _begin_check(folder / "update-check.json", now, manual)
        check_modules = (self._modules is not None and self._module_scan is None
                         and _begin_check(folder / "module-update-check.json", now, manual))
        if not check_app and not check_modules:
            return
        self.startup_timer.stop()
        if not inherited:
            self._catalogue = Future() if before_sign_in is not None else None
        self._manual = manual or (inherited and self._manual)
        self._unconfirmed_server = False
        self._modules_only = not check_app
        self.running = True
        logger.info("Checking for Open ERP updates (installed %s, manual=%s)", __version__, self._manual)
        Thread(target=self._fetch, args=(before_sign_in, inherited, check_modules),
               name="OpenERP-update-check", daemon=True).start()
        self.timer.start(POLL_MS)

    def _fetch(
        self, before_sign_in: Callable[[], ServerContract | None] | None, inherited: bool, check_modules: bool,
    ) -> None:
        try:
            outcome: Release | Exception | None = (
                None if self._modules_only else self._desktop_release(before_sign_in, inherited)
            )
        except (*_NETWORK_ERRORS, ApiError) as error:
            if self._catalogue is not None and not inherited and not self._catalogue.done():
                self._catalogue.set_exception(error)
            outcome = error
        if check_modules and self._modules is not None and not self._stopped:
            try:
                self._module_scan = self._modules.scan()
            except Exception:  # noqa: BLE001 - a daemon thread must not die and leave checks stuck.
                logger.exception("Measurement module update check failed")
        self._results.put(outcome)

    def _desktop_release(
        self, before_sign_in: Callable[[], ServerContract | None] | None, inherited: bool,
    ) -> Release | None:
        catalogue = self._catalogue
        if catalogue is None and self._server is None:
            return fetch_latest_release()
        if inherited and catalogue is not None:
            published = catalogue.result()
        else:
            published = fetch_releases()
            if catalogue is not None:
                catalogue.set_result(published)
        if self._stopped:
            return None
        if before_sign_in is not None:
            server = before_sign_in()
            self._unconfirmed_server = server is None
            server = server or ServerContract(CONTRACT, CONTRACT)
        else:
            server = self._server() if self._server else None
        newest = newest_release(published)
        if server is None:
            return newest
        if newest is not None and mismatch(newest.contract, server) is not None:
            self._held = newest
        return newest_for_server(published, server)

    def _poll(self) -> None:
        if self._stopped or not self.running:
            return
        if _input_grabbed(self.window) or (self._can_prompt is not None and not self._can_prompt()):
            self.timer.start(POLL_MS)
            return
        try:
            result = self._results.get_nowait()
        except Empty:
            self.timer.start(POLL_MS)
            return
        self.running = False
        if self._modules_only and self._manual:
            # Help was clicked during a module-only scan. Keep its result and check the desktop too.
            self.check(manual=True)
            return
        scan, self._module_scan = self._module_scan, None
        if not self._modules_only:
            self._report(result, scan)
        # An Open ERP update that is installing closes the app, so module updates wait for the next check.
        if scan and scan.updates and isinstance(self._modules, QtModuleUpdates) and not self.installing:
            self._modules.offer(self.window, scan.updates)

    def _report(self, result: Release | Exception | None, scan: ModuleScan | None) -> None:
        catalogue, self._catalogue = self._catalogue, None
        held, self._held = self._held, None
        report, self._page_result = self._page_result, None
        explain = self._manual and not (scan and scan.updates)
        modules_note = scan.note if scan is not None else ""
        if scan and scan.updates and not scan.problems:
            modules_note = f"\n\nMeasurement module updates found: {len(scan.updates)}."
        if isinstance(result, Exception):
            logger.warning("Update check failed: %s", result)
            reason = (f"Could not check for updates:\n{result}\n\n"
                      "Check your internet connection and try again later. You can also visit:\n"
                      f"{REPOSITORY_URL}/releases")
            if report:
                report(reason + modules_note, True, None)
            elif self._manual:
                QMessageBox.warning(self.window, "Check for Updates", reason)
            return
        elif result is not None and version_key(result.version) > version_key(__version__):
            logger.info("New release %s available; verified download supported: %s", result.version, result.can_install)
            if report:
                report(f"Open ERP {result.version} is available." + modules_note, False, result)
            else:
                self.offer_update(result)
            return
        elif held is not None and version_key(held.version) > version_key(__version__):
            # A different server or a local workspace may accept a release held at sign-in.
            self._catalogue = catalogue
            if self._unconfirmed_server:
                reason = (f"Open ERP {held.version} has been released.\nInstalled: {__version__}\n\n"
                          "Server compatibility could not be confirmed. Before sign-in, only updates matching "
                          "this desktop's compatibility version are offered.")
            else:
                reason = (f"Open ERP {held.version} has been released, but this server does not work with it yet.\n"
                          f"Installed: {__version__}\n\nAsk your administrator to update the server first. "
                          "Open ERP will offer the update after that.")
            logger.info("Update held back: %s", reason)
        elif result is None:
            reason = ("No compatible update is available." if held is not None
                      else "No installer release has been published yet.")
            logger.info(reason)
        else:
            logger.info("Open ERP up to date; published version %s", result.version)
            reason = f"You are up to date.\nInstalled: {__version__}\nLatest published: {result.version}"
        if report:
            report(reason + modules_note, False, None)
        elif explain:
            QMessageBox.information(self.window, "Check for Updates", reason + modules_note)

    def offer_update(self, release: Release, *, problem: str | None = None) -> None:
        """Offer `release`: a newer version, or (with `problem`) the one that matches the server that refused this one."""
        if self.installing:
            return
        title = "Open ERP Update Available"
        kept = "Your database, documents and settings are kept."
        if problem is None:
            heading = f"Open ERP {release.version} has been released.\nYou are running {__version__}.\n\n"
        elif problem == CLIENT_TOO_OLD:
            title = "Update Open ERP for This Server"
            heading = (f"This copy of Open ERP ({__version__}) is too old for the server.\n"
                       f"Open ERP {release.version} works with it.\n\n")
            kept = "Your settings and saved servers are kept."
        else:
            title = "Install the Open ERP Version That Matches the Server"
            heading = (f"This copy of Open ERP ({__version__}) is newer than the server.\n"
                       f"Open ERP {release.version} is the newest version that works with it.\n\n")
            kept = ("Setup replaces this version's program files. Your settings and saved servers are kept. "
                    "Install the newer version again after the server is updated.\n\n"
                    "Choose No to cancel and ask your administrator to update the server instead.")
        automatic = release.can_install and self._confirm_close is not None and self._finish_close is not None
        if not is_packaged():
            heading += "Setup updates the installed Windows app, not the source files you are running.\n\n"
        if not automatic:
            if _ask(
                self.window, title,
                heading + "Open the download page now?\n\n"
                "Download and run the Setup installer when you are ready. "
                "Save your work before installing. " + kept,
            ):
                self._open_download_page(release)
            return
        if _ask(
            self.window, title,
            heading + ("Update now?" if problem is None else f"Install Open ERP {release.version} now?") + "\n\n"
            "Open ERP will download and verify the installer, "
            + ("ask about unsaved work, then start Setup " if problem is None else "then start Setup ")
            + "and close. Follow the Setup wizard. " + kept,
        ):
            self.installing = True
            _record_install(release.version, InstallState.DOWNLOADING)
            DownloadDialog(
                self.window, f"Downloading Open ERP {release.version}...", release.installer_size,
                lambda progress, cancel: download_installer(release, progress, cancel),
                lambda installer: self._downloaded(release, installer),
                lambda error: self._download_failed(release, error),
                retries=DOWNLOAD_RETRIES,
            )
        else:
            logger.info("Open ERP %s update postponed", release.version)

    def _downloaded(self, release: Release, installer: Path) -> None:
        try:
            if not self._stopped:
                self._start_setup(release, installer)
        finally:
            self.installing = False

    def _start_setup(self, release: Release, installer: Path) -> None:
        if self._confirm_close is None or self._finish_close is None:
            raise RuntimeError("Installing an update requires the application close checks.")
        _record_install(release.version, InstallState.VERIFIED)
        if not self._confirm_close():
            _record_install(release.version, InstallState.POSTPONED)
            QMessageBox.information(
                self.window, "Open ERP Update",
                "The update was not installed because Open ERP stayed open.\n"
                "Use Help > Check for Updates... when you are ready.",
            )
            return
        process = QProcess()
        process.setProgram(str(installer))
        result = process.startDetached()
        # PySide versions differ on whether they also return the process ID.
        started = result[0] if isinstance(result, tuple) else result
        if not started:
            _record_install(release.version, InstallState.BLOCKED)
            logger.warning("Could not start update installer %s: %s", installer, process.errorString())
            if _ask(self.window, "Open ERP Update",
                    f"Could not start the installer:\n{process.errorString()}\n\nIt was saved to:\n{installer}"
                    "\n\nOpen the download page instead?"):
                self._open_download_page(release)
            return
        _record_install(release.version, InstallState.STARTED)
        if self._finish_close() is False:
            logger.warning("Setup started but the application could not close")
            QMessageBox.warning(self.window, "Open ERP Update",
                                "Setup started, but Open ERP is still open. Save your work and close it manually.")

    def _download_failed(self, release: Release, error: Exception | None) -> None:
        self.installing = False
        if error is None:
            _record_install(release.version, InstallState.CANCELED)
            return
        _record_install(release.version, InstallState.FAILED)
        logger.warning("Update download failed: %s", error)
        if _ask(self.window, "Open ERP Update",
                f"The update could not be downloaded:\n{error}\n\nOpen the download page instead?"):
            self._open_download_page(release)

    def _open_download_page(self, release: Release) -> None:
        logger.info("Opening manual download page for %s", release.version)
        if not QDesktopServices.openUrl(QUrl(release.url)):
            logger.warning("Browser did not open update download page %s", release.url)
            QMessageBox.critical(self.window, "Update Download", f"Could not open your browser.\nVisit:\n{release.url}")

    def stop(self) -> None:
        self._stopped = True
        self._page_result = None
        self.timer.stop()
        self.startup_timer.stop()
