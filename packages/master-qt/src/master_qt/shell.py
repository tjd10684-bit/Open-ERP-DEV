"""Qt navigation shell; module content is migrated separately."""

from collections.abc import Callable
from dataclasses import replace
import logging
from pathlib import Path
from time import monotonic

from master_front_end import __version__
from PySide6.QtCore import QEvent, QSettings, QThread, QTimer
from PySide6.QtGui import QAction, QColor, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QInputDialog, QLabel, QMainWindow, QMenu, QMessageBox, QPushButton,
    QStackedWidget, QVBoxLayout, QWidget,
)

from erp_api.access import ADMIN_PERMISSION, Access, FULL_ACCESS, INBOX_NEEDS_SCREENS, INBOX_SCREENS
from erp_api.access_client import RemoteAccessStore
from erp_api.client import ApiError, CleanupFolder
from erp_api.maintenance_client import RemoteBackups
from erp_api.module_catalog import MODULES
from master_front_end.diagnostics import about_text, log_dir
from master_front_end.todo_summary import skipped_today
from master_front_end.workspace_connection import identity_roles
from qms_common.database import get_database_path
from qms_common.document_store import DocumentRootUnavailable, current_document_root
from qms_common.measurement_modules.host import stop_measurement_modules
from qms_common.theme import DARK, LIGHT, PALETTES
from qms_common.session_core import (
    DEFAULT_TIMEOUT_MINUTES, MAX_TIMEOUT_MINUTES, MIN_TIMEOUT_MINUTES, DraftRecord, DraftStore,
)

from .company_profile import CompanyProfileDialog
from .app_settings import app_settings
from .backups import BackupSettingsDialog, BackupStatusDialog, HostSnapshotsDialog, restored_message
from .newer_desktops import NewerDesktopsNotice
from .connection import WorkspaceSession
from .cpi import CPIStartup
from . import folder_cleanup, opened_files
from .document_folder import DocumentFolderDialog
from .document_inbox import DocumentInboxDialog
from .drafts import DraftsDialog, RestoreResult
from .folder_cleanup import FolderCleanupDialog
from .local_timeout import LocalTimeout
from .margin_colors import MarginColorsDialog
from .monitoring import STATUS_COLORS, ServerHealthDialog
from .opening import open_local_or_alert
from .requests import Request, RequestOwner, api_context
from .ribbon import MenuRibbon, unavailable_action
from .server_accounts import ServerAccountsDialog
from .sidebar import ADMINISTRATION, IT_SYSTEMS, NavigationItems, NavigationSidebar
from .todo import TodoSettingsDialog, TodoWindow
from .troubleshooting import TroubleshootingDialog
from .updates import QtModuleUpdates, UpdateChecker
from .user_guide import open_guided_tour, show_user_guide
from .users_permissions import UsersPermissionsDialog
from .widgets import hint

NEEDS_WORKSPACE = "Requires a connected workspace."
# Why a command is greyed out on a server workspace.
ADMIN_ROLE_ONLY = "Only the Admin role can use this on a server workspace."
SETUP_ADMIN_ONLY = "Only a server setup administrator can use this."
RESTORE_ON_SERVER = "Restore snapshots on the server PC."
logger = logging.getLogger(__name__)


STYLE = """
QWidget { background: @bg; color: @fg;
    selection-background-color: @select_bg; selection-color: @select_fg; }
QMainWindow { background: @bg; color: @fg; }
ToggleSwitch { qproperty-onColor: @select_bg; qproperty-offColor: @border; qproperty-knobColor: @select_fg; }
QLabel { background: transparent; color: @fg; }
QLabel#pageTitle { font-size: 24px; font-weight: 700; }
QLabel#hint { color: @hint; }
QLabel#warning { color: @warning; }
QLabel[stock="covers"] { color: @success; }
QLabel[stock="partial"] { color: @calendar_due_soon; }
QLabel[stock="none"] { color: @note; }
QLabel[stockChange="positive"] { color: @success; font-weight: 700; }
QLabel[stockChange="negative"] { color: @warning; font-weight: 700; }
QToolButton { padding: 6px 12px; color: @fg; }
QToolButton:disabled { color: @disabled_fg; }
QToolButton#iconButton { background: @button; border: 1px solid @border; border-radius: 5px; padding: 5px; }
QToolButton#iconButton:hover { background: @button_active; }
QToolButton#iconButton:pressed { background: @select_bg; }
QToolButton#iconButton:disabled { background: @button; }
QToolButton#reconciliationToggle { background: @button; border: 1px solid @border;
    border-radius: 4px; padding: 2px 8px; }
QToolButton#reconciliationToggle:hover { background: @button_active; }
QToolButton#reconciliationToggle:checked { background: @select_bg; color: @select_fg; }
QToolButton#splitButton { background: @button; border: 1px solid @border; border-radius: 5px;
    padding: 6px 10px; padding-right: 28px; }
QToolButton#splitButton::menu-button { border: none; border-left: 1px solid @border; width: 22px; }
QScrollArea#reconciliationDrawer { border: none; border-top: 2px solid @select_bg; }
QWidget#reconciliationDetails { background: @readonly_field; }
QToolBar#menuRibbon { background: @heading; border: none; border-bottom: 1px solid @border;
    padding: 0px; spacing: 0px; }
QToolBar#menuRibbon::separator { background: @border; width: 1px; margin: 6px 4px; }
QWidget#ribbonSpacer { background: transparent; }
QToolBar#menuRibbon QToolButton { background: @heading; color: @fg; border: none; padding: 5px 10px; }
QToolBar#menuRibbon QToolButton:hover { background: @button_active; }
QToolBar#menuRibbon QToolButton:pressed { background: @select_bg; color: @select_fg; }
QToolBar#menuRibbon QToolButton:disabled { background: @heading; color: @disabled_fg; }
QToolBar#menuRibbon QToolButton::menu-indicator { image: none; width: 0px; }
QMenu { background: @field; color: @fg; border: 1px solid @border; }
QMenu::item:selected { background: @select_bg; color: @select_fg; }
QMenu::item:disabled { color: @disabled_fg; }
QMenu::separator { height: 1px; background: @border; margin: 4px 8px; }
QFrame#dateCalendarPopup { background: @field; color: @fg; border: 1px solid @select_bg; }
QFrame#dateCalendarPopup QCalendarWidget QWidget#qt_calendar_navigationbar { background: @heading; }
QFrame#dateCalendarPopup QCalendarWidget QToolButton { background: transparent; color: @fg;
    border: none; padding: 4px 8px; border-radius: 4px; }
QFrame#dateCalendarPopup QCalendarWidget QToolButton:hover { background: @button_active; }
QFrame#dateCalendarPopup QCalendarWidget QToolButton::menu-indicator { image: none; }
QFrame#dateCalendarPopup QCalendarWidget QSpinBox { background: @field; color: @fg; border: 1px solid @border;
    selection-background-color: @select_bg; selection-color: @select_fg; }
QFrame#dateCalendarPopup QCalendarWidget QAbstractItemView:enabled { background: @field; color: @fg; outline: 0;
    selection-background-color: @select_bg; selection-color: @select_fg; border: none; }
QFrame#dateCalendarPopup QCalendarWidget QAbstractItemView:disabled { color: @disabled_fg; }
QFrame#page { background: @field; border: 1px solid @border; border-radius: 10px; }
QComboBox { background: @button; color: @fg; padding: 5px 10px; border: 1px solid @border; }
QComboBox QAbstractItemView { background: @field; color: @fg; }
QStatusBar { background: @bg; color: @hint; }
QGroupBox { border: 1px solid @border; border-radius: 8px; margin-top: 10px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }
QLineEdit, QTextEdit, QPlainTextEdit, QDateEdit, QSpinBox, QTableWidget, QTreeWidget, QListWidget {
    background: @field; color: @fg;
    border: 1px solid @border; }
QLineEdit QToolButton { background: transparent; border: none; padding: 0px 4px; }
QLineEdit QToolButton:hover { background: @button_active; border-radius: 3px; }
QSpinBox#quoteQuantity:focus { border: 2px solid @select_bg; }
QSpinBox#quoteQuantity::up-button, QSpinBox#quoteQuantity::down-button { width: 22px; }
QLineEdit { padding: 5px; }
QHeaderView::section { background: @heading; color: @fg; padding: 6px; border: 1px solid @border; }
QPushButton { background: @button; color: @fg; border: 1px solid @border;
    border-radius: 5px; padding: 6px 10px; }
QPushButton:checked { background: @select_bg; color: @select_fg; }
QPushButton#segment { border-radius: 0px; padding: 5px 14px; }
QPushButton:disabled, QLineEdit:disabled, QComboBox:disabled { color: @disabled_fg; }
QTabWidget::pane { border: none; border-top: 1px solid @border; }
QTabBar::tab { background: @button; color: @fg; border: 1px solid @border; padding: 6px 16px; }
QTabBar::tab:selected { background: @select_bg; color: @select_fg; }
QFrame#calendarDay { background: @field; border: 1px solid @border; }
QListWidget#calendarList { border: none; }
QListWidget#workspaceList::item { padding: 4px 6px; }
QLabel#calendarToday { background: @select_bg; color: @select_fg; font-weight: 700; padding: 0 3px; }
QFrame#boardColumn { background: @readonly_field; border: 1px solid @border; border-radius: 6px; }
QFrame#boardColumn[drop="next"] { border: 2px dashed @success; }
QFrame#boardColumn[drop="hover"] { border: 2px solid @select_bg; }
QWidget#columnCards { background: @readonly_field; }
QFrame#kanbanCard { background: @field; border: 1px solid @border; border-radius: 6px; }
QFrame#kanbanCard:hover { border-color: @hint; }
QFrame#kanbanCard[state="late"] { border-color: @warning; }
QFrame#kanbanCard[state="blocked"] { border: 1px dashed @warning; }
QFrame#kanbanCard[state="ready"] { border-color: @success; }
QFrame#kanbanCard[selected="true"] { border: 2px solid @select_bg; }
QLabel#poGroupTitle { font-weight: 700; background: transparent; padding: 1px 2px; }
QLabel#cardTitle, QLabel#panelTitle { font-weight: 700; }
QLabel#panelTitle { font-size: 15px; }
QLabel#cardMeta, QLabel#columnLoad { color: @hint; }
QLabel#cardDue[late="true"] { color: @warning; font-weight: 700; }
QLabel#cardWarning { color: @warning; }
QLabel#cardComment { color: @note; font-style: italic; }
QLabel#sectionTitle { color: @hint; font-weight: 700; margin-top: 6px; }
QLabel#recordTitle { font-size: 20px; font-weight: 700; }
QLabel#statusBadge { color: @hint; border: 1px solid @border; border-radius: 9px; padding: 1px 8px; }
QLabel#statusBadge[active="true"] { color: @success; border-color: @success; }
QFrame#sideFlyout { background: @readonly_field; border: none; border-left: 2px solid @select_bg; }
QWidget#sideFlyoutBody { background: @readonly_field; }
QLabel#dropHint { color: @hint; border: 1px dashed @border; border-radius: 6px; padding: 10px; }
QProgressBar#capacityBar { background: @border; border: none; border-radius: 2px; }
QProgressBar#capacityBar::chunk { background: @success; border-radius: 2px; }
QProgressBar#capacityBar[status="near"]::chunk { background: @calendar_due_soon; }
QProgressBar#capacityBar[status="over"]::chunk { background: @warning; }
QFrame#undoBar { background: @heading; border: 1px solid @select_bg; border-radius: 6px; }
QFrame#undoBar[kind="error"] { border: 1px solid @warning; }
QFrame#undoBar QLabel { color: @fg; }
QFrame#undoBar[kind="error"] QLabel { color: @warning; }
QFrame#cardPanel { background: @field; border: none; border-left: 1px solid @border; }
QFrame#cardPanel QLabel { background: transparent; }
QPushButton#primaryAction { background: @select_bg; color: @select_fg; font-weight: 700; }
QPushButton#primaryAction:disabled { background: @button; color: @disabled_fg; }
QSplitter::handle { background: @border; }
"""


class MasterQtShell(RequestOwner, QMainWindow):
    def __init__(
        self, access: Access = FULL_ACCESS, *, settings: QSettings | None = None,
        session: WorkspaceSession | None = None,
    ) -> None:
        super().__init__()
        if session is not None:
            access = session.access
        self.access = access
        self.session = session
        local = session is None or session.local_server is not None
        remote = session.server_session if session is not None and not local else None
        self.setup_admin = remote is not None and remote.is_admin
        self.last_activity = monotonic()
        # A server workspace's idle timeout, read from the server once it is open.
        self.server_timeout_minutes = DEFAULT_TIMEOUT_MINUTES
        self.locked = False
        self._timeout_closing = False
        self.local_timeout: LocalTimeout | None = None
        self._agent_hooks_closed = False
        self.modules = {}
        for entry in MODULES:
            if access.module_allowed(entry.module_id):
                self.modules[entry.module_id] = entry
                if entry.module_id == "master_schedule":
                    # Qt splits the two destinations without changing Tk's registry or existing grants.
                    self.modules["shop_board"] = replace(entry, module_id="shop_board", label="Shop Board")
        if not self.modules and not self.setup_admin:
            raise ValueError("The signed-in employee has no modules to open.")
        self.pages: dict[str, QWidget] = {}
        self.schedule_workspace = None
        self.module_menus: dict[str, QMenu | None] = {}
        self.active_module_id: str | None = None
        self.back_history: list[str] = []
        self.forward_history: list[str] = []
        self.backup_window: BackupStatusDialog | None = None
        self.health_window: ServerHealthDialog | None = None
        self.newer_desktops: NewerDesktopsNotice | None = None
        if remote is not None and remote.is_admin:
            self.newer_desktops = NewerDesktopsNotice(self, session.client)
            self.health_window = ServerHealthDialog(self, session.client)
            if remote.backend == "postgresql":
                self.backup_window = BackupStatusDialog(self, RemoteBackups(session.client))
        self.setWindowTitle(
            f"Open ERP {__version__}" + (f" | {session.label}" if session is not None else "")
        )
        self.resize(1300, 800)
        self.setMinimumSize(1000, 600)
        self.settings = settings if settings is not None else app_settings()
        self._update_closing = False
        self.update_checker = UpdateChecker(self, self.confirm_close, self._close_for_update, QtModuleUpdates(),
                                            server=session.client.compatibility if remote is not None else None)
        self.cpi_startup = CPIStartup(
            self, session.client if session else None, access.employee_name,
            allowed=bool(session and access.allows(ADMIN_PERMISSION)),
        )
        self.cpi_startup.updated.connect(self._cpi_updated)
        saved_mode = self.settings.value("appearance/theme", DARK)
        self.theme_mode = saved_mode if saved_mode in PALETTES else DARK
        root = QWidget()
        self.content_root = root
        administration: NavigationItems = {}
        systems: NavigationItems = {}
        self.database_menu = self._build_database_menu(administration, systems)
        self.help_menu = self._build_help_menu(systems)
        groups: dict[str, NavigationItems] = {}
        for entry in self.modules.values():
            groups.setdefault(entry.group, {})[entry.module_id] = entry.label
        if access.allows(ADMIN_PERMISSION):
            groups[ADMINISTRATION] = administration
        if self.setup_admin or (local and access.allows(ADMIN_PERMISSION)):
            groups[IT_SYSTEMS] = systems
        self.navigation = NavigationSidebar(groups, self.settings, PALETTES[self.theme_mode], root)
        self.navigation.moduleSelected.connect(self.open_module)
        self.navigation.saveFailed.connect(
            lambda: self.statusBar().showMessage("Sidebar preference changed, but the preference could not be saved.")
        )
        if self.health_window is not None:
            self.health_window.statusChanged.connect(self._show_server_health)
        self.apply_theme(self.theme_mode)

        # Same order as the Tk ribbon: history, Database, View, active module menu, Help; To Do on the right.
        self.ribbon = MenuRibbon(self)
        self.addToolBar(self.ribbon)
        self.back_action = QAction("◀ Back", self)
        self.back_action.setShortcut(QKeySequence("Alt+Left"))
        self.back_action.triggered.connect(self.go_back)
        self.ribbon.addAction(self.back_action)
        self.forward_action = QAction("Forward ▶", self)
        self.forward_action.setShortcut(QKeySequence("Alt+Right"))
        self.forward_action.triggered.connect(self.go_forward)
        self.ribbon.addAction(self.forward_action)
        self.ribbon.addSeparator()
        self.ribbon.add_menu(self.database_menu)
        self.view_menu = QMenu("View", self)
        self.dark_mode_action = self.view_menu.addAction("Dark Mode")
        self.dark_mode_action.setCheckable(True)
        self.dark_mode_action.setChecked(self.theme_mode == DARK)
        self.dark_mode_action.triggered.connect(self._toggle_dark_mode)
        self.ribbon.add_menu(self.view_menu)
        self.ribbon.add_module_menu_slot()
        self.ribbon.add_menu(self.help_menu)
        self.ribbon.add_stretch()
        if session is not None:
            sign_out = QAction("Sign Out", self)
            sign_out.triggered.connect(self.close)
            self.ribbon.addAction(sign_out)
        self.todo_action: QAction | None = None
        self.todo_window: TodoWindow | None = None
        self.cleanup_notice: QWidget | None = None
        self.cleanup_timer = QTimer(self)
        self.cleanup_timer.timeout.connect(self.check_folder_cleanup)
        if access.module_allowed("master_schedule"):
            self.todo_action = QAction("To Do", self)
            if session is None:
                self.todo_action.setEnabled(False)
                self.todo_action.setToolTip(NEEDS_WORKSPACE)
            else:
                self.todo_action.triggered.connect(lambda: self.show_todo())
            self.ribbon.addAction(self.todo_action)

        self.stack = QStackedWidget(root)
        # The page resizes beside the sidebar on every frame as it folds, instead of being covered by it.
        self.navigation.widthChanged.connect(self._layout_workspace)
        self._layout_workspace(self.navigation.visible_width)
        root.installEventFilter(self)
        self.setCentralWidget(root)
        self.statusBar().showMessage("Ready")
        if self.modules:
            self.open_module(next(iter(self.modules)))
        else:
            self._show_it_home()
        self.session_timer = QTimer(self)
        if session is not None and session.server_session is not None:
            app = QApplication.instance()
            app.installEventFilter(self)
            self.session_timer.timeout.connect(self.check_session)
            self.session_timer.start(15_000)
            self.launch(session.client.timeout_minutes, self._set_server_timeout, self._server_timeout_failed,
                        queue=True)
            if self.backup_window is not None:
                self.backup_window.check(automatic=True)
            if self.health_window is not None:
                self.health_window.check(automatic=True)
            if self.newer_desktops is not None:
                self.newer_desktops.check()
        elif session is not None and session.local_server is not None:
            self.local_timeout = LocalTimeout(self)

    def _show_server_health(self, status: str) -> None:
        """The sidebar dot beside Server Health; the window itself never opens by itself."""
        descriptions = {
            "ok": "Server Health: all checks OK.", "attention": "Server Health: needs attention.",
            "problem": "Server Health: a problem needs fixing.", "unavailable": "Server Health: could not check.",
        }
        self.navigation.set_badge("server_health", STATUS_COLORS.get(status), descriptions.get(status, ""))

    def _show_it_home(self) -> None:
        """An IT-only account has tools but no business page to open at sign-in."""
        self.back_action.setEnabled(False)
        self.forward_action.setEnabled(False)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 24, 24, 24)
        title = QLabel(IT_SYSTEMS)
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        layout.addWidget(QLabel("Server setup administrator"))
        layout.addWidget(hint(
            "Choose a tool on the left. Open Server Accounts to manage sign-ins, share a connection "
            "code or review account history. This account has no business role."
        ))
        layout.addStretch()
        self.stack.addWidget(page)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.content_root and event.type() == QEvent.Type.Resize:
            self._layout_workspace(self.navigation.visible_width)
        if event.type() in (
            QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel, QEvent.Type.MouseMove,
        ) and isinstance(watched, QWidget) and (watched is self or self.isAncestorOf(watched)):
            self.last_activity = monotonic()
        return super().eventFilter(watched, event)

    def _layout_workspace(self, sidebar_width: int) -> None:
        bounds = self.content_root.rect()
        self.navigation.setGeometry(0, 0, sidebar_width, bounds.height())
        self.stack.setGeometry(bounds.adjusted(sidebar_width, 0, 0, 0))

    def check_session(self) -> None:
        if self.session is None or self.session.server_session is None:
            return
        if self.busy:
            return
        if monotonic() - self.last_activity >= self.server_timeout_minutes * 60:
            self.lock_session(ValueError("Server session locked after inactivity. Sign in again to continue."))
            return
        self.launch(self.session.client.current_user, self.check_identity, self.lock_session)

    def _set_server_timeout(self, minutes: int) -> None:
        self.server_timeout_minutes = int(minutes)

    def _server_timeout_failed(self, error: Exception) -> None:
        if not self.modules:
            # Older servers only report this setting to business roles.
            self.server_timeout_minutes = MIN_TIMEOUT_MINUTES
            self.statusBar().showMessage(
                f"Cannot read the server timeout. This session will lock after {MIN_TIMEOUT_MINUTES} idle minutes."
            )
        logger.warning(
            "Could not read the server's idle timeout; using %s minutes: %s", self.server_timeout_minutes, error,
        )

    def check_identity(self, identity: dict) -> None:
        session = self.session.server_session
        try:
            roles, permissions = identity_roles(identity)
        except ValueError:
            roles, permissions = None, None
        if (identity.get("id"), identity.get("username"), identity.get("is_admin"), roles, permissions) != (
            session.account_id, session.username, session.is_admin, session.roles, session.permissions,
        ):
            self.lock_session(ValueError("Your server account access changed. Sign in again."))

    def lock_session(self, error: Exception) -> None:
        self.session_timer.stop()
        self._agent_hooks_closed = True
        failures = []
        for module_id, page in self.pages.items():
            save_draft = getattr(page, "save_session_draft", None)
            if not callable(save_draft) or not getattr(page, "has_unsaved_changes", lambda: False)():
                continue
            try:
                save_draft()
            except (OSError, RuntimeError, TypeError, ValueError) as save_error:
                failures.append(f"{module_id}: {save_error}")
        if failures:
            details = "\n".join(failures)
            self.statusBar().showMessage("Server session expired. Unsaved work could not be fully recovered.")
            QMessageBox.warning(
                self, "Server Session",
                f"{error}\n\nThe window remains open because a local draft could not be saved:\n{details}\n\n"
                "Keep this window open and retry saving the draft before closing.",
            )
            return
        self.locked = True
        self.setEnabled(False)
        QMessageBox.warning(self, "Server Session", str(error))
        self.close()

    def confirm_close(self) -> bool:
        """True when the window may close; pages holding unsaved work and opened copies holding unsent
        changes may ask first."""
        if any(request.running for request in self.findChildren(Request)):
            self.statusBar().showMessage("Wait for the workspace request to finish before closing.")
            return False
        copies = opened_files.existing_tracker()
        # An expired session cannot send anything back; the copies stay on this computer.
        if copies is not None and self.session is not None and not self.locked:
            if not copies.confirm_close(self, self.session.client):
                return False
        # A page holding unsaved work (Quality Builder's recorded measurements) may keep the window open.
        return all(getattr(page, "confirm_close", lambda: True)() for page in self.pages.values())

    def _close_for_update(self) -> bool:
        # Setup was started synchronously after confirm_close; don't ask about the same edits twice.
        self._update_closing = True
        try:
            return self.close()
        finally:
            self._update_closing = False

    def closeEvent(self, event) -> None:
        if self.local_timeout is not None and self.local_timeout.finishing and not self._timeout_closing:
            event.ignore()
            return
        if not self._timeout_closing and not self._update_closing and not self.confirm_close():
            event.ignore()
            if self.locked and any(request.running for request in self.findChildren(Request)):
                QTimer.singleShot(50, self.close)
            return
        self._agent_hooks_closed = True
        self.session_timer.stop()
        if self.local_timeout is not None:
            self.local_timeout.stop()
        self.update_checker.stop()
        self.cpi_startup.stop()
        self.cleanup_timer.stop()
        if self.todo_window is not None:
            self.todo_window.close()
        if self.backup_window is not None:
            self.backup_window.close()
        if self.health_window is not None:
            self.health_window.stop()
            self.health_window.close()
        if self.newer_desktops is not None:
            self.newer_desktops.close()
        app = QApplication.instance()
        app.removeEventFilter(self)
        stop_measurement_modules()
        copies = opened_files.existing_tracker()
        if copies is not None and self.session is not None:
            copies.forget(self.session.client)
        if self.session and any(name in self.pages for name in ("job_traveler", "inspection_front_end", "master_schedule")):
            from master_front_end.module_registry import set_api_client

            set_api_client(None)
        super().closeEvent(event)

    def apply_theme(self, mode: str) -> None:
        colors = PALETTES[mode]
        self.theme_mode = mode
        # Completer popups are top-level views outside the shell's style sheet.
        palette = QApplication.palette()
        palette.setColor(QPalette.ColorRole.Highlight, QColor(colors["select_bg"]))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor(colors["select_fg"]))
        QApplication.setPalette(palette)

        for role, color in (
            (QPalette.ColorRole.Window, "bg"), (QPalette.ColorRole.WindowText, "fg"),
            (QPalette.ColorRole.Base, "field"), (QPalette.ColorRole.AlternateBase, "readonly_field"),
            (QPalette.ColorRole.Text, "fg"), (QPalette.ColorRole.Button, "button"),
            (QPalette.ColorRole.ButtonText, "fg"),
            (QPalette.ColorRole.ToolTipBase, "field"), (QPalette.ColorRole.ToolTipText, "fg"),
            (QPalette.ColorRole.PlaceholderText, "hint"),
        ):
            palette.setColor(role, QColor(colors[color]))
        for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
            palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(colors["disabled_fg"]))
        self.setPalette(palette)
        style = STYLE
        # Longest names first, so "@button" never rewrites part of "@button_active".
        for role in sorted(colors, key=len, reverse=True):
            style = style.replace(f"@{role}", colors[role])
        self.setStyleSheet(style)
        self.navigation.apply_theme(colors)

    def _build_database_menu(self, administration: NavigationItems, systems: NavigationItems) -> QMenu:
        menu = QMenu("Database", self)
        systems["current_database"] = menu.addAction("Current Database...", self._show_database_location)
        server = self.session is not None and self.session.local_server is None
        # The server's setup administrator (backups) and its Admin role (shop-wide settings) are separate.
        admin_role = self.access.allows(ADMIN_PERMISSION)

        def unless(allowed: bool, reason: str) -> str | None:
            return reason if server and not allowed else None

        snapshot = self._workspace_action(
            menu, "Create Recovery Snapshot Now", self.create_recovery_snapshot,
            unavailable=unless(self.setup_admin, SETUP_ADMIN_ONLY),
        )
        snapshot.setIconText("Create Recovery Snapshot")
        restore = None
        if self.session is not None:
            restore = self._workspace_action(
                menu, "Browse and Restore Host Snapshots...", self.show_host_snapshots,
                unavailable=RESTORE_ON_SERVER if server else None,
            )
        else:
            # The layout preview lists the commands Tk shows for a database opened without the API.
            for text in ("Restore Database from JSON Exports...", "Open Backup Folder"):
                self._workspace_action(menu, text, lambda: None)
        if self.modules:
            menu.addSeparator()
            administration["document_folder"] = self._workspace_action(
                menu, "Document Folder...", self.show_document_folder,
            )
            self._workspace_action(menu, "Open Document Folder", self.open_document_folder)
            administration["document_inbox"] = self._workspace_action(
                menu, "Document Inbox...", self.show_document_inbox,
                unavailable=unless(all(self.access.module_allowed(screen) for screen in INBOX_SCREENS),
                                   INBOX_NEEDS_SCREENS),
            )
            administration["folder_cleanup"] = self._workspace_action(
                menu, "Folder Cleanup...", self.show_folder_cleanup, unavailable=unless(admin_role, ADMIN_ROLE_ONLY),
            )
        menu.addSeparator()
        if self.access.module_allowed("master_schedule"):
            for text in ("Agent API...", "Start Assistant", "Assistant Program..."):
                unavailable_action(menu, text)
            menu.addSeparator()
        administration["company_profile"] = self._workspace_action(
            menu, "Company Profile...", self.show_company_profile,
        )
        if self.modules:
            administration["session_timeout"] = self._workspace_action(
                menu, "Session Timeout...", self.change_session_timeout,
                unavailable=unless(admin_role, ADMIN_ROLE_ONLY),
            )
            self._workspace_action(menu, "Unsaved Drafts...", self.show_drafts)
        if admin_role or self.setup_admin:
            menu.addSeparator()
            if server:
                systems["server_accounts"] = self._workspace_action(
                    menu, "Server Accounts...", self.show_server_accounts,
                    unavailable=unless(self.setup_admin, SETUP_ADMIN_ONLY),
                )
                if self.backup_window is not None:
                    systems["backup_status"] = self._workspace_action(
                        menu, "Backup Status...", self.backup_window.check,
                    )
                if self.health_window is not None:
                    systems["server_health"] = self._workspace_action(
                        menu, "Server Health...", self.health_window.check,
                    )
            elif admin_role:
                administration["users_permissions"] = self._workspace_action(
                    menu, "Users & Permissions...", self.show_permissions,
                )
            systems["backup_settings"] = self._workspace_action(
                menu, "Backup Settings...", self.show_backup_settings,
                unavailable=unless(self.setup_admin, SETUP_ADMIN_ONLY),
            )
            systems["create_snapshot"] = snapshot
            if restore is not None and not server:
                restore.setIconText("Restore Host Snapshots")
                systems["restore_snapshots"] = restore
            if admin_role:
                administration["todo_settings"] = self._workspace_action(
                    menu, "To Do Settings...", self.show_todo_settings,
                )
                administration["margin_colors"] = self._workspace_action(
                    menu, "Margin Colors...", self.show_margin_colors,
                )
        return menu

    def _workspace_action(self, menu: QMenu, text: str, slot, *, unavailable: str | None = None) -> QAction:
        """A command that needs the connected workspace; greyed out in the layout-only preview.

        ``unavailable`` greys it out for this workspace and says why.
        """
        menu.setToolTipsVisible(True)
        action = menu.addAction(text.replace("&", "&&"))
        if self.session is None:
            action.setEnabled(False)
            action.setToolTip(NEEDS_WORKSPACE)
        elif unavailable is not None:
            action.setEnabled(False)
            action.setToolTip(unavailable)
        else:
            action.triggered.connect(lambda: slot())
        return action

    def _report(self, title: str) -> Callable[[Exception], None]:
        return lambda error: QMessageBox.critical(self, title, str(error))

    def create_recovery_snapshot(self) -> None:
        backups = RemoteBackups(self.session.client)

        def created(snapshot: str | None) -> None:
            self.statusBar().clearMessage()
            QMessageBox.information(self, "Recovery Snapshot Created", f"Recovery snapshot saved on the API host:\n{snapshot}")

        def failed(error: Exception) -> None:
            self.statusBar().clearMessage()
            QMessageBox.critical(self, "Recovery Snapshot Failed", str(error))

        self.statusBar().showMessage("Creating a recovery snapshot...")
        self.launch(lambda: backups.snapshot(automatic=False), created, failed, queue=True)

    def show_host_snapshots(self) -> None:
        backups = RemoteBackups(self.session.client)

        def listed(names: list[str]) -> None:
            if not names:
                QMessageBox.information(self, "Recovery Snapshots", "No snapshots are available on the API host.")
                return
            dialog = HostSnapshotsDialog(self, backups, names)
            dialog.exec()
            restored = dialog.restored
            dialog.deleteLater()
            if restored is not None:
                QMessageBox.information(self, "Database Restored", restored_message(*restored))

        self.launch(backups.snapshots, listed, self._report("Recovery Snapshots"), queue=True)

    def show_backup_settings(self) -> None:
        backups = RemoteBackups(self.session.client)
        server_setup = self.session.local_server is None

        def opened(policy) -> None:
            dialog = BackupSettingsDialog(self, backups, policy, server_setup=server_setup)
            dialog.exec()
            dialog.deleteLater()

        self.launch(backups.policy, opened, self._report("Backup Settings"), queue=True)

    def show_permissions(self) -> None:
        client = self.session.client
        store = RemoteAccessStore(client)

        def opened(loaded) -> None:
            config, employees = loaded
            dialog = UsersPermissionsDialog(self, store, config, employees)
            dialog.exec()
            dialog.deleteLater()

        self.launch(lambda: (store.load(), client.employees()), opened, self._report("Users & Permissions"),
                    queue=True)

    def show_server_accounts(self) -> None:
        account = self.session.server_session
        # Owner-level: a setup administrator whose roles include Users & Permissions may also give roles,
        # change them and link employees.
        dialog = ServerAccountsDialog(self, self.session.client, account_id=account.account_id, owner=account.owner)
        dialog.exec()
        dialog.deleteLater()

    def show_company_profile(self) -> None:
        client = self.session.client

        def opened(profile) -> None:
            dialog = CompanyProfileDialog(self, client, profile)
            dialog.exec()
            dialog.deleteLater()

        self.launch(client.company_profile, opened, self._report("Company Profile"), queue=True)

    def change_session_timeout(self) -> None:
        client = self.session.client

        def loaded(current: int) -> None:
            minutes, accepted = QInputDialog.getInt(
                self, "Session Timeout",
                "Close Open ERP after this many minutes without keyboard or mouse use\n"
                f"({MIN_TIMEOUT_MINUTES}-{MAX_TIMEOUT_MINUTES}). This applies to every computer using this database.",
                current, MIN_TIMEOUT_MINUTES, MAX_TIMEOUT_MINUTES,
            )
            if not accepted:
                return
            def saved(_result) -> None:
                if self.local_timeout is not None:
                    self.local_timeout.set_minutes(minutes)
                else:
                    self.server_timeout_minutes = minutes
                QMessageBox.information(
                    self, "Session Timeout",
                    f"The idle timeout is now {minutes} minutes for every computer using this workspace.",
                )

            self.launch(lambda: client.save_timeout_minutes(minutes), saved, self._report("Session Timeout"), queue=True)

        self.launch(client.timeout_minutes, loaded, self._report("Session Timeout"), queue=True)

    def offer_drafts(self) -> None:
        """At start-up, list drafts an earlier session left behind, if there are any."""
        try:
            if DraftStore().list():
                self.show_drafts()
        except (RuntimeError, OSError) as error:
            logger.warning("Could not check for session drafts: %s", error)

    def show_drafts(self) -> None:
        try:
            dialog = DraftsDialog(self, self.restore_draft, self._module_label)
        except (RuntimeError, OSError) as error:
            QMessageBox.critical(self, "Unsaved Drafts", str(error))
            return
        dialog.exec()
        dialog.deleteLater()

    def _module_label(self, module_id: str) -> str:
        entry = self.modules.get(module_id)
        return entry.label if entry is not None else module_id

    def show_todo(self, automatic: bool = False) -> None:
        """Open the To Do window or bring it forward; the automatic start-up call respects "not today"."""
        if self.todo_action is None or not self.todo_action.isEnabled():
            return
        if self.todo_window is not None:
            self.todo_window.bring_forward()
            return
        if automatic and skipped_today():
            return
        self.todo_window = TodoWindow(
            self, self.session.client, include_billing=not self.access.schedule_limited,
            open_record=self.open_todo_record, only_salesperson=self.access.own_time_only or None,
        )
        self.todo_window.show()

    def open_todo_record(self, kind: str, record_id: str) -> None:
        module_id, label, opener = {
            "po": ("po_builder", "PO Builder", "load_purchase_order"),
            "invoice": ("invoicing", "Invoice Builder", "load_invoice"),
            "quote": ("quote_builder", "Quote Builder", "load_quote"),
        }[kind]
        if module_id not in self.modules:
            raise PermissionError(f"You don't have access to {label}.")
        if self.open_module(module_id):
            getattr(self.pages[module_id], opener)(record_id)

    def show_todo_settings(self) -> None:
        client = self.session.client

        def opened(settings) -> None:
            dialog = TodoSettingsDialog(self, client, settings)
            dialog.exec()
            dialog.deleteLater()

        self.launch(client.todo_settings, opened, self._report("To Do Settings"), queue=True)

    def show_margin_colors(self) -> None:
        client = self.session.client

        def opened(limits) -> None:
            dialog = MarginColorsDialog(self, client, limits)
            dialog.exec()
            saved = dialog.saved
            dialog.deleteLater()
            if saved is not None:
                self.apply_margin_limits(saved)

        self.launch(client.crystal_ball_margin_limits, opened, self._report("Margin Colors"), queue=True)

    def apply_margin_limits(self, limits) -> None:
        """Recolor open Quote Builder and Pricing screens, as Tk does after a save."""
        for page in self.pages.values():
            for widget in (page, *page.findChildren(QWidget)):
                apply = getattr(widget, "apply_margin_limits", None)
                if callable(apply):
                    apply(limits)

    def show_document_folder(self) -> None:
        server = self.session.local_server is None
        dialog = DocumentFolderDialog(
            self, self.session.client, self._workspace_location() or "",
            None if server else Path(get_database_path()), server=server,
        )
        dialog.exec()
        dialog.deleteLater()

    def with_document_root(self, title: str, use: Callable[[Path], None]) -> None:
        """Find the workspace's document folder on this computer, or offer to set it up or locate it."""
        client = self.session.client

        def find() -> Path:
            with api_context(client):
                return current_document_root()

        def missing(error: Exception) -> None:
            if isinstance(error, DocumentRootUnavailable):
                if QMessageBox.question(
                    self, title, f"{error}\n\nOpen the Document Folder settings?",
                ) == QMessageBox.StandardButton.Yes:
                    self.show_document_folder()
                return
            QMessageBox.critical(self, title, str(error))

        self.launch(find, use, missing, queue=True)

    def open_document_folder(self) -> None:
        self.with_document_root(
            "Document Folder", lambda root: open_local_or_alert(self, "Document Folder", root, "the document folder"),
        )

    def show_document_inbox(self) -> None:
        dialog = DocumentInboxDialog(self, self.session.client, local=self.session.local_server is not None)
        dialog.exec()
        dialog.deleteLater()

    def show_folder_cleanup(self) -> None:
        client = self.session.client

        def opened(candidates: list[CleanupFolder]) -> None:
            self.hide_cleanup_notice()
            dialog = FolderCleanupDialog(self, client, candidates)
            dialog.exec()
            dialog.deleteLater()

        self.launch(
            lambda: folder_cleanup.scan(client, acknowledge=True), opened, self._report("Folder Cleanup"), queue=True,
        )

    def start_cleanup_reminders(self) -> None:
        """Check now and hourly whether this month's folder cleanup review is due.

        On a server workspace only the Admin role cleans up folders, so only it is reminded.
        """
        if self.session is None or (self.session.local_server is None and not self.access.allows(ADMIN_PERMISSION)):
            return
        self.cleanup_timer.start(60 * 60 * 1000)
        QTimer.singleShot(1500, self.check_folder_cleanup)

    def check_folder_cleanup(self) -> None:
        client = self.session.client

        def failed(error: Exception) -> None:
            self.hide_cleanup_notice()
            if not (isinstance(error, ApiError) and isinstance(error.detail, dict)
                    and error.detail.get("error") == "no_folder"):
                logger.warning("Could not check the monthly folder cleanup reminder: %s", error)

        self.launch(client.cleanup_reminder_due,
                    lambda is_due: self.show_cleanup_notice() if is_due else self.hide_cleanup_notice(),
                    failed, queue=True)

    def show_cleanup_notice(self) -> None:
        if self.cleanup_notice is not None:
            return
        notice = self.cleanup_notice = QWidget()
        row = QHBoxLayout(notice)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("Monthly folder cleanup review is due."))
        for text, action in (("Review Folders...", self.show_folder_cleanup),
                             ("Dismiss This Month", self.dismiss_cleanup_notice)):
            control = QPushButton(text)
            control.clicked.connect(lambda _checked=False, run=action: run())
            row.addWidget(control)
        self.statusBar().addPermanentWidget(notice)

    def hide_cleanup_notice(self) -> None:
        if self.cleanup_notice is not None:
            self.statusBar().removeWidget(self.cleanup_notice)
            self.cleanup_notice.deleteLater()
            self.cleanup_notice = None

    def dismiss_cleanup_notice(self) -> None:
        client = self.session.client
        self.launch(client.acknowledge_cleanup_reminder, lambda _result: self.hide_cleanup_notice(),
                    self._report("Folder Cleanup Reminder"), queue=True)

    def restore_draft(self, record: DraftRecord) -> bool | RestoreResult:
        if record.module_id not in self.modules:
            QMessageBox.critical(self, "Unsaved Drafts", f"You cannot open {self._module_label(record.module_id)}.")
            return False
        if not self.open_module(record.module_id):
            return False
        page = self.pages[record.module_id]
        screen = next((
            candidate for candidate in (page, *page.findChildren(QWidget))
            if getattr(candidate, "session_key", None) == record.session_key
            and callable(getattr(candidate, "session_restore", None))
        ), None)
        if screen is None:
            QMessageBox.critical(
                self, "Unsaved Drafts", f"{self._module_label(record.module_id)} has no screen for this draft.",
            )
            return False
        # A screen that confirms its own replacement (Job Builder) is not asked twice.
        if (not getattr(screen, "confirms_draft_restore", False)
                and getattr(screen, "has_unsaved_changes", lambda: False)()
                and QMessageBox.question(
                    self, "Unsaved Drafts", "Replace the unsaved work on this screen with the draft?",
                ) != QMessageBox.StandardButton.Yes):
            return False
        try:
            restore_record = getattr(screen, "restore_draft_record", None)
            if callable(restore_record):
                return RestoreResult.DEFERRED if restore_record(record) else False
            screen.session_restore(record.draft)
        except Exception as error:  # noqa: BLE001 - a stale draft must not crash the window.
            logger.exception("Could not reopen draft %s", record.path)
            QMessageBox.critical(self, "Unsaved Drafts", f"The draft could not be reopened:\n{error}")
            return False
        return True

    def _build_help_menu(self, systems: NavigationItems) -> QMenu:
        menu = QMenu("Help", self)
        menu.addAction("User Guide...").triggered.connect(lambda: show_user_guide(self))
        menu.addAction("Guided Tour...").triggered.connect(lambda: open_guided_tour(self))
        systems["check_updates"] = menu.addAction(
            "Check for Updates...", lambda: self.update_checker.check(manual=True),
        )
        systems["troubleshoot"] = menu.addAction("Troubleshoot...", self._troubleshoot)
        menu.addAction("About Open ERP...").triggered.connect(self._show_about)
        systems["error_logs"] = menu.addAction("Open Error Log Folder", self._open_log_folder)
        return menu

    def _troubleshoot(self) -> None:
        local = self.session if self.session and self.session.local_server is not None else None
        dialog = TroubleshootingDialog(self, get_database_path() if local else None, local.opening if local else None)
        dialog.exec()
        dialog.deleteLater()

    def _workspace_location(self) -> str | None:
        if self.session is None:
            return None
        if self.session.local_server is not None:
            return str(get_database_path())
        return self.session.label

    def _show_database_location(self) -> None:
        location = self._workspace_location()
        QMessageBox.information(
            self, "Current Database",
            f"Open ERP is using:\n{location}" if location else "No workspace is connected.",
        )

    def _show_about(self) -> None:
        QMessageBox.information(self, "About Open ERP", about_text(self._workspace_location()))

    def _open_log_folder(self) -> None:
        try:
            folder = log_dir()
        except OSError as error:
            QMessageBox.critical(self, "Unable to Open Error Log Folder", str(error))
            return
        open_local_or_alert(self, "Unable to Open Error Log Folder", folder, "the error log folder")

    def _toggle_dark_mode(self, checked: bool) -> None:
        mode = DARK if checked else LIGHT
        self.apply_theme(mode)
        self.settings.setValue("appearance/theme", mode)
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.statusBar().showMessage("Appearance changed, but the preference could not be saved.")

    def _show_module(self, module_id: str) -> None:
        if module_id not in self.pages:
            page = self._build_page(module_id)
            if module_id in ("part_builder", "quote_builder", "po_builder", "job_traveler", "invoicing", "crystal_ball"):
                page.changed.connect(self._refresh_schedule)
            if module_id in ("quote_builder", "crystal_ball"):
                page.cpi_updated.connect(self._cpi_updated)
            self.pages[module_id] = page
            ribbon_menu = getattr(page, "ribbon_menu", None)
            self.module_menus[module_id] = ribbon_menu() if ribbon_menu is not None else None
            self.stack.addWidget(page)
        elif module_id == "material_planner":
            self.pages[module_id].refresh_lines()
        self.active_module_id = module_id
        self.stack.setCurrentWidget(self.pages[module_id])
        self.ribbon.set_module_menu(self.module_menus[module_id])
        self.navigation.set_current(module_id)
        self.back_action.setEnabled(bool(self.back_history))
        self.forward_action.setEnabled(bool(self.forward_history))

    def _build_page(self, module_id: str) -> QWidget:
        open_part = self._open_part if self.session and "part_builder" in self.modules else None
        if module_id == "part_builder":
            from .part_builder import PartBuilderPage

            return PartBuilderPage(self.session.client if self.session is not None else None)
        elif module_id == "quote_builder":
            from .quote_builder import QuoteBuilderPage

            return QuoteBuilderPage(
                self.session.client if self.session is not None else None, access=self.access,
                open_employees=(lambda: self.open_module("employee_registry"))
                if self.session and "employee_registry" in self.modules else None,
            )
        elif module_id == "po_builder":
            from .po_builder import PurchaseOrderBuilderPage

            return PurchaseOrderBuilderPage(self.session.client if self.session is not None else None,
                                            self.access.employee_id, self.access.employee_name)
        elif module_id == "job_traveler":
            from .job_builder import JobBuilderPage

            page = JobBuilderPage(
                self.session.client if self.session is not None else None, stock_allowed="crystal_ball" in self.modules,
                folder_moves_allowed="part_builder" in self.modules,
                initial_line=self._job_target, open_part=open_part,
            )
            page.inspection_open = lambda: (
                "inspection_front_end" in self.pages and
                self.pages["inspection_front_end"].job_info.current_job_path is not None
            )
            return page
        elif module_id == "invoicing":
            from .invoice_builder import InvoiceBuilderPage

            return InvoiceBuilderPage(self.session.client if self.session is not None else None)
        elif module_id == "material_planner":
            from .material_planner import MaterialPlannerPage

            return MaterialPlannerPage(
                self.session.client if self.session else None, open_part=open_part,
                open_inspection=self._open_inspection if self.session and "inspection_front_end" in self.modules
                else None,
            )
        elif module_id in ("master_schedule", "shop_board"):
            from .master_schedule import MasterSchedulePage, ShopBoardPage

            session = self.session
            page_type = ShopBoardPage if module_id == "shop_board" else MasterSchedulePage
            page = page_type(
                session.client if session is not None else None,
                workspace=self.schedule_workspace,
                limited=self.access.schedule_limited,
                only_salesperson=self.access.own_time_only or None,
                open_part=open_part,
                open_invoice=self._open_invoice if session and "invoicing" in self.modules else None,
                open_job=self._open_job if session and "job_traveler" in self.modules else None,
                open_quote=self._open_quote if session and "quote_builder" in self.modules else None,
                inspection_open=lambda: (
                    "inspection_front_end" in self.pages and
                    (self.pages["inspection_front_end"].job_info.current_job_path is not None or
                     any(request.running for request in self.pages["inspection_front_end"].findChildren(Request)))
                ),
                open_board_tool=self._open_schedule_board_tool,
            )
            self.schedule_workspace = page.workspace
            return page
        elif module_id == "crystal_ball":
            from .crystal_ball import CrystalBallPage

            return CrystalBallPage(self.session.client if self.session is not None else None, access=self.access)
        elif module_id == "inspection_front_end":
            from .quality_builder import QualityBuilderPage

            return QualityBuilderPage(
                self.session.client if self.session is not None else None, self.access.employee_name,
            )
        elif module_id == "employee_registry":
            from .employee_registry import EmployeeRegistryPage

            return EmployeeRegistryPage(
                self.session.client if self.session is not None else None, self.access,
            )
        elif module_id == "time_tracker":
            from .time_tracker import TimeTrackerPage

            return TimeTrackerPage(
                self.session.client if self.session is not None else None, self.access,
            )
        elif module_id == "customer_registry":
            from .contact_registry import ContactRegistryPage

            return ContactRegistryPage(self.session.client if self.session is not None else None)
        elif module_id == "metrology_library":
            from .metrology_library import MetrologyLibraryPage

            return MetrologyLibraryPage(
                self.session.client if self.session is not None else None, access=self.access,
            )
        elif module_id == "material_certificates":
            from .material_certificates import MaterialCertificatesPage

            return MaterialCertificatesPage(self.session.client if self.session is not None else None)
        elif module_id == "tooling_library":
            from .tooling_library import ToolingLibraryPage

            return ToolingLibraryPage(self.session.client if self.session is not None else None)
        elif module_id == "sales":
            from .sales import SalesPage

            return SalesPage(self.session.client if self.session is not None else None)
        elif module_id == "expense_tracker":
            from .expense_tracker import ExpenseTrackerPage

            return ExpenseTrackerPage(self.session.client if self.session is not None else None)
        elif module_id == "finance":
            from .finance import FinancePage

            return FinancePage(
                self.session.client if self.session is not None else None,
                period_actor=self.access.employee_name,
                can_reopen_periods=self.access.allows(ADMIN_PERMISSION),
                open_source=self._open_finance_source,
            )
        else:
            entry = self.modules[module_id]
            page = QWidget()
            outer = QVBoxLayout(page)
            outer.setContentsMargins(24, 24, 24, 24)
            panel = QFrame()
            panel.setObjectName("page")
            content = QVBoxLayout(panel)
            content.setContentsMargins(28, 26, 28, 26)
            title = QLabel(entry.label)
            title.setObjectName("pageTitle")
            content.addWidget(title)
            hint = QLabel(
                "This module has not been migrated yet.\n\n"
                "Its Qt screen will appear here as the client migration progresses.\n"
                "Continue using the existing Open ERP application for production work."
            )
            hint.setObjectName("hint")
            hint.setWordWrap(True)
            content.addWidget(hint)
            content.addStretch()
            outer.addWidget(panel)
            return page

    _job_target: tuple[str, str] | None = None

    def _open_part(self, customer: str, part_number: str, revision: str, build_id: str) -> None:
        if self.open_module("part_builder"):
            self.pages["part_builder"].open_part_for(customer, part_number, revision, build_id)

    def _open_inspection(self, key: str) -> None:
        if self.open_module("inspection_front_end"):
            self.pages["inspection_front_end"].job_info.open_path(key)

    def _open_job(self, po_id: str, line_id: str) -> None:
        if "job_traveler" in self.pages:
            if self.open_module("job_traveler"):
                self.pages["job_traveler"].load_order(po_id, line_id)
            return
        self._job_target = po_id, line_id
        try:
            self.open_module("job_traveler")
        finally:
            self._job_target = None

    def _open_quote(self, key: str, follow_up: bool) -> None:
        if self.open_module("quote_builder"):
            self.pages["quote_builder"].load_quote(key, follow_up=follow_up)

    def _open_invoice(self, po_id: str, line_id: str, invoice_id: str = "", payment: bool = False) -> None:
        if self.open_module("invoicing"):
            page = self.pages["invoicing"]
            if invoice_id:
                page.load_invoice(invoice_id, payment=payment)
            else:
                page.start_invoice(po_id, line_id)

    def _open_finance_source(self, source: str, identity: str) -> None:
        if source == "Invoice":
            if self.open_module("invoicing"):
                self.pages["invoicing"].load_invoice(identity)
        elif source == "Expense":
            if self.open_module("expense_tracker"):
                self.pages["expense_tracker"].load_purchase(identity)
        elif source == "PO":
            if self.open_module("po_builder"):
                self.pages["po_builder"].load_purchase_order(identity)
        elif source == "Bank Other Income":
            if self.open_module("finance"):
                page = self.pages["finance"]
                page.tabs.setCurrentWidget(page.reconciliation_page)
                page.reconciliation_page.open_transaction(identity)
        else:
            raise ValueError(f"No Qt source screen is available for {source!r}.")

    def _refresh_schedule(self) -> None:
        if self.schedule_workspace is not None:
            self.schedule_workspace.refresh()

    def _cpi_updated(self) -> None:
        for module_id in ("crystal_ball", "quote_builder"):
            page = self.pages.get(module_id)
            if page is not None and page is not self.sender():
                page.refresh_cpi_views()

    def _open_schedule_board_tool(self, tool: str) -> None:
        if self.open_module("shop_board"):
            board = self.pages["shop_board"].board
            if tool == "capacity":
                board.open_capacity()
            else:
                board.open_display()

    def open_module(self, module_id: str) -> bool:
        if module_id not in self.modules:
            self.statusBar().showMessage(f"Module unavailable or not permitted: {module_id}")
            return False
        if module_id == self.active_module_id:
            return True
        if self.active_module_id is not None:
            self.back_history.append(self.active_module_id)
        self.forward_history.clear()
        self._show_module(module_id)
        return True

    def agent_api_modules(self) -> dict[str, str]:
        """Modules offered to the v1 Agent API; call on the Qt GUI thread."""
        self._check_agent_hook()
        return {
            entry.module_id: entry.label for entry in MODULES
            if entry.module_id != "employee_registry" and self.access.module_allowed(entry.module_id)
        }

    def agent_open_module(self, module_id: str) -> bool:
        """v1 open_module callback; the integration must dispatch it to the GUI thread."""
        self._check_agent_hook()
        if module_id not in self.agent_api_modules():
            raise PermissionError(f"Module unavailable or not permitted for the Agent API: {module_id}")
        return self.open_module(module_id)

    def _check_agent_hook(self) -> None:
        if QThread.currentThread() != self.thread():
            raise RuntimeError("Agent API screen requests must run on the Qt GUI thread.")
        if self.session is None or self.locked or self._agent_hooks_closed:
            raise RuntimeError("Open ERP is not accepting Agent API screen requests.")
        if not self.access.module_allowed("master_schedule"):
            raise PermissionError("Your Open ERP permissions do not allow Agent API access.")
        if QApplication.activeModalWidget() is not None:
            raise RuntimeError("Finish the open Open ERP dialog before requesting a screen change.")

    def go_back(self) -> None:
        if self.back_history and self.active_module_id is not None:
            self.forward_history.append(self.active_module_id)
            self._show_module(self.back_history.pop())

    def go_forward(self) -> None:
        if self.forward_history and self.active_module_id is not None:
            self.back_history.append(self.active_module_id)
            self._show_module(self.forward_history.pop())
