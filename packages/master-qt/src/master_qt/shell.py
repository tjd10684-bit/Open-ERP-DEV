"""Qt navigation shell; module content is migrated separately."""

from dataclasses import replace
from time import monotonic

from PySide6.QtCore import QEvent, QSettings, QTimer
from PySide6.QtGui import QAction, QColor, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QApplication, QFrame, QLabel, QMainWindow, QMenu, QMessageBox, QStackedWidget, QVBoxLayout, QWidget,
)

from master_front_end.access import ADMIN_PERMISSION, Access, FULL_ACCESS
from master_front_end.diagnostics import about_text, log_dir
from master_front_end.module_registry import MODULES, set_api_client
from qms_common.database import get_database_path
from qms_common.measurement_modules.host import stop_measurement_modules
from qms_common.theme import DARK, LIGHT, PALETTES
from qms_common.session import get_timeout_minutes

from .connection import WorkspaceSession
from .opening import open_local_or_alert
from .requests import Request, RequestOwner
from .ribbon import NOT_MIGRATED, MenuRibbon, unavailable_action
from .sidebar import NavigationSidebar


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
        self.last_activity = monotonic()
        self.locked = False
        self.modules = {}
        for entry in MODULES:
            if access.module_allowed(entry.module_id):
                self.modules[entry.module_id] = entry
                if entry.module_id == "master_schedule":
                    # Qt splits the two destinations without changing Tk's registry or existing grants.
                    self.modules["shop_board"] = replace(entry, module_id="shop_board", label="Shop Board")
        if not self.modules:
            raise ValueError("The signed-in employee has no modules to open.")
        self.pages: dict[str, QWidget] = {}
        self.schedule_workspace = None
        self.module_menus: dict[str, QMenu | None] = {}
        self.active_module_id: str | None = None
        self.back_history: list[str] = []
        self.forward_history: list[str] = []
        # Like Tk, the window title identifies the connected workspace instead of the ribbon.
        self.setWindowTitle(
            f"Open ERP | Qt Client Migration - "
            f"{session.label if session is not None else 'Shell only, no workspace connected'}"
        )
        self.resize(1300, 800)
        self.setMinimumSize(1000, 600)
        self.settings = settings if settings is not None else QSettings("OpenERP", "QtClient")
        saved_mode = self.settings.value("appearance/theme", DARK)
        self.theme_mode = saved_mode if saved_mode in PALETTES else DARK
        root = QWidget()
        self.content_root = root
        self.navigation = NavigationSidebar(self.modules.values(), self.settings, PALETTES[self.theme_mode], root)
        self.navigation.moduleSelected.connect(self.open_module)
        self.navigation.saveFailed.connect(
            lambda: self.statusBar().showMessage("Sidebar preference changed, but the preference could not be saved.")
        )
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
        self.database_menu = self._build_database_menu()
        self.ribbon.add_menu(self.database_menu)
        self.view_menu = QMenu("View", self)
        self.dark_mode_action = self.view_menu.addAction("Dark Mode")
        self.dark_mode_action.setCheckable(True)
        self.dark_mode_action.setChecked(self.theme_mode == DARK)
        self.dark_mode_action.triggered.connect(self._toggle_dark_mode)
        self.ribbon.add_menu(self.view_menu)
        self.ribbon.add_module_menu_slot()
        self.help_menu = self._build_help_menu()
        self.ribbon.add_menu(self.help_menu)
        self.ribbon.add_stretch()
        if session is not None:
            sign_out = QAction("Sign Out", self)
            sign_out.triggered.connect(self.close)
            self.ribbon.addAction(sign_out)
        self.todo_action: QAction | None = None
        if access.module_allowed("master_schedule"):
            self.todo_action = QAction("To Do", self)
            self.todo_action.setEnabled(False)
            self.todo_action.setToolTip(NOT_MIGRATED)
            self.ribbon.addAction(self.todo_action)

        self.stack = QStackedWidget(root)
        # The page resizes beside the sidebar on every frame as it folds, instead of being covered by it.
        self.navigation.widthChanged.connect(self._layout_workspace)
        self._layout_workspace(self.navigation.visible_width)
        root.installEventFilter(self)
        self.setCentralWidget(root)
        self.statusBar().showMessage(
            "Client migration in progress. Existing Tk application, API, and measurement capture are unchanged."
        )
        self.open_module(next(iter(self.modules)))
        self.session_timer = QTimer(self)
        if session is not None and session.server_session is not None:
            app = QApplication.instance()
            app.installEventFilter(self)
            self.session_timer.timeout.connect(self.check_session)
            self.session_timer.start(15_000)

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
        if monotonic() - self.last_activity >= get_timeout_minutes() * 60:
            self.lock_session(ValueError("Server session locked after inactivity. Sign in again to continue."))
            return
        self.launch(self.session.client.current_user, self.check_identity, self.lock_session)

    def check_identity(self, identity: dict) -> None:
        session = self.session.server_session
        if (identity.get("id"), identity.get("username"), identity.get("is_admin"), identity.get("role")) != (
            session.account_id, session.username, session.is_admin, session.role,
        ):
            self.lock_session(ValueError("Your server account access changed. Sign in again."))

    def lock_session(self, error: Exception) -> None:
        self.session_timer.stop()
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

    def closeEvent(self, event) -> None:
        if any(request.running for request in self.findChildren(Request)):
            self.statusBar().showMessage("Wait for the workspace request to finish before closing.")
            event.ignore()
            if self.locked:
                QTimer.singleShot(50, self.close)
            return
        # A page holding unsaved work (Quality Builder's recorded measurements) may keep the window open.
        if not all(getattr(page, "confirm_close", lambda: True)() for page in self.pages.values()):
            event.ignore()
            return
        self.session_timer.stop()
        app = QApplication.instance()
        app.removeEventFilter(self)
        stop_measurement_modules()
        if self.session and ("job_traveler" in self.pages or "inspection_front_end" in self.pages):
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

    def _build_database_menu(self) -> QMenu:
        menu = QMenu("Database", self)
        menu.addAction("Current Database...").triggered.connect(self._show_database_location)
        unavailable_action(menu, "Create Recovery Snapshot Now")
        if self.session is not None:
            unavailable_action(menu, "Browse and Restore Host Snapshots...")
        else:
            unavailable_action(menu, "Restore Database from JSON Exports...")
            unavailable_action(menu, "Open Backup Folder")
        menu.addSeparator()
        for text in ("Document Folder...", "Open Document Folder", "Document Inbox...", "Folder Cleanup..."):
            unavailable_action(menu, text)
        menu.addSeparator()
        if self.access.module_allowed("master_schedule"):
            for text in ("Agent API...", "Start Assistant", "Assistant Program..."):
                unavailable_action(menu, text)
            menu.addSeparator()
        for text in ("Company Profile...", "Session Timeout...", "Unsaved Drafts..."):
            unavailable_action(menu, text)
        if self.access.allows(ADMIN_PERMISSION):
            menu.addSeparator()
            for text in ("Users & Permissions...", "Backup Settings...", "To Do Settings...", "Margin Colors..."):
                unavailable_action(menu, text)
        return menu

    def _build_help_menu(self) -> QMenu:
        menu = QMenu("Help", self)
        for text in ("User Guide...", "Guided Tour...", "Check for Updates..."):
            unavailable_action(menu, text)
        menu.addAction("About Open ERP...").triggered.connect(self._show_about)
        menu.addAction("Open Error Log Folder").triggered.connect(self._open_log_folder)
        return menu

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

            page = JobBuilderPage(self.session.client if self.session is not None else None,
                                  stock_allowed="crystal_ball" in self.modules, initial_line=self._job_target)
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
                self.session.client if self.session else None,
                open_part=self._open_part if self.session and "part_builder" in self.modules else None,
            )
        elif module_id in ("master_schedule", "shop_board"):
            from .master_schedule import MasterSchedulePage, ShopBoardPage

            session = self.session
            page_type = ShopBoardPage if module_id == "shop_board" else MasterSchedulePage
            page = page_type(
                session.client if session is not None else None,
                workspace=self.schedule_workspace,
                limited=self.access.schedule_limited,
                server_workspace=session is not None and session.local_server is None,
                only_salesperson=self.access.own_time_only or None,
                open_invoice=self._open_invoice if session and "invoicing" in self.modules else None,
                open_job=self._open_job if session and "job_traveler" in self.modules else None,
                open_quote=self._open_quote if session and "quote_builder" in self.modules else None,
            )
            self.schedule_workspace = page.workspace
            return page
        elif module_id == "crystal_ball":
            from .crystal_ball import CrystalBallPage

            return CrystalBallPage(self.session.client if self.session is not None else None)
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

    def go_back(self) -> None:
        if self.back_history and self.active_module_id is not None:
            self.forward_history.append(self.active_module_id)
            self._show_module(self.back_history.pop())

    def go_forward(self) -> None:
        if self.forward_history and self.active_module_id is not None:
            self.back_history.append(self.active_module_id)
            self._show_module(self.forward_history.pop())
