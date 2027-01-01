"""Database & Backups: the connected workspace, recovery snapshots and backup controls.

The desktop edits automatic backups and retention; extra backup locations are configured on
the host. A PostgreSQL workspace has no policy here: its server owns scheduled backups.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpinBox,
    QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.access import ADMIN_PERMISSION
from erp_api.backup_status import BackupJob, BackupStatus, Destination
from erp_api.maintenance_client import RemoteBackups
from qms_common.backup_policy import BackupPolicy, snapshot_time

from .connection import WorkspaceSession
from .editing import confirm_discard
from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import ElidedLabel, bold, hint, set_notice, tree

TITLE = "Database & Backups"
SETTINGS_TITLE = "Backup Settings"
SNAPSHOTS_TITLE = "Recovery Snapshots"
STATUS_TITLE = "Backup Status"


class BackupStatusPanel(RequestOwner, QWidget):
    """Check at sign-in, then poll only while the administrator is viewing this tab."""

    attention_changed = Signal(bool)

    def __init__(self, parent: QWidget, backups: RemoteBackups) -> None:
        super().__init__(parent)
        self.backups = backups
        self.status: BackupStatus | None = None
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        self.summary = bold(ElidedLabel("Checking backups..."), 12)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        heading.addWidget(self.summary, 1)
        self.refresh = QPushButton("Refresh", clicked=self.check)
        heading.addWidget(self.refresh)
        layout.addLayout(heading)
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
        layout.addWidget(hint("The server manages scheduling and retention. Times are shown on this PC's clock. "
                              "Refreshes every 30 seconds while this tab is open."))
        layout.addStretch()
        self.timer = QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(self.check)
        self.hide()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.check()

    def hideEvent(self, event) -> None:
        self.timer.stop()
        super().hideEvent(event)

    def _resume(self) -> None:
        self.refresh.setEnabled(True)
        if self.isVisible():
            self.timer.start()

    def _wait(self) -> None:
        self.timer.stop()
        self.refresh.setEnabled(False)
        for button in self.retries.values():
            button.setEnabled(False)

    def check(self) -> None:
        if not self.busy:
            self._wait()
            self.launch(self.backups.status, self._loaded, self._failed)

    def _loaded(self, status: BackupStatus | None) -> None:
        self.status = status
        if status is None:
            set_notice(self.summary, "Update the Open ERP server to see Backup Status.")
            for destination in self.messages:
                self.messages[destination].clear()
                self.times[destination].clear()
            self.refresh.setEnabled(True)
            self.attention_changed.emit(False)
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
        self.attention_changed.emit(status.needs_attention)
        self._resume()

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
        self.attention_changed.emit(True)
        self._resume()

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
            self._resume()
            return
        attempt = self.status.job(destination).last_attempt
        backups = self.backups

        def queued(_result: None) -> None:
            self.status = None
            set_notice(self.summary, "Retry requested. This is not yet a verified backup.")
            set_notice(self.messages[destination], "Queued. Waiting for the server.")
            self._resume()

        self._wait()
        self.launch(lambda: backups.retry(destination, attempt, confirm_pause=local), queued, self._failed)


class DatabaseBackupsPage(RequestOwner, QWidget):
    def __init__(self, session: WorkspaceSession, location: str, status: BackupStatusPanel | None) -> None:
        super().__init__()
        self.backups = RemoteBackups(session.client)
        self.local = session.local_server is not None
        server = session.server_session
        manage = session.access.allows(ADMIN_PERMISSION) if self.local else server is not None and server.is_admin
        self.policy: BackupPolicy | None = None
        self.settings: QScrollArea | None = None
        self.snapshot_tab: QWidget | None = None
        self.snapshots: QTreeWidget | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        heading = QHBoxLayout()
        heading.addWidget(QLabel(TITLE, objectName="pageTitle"))
        if self.local:
            mode = "Local SQLite"
        elif server is not None:
            mode = "PostgreSQL server" if server.backend == "postgresql" else "SQLite server"
        else:
            mode = "Private server"
        heading.addWidget(QLabel(mode, objectName="statusBadge"))
        heading.addStretch()
        layout.addLayout(heading)
        current = QHBoxLayout()
        current.addWidget(QLabel("Current Database", objectName="panelTitle"))
        self.location = QLineEdit(location)
        self.location.setReadOnly(True)
        self.location.setAccessibleName("Current Database")
        self.location.setToolTip(location)
        current.addWidget(self.location, 1)
        layout.addLayout(current)

        self.tabs = QTabWidget(self)
        if not self.local and not manage:
            self.tabs.hide()
            layout.addWidget(hint("Only a server setup administrator can manage backups. "
                                  "Restore snapshots on the server PC."))
            layout.addStretch()
            return
        if status is not None:
            self.tabs.addTab(status, STATUS_TITLE)
        self.snapshot_tab = self._snapshot_tab()
        self.tabs.addTab(self.snapshot_tab, SNAPSHOTS_TITLE)
        if manage and status is None:
            self.settings = self._settings_tab()
            self.tabs.addTab(self.settings, SETTINGS_TITLE)
        layout.addWidget(self.tabs, 1)
        self.tabs.currentChanged.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        if self.busy:
            return
        if self.snapshots is not None and self.tabs.currentWidget() is self.snapshot_tab:
            self.list_snapshots()
        elif self.settings is not None and self.tabs.currentWidget() is self.settings and not self.dirty:
            self.reload_settings()

    # ----- recovery snapshots -----

    def _snapshot_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        toolbar = QHBoxLayout()
        self.create_button = QPushButton("Create Recovery Snapshot Now", objectName="primaryAction",
                                         clicked=self.create_snapshot)
        toolbar.addWidget(self.create_button)
        layout.addLayout(toolbar)
        self.snapshot_notice = ElidedLabel()
        self.snapshot_notice.setTextFormat(Qt.TextFormat.PlainText)
        self.snapshot_notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        toolbar.addWidget(self.snapshot_notice, 1)
        if not self.local:
            layout.addWidget(hint("A recovery snapshot saves the database on the server, not the documents. "
                                  "It does not replace scheduled backups. Browse and restore snapshots on the "
                                  "server PC."))
            layout.addWidget(hint("Deleting a purchase order also requires a fresh snapshot. "
                                  "If the snapshot fails, the order is not deleted."))
            layout.addStretch()
            return tab

        self.refresh_button = QPushButton("Refresh", clicked=lambda: self.list_snapshots())
        toolbar.addWidget(self.refresh_button)
        layout.addWidget(hint("Snapshots include the SQLite database and JSON exports. Back up documents separately."))
        self.list_notice = ElidedLabel()
        self.list_notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.list_notice)
        view = self.snapshots = tree((("created", "Created", 200), ("name", "Snapshot folder", 300)))
        view.setAccessibleName("Recovery snapshots, newest first")
        view.setSortingEnabled(False)
        view.header().setStretchLastSection(True)
        layout.addWidget(view, 1)
        restore = QHBoxLayout()
        self.restore_button = QPushButton("Restore to New Database", clicked=self.restore)
        self.restore_button.setEnabled(False)
        view.itemSelectionChanged.connect(lambda: self.restore_button.setEnabled(bool(view.selectedItems())))
        restore.addWidget(self.restore_button)
        restore.addWidget(hint("Rebuild from the selected JSON exports beside the original. "
                               "The current database and snapshot stay unchanged."), 1)
        layout.addLayout(restore)
        return tab

    def list_snapshots(self, select: str | None = None) -> None:
        if self.snapshots is None or self.busy:
            return
        view = self.snapshots
        if select is None and view.selectedItems():
            select = view.selectedItems()[0].text(1)
        view.clear()
        self.restore_button.setEnabled(False)
        set_notice(self.list_notice, "Loading snapshots...")

        def listed(names: list[str]) -> None:
            for name in names:
                stamp = snapshot_time(name)
                item = QTreeWidgetItem([f"{stamp:%Y-%m-%d %H:%M:%S}" if stamp else "Unknown", name])
                view.addTopLevelItem(item)
                if name == select or (select is None and name == names[0]):
                    view.setCurrentItem(item)
            set_notice(self.list_notice, "Newest first" if names else "No recovery snapshots are available yet.")

        self.launch(self.backups.snapshots, listed,
                    lambda error: set_notice(self.list_notice, f"Could not list snapshots: {error}", warning=True),
                    freeze=True)

    def create_snapshot(self) -> None:
        if self.snapshot_tab is None or self.busy:
            return
        backups = self.backups
        set_notice(self.snapshot_notice, "Creating a recovery snapshot...")

        def created(name: str | None) -> None:
            if not name:
                set_notice(self.snapshot_notice, "The host did not confirm a new snapshot.", warning=True)
                return
            set_notice(self.snapshot_notice, f"Snapshot saved: {name}")
            if self.local:
                self.list_snapshots(select=name)

        self.launch(lambda: backups.snapshot(automatic=False), created,
                    lambda error: set_notice(self.snapshot_notice, f"Snapshot failed: {error}", warning=True),
                    freeze=True)

    def restore(self) -> None:
        if self.busy or self.snapshots is None or not self.snapshots.selectedItems():
            return
        backups, snapshot = self.backups, self.snapshots.selectedItems()[0].text(1)
        set_notice(self.snapshot_notice, "Restoring to a new database...")

        def restored(result: tuple[str, list[str]]) -> None:
            set_notice(self.snapshot_notice, "Restored to a new database. The current database is unchanged.")
            QMessageBox.information(self, "Database Restored", restored_message(*result))

        self.launch(lambda: backups.restore(snapshot), restored,
                    lambda error: set_notice(self.snapshot_notice, f"Restore failed: {error}", warning=True),
                    freeze=True)

    # ----- SQLite backup settings -----

    def _settings_tab(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        layout = QVBoxLayout(body)
        toolbar = QHBoxLayout()
        self.save = QPushButton("Save Changes", objectName="primaryAction", clicked=self.save_settings)
        self.reload = QPushButton("Reload", clicked=self.reload_settings)
        self.cleanup_button = QPushButton("Clean Up Now", clicked=lambda: self.save_settings(cleanup=True))
        for button in (self.save, self.reload, self.cleanup_button):
            toolbar.addWidget(button)
        toolbar.addStretch()
        layout.addLayout(toolbar)
        QShortcut(QKeySequence.StandardKey.Save, scroll, self.save.click,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.notice = ElidedLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)
        self.enabled = ToggleSwitch("Automatic backups")
        layout.addWidget(self.enabled)
        layout.addWidget(hint("Back up when this session times out. This does not schedule hourly backups or "
                              "backups on normal exit." if self.local else
                              "Allow automatic backups requested by the host. Set up scheduling on the server."))
        self.retention = QGroupBox("Keep backups")
        grid = QGridLayout(self.retention)
        self.hours = self._retention_row(grid, 0, "Every backup for the last", "hours", 24 * 30)
        self.days = self._retention_row(grid, 1, "Then one per day for the last", "days", 365)
        self.weeks = self._retention_row(grid, 2, "Then one per week for the last", "weeks", 520)
        self.monthly = ToggleSwitch("Then keep one per month forever")
        grid.addWidget(self.monthly, 3, 0, 1, 3)
        grid.addWidget(hint("Older backups outside these tiers are deleted after each new backup. "
                            "Manually named backups are always kept."), 4, 0, 1, 3)
        grid.setColumnStretch(2, 1)
        layout.addWidget(self.retention)
        layout.addWidget(hint("Configure extra backup locations on the API host."))
        layout.addStretch()
        for control in (self.enabled, self.retention, self.save, self.cleanup_button):
            control.setEnabled(False)
        for box in (self.hours, self.days, self.weeks):
            box.valueChanged.connect(self.changed)
        self.enabled.toggled.connect(self.changed)
        self.monthly.toggled.connect(self.changed)
        scroll.setWidget(body)
        return scroll

    @staticmethod
    def _retention_row(grid: QGridLayout, row: int, label: str, unit: str, maximum: int) -> QSpinBox:
        grid.addWidget(QLabel(label), row, 0)
        box = QSpinBox()
        box.setAccessibleName(f"{label} {unit}")
        box.setRange(1, maximum)
        grid.addWidget(box, row, 1)
        grid.addWidget(QLabel(unit), row, 2)
        return box

    def reload_settings(self) -> None:
        if self.settings is None or not self.confirm_close():
            return
        set_notice(self.notice, "Loading backup settings...")
        self.launch(self.backups.policy, self.show_policy,
                    lambda error: set_notice(self.notice, f"Could not load backup settings: {error}", warning=True),
                    freeze=True)

    def show_policy(self, policy: BackupPolicy | None) -> None:
        self.policy = policy
        for control in (self.enabled, self.retention, self.cleanup_button):
            control.setEnabled(policy is not None)
        if policy is None:
            self.save.setEnabled(False)
            set_notice(self.notice, "Scheduling and retention are managed on the server.")
            return
        self.enabled.setChecked(policy.enabled)
        self.hours.setValue(policy.keep_all_hours)
        self.days.setValue(policy.keep_daily_days)
        self.weeks.setValue(policy.keep_weekly_weeks)
        self.monthly.setChecked(policy.keep_monthly)
        self.changed()

    def read_policy(self) -> BackupPolicy:
        return BackupPolicy(
            enabled=self.enabled.isChecked(), keep_all_hours=self.hours.value(), keep_daily_days=self.days.value(),
            keep_weekly_weeks=self.weeks.value(), keep_monthly=self.monthly.isChecked(),
        )

    @property
    def dirty(self) -> bool:
        return self.policy is not None and self.read_policy() != self.policy

    def changed(self) -> None:
        self.save.setEnabled(self.dirty)
        set_notice(self.notice, "Unsaved changes." if self.dirty else "")

    def confirm_close(self) -> bool:
        return not self.busy and (not self.dirty or confirm_discard(self, SETTINGS_TITLE))

    def save_settings(self, *, cleanup: bool = False) -> None:
        if self.busy or self.policy is None or not (self.dirty or cleanup):
            return
        if cleanup and QMessageBox.question(
            self, "Clean Up Backups", "Save these settings and delete old backups outside the retention limits "
            "from the primary folder and its mirrors?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        backups, policy = self.backups, self.read_policy()
        set_notice(self.notice, "Saving and cleaning up backups..." if cleanup else "Saving backup settings...")

        def saved(result: tuple[BackupPolicy, int]) -> None:
            policy, removed = result
            self.show_policy(policy)
            message = "Backup settings saved."
            if cleanup:
                message += (f" Removed {removed} old backup{'s' if removed != 1 else ''} from the primary folder"
                            " (mirrors pruned with the same rules).")
            set_notice(self.notice, message)

        self.launch(lambda: backups.save(policy, cleanup=cleanup), saved,
                    lambda error: set_notice(self.notice, f"Backup settings operation failed: {error}", warning=True),
                    freeze=True)


def restored_message(filename: str, missing: list[str]) -> str:
    warning = "\n\nOlder snapshot: these exports were absent:\n" + "\n".join(missing) if missing else ""
    return f"New database on the API host:\n{filename}\n\nSelect this file on the host at the next launch.{warning}"
