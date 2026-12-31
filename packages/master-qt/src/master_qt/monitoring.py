"""IT & Systems > Server Health: the shop server's health board and the PCs signed in to it.

Setup administrators only. The server runs every check (erp_api.monitoring); this window shows them,
refreshes every 30 seconds while open, and checks quietly every 5 minutes so the sidebar can show a
coloured dot. It never opens by itself.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QTabWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, UserSessionSummary
from erp_api.monitoring import CONNECTED_MINUTES, HealthTile, MonitorAlert, ServerHealth

from .requests import RequestOwner
from .server_accounts import message, when
from .widgets import bold, colors_for, hint, tree

TITLE = "Server Health"
WATCH_MINUTES = 5
# A symbol beside each word, so the status never depends on colour alone. Text symbols only: emoji-capable
# ones (such as ✔) can be drawn from a colour emoji font and lose the status colour.
STATUS_TEXT = {
    "ok": "✓ OK", "attention": "▲ Attention", "problem": "✕ Problem", "not_set_up": "— Not set up",
    "unavailable": "? Unavailable", "info": "• Info",
}
# Theme colour roles, also used for the sidebar dot.
STATUS_COLORS = {"ok": "success", "attention": "purchase_stock", "unavailable": "purchase_stock", "problem": "warning"}
HEADINGS = {
    "ok": "✓ The server is healthy.", "attention": "▲ The server needs attention.",
    "problem": "✕ The server has a problem.",
}
ALERT_COLUMNS = (("alert", "Alert", 180), ("severity", "Severity", 90), ("since", "Since", 130),
                 ("summary", "Summary", 420))
DEVICE_COLUMNS = (("device", "Device", 190), ("account", "Account", 120), ("signed_in", "Signed in", 130),
                  ("last", "Last contact", 190), ("address", "Address", 120), ("app", "App", 70))


def _color(label: QLabel, status: str) -> None:
    role = STATUS_COLORS.get(status, "hint")
    label.setStyleSheet(f"color: {colors_for(label)[role]};")


class HealthTileBox(QGroupBox):
    def __init__(self, title: str) -> None:
        super().__init__(title)
        layout = QVBoxLayout(self)
        self.state = bold(QLabel())
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.detail = hint()
        self.time = hint()
        for label in (self.state, self.summary, self.detail, self.time):
            label.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(label)
        layout.addStretch()

    def show_tile(self, tile: HealthTile) -> None:
        self.setTitle(tile.title)
        self.state.setText(STATUS_TEXT[tile.status])
        _color(self.state, tile.status)
        self.summary.setText(tile.summary)
        self.detail.setText(tile.detail)
        self.detail.setVisible(bool(tile.detail))
        when_text = f"{tile.time_label}: {tile.time.astimezone():%Y-%m-%d %H:%M}" if tile.time else ""
        self.time.setText(when_text)
        self.time.setVisible(bool(when_text))
        self.setAccessibleName(f"{tile.title}: {STATUS_TEXT[tile.status][2:]}. {tile.summary}")


class ServerHealthDialog(RequestOwner, QDialog):
    statusChanged = Signal(str)  # "ok", "attention" or "problem"; "unavailable" when the check failed; "" for none

    def __init__(self, parent: QWidget, client: ApiClient) -> None:
        super().__init__(parent)
        self.client = client
        self.health: ServerHealth | None = None
        self.sessions: list[UserSessionSummary] = []
        self.setWindowTitle(TITLE)
        self.resize(900, 560)
        layout = QVBoxLayout(self)
        self.summary = bold(hint("Checking the server..."), 12)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        board = QWidget()
        board_layout = QVBoxLayout(board)
        self.grid = QGridLayout()
        board_layout.addLayout(self.grid)
        self.tiles: dict[str, HealthTileBox] = {}
        self.show_devices = QPushButton("Show Devices")
        self.show_devices.setAutoDefault(False)
        self.show_devices.clicked.connect(lambda: self.tabs.setCurrentIndex(1))
        board_layout.addWidget(bold(QLabel("Alerts")))
        self.alerts = tree(ALERT_COLUMNS)
        self.alerts.setAccessibleName("Firing alerts")
        board_layout.addWidget(self.alerts, 1)
        self.no_alerts = hint()
        board_layout.addWidget(self.no_alerts)
        self.source = hint()
        board_layout.addWidget(self.source)
        self.tabs.addTab(board, "Health")

        devices = QWidget()
        devices_layout = QVBoxLayout(devices)
        devices_layout.addWidget(hint(
            f"PCs signed in to this server. Not responding: no contact for {CONNECTED_MINUTES} minutes, "
            "so the PC may be off or disconnected. Sign one out to end its session; unsaved work there may be lost."
        ))
        self.devices = tree(DEVICE_COLUMNS)
        self.devices.setAccessibleName("Connected devices")
        self.devices.itemSelectionChanged.connect(self._selection_changed)
        devices_layout.addWidget(self.devices, 1)
        row = QHBoxLayout()
        self.sign_out = QPushButton("Sign Out Selected...")
        self.sign_out.setAutoDefault(False)
        self.sign_out.setEnabled(False)
        self.sign_out.clicked.connect(self.sign_out_selected)
        row.addWidget(self.sign_out)
        row.addStretch()
        devices_layout.addLayout(row)
        self.tabs.addTab(devices, "Connected Devices")

        layout.addWidget(hint("Times are shown on this PC's clock. Refreshes every 30 seconds while open."))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.refresh = buttons.addButton("Refresh", QDialogButtonBox.ButtonRole.ActionRole)
        self.refresh.setAutoDefault(False)
        self.refresh.clicked.connect(lambda: self.check())
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.timer = QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(lambda: self.check(automatic=True))
        self.finished.connect(lambda: self.timer.stop())
        self.watch = QTimer(self)
        self.watch.setInterval(WATCH_MINUTES * 60_000)
        self.watch.timeout.connect(lambda: self.check(automatic=True))

    def check(self, *, automatic: bool = False) -> None:
        """Open and refresh the window; ``automatic`` checks quietly, for the sidebar dot."""
        if not self.watch.isActive():
            self.watch.start()
        if not automatic:
            self.show()
            self.raise_()
            self.activateWindow()
        if self.busy:
            return
        self.timer.stop()
        self.refresh.setEnabled(False)
        client, with_devices = self.client, self.isVisible()
        self.launch(lambda: (client.server_health(), client.user_sessions() if with_devices else None),
                    self._loaded, self._failed)

    def stop(self) -> None:
        self.watch.stop()
        self.timer.stop()

    def _loaded(self, result: tuple[ServerHealth | None, list[UserSessionSummary] | None]) -> None:
        health, sessions = result
        self.refresh.setEnabled(True)
        if sessions is not None:
            self._show_devices(sessions)
        self.health = health
        if health is None:
            self.summary.setText("Update the Open ERP server to see Server Health.")
            _color(self.summary, "info")
            self.statusChanged.emit("")
        else:
            self._show_health(health)
            self.statusChanged.emit(health.overall)
        if self.isVisible():
            self.timer.start()

    def _failed(self, error: Exception) -> None:
        self.refresh.setEnabled(True)
        self.summary.setText(f"Could not check the server. {message(error)}")
        _color(self.summary, "problem")
        self.statusChanged.emit("unavailable")
        if self.isVisible():
            self.timer.start()

    def _show_health(self, health: ServerHealth) -> None:
        overall = health.overall
        needs_look = sum(tile.status in ("attention", "problem", "unavailable") for tile in health.tiles)
        heading = HEADINGS[overall]
        if needs_look:
            heading += f" {needs_look} check{'s' * (needs_look != 1)} need{'s' * (needs_look == 1)} a look."
        self.summary.setText(heading)
        _color(self.summary, overall)
        for box in list(self.tiles.values()):
            self.grid.removeWidget(box)
        shown = set()
        for index, tile in enumerate(health.tiles):
            box = self.tiles.get(tile.key)
            if box is None:
                box = self.tiles[tile.key] = HealthTileBox(tile.title)
                if tile.key == "devices":
                    box.layout().addWidget(self.show_devices)
            box.show_tile(tile)
            box.show()
            self.grid.addWidget(box, index // 4, index % 4)
            shown.add(tile.key)
        for key, box in self.tiles.items():
            box.setVisible(key in shown)
        self._show_alerts(health.alerts)
        self.source.setText(f"Source: {health.source}. Checked {health.checked_at.astimezone():%H:%M:%S}.")

    def _show_alerts(self, alerts: list[MonitorAlert]) -> None:
        self.alerts.clear()
        for alert in alerts:
            since = f"{alert.since.astimezone():%Y-%m-%d %H:%M}" if alert.since else ""
            item = QTreeWidgetItem([alert.name, alert.severity, since, alert.summary])
            item.setToolTip(3, alert.summary)
            self.alerts.addTopLevelItem(item)
        self.alerts.setVisible(bool(alerts))
        self.no_alerts.setText("" if alerts else "No alerts firing.")
        self.no_alerts.setVisible(not alerts)

    def _show_devices(self, sessions: list[UserSessionSummary]) -> None:
        selected = self.selected_session()
        self.sessions = sessions
        self.devices.clear()
        silent_before = datetime.now(timezone.utc) - timedelta(minutes=CONNECTED_MINUTES)
        for index, session in enumerate(sessions):
            device = session.device or "Unknown PC"
            last = when(session.last_seen_at) if session.last_seen_at else "Not recorded"
            try:
                silent = session.last_seen_at is not None and datetime.fromisoformat(session.last_seen_at) < silent_before
            except ValueError:
                silent = False
            item = QTreeWidgetItem([
                device + (" (this window)" if session.is_current else ""), session.username,
                when(session.created_at), last + (" - not responding" if silent else ""),
                session.address or "", session.release or "",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, index)
            self.devices.addTopLevelItem(item)
            if selected is not None and session.session_id == selected.session_id:
                item.setSelected(True)
        self._selection_changed()

    def selected_session(self) -> UserSessionSummary | None:
        items = self.devices.selectedItems()
        if not items:
            return None
        index = items[0].data(0, Qt.ItemDataRole.UserRole)
        return self.sessions[index] if isinstance(index, int) and index < len(self.sessions) else None

    def _selection_changed(self) -> None:
        session = self.selected_session()
        self.sign_out.setEnabled(session is not None and not session.is_current)
        self.sign_out.setToolTip("You cannot sign out this window here. Use Sign Out instead."
                                 if session is not None and session.is_current else "")

    def sign_out_selected(self) -> None:
        session = self.selected_session()
        if session is None or session.is_current or self.busy:
            return
        device = session.device or "this PC"
        if QMessageBox.question(
            self, TITLE, f"Sign {session.username} out on {device} now? Unsaved work there may be lost.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        client = self.client

        def signed_out(_result: None) -> None:
            self.check(automatic=True)

        def failed(error: Exception) -> None:
            self.refresh.setEnabled(True)
            QMessageBox.warning(self, TITLE, f"Could not sign {session.username} out. {message(error)}")

        self.timer.stop()
        self.refresh.setEnabled(False)
        self.sign_out.setEnabled(False)
        self.launch(lambda: client.revoke_user_session(session.session_id), signed_out, failed)
