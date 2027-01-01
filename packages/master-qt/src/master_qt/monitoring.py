"""IT & Systems > Server Health: the shop server's health board, signed-in PCs and updates.

Setup administrators only. The server runs every check (erp_api.monitoring); this page shows them,
refreshes every 30 seconds while visible, and checks quietly every 5 minutes so the sidebar can show a
coloured dot. It never opens by itself.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame, QGraphicsOpacityEffect, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QMessageBox, QPushButton, QScrollArea, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, UserSessionSummary
from erp_api.monitoring import CONNECTED_MINUTES, HealthTile, MonitorAlert, ServerHealth
from erp_api.server_updates import ServerUpdate

from .requests import RequestOwner
from .server_accounts import message, when
from .widgets import DrawerBox, ElidedLabel, PageLayout, bold, colors_for, hint, tree

TITLE = "Server Health"
WATCH_MINUTES = 5
TILE_COLUMNS = 4
# Shown as the drawers below the tiles instead of as tiles.
DRAWER_TILES = ("alerts", "devices")
LIST_ROWS = 5  # A drawer's list scrolls past this many rows
BLINK_MS = 700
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


def _list(columns: tuple[tuple[str, str, int], ...]) -> QTreeWidget:
    """A list LIST_ROWS rows tall that scrolls, so an open drawer never stretches the window."""
    widget = tree(columns)
    row = widget.fontMetrics().height() + 4
    widget.setFixedHeight(widget.header().sizeHint().height() + LIST_ROWS * row + 2 * widget.frameWidth())
    return widget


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


class ServerUpdatesDrawer(RequestOwner, DrawerBox):
    installRequested = Signal(str, str)

    def __init__(self, client: ApiClient) -> None:
        content = QWidget()
        super().__init__("Server Updates", content, key="server_health/updates")
        self.client = client
        self.offer: ServerUpdate | None = None
        self.alone = False
        self._stale = False
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        self.versions = bold(hint())
        self.result = hint()
        self.result.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.versions)
        layout.addWidget(self.result)
        row = QHBoxLayout()
        self.check_button = QPushButton("Check for Updates", clicked=self.check_release)
        self.install_button = QPushButton("Install Update...", clicked=self.install)
        for button in (self.check_button, self.install_button):
            button.setAutoDefault(False)
            button.setEnabled(False)
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.poll = QTimer(self)
        self.poll.setSingleShot(True)
        self.poll.setInterval(2_000)
        self.poll.timeout.connect(self.read_status)

    def refresh(self, sessions: list[UserSessionSummary]) -> None:
        self.alone = len(sessions) == 1 and sessions[0].is_current
        self.read_status()

    def suspend(self) -> None:
        self.poll.stop()
        self._stale = True
        self.alone = False
        self.check_button.setEnabled(False)
        self.install_button.setEnabled(False)

    def read_status(self) -> None:
        if self.isVisible() and not self.busy:
            self.poll.stop()
            self.install_button.setEnabled(False)
            self.check_button.setEnabled(False)
            self._stale = False
            self.launch(self.client.server_update, self._received, self.failed)

    def _received(self, status: ServerUpdate | None) -> None:
        if self._stale:
            self.read_status()  # Only if the page has already reopened.
        else:
            self._loaded(status)

    def check_release(self) -> None:
        if self.busy or not self.check_button.isEnabled():
            return
        self._loaded(ServerUpdate(state="checking", message="Checking the published release on the server..."))
        self.launch(self.client.check_server_update, lambda _: self.read_status(), self.failed)

    def _loaded(self, status: ServerUpdate | None) -> None:
        self.offer = status
        self.poll.stop()
        if status is None:
            status = ServerUpdate(state="unconfigured", message="Update the server manually to enable Server Updates.")
        ready = status.state == "ready"
        self.check_button.setEnabled(status.state not in ("unconfigured", "checking", "installing"))
        self.install_button.setEnabled(ready and self.alone)
        self.install_button.setText(f"Install {status.available}..." if ready else "Install Update...")
        versions = f"Installed: {status.installed or '-'}     Published: {status.available or '-'}"
        if status.updated_at:
            versions += f"     Last result: {status.updated_at.astimezone():%Y-%m-%d %H:%M}"
        self.versions.setText(versions)
        self.versions.setVisible(bool(status.installed or status.available or status.updated_at))
        summary = f"Open ERP {status.available} is available." if ready else status.message
        self.set_summary(summary)
        _color(self.summary, "attention" if ready or status.state in ("manual", "failed") else "info")
        self.result.setText("Other sessions are signed in. Review Connected devices, ask everyone else to sign "
                            "out, then click Refresh." if ready and not self.alone else status.message)
        if status.state == "checking" and self.isVisible():
            self.poll.start()

    def failed(self, error: Exception) -> None:
        self.suspend()
        self.offer = None
        self.versions.hide()
        self.install_button.setText("Install Update...")
        self.set_summary(message(error))
        _color(self.summary, "attention")
        self.result.setText("Refresh Server Health to try again.")

    def install(self) -> None:
        offer = self.offer
        if self.busy or not self.install_button.isEnabled() or not offer or not offer.available or not offer.commit:
            return
        if QMessageBox.question(
            self, "Server Updates",
            f"Install Open ERP {offer.available} on the server?\n\n"
            "This desktop will close when the request is queued. The server will pause sign-ins, verify a "
            "backup of the database and documents, then update and restart. Other desktops won't be changed.\n\n"
            "Sign back in later and check Server Health for the result.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes and self.offer == offer and self.install_button.isEnabled():
            self.installRequested.emit(offer.available, offer.commit)


class ServerHealthPage(RequestOwner, QWidget):
    statusChanged = Signal(str)  # "ok", "attention" or "problem"; "unavailable" when the check failed; "" for none

    def __init__(self, parent: QWidget, client: ApiClient) -> None:
        super().__init__(parent)
        self.client = client
        self.health: ServerHealth | None = None
        self.sessions: list[UserSessionSummary] = []
        self._sessions_stale = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        heading = QHBoxLayout()
        heading.addWidget(QLabel(TITLE, objectName="pageTitle"))
        heading.addStretch()
        self.refresh = QPushButton("Refresh", clicked=self.check)
        heading.addWidget(self.refresh)
        layout.addLayout(heading)
        self.summary = bold(ElidedLabel("Checking the server..."), 12)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        body = QWidget()
        page = PageLayout(body)
        page.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self.grid = QGridLayout()
        for column in range(TILE_COLUMNS):
            self.grid.setColumnStretch(column, 1)
        page.addLayout(self.grid)
        self.tiles: dict[str, HealthTileBox] = {}

        alerts = QWidget()
        alerts_layout = QVBoxLayout(alerts)
        alerts_layout.setContentsMargins(0, 0, 0, 0)
        self.alerts = _list(ALERT_COLUMNS)
        self.alerts.setAccessibleName("Firing alerts")
        alerts_layout.addWidget(self.alerts)
        self.no_alerts = hint()
        alerts_layout.addWidget(self.no_alerts)
        self.alert_drawer = DrawerBox("Alerts", alerts, key="server_health/alerts")
        # A blinking symbol while an alert fires and the drawer is closed, so it is noticed without opening.
        self.alert_icon = bold(QLabel())
        self.alert_icon.setVisible(False)
        self.alert_fade = QGraphicsOpacityEffect(self.alert_icon)
        self.alert_icon.setGraphicsEffect(self.alert_fade)
        self.alert_drawer.head.insertWidget(1, self.alert_icon)
        self.alert_drawer.toggle.clicked.connect(self._blink_if_needed)
        self.blink = QTimer(self)
        self.blink.setInterval(BLINK_MS)
        self.blink.timeout.connect(self._blink_step)
        page.addWidget(self.alert_drawer)

        devices = QWidget()
        devices_layout = QVBoxLayout(devices)
        devices_layout.setContentsMargins(0, 0, 0, 0)
        devices_layout.addWidget(hint(
            f"PCs signed in to this server. Not responding: no contact for {CONNECTED_MINUTES} minutes, "
            "so the PC may be off or disconnected. Sign one out to end its session; unsaved work there may be lost."
        ))
        self.devices = _list(DEVICE_COLUMNS)
        self.devices.setAccessibleName("Connected devices")
        self.devices.itemSelectionChanged.connect(self._selection_changed)
        devices_layout.addWidget(self.devices)
        row = QHBoxLayout()
        self.sign_out = QPushButton("Sign Out Selected...")
        self.sign_out.setAutoDefault(False)
        self.sign_out.setEnabled(False)
        self.sign_out.clicked.connect(self.sign_out_selected)
        row.addWidget(self.sign_out)
        row.addStretch()
        devices_layout.addLayout(row)
        self.device_drawer = DrawerBox("Connected devices", devices, key="server_health/devices")
        page.addWidget(self.device_drawer)
        self.update_drawer = ServerUpdatesDrawer(client)
        page.addWidget(self.update_drawer)
        page.addStretch(1)
        self.source = ElidedLabel()
        layout.addWidget(self.source)

        layout.addWidget(hint("Times use this PC's clock. Refreshes every 30 seconds while visible."))
        self.timer = QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(self.check)
        self.watch = QTimer(self)
        self.watch.setInterval(WATCH_MINUTES * 60_000)
        self.watch.timeout.connect(self.check)
        self.hide()  # The sidebar badge starts checking before this page enters the workspace stack.

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._blink_if_needed()
        self.check()

    def hideEvent(self, event) -> None:
        self.timer.stop()
        self.blink.stop()
        self.alert_fade.setOpacity(1.0)
        self._sessions_stale = True
        self.update_drawer.suspend()
        super().hideEvent(event)

    def check(self) -> None:
        """Only fetch connected devices and update status when the page is visible."""
        if not self.watch.isActive():
            self.watch.start()
        if self.busy:
            return
        self.timer.stop()
        self.refresh.setEnabled(False)
        self._sessions_stale = False
        client, with_devices = self.client, self.isVisible()
        self.launch(lambda: (client.server_health(), client.user_sessions() if with_devices else None),
                    self._loaded, self._failed)

    def stop(self) -> None:
        self.watch.stop()
        self.timer.stop()
        self.blink.stop()
        self.update_drawer.suspend()

    def _loaded(self, result: tuple[ServerHealth | None, list[UserSessionSummary] | None]) -> None:
        health, sessions = result
        self.refresh.setEnabled(True)
        if self._sessions_stale:
            sessions = None
        if sessions is not None and self.isVisible():
            self._show_devices(sessions)
            self.update_drawer.refresh(sessions)
        self.health = health
        if health is None:
            self.summary.setText("Update the Open ERP server to see Server Health.")
            _color(self.summary, "info")
            self.statusChanged.emit("")
        else:
            self._show_health(health)
            self.statusChanged.emit(health.overall)
        if self.isVisible() and sessions is None:
            self.check()  # Opened during a quiet check or reopened before the previous check finished.
        elif self.isVisible():
            self.timer.start()

    def _failed(self, error: Exception) -> None:
        self.refresh.setEnabled(True)
        self.summary.setText(f"Could not check the server. {message(error)}")
        _color(self.summary, "problem")
        self.statusChanged.emit("unavailable")
        if self.isVisible():
            self.update_drawer.failed(error)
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
        for index, tile in enumerate(item for item in health.tiles if item.key not in DRAWER_TILES):
            box = self.tiles.get(tile.key)
            if box is None:
                box = self.tiles[tile.key] = HealthTileBox(tile.title)
            self.grid.addWidget(box, index // TILE_COLUMNS, index % TILE_COLUMNS)
            box.show_tile(tile)
            box.show()
            shown.add(tile.key)
        for key, box in self.tiles.items():
            box.setVisible(key in shown)
        found = {tile.key: tile for tile in health.tiles}
        self._show_alerts(health.alerts, found.get("alerts"))
        devices = found.get("devices")
        self.device_drawer.set_summary(devices.summary if devices else "")
        _color(self.device_drawer.summary, devices.status if devices else "info")
        self.source.setText(f"Source: {health.source}. Checked {health.checked_at.astimezone():%H:%M:%S}.")

    def _show_alerts(self, alerts: list[MonitorAlert], tile: HealthTile | None) -> None:
        self.alerts.clear()
        for alert in alerts:
            since = f"{alert.since.astimezone():%Y-%m-%d %H:%M}" if alert.since else ""
            item = QTreeWidgetItem([alert.name, alert.severity, since, alert.summary])
            item.setToolTip(3, alert.summary)
            self.alerts.addTopLevelItem(item)
        self.alerts.setVisible(bool(alerts))
        self.no_alerts.setText("" if alerts else "No alerts firing.")
        self.no_alerts.setVisible(not alerts)
        status = tile.status if tile is not None else "attention" if alerts else "ok"
        if alerts:
            names = ", ".join(alert.name for alert in alerts[:3]) + (", ..." if len(alerts) > 3 else "")
            text = f"{len(alerts)} firing: {names}"
        else:
            text = tile.summary if tile is not None else "None firing."
        self.alert_drawer.set_summary(text)
        _color(self.alert_drawer.summary, status)
        self.alert_icon.setText(STATUS_TEXT[status][0] if alerts else "")
        self.alert_icon.setAccessibleName(f"{len(alerts)} alert{'s' * (len(alerts) != 1)} firing")
        _color(self.alert_icon, status)
        self.alert_icon.setVisible(bool(alerts))
        self._blink_if_needed()

    def _blink_if_needed(self) -> None:
        if not self.alert_icon.isHidden() and not self.alert_drawer.expanded and self.isVisible():
            if not self.blink.isActive():
                self.blink.start()
        else:
            self.blink.stop()
            self.alert_fade.setOpacity(1.0)

    def _blink_step(self) -> None:
        self.alert_fade.setOpacity(0.15 if self.alert_fade.opacity() > 0.5 else 1.0)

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
            self.check()

        def failed(error: Exception) -> None:
            self.check()
            QMessageBox.warning(self, TITLE, f"Could not sign {session.username} out. {message(error)}")

        self.timer.stop()
        self.refresh.setEnabled(False)
        self.sign_out.setEnabled(False)
        self.launch(lambda: client.revoke_user_session(session.session_id), signed_out, failed)
