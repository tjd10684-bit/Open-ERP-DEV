"""Database > recovery snapshots and Backup Settings, managed by the API host.

As in Tk's API mode, the desktop edits only the retention tiers; extra backup locations are configured
on the host. A PostgreSQL workspace has no policy here: its server owns scheduled backups.
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QGridLayout, QGroupBox, QLabel, QMessageBox, QPushButton, QSpinBox,
    QVBoxLayout, QWidget,
)

from erp_api.maintenance_client import RemoteBackups
from qms_common.backup_policy import BackupPolicy

from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import bold, hint, warning_label

SETTINGS_TITLE = "Backup Settings"
SNAPSHOTS_TITLE = "Recovery Snapshots"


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
