"""Settings > Measurement Devices: installed measurement modules, their status and setup windows."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import Future
import logging
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from qms_common.documents import open_file
from qms_common.measurement_accessory import Equipment, get_accessory
from qms_common.measurement_modules.helper import ModuleError, ModuleStatus
from qms_common.measurement_modules.host import start_measurement_modules, sync_registration
from qms_common.measurement_modules.manager import ModuleManager, current_manager
from qms_common.measurement_modules.manifest import ManifestError
from qms_common.measurement_modules.package import inspect_package
from qms_common.theme import DARK, LIGHT

from .widgets import colors_for, hint

logger = logging.getLogger(__name__)

TITLE = "Measurement Devices"
POLL_MS = 300
INTRO = (
    "Each module talks to one brand of measuring device. Open a module's setup to link its devices to "
    "Open ERP assets; Inspection then captures from the linked device."
)
EMPTY = (
    "No measurement modules are installed. Get a module package (.zip) for your devices from its "
    "publisher, then choose Add Module..."
)
TRUST = (
    "Modules are programs. They run on this computer with your Windows permissions. "
    "Only add modules from publishers you trust."
)
ID_ROLE = Qt.ItemDataRole.UserRole


def _ask(parent: QWidget, text: str) -> bool:
    return QMessageBox.warning(
        parent, TITLE, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    ) == QMessageBox.StandardButton.Yes


class ModulesDialog(QDialog):
    """Lists the installed modules; each module links its own devices to assets in its setup."""

    def __init__(self, parent: QWidget | None, manager: ModuleManager, equipment: Iterable[Equipment]) -> None:
        super().__init__(parent)
        self.manager = manager
        self.equipment = tuple(equipment)
        self.task: tuple[Future, str] | None = None
        self.setup: tuple[Future, str] | None = None
        self.statuses: dict[str, ModuleStatus] = {}
        manager.discover()
        self.setWindowTitle(TITLE)
        self.resize(760, 420)
        self.setMinimumSize(560, 320)
        layout = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(["Module", "Version", "Publisher", "Status"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        for index, width in enumerate((220, 90, 160, 220)):
            self.tree.header().resizeSection(index, width)
        self.tree.itemSelectionChanged.connect(self._update_controls)
        self.tree.itemDoubleClicked.connect(lambda _item, _column: self.open_setup())
        self.tree.installEventFilter(self)
        layout.addWidget(self.tree, 1)
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.busy = hint("")
        layout.addWidget(self.busy)
        buttons = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        for key, text, command in (
            ("setup", "Open Setup...", self.open_setup),
            ("add", "Add Module...", self.add_module),
            ("restart", "Restart", self.restart),
            ("remove", "Remove", self.remove),
            ("log", "View Log", self.view_log),
        ):
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(command)
            buttons.addWidget(button)
            self.buttons[key] = button
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self._refresh()
        if self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
        self._update_controls()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.timer.start(POLL_MS)

    # -- display --------------------------------------------------------------------------

    def selected(self) -> ModuleStatus | None:
        item = self.tree.currentItem()
        return self.statuses.get(item.data(0, ID_ROLE)) if item is not None and item.isSelected() else None

    def _refresh(self) -> None:
        statuses = self.manager.statuses()
        self.statuses = {status.module_id: status for status in statuses}
        items = {
            self.tree.topLevelItem(index).data(0, ID_ROLE): self.tree.topLevelItem(index)
            for index in range(self.tree.topLevelItemCount())
        }
        for stale in set(items) - set(self.statuses):
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(items.pop(stale)))
        for index, status in enumerate(statuses):
            values = (status.name, status.version, status.publisher, status.state_label)
            item = items.get(status.module_id)
            if item is None:
                item = QTreeWidgetItem(list(values))
                item.setData(0, ID_ROLE, status.module_id)
                self.tree.insertTopLevelItem(index, item)
            else:
                for column, value in enumerate(values):
                    if item.text(column) != value:
                        item.setText(column, value)

    def _detail(self, status: ModuleStatus | None) -> str:
        if not self.statuses:
            return EMPTY
        if status is None:
            return "Select a module."
        lines = [status.description] if status.description else []
        if status.message:
            lines.append(status.message)
        if status.state == "running":
            reading = "a new reading" if status.acquisition_mode == "fresh" else "the latest reading"
            lines.append(f"Linked assets: {status.linked_assets}. Each capture takes {reading} from the device.")
        return "\n".join(lines)

    def _update_controls(self) -> None:
        status = self.selected()
        busy = self.task is not None or self.setup is not None
        enabled = {
            "setup": status is not None and status.state == "running" and not busy,
            "add": not busy,
            "restart": status is not None and not busy,
            "remove": status is not None and not busy,
            "log": status is not None,
        }
        for key, button in self.buttons.items():
            button.setEnabled(enabled[key])
        self.buttons["restart"].setText("Start" if status is not None and status.state == "stopped" else "Restart")
        self.detail.setText(self._detail(status))

    def _poll(self) -> None:
        if self.task is not None and self.task[0].done():
            future, success = self.task
            self.task = None
            error = future.exception()
            self.busy.setText(success if error is None else "")
            if error is not None:
                QMessageBox.critical(self, TITLE, str(error))
        if self.setup is not None and self.setup[0].done():
            future, name = self.setup
            self.setup = None
            error = future.exception()
            self.busy.setText("" if error is None else f"{name} setup did not finish.")
            if error is not None:
                QMessageBox.critical(self, TITLE, f"{name} setup did not finish: {error}")
        self._refresh()
        self._update_controls()

    def _begin(self, future: Future, busy: str, success: str) -> None:
        self.task = (future, success)
        self.busy.setText(busy)
        self._update_controls()

    def eventFilter(self, watched, event) -> bool:
        if (
            watched is self.tree and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            self.open_setup()
            return True
        return super().eventFilter(watched, event)

    # -- actions --------------------------------------------------------------------------

    def theme(self) -> dict:
        colors = colors_for(self)
        dark = self.palette().color(QPalette.ColorRole.Window).lightness() < 128
        return {
            "version": 1,
            "mode": DARK if dark else LIGHT,
            "colors": {
                "background": colors["bg"],
                "field": colors["field"],
                "field_readonly": colors["readonly_field"],
                "border": colors["border"],
                "button": colors["button"],
                "button_active": colors["button_active"],
                "text": colors["fg"],
                "text_muted": colors["hint"],
                "text_disabled": colors["disabled_fg"],
                "selection": colors["select_bg"],
                "selection_text": colors["select_fg"],
                "ready": colors["success"],
                "caution": colors["purchase_stock"],
                "error": colors["warning"],
                "neutral": colors["note"],
                "accent": colors["charge"],
            },
        }

    def open_setup(self) -> None:
        status = self.selected()
        if status is None or status.state != "running" or self.task is not None or self.setup is not None:
            return
        try:
            future = self.manager.open_setup(status.module_id, self.equipment, theme=self.theme())
        except ModuleError as error:
            QMessageBox.critical(self, TITLE, str(error))
            return
        self.setup = (future, status.name)
        self.busy.setText(f"{status.name} setup is open. Finish there; this list updates when it closes.")
        self._update_controls()

    def add_module(self) -> None:
        if self.task is not None or self.setup is not None:
            return
        chosen, _filter = QFileDialog.getOpenFileName(
            self, "Add Measurement Module", "", "Module packages (*.zip);;All files (*.*)",
        )
        if not chosen:
            return
        package = Path(chosen)
        try:
            manifest = inspect_package(package)
        except (ModuleError, ManifestError, OSError) as error:
            QMessageBox.critical(self, TITLE, f"{package.name} is not a usable module package.\n\n{error}")
            return
        problem = manifest.incompatibility()
        if problem:
            QMessageBox.critical(self, TITLE, problem)
            return
        existing = self.statuses.get(manifest.module_id)
        replaces = f"\n\nThis replaces {existing.name} {existing.version}. Its settings are kept." if existing else ""
        if not _ask(
            self,
            f"{manifest.name} {manifest.version}\nPublisher: {manifest.publisher or 'not stated'}{replaces}"
            f"\n\n{TRUST}\n\nAdd this module?",
        ):
            return
        self._begin(
            self.manager.install_package(package), f"Adding {manifest.name}...",
            f"{manifest.name} {manifest.version} was added. Choose Open Setup... to link its devices to assets.",
        )

    def restart(self) -> None:
        status = self.selected()
        if status is None or self.task is not None or self.setup is not None:
            return
        self._begin(self.manager.restart(status.module_id), f"Starting {status.name}...", f"{status.name} is running.")

    def remove(self) -> None:
        status = self.selected()
        if status is None or self.task is not None or self.setup is not None:
            return
        if not _ask(
            self,
            f"Remove {status.name}?\n\nAssets linked through it can no longer be captured. "
            "Its settings are kept in case you add it again.",
        ):
            return
        self._begin(self.manager.remove(status.module_id), f"Removing {status.name}...", f"{status.name} was removed.")

    def view_log(self) -> None:
        status = self.selected()
        if status is None:
            return
        if not status.log_path.is_file():
            QMessageBox.information(self, TITLE, f"{status.name} has no log yet.")
            return
        try:
            open_file(status.log_path)
        except OSError as error:
            QMessageBox.critical(self, TITLE, f"Could not open the log: {error}")

    def reject(self) -> None:
        # Close, Escape and the title bar all end here; a running install or removal must finish first.
        if self.task is not None:
            QMessageBox.information(self, TITLE, f"Wait until this finishes: {self.busy.text()}")
            return
        self.timer.stop()
        super().reject()


def show_measurement_devices(
    parent: QWidget, *, before: Callable[[], None] | None = None,
    after: Callable[[], None] | None = None, host_version: str = "",
) -> None:
    """Open the installed-module list, or explain a provider that only the Tk client can configure."""
    from inspection_front_end.modules.tool_lookup import load_asset_tag_options

    if before is not None:
        before()
    try:
        registration = get_accessory()
        manager = current_manager(create=False)
        if registration is not None and (manager is None or registration.accessory is not manager):
            # In-process accessories register a Tk settings window, which a Qt window cannot host.
            QMessageBox.information(
                parent, TITLE,
                f"{registration.accessory.name} is set up from the Open ERP desktop (Tk) client: "
                "Quality Builder > Settings > Measurement Devices...",
            )
            return
        equipment = tuple(
            Equipment(option["id"], option["tag"], option["name"], option["category"])
            for option in load_asset_tag_options()
        )
        ModulesDialog(parent, start_measurement_modules(host_version), equipment).exec()
    except (OSError, RuntimeError, ValueError, TypeError) as error:
        logger.error("Measurement device setup failed", exc_info=True)
        QMessageBox.critical(parent, TITLE, str(error))
    finally:
        manager = current_manager(create=False)
        if manager is not None:
            sync_registration(manager)
        if after is not None:
            after()
