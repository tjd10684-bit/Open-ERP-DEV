"""Database > Backup Status, recovery snapshots and Backup Settings, managed by the API host.

As in Tk's API mode, the desktop edits only the retention tiers; extra backup locations are configured
on the host. A PostgreSQL workspace has no policy here: its server owns scheduled backups.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QGridLayout, QGroupBox, QLabel, QMessageBox, QPushButton, QSpinBox,
    QVBoxLayout, QWidget,
)

from erp_api.backup_status import BackupJob, BackupStatus, Destination
from erp_api.maintenance_client import RemoteBackups
from qms_common.backup_policy import BackupPolicy

from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import bold, hint, set_notice, warning_label

SETTINGS_TITLE = "Backup Settings"
SNAPSHOTS_TITLE = "Recovery Snapshots"
STATUS_TITLE = "Backup Status"


class BackupStatusDialog(RequestOwner, QDialog):
    """A quiet sign-in check unless the administrator needs to look at a job."""

    def __init__(self, parent: QWidget, backups: RemoteBackups) -> None:
        super().__init__(parent)
        self.backups = backups
        self.status: BackupStatus | None = None
        self.setWindowTitle(STATUS_TITLE)
        self.resize(530, 340)
        layout = QVBoxLayout(self)
        self.summary = bold(hint("Checking backups..."), 12)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.messages: dict[Destination, QLabel] = {}
        self.times: dict[Destination, QLabel] = {}
        self.retries: dict[Destination, QPushButton] = {}
        titles: dict[Destination, str] = {"local": "Local backup - database and documents", "offsite": "Off-site copy"}
        for destination, title in titles.items():
            group = QGroupBox(title)
            grid = QGridLayout(group)
            self.messages[destination] = bold(hint())
            self.times[destination] = hint()
            button = self.retries[destination] = QPushButton("Retry")
            button.setAccessibleName(f"Retry {title}")
            button.setToolTip("Run a new backup. This briefly disconnects all users." if destination == "local"
                              else "Copy only missing verified backups without interrupting Open ERP.")
            button.setAutoDefault(False)
            button.setEnabled(False)
            button.clicked.connect(lambda _checked=False, job=destination: self.retry(job))
            grid.addWidget(self.messages[destination], 0, 0)
            grid.addWidget(self.times[destination], 1, 0)
            grid.addWidget(button, 0, 1, 2, 1)
            grid.setColumnStretch(0, 1)
            layout.addWidget(group)
        layout.addWidget(hint("Times are shown on this PC's clock. Refreshes every 30 seconds while open."))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.refresh = buttons.addButton("Refresh", QDialogButtonBox.ButtonRole.ActionRole)
        self.refresh.clicked.connect(lambda: self.check())
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.timer = QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(lambda: self.check(automatic=True))
        self.finished.connect(lambda: self.timer.stop())

    def _wait(self) -> None:
        self.timer.stop()
        self.refresh.setEnabled(False)
        for button in self.retries.values():
            button.setEnabled(False)

    def check(self, *, automatic: bool = False) -> None:
        if not automatic:
            self.show()
            self.raise_()
            self.activateWindow()
        if not self.busy:
            self._wait()
            self.launch(self.backups.status, self._loaded, self._failed)

    def _loaded(self, status: BackupStatus | None) -> None:
        self.status = status
        self.refresh.setEnabled(True)
        if status is None:
            set_notice(self.summary, "Update the Open ERP server to see Backup Status.")
            return
        heading = "Backup needs attention" if status.needs_attention else "Scheduled backups"
        if status.local.state == "verified" and status.offsite.needs_attention:
            heading = "Local backup verified. Off-site copy needs attention."
        set_notice(self.summary, heading, warning=status.needs_attention)
        for destination, button in self.retries.items():
            job = status.job(destination)
            set_notice(self.messages[destination], self._message(destination, job), warning=job.needs_attention)
            attempt, verified = job.last_attempt, job.last_verified
            lines = []
            if attempt:
                lines.append(f"Last attempt: {attempt.astimezone():%Y-%m-%d %H:%M}")
            if job.state not in ("disabled", "unavailable"):
                last = f"{verified.astimezone():%Y-%m-%d %H:%M}" if verified else "None recorded"
                lines.append(f"Last verified: {last}")
            self.times[destination].setText("\n".join(lines))
            button.setEnabled(job.can_retry)
        if status.needs_attention and not self.isVisible():
            self.show()
        if self.isVisible():
            self.timer.start()

    @staticmethod
    def _message(destination: Destination, job: BackupJob) -> str:
        text = {
            "disabled": "Monitoring is not enabled on this server.",
            "verified": "Verified successfully.",
            "failed": ("The backup did not finish successfully. Check the server backup log." if destination == "local"
                       else "The copy did not finish successfully. Check the connection and off-site storage."),
            "missed": ("No verified result for the last scheduled run." if destination == "local"
                       else "No verified copy covering the latest backup due."),
            "running": "Running. Waiting for verification.",
            "queued": "Queued. Waiting for the server.",
            "retrying": "The last attempt failed. The server is waiting to retry.",
            "unavailable": "Status unavailable. Check the backup service on the server.",
        }[job.state]
        if job.state in ("failed", "missed") and not job.can_retry:
            text += " Retry is not available right now."
        return text

    def _failed(self, error: Exception) -> None:
        self.status = None
        set_notice(self.summary, f"Could not confirm backup status. {error}", warning=True)
        for destination in self.retries:
            self.messages[destination].setText("Refresh before retrying.")
            self.times[destination].clear()
        self.refresh.setEnabled(True)
        self.show()
        self.timer.start()

    def retry(self, destination: Destination) -> None:
        if self.busy or self.status is None or not self.status.job(destination).can_retry:
            return
        self.timer.stop()
        local = destination == "local"
        if local and QMessageBox.question(
            self, "Retry Local Backup",
            "This backs up the database and documents and briefly disconnects everyone from Open ERP. "
            "You may need to sign in again.\n\nHas everyone saved their work and stopped using Open ERP?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            self.timer.start()
            return
        attempt = self.status.job(destination).last_attempt
        backups = self.backups

        def queued(_result: None) -> None:
            self.status = None
            set_notice(self.summary, "Retry requested. This is not yet a verified backup.")
            set_notice(self.messages[destination], "Queued. Waiting for the server.")
            self.refresh.setEnabled(True)
            self.timer.start()

        self._wait()
        self.launch(lambda: backups.retry(destination, attempt, confirm_pause=local), queued, self._failed)

    def reject(self) -> None:
        if not self.busy:
            super().reject()


class BackupSettingsDialog(RequestOwner, QDialog):
    def __init__(
        self, parent: QWidget, backups: RemoteBackups, policy: BackupPolicy | None, *, server_setup: bool = False,
    ) -> None:
        super().__init__(parent)
        self.backups = backups
        self.policy = policy
        self.server_setup = server_setup
        self.setWindowTitle(SETTINGS_TITLE)
        layout = QVBoxLayout(self)
        if policy is None:
            self._build_server_managed(layout)
            return
        self.enabled = ToggleSwitch(
            "Allow automatic backups when triggered by the host" if server_setup else
            "Automatically back up this database (hourly, on close, and before big changes)"
        )
        layout.addWidget(self.enabled)
        retention = QGroupBox("Keep backups")
        grid = QGridLayout(retention)
        self.hours = self._retention_row(grid, 0, "Every backup for the last", "hours", 24 * 30)
        self.days = self._retention_row(grid, 1, "Then one per day for the last", "days", 365)
        self.weeks = self._retention_row(grid, 2, "Then one per week for the last", "weeks", 520)
        self.monthly = ToggleSwitch("Then keep one per month forever")
        grid.addWidget(self.monthly, 3, 0, 1, 3)
        grid.addWidget(hint("Older backups outside these tiers are deleted after each new backup. "
                            "Manually named backups are always kept."), 4, 0, 1, 3)
        grid.setColumnStretch(2, 1)
        layout.addWidget(retention)
        text = "Configure extra backup locations on the API host."
        if server_setup:
            text += " The setup pilot does not schedule backups."
        layout.addWidget(hint(text))
        self.error = warning_label()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.cleanup_button = buttons.addButton("Clean Up Now", QDialogButtonBox.ButtonRole.ActionRole)
        self.cleanup_button.clicked.connect(lambda: self.save(cleanup=True))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.show_policy(policy)

    def _build_server_managed(self, layout: QVBoxLayout) -> None:
        layout.addWidget(bold(QLabel("Backups are handled by the server"), 12))
        layout.addWidget(hint(
            "An administrator must configure and verify scheduled backups for this "
            "PostgreSQL database on the server. These are not scheduled by Open ERP.\n\n"
            "PO deletion also requires a fresh recovery snapshot. If it cannot be "
            "created, the purchase order is not deleted."
        ))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _retention_row(grid: QGridLayout, row: int, label: str, unit: str, maximum: int) -> QSpinBox:
        grid.addWidget(QLabel(label), row, 0)
        box = QSpinBox()
        box.setAccessibleName(f"{label} {unit}")
        box.setRange(1, maximum)
        grid.addWidget(box, row, 1)
        grid.addWidget(QLabel(unit), row, 2)
        return box

    def show_policy(self, policy: BackupPolicy) -> None:
        self.policy = policy
        self.enabled.setChecked(policy.enabled)
        self.hours.setValue(policy.keep_all_hours)
        self.days.setValue(policy.keep_daily_days)
        self.weeks.setValue(policy.keep_weekly_weeks)
        self.monthly.setChecked(policy.keep_monthly)

    def read_policy(self) -> BackupPolicy:
        return BackupPolicy(
            enabled=self.enabled.isChecked(), keep_all_hours=self.hours.value(), keep_daily_days=self.days.value(),
            keep_weekly_weeks=self.weeks.value(), keep_monthly=self.monthly.isChecked(),
        )

    def save(self, *, cleanup: bool = False) -> None:
        if self.busy:
            return
        backups, policy = self.backups, self.read_policy()

        def saved(result: tuple[BackupPolicy, int]) -> None:
            policy, removed = result
            if not cleanup:
                QDialog.accept(self)
                return
            self.show_policy(policy)
            QMessageBox.information(
                self, SETTINGS_TITLE,
                f"Removed {removed} old backup{'s' if removed != 1 else ''} from the primary folder"
                " (mirrors pruned with the same rules).",
            )

        self.error.clear()
        self.launch(lambda: backups.save(policy, cleanup=cleanup), saved,
                    lambda error: self.error.setText(str(error)), freeze=True)

    def accept(self) -> None:
        if self.policy is None:
            super().accept()
        else:
            self.save()

    def reject(self) -> None:
        if not self.busy:
            super().reject()


class HostSnapshotsDialog(RequestOwner, QDialog):
    """Rebuild a snapshot's exports into a new database on the host, without passing paths around."""

    def __init__(self, parent: QWidget, backups: RemoteBackups, names: list[str]) -> None:
        super().__init__(parent)
        self.backups = backups
        self.restored: tuple[str, list[str]] | None = None
        self.setWindowTitle(SNAPSHOTS_TITLE)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Snapshot on the API host (newest first):"))
        self.snapshot = QComboBox()
        self.snapshot.setAccessibleName("Snapshot")
        self.snapshot.addItems(names)
        layout.addWidget(self.snapshot)
        layout.addWidget(QLabel("Restore JSON exports to a new database beside the original.\n"
                                "The active database and snapshot will not change."))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        restore = QPushButton("Restore to New Database")
        buttons.addButton(restore, QDialogButtonBox.ButtonRole.ActionRole)
        restore.clicked.connect(self.restore)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def restore(self) -> None:
        backups, snapshot = self.backups, self.snapshot.currentText()

        def restored(result: tuple[str, list[str]]) -> None:
            self.restored = result
            QDialog.accept(self)

        self.launch(lambda: backups.restore(snapshot), restored,
                    lambda error: QMessageBox.critical(self, "Database Restore Failed", str(error)), freeze=True)

    def reject(self) -> None:
        if not self.busy:
            super().reject()


def restored_message(filename: str, missing: list[str]) -> str:
    warning = "\n\nOlder snapshot: these exports were absent:\n" + "\n".join(missing) if missing else ""
    return f"New database on the API host:\n{filename}\n\nSelect this file on the host at the next launch.{warning}"
