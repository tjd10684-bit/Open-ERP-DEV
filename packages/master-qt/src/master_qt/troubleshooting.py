"""Timed opening steps and read-only checks available even without an open workspace."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import hashlib
import logging
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import tempfile
from threading import Event, Lock
from time import monotonic

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QDialog, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from master_front_end import __version__, updates
from master_front_end.diagnostics import is_packaged, log_dir
from qms_common import sync_guard
from qms_common.database import get_config_dir
from qms_common.database_picker import check_database

from .app_settings import app_settings
from .opening import open_local_or_alert
from .requests import RequestOwner
from .updates import InstallState, UpdateChecker
from .widgets import ElidedLabel, hint, set_notice

logger = logging.getLogger("open_erp.connection")
TITLE = "Updates & Troubleshooting"


class OpeningCancelled(Exception):
    def __init__(self) -> None:
        super().__init__("Workspace opening canceled.")


class OpeningProgress:
    """The worker writes only fixed stage names; Qt polls a snapshot on its own thread."""

    def __init__(self) -> None:
        self.cancelled = Event()
        self._lock = Lock()
        self._can_cancel = True
        self._started = self._since = monotonic()
        self._stage = ""
        self._lines: list[str] = []
        self._finished: float | None = None

    def cancel(self) -> None:
        with self._lock:
            if self._can_cancel:
                self.cancelled.set()

    def step(self, stage: str, *, cancellable: bool = False) -> None:
        with self._lock:
            if self.cancelled.is_set():
                raise OpeningCancelled()
            self._record("Done")
            self._stage = stage
            self._can_cancel = cancellable
            logger.info("Workspace: %s", stage)

    def _record(self, result: str) -> None:
        now = monotonic()
        if self._stage:
            line = f"{result}: {self._stage} ({now - self._since:.1f}s)"
            self._lines.append(line)
            logger.info("Workspace: %s", line)
        self._since = now

    def wait_for_retry(self, number: int, seconds: int, reason: str) -> None:
        with self._lock:
            self._record(reason)
            self._can_cancel = True
            self._stage = f"Retry {number} in {seconds}s"
        if self.cancelled.wait(seconds):
            raise OpeningCancelled()

    def finish(self, result: str) -> None:
        with self._lock:
            self._record(result)
            self._finished = self._since
            self._stage = ""
            self._can_cancel = False

    def snapshot(self) -> tuple[str, bool]:
        with self._lock:
            lines = list(self._lines)
            now = self._finished or monotonic()
            if self._stage:
                label = "Canceling" if self.cancelled.is_set() else "Waiting"
                lines.append(f"{label}: {self._stage} ({now - self._since:.1f}s)")
            lines.append(f"Elapsed: {now - self._started:.1f}s")
            return "\n".join(lines), self._can_cancel and not self.cancelled.is_set()


def _file_checks(path: Path) -> str:
    size = path.stat().st_size
    writable = "appears available (no write attempted)" if os.access(path.parent, os.W_OK) else "not indicated"
    lines = [f"File found: {size:,} bytes", f"Folder write access: {writable}"]
    try:
        state, _ = check_database(path, raise_busy=True)
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorcode", 0) & 255
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        return "\n".join([*lines, "Database locked. Close the other copy and retry."])
    lines.append(f"SQLite quick check: {state}")
    if state == "Corrupt":
        lines.append("Do not use this file. Check backups before recovering to a new file.")
    elif state != "Ready":
        lines.append("Check drive access and sync. The diagnostic check is time-limited; Open Workspace waits longer.")
    else:
        stamp = sync_guard.database_stamp(path)
        if stamp:
            try:
                lines.append(f"Last recorded save: {datetime.fromisoformat(stamp.saved_at).isoformat()}")
            except ValueError:
                lines.append("Save time not recognized")
        stale = sync_guard.check_stale(path)
        marker = sync_guard.open_elsewhere(path)
        lines.append("Newer save detected. Wait for sync." if stale else "No newer save detected in available stamps.")
        lines.append("Other computer detected. Check before opening." if marker else "No other computer detected.")
    return "\n".join(lines)


def _update_checks() -> str:
    release = updates.fetch_latest_release()
    if release is None:
        return "No published stable release found."
    latest = f"Latest release: {release.version}"
    if not release.can_install:
        return f"{latest}\nAutomatic installation unavailable. Use the download page."
    expected = updates.fetch_expected_sha256(release.checksums_url, release.installer_name)
    lines = [latest, f"Installer listed: {release.installer_size:,} bytes; checksum available."]
    cached = updates.update_folder() / release.installer_name
    if not cached.is_file():
        lines.append("No cached installer for this release.")
    elif cached.stat().st_size != release.installer_size:
        lines.append("Cached installer size mismatch. Download again.")
    else:
        digest = hashlib.sha256()
        with cached.open("rb") as stream:
            for block in iter(lambda: stream.read(256 * 1024), b""):
                digest.update(block)
        lines.append("Cached installer verified." if digest.hexdigest() == expected
                     else "Cached installer checksum mismatch. Do not run it.")
    return "\n".join(lines)


def _update_history() -> str:
    settings = app_settings()
    lines = []
    try:
        previous = updates.last_attempt(get_config_dir() / "update-check.json")
        if previous:
            lines.append(f"Last update check attempted: {previous.astimezone():%Y-%m-%d %H:%M:%S}")
        if settings.contains("updates/outcome"):
            result = InstallState(settings.value("updates/outcome"))
            target = settings.value("updates/target", "", type=str)
            updates.version_key(target)
            when = datetime.fromisoformat(settings.value("updates/time", "", type=str))
            lines.append(f"{target}: {result.value} ({when.astimezone():%Y-%m-%d %H:%M:%S})")
    except (OSError, ValueError, TypeError) as error:
        logger.warning("Could not read update history: %s", error)
        lines.append("Update history unavailable.")
    return "\n".join(lines) or "No recorded update attempts."


class TroubleshootingPanel(RequestOwner, QWidget):
    """The same read-only checks before sign-in and inside a workspace."""

    def __init__(
        self, path: Path | None, opening: OpeningProgress | None, *, retry: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.path = path
        self.opening = opening
        self.file_result = ""
        self.update_result = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        heading = ElidedLabel(str(path) if path is not None else "Check File is available for local databases only.")
        heading.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(heading)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setAccessibleName("Diagnostic report")
        layout.addWidget(self.report)
        self.status = ElidedLabel("Copy Report excludes the path, user names, credentials and raw logs.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        checks = QHBoxLayout()
        self.file_button = QPushButton("Check File")
        self.file_button.clicked.connect(self.check_file)
        self.file_button.setEnabled(path is not None)
        self.update_button = QPushButton("Check Installer")
        self.update_button.clicked.connect(self.check_update)
        logs = QPushButton("Open Error Log Folder")
        logs.clicked.connect(lambda: open_log_folder(self))
        downloads = QPushButton("Download Page")
        downloads.clicked.connect(self.open_downloads)
        for button in (self.file_button, self.update_button, logs, downloads):
            checks.addWidget(button)
        layout.addLayout(checks)
        self.actions = QHBoxLayout()
        if path is not None:
            folder = QPushButton("Database Folder")
            folder.clicked.connect(lambda: open_local_or_alert(self, "Database Folder", path.parent))
            self.actions.addWidget(folder)
        self.actions.addStretch()
        copy = QPushButton("Copy Report")
        copy.clicked.connect(self.copy_report)
        self.actions.addWidget(copy)
        self.retry = None
        if retry is not None and path is not None:
            self.retry = QPushButton("Retry Connection", clicked=retry)
            self.actions.addWidget(self.retry)
        layout.addLayout(self.actions)
        self.refresh()

    def refresh(self) -> None:
        mode = "installed" if is_packaged() else "source"
        lines = [f"Open ERP {__version__} ({mode}) | {platform.system()} {platform.release()}"]
        try:
            free = shutil.disk_usage(tempfile.gettempdir()).free
            lines.append(f"Free space on download drive: {free / 1024**3:.1f} GB")
        except OSError as error:
            logger.warning("Cannot check download drive: %s", error)
            lines.append("Download drive space unavailable.")
        if self.path is not None:
            lines.extend(["", "DATABASE CONNECTION"])
            if self.opening is not None:
                lines.append(self.opening.snapshot()[0])
            lines.append(self.file_result or "Check File reads the selected database without opening a session.")
            lines.append("Cloud sync not confirmed. Check Drive and allow sync to finish before switching PCs.")
        lines.extend(["", "APPLICATION UPDATES", _update_history(),
                      self.update_result or "Check Installer checks the latest published installer without running it."])
        self.report.setPlainText("\n".join(lines))

    def _busy(self, busy: bool) -> None:
        self.file_button.setEnabled(not busy and self.path is not None)
        self.update_button.setEnabled(not busy)
        if self.retry is not None:
            self.retry.setEnabled(not busy)

    def check_file(self) -> None:
        path = self.path
        if path is not None:
            self._run(lambda: _file_checks(path), file=True)

    def check_update(self) -> None:
        self._run(_update_checks, file=False)

    def _run(self, action: Callable[[], str], *, file: bool) -> None:
        self._busy(True)
        self.status.setText("Checking file and available save stamps..." if file
                            else "Checking published release and cached installer...")

        def done(result: str) -> None:
            if file:
                self.file_result = result
            else:
                self.update_result = result
            self._busy(False)
            self.status.setText("Check complete. Review the report before sharing.")
            self.refresh()

        def failed(error: Exception) -> None:
            logger.warning("Diagnostic check failed: %s", error)
            hint = "Check drive access and sync." if file else "Check internet access and the download page."
            done(f"Check failed: {type(error).__name__}. {hint}")
            self.status.setText(f"Check failed: {error}")

        self.launch(action, done, failed)

    def copy_report(self) -> None:
        QApplication.clipboard().setText(self.report.toPlainText())
        self.status.setText("Report copied. Paths and raw logs are excluded.")

    def open_downloads(self) -> None:
        url = f"{updates.REPOSITORY_URL}/releases"
        if not QDesktopServices.openUrl(QUrl(url)):
            QMessageBox.warning(self, "Download Page", f"Could not open your browser. Visit:\n{url}")


def open_log_folder(parent: QWidget) -> None:
    try:
        folder = log_dir()
    except OSError as error:
        QMessageBox.critical(parent, "Unable to Open Error Log Folder", str(error))
        return
    open_local_or_alert(parent, "Unable to Open Error Log Folder", folder, "the error log folder")


class TroubleshootingDialog(QDialog):
    """The workspace chooser has no page stack until sign-in succeeds."""

    def __init__(
        self, parent: QWidget, path: Path | None, opening: OpeningProgress | None = None, *, retry: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open ERP Troubleshooting")
        self.resize(630, 490)
        self.panel = TroubleshootingPanel(path, opening, retry=self.accept if retry else None)
        QVBoxLayout(self).addWidget(self.panel)
        close = QPushButton("Close", clicked=self.reject)
        close.setDefault(True)
        self.panel.actions.addWidget(close)

    def reject(self) -> None:
        if self.panel.busy:
            self.panel.status.setText("Wait for the current check to finish before closing.")
            return
        super().reject()


class UpdatesPage(QWidget):
    def __init__(self, checker: UpdateChecker, path: Path | None, opening: OpeningProgress | None) -> None:
        super().__init__()
        self.checker = checker
        self.release: updates.Release | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        layout.addWidget(QLabel(TITLE, objectName="pageTitle"))
        desktop = QGroupBox("Windows updates")
        controls = QVBoxLayout(desktop)
        row = QHBoxLayout()
        row.addWidget(QLabel(f"Open ERP {__version__}"))
        self.check_button = QPushButton("Check for Updates", objectName="primaryAction", clicked=self.check)
        row.addWidget(self.check_button)
        self.review = QPushButton("Review Update...", clicked=self.review_update)
        self.review.hide()
        row.addWidget(self.review)
        row.addStretch()
        controls.addLayout(row)
        self.result = hint("Setup updates the installed Windows application, not the server or development files.")
        self.result.setTextFormat(Qt.TextFormat.PlainText)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.result.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        results = QScrollArea()
        results.setFrameShape(QScrollArea.Shape.NoFrame)
        results.setWidgetResizable(True)
        results.setWidget(self.result)
        controls.addWidget(results)
        layout.addWidget(desktop)
        diagnostics = QGroupBox("Troubleshooting")
        self.panel = TroubleshootingPanel(path, opening)
        QVBoxLayout(diagnostics).addWidget(self.panel)
        layout.addWidget(diagnostics, 1)

    def check(self) -> None:
        if self.checker.installing:
            set_notice(self.result, "An update is already in progress.")
            return
        self.release = None
        self.review.hide()
        self.check_button.setEnabled(False)
        set_notice(self.result, "Checking for updates...")
        self.checker.check(page_result=self._checked)

    def _checked(self, text: str, warning: bool, release: updates.Release | None) -> None:
        self.release = release
        self.review.setVisible(release is not None)
        self.check_button.setEnabled(True)
        set_notice(self.result, text, warning=warning)
        self.panel.refresh()

    def review_update(self) -> None:
        if self.release is not None:
            self.checker.offer_update(self.release)

    def refresh(self) -> None:
        self.panel.refresh()
