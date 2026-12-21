"""Local idle warning and recovery of screens that already support drafts."""

from __future__ import annotations

import logging
from time import monotonic

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from erp_api.maintenance_client import RemoteBackups
from master_front_end import __version__
from qms_common.session_core import DraftStore, SessionSaveResult

from .requests import Request

logger = logging.getLogger(__name__)
WARNING_SECONDS = 120


class LocalTimeout(QObject):
    def __init__(self, shell) -> None:
        super().__init__(shell)
        self.shell = shell
        self.minutes: int | None = None
        self.last_activity = monotonic()
        self.warning: QDialog | None = None
        self.countdown: QLabel | None = None
        self.finishing = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check)
        QApplication.instance().installEventFilter(self)
        shell.launch(shell.session.client.timeout_minutes, self.set_minutes, self._load_failed, queue=True)

    def _load_failed(self, error: Exception) -> None:
        logger.error("Could not load local session timeout: %s", error)
        QMessageBox.warning(
            self.shell, "Session Timeout",
            f"The idle timeout could not be started:\n{error}\n\nOpen Session Timeout to retry.",
        )

    def set_minutes(self, minutes: int) -> None:
        self.minutes = minutes
        self.touch()
        self.timer.start(1000)

    def stop(self) -> None:
        self.timer.stop()
        self._close_warning()
        QApplication.instance().removeEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        if (
            not self.finishing
            and event.type() in (
                QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel, QEvent.Type.MouseMove,
            )
            and isinstance(watched, QWidget)
            and (watched is self.shell or self.shell.isAncestorOf(watched))
        ):
            self.touch()
        return super().eventFilter(watched, event)

    def touch(self) -> None:
        self.last_activity = monotonic()
        self._close_warning()

    def _close_warning(self) -> None:
        if self.warning is not None:
            warning, self.warning = self.warning, None
            self.countdown = None
            warning.close()
            warning.deleteLater()

    def _show_warning(self) -> None:
        dialog = QDialog(self.shell)
        dialog.setWindowTitle("Open ERP Session Timeout")
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        layout = QVBoxLayout(dialog)
        self.countdown = QLabel()
        self.countdown.setWordWrap(True)
        layout.addWidget(self.countdown)
        button = QPushButton("I'm still here")
        button.clicked.connect(self.touch)
        layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignRight)
        dialog.rejected.connect(lambda: None if self.finishing else self.touch())
        self.warning = dialog
        dialog.show()
        dialog.raise_()

    def check(self) -> None:
        if self.minutes is None or self.finishing:
            return
        remaining = self.minutes * 60 - (monotonic() - self.last_activity)
        if remaining <= 0:
            if any(request.running for request in self.shell.findChildren(Request)):
                if self.countdown is not None:
                    self.countdown.setText("Waiting for ongoing work to finish before timing out.")
                return
            self._time_out()
        elif remaining <= WARNING_SECONDS:
            if self.warning is None:
                self._show_warning()
            seconds = max(0, int(remaining))
            self.countdown.setText(
                f"Open ERP will time out in {seconds // 60}:{seconds % 60:02d} because it has been idle.\n\n"
                "Supported unfinished work will be kept as drafts. Tooling Library and other unsupported "
                "unfinished screens and dialogs may be lost. Activity or 'I'm still here' keeps the session open."
            )

    def _participants(self):
        for module_id, page in self.shell.pages.items():
            # Tooling drafts do not yet protect against overwriting a newer record.
            if module_id == "tooling_library":
                continue
            for screen in (page, *page.findChildren(QWidget)):
                if (
                    isinstance(getattr(screen, "session_key", None), str)
                    and all(callable(getattr(screen, name, None)) for name in (
                        "has_unsaved_changes", "session_title", "session_draft", "session_restore",
                    ))
                ):
                    yield module_id, screen

    def _protected_dialogs(self, participants) -> set[QDialog]:
        protected = set()
        for _module_id, screen in participants:
            for name in ("_active_line_editor", "_balloon_editor"):
                editor = getattr(screen, name, None)
                if editor and isinstance(editor[0], QDialog):
                    protected.add(editor[0])
            decision = getattr(screen, "decision_dialog", None)
            if isinstance(decision, QDialog):
                protected.add(decision)
        return protected

    def _dismiss_dialogs(self, protected: set[QDialog]) -> None:
        for dialog in reversed(self.shell.findChildren(QDialog)):
            if dialog is not self.warning and dialog.isVisible() and dialog not in protected:
                QDialog.done(dialog, QDialog.DialogCode.Rejected)

    def _time_out(self) -> None:
        self.finishing = True
        started = False
        try:
            started = self._prepare_timeout()
        finally:
            if self.finishing and not started:
                self.shell.setEnabled(True)
                self.finishing = False
                self.touch()

    def _prepare_timeout(self) -> bool:
        self._close_warning()
        participants = list(self._participants())
        self._dismiss_dialogs(self._protected_dialogs(participants))
        if any(request.running for request in self.shell.findChildren(Request)):
            self.finishing = False
            return False
        self.shell.setEnabled(False)
        drafts = []
        try:
            store = DraftStore()
            for module_id, screen in participants:
                if not screen.has_unsaved_changes():
                    continue
                title = screen.session_title()
                result = SessionSaveResult(
                    screen.session_key, title, "draft", "Kept after the local session timed out.",
                    screen.session_draft(),
                )
                store.save(getattr(screen, "session_module_id", module_id), result, __version__)
                drafts.append(title)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
            logger.exception("Could not keep local timeout draft")
            self._failed(f"Could not keep the unfinished work as a draft:\n{error}")
            return False

        def finished(snapshot: str | None) -> None:
            lines = ["The local session timed out."]
            if drafts:
                lines.extend(["", "Kept as drafts:"] + [f"  - {title}" for title in drafts])
            else:
                lines.extend(["", "No supported unfinished work needed a draft."])
            lines.append("\nUnfinished Tooling Library work and other unsupported dialogs may have been discarded.")
            if snapshot is None:
                lines.append("\nAutomatic recovery snapshots are disabled in Backup Settings.")
            else:
                lines.append(f"\nRecovery snapshot: {snapshot}")
            QMessageBox.information(None, "Session Timed Out", "\n".join(lines))
            self._dismiss_dialogs(set())
            QTimer.singleShot(0, self._close_when_idle)

        started = self.shell.launch(
            lambda: RemoteBackups(self.shell.session.client).snapshot(automatic=True),
            finished,
            lambda error: self._failed(f"Could not create the recovery snapshot:\n{error}"),
        )
        if not started:
            self._failed("The recovery snapshot could not be started because the workspace is busy.")
        return started

    def _close_when_idle(self) -> None:
        if (
            any(request.running for request in self.shell.findChildren(Request))
            or self.shell._queued_requests
        ):
            QTimer.singleShot(50, self._close_when_idle)
            return
        self.shell._timeout_closing = True
        self.shell.close()

    def _failed(self, message: str) -> None:
        self.shell.setEnabled(True)
        self.finishing = False
        self.touch()
        QMessageBox.warning(
            self.shell, "Session Timeout",
            f"{message}\n\nOpen ERP remains open. Any drafts already saved are available in Unsaved Drafts.",
        )
