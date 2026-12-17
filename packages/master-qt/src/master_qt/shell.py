"""Qt navigation shell; module content is migrated separately."""

from time import monotonic

from PySide6.QtCore import QEvent, QSettings, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QStackedWidget, QToolBar,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from master_front_end.access import Access, FULL_ACCESS
from master_front_end.module_registry import GROUPS, MODULES
from qms_common.theme import DARK, LIGHT, PALETTES
from qms_common.session import get_timeout_minutes

from .connection import WorkspaceSession
from .requests import Request


STYLE = """
QWidget { background: @bg; color: @fg; }
QMainWindow { background: @bg; color: @fg; }
QWidget#sidebar { background: @readonly_field; }
QLabel { background: transparent; color: @fg; }
QLabel#brand { font-size: 22px; font-weight: 700; padding: 8px; }
QLabel#pageTitle { font-size: 24px; font-weight: 700; }
QLabel#hint { color: @hint; }
QTreeWidget { background: transparent; border: none; color: @fg;
              font-size: 13px; }
QTreeWidget::item { padding: 9px 5px; }
QTreeWidget::item:selected { background: @select_bg; color: @select_fg; }
QToolBar { background: @field; border-bottom: 1px solid @border; spacing: 8px; padding: 6px; }
QToolButton { padding: 6px 12px; color: @fg; }
QToolButton:disabled { color: @disabled_fg; }
QFrame#page { background: @field; border: 1px solid @border; border-radius: 10px; }
QComboBox { background: @button; color: @fg; padding: 5px 10px; border: 1px solid @border; }
QComboBox QAbstractItemView { background: @field; color: @fg;
    selection-background-color: @select_bg; selection-color: @select_fg; }
QStatusBar { background: @bg; color: @hint; }
QGroupBox { border: 1px solid @border; border-radius: 8px; margin-top: 10px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }
QLineEdit, QDateEdit, QSpinBox, QTableWidget { background: @field; color: @fg; border: 1px solid @border; }
QLineEdit { padding: 5px; }
QHeaderView::section { background: @heading; color: @fg; padding: 6px; border: 1px solid @border; }
QPushButton { background: @button; color: @fg; border: 1px solid @border;
    border-radius: 5px; padding: 6px 10px; }
QPushButton:disabled, QLineEdit:disabled, QComboBox:disabled { color: @disabled_fg; }
QSplitter::handle { background: @border; }
"""


class MasterQtShell(QMainWindow):
    def __init__(
        self, access: Access = FULL_ACCESS, *, settings: QSettings | None = None,
        session: WorkspaceSession | None = None,
    ) -> None:
        super().__init__()
        if session is not None:
            access = session.access
        self.access = access
        self.session = session
        self.session_request: Request | None = None
        self.last_activity = monotonic()
        self.locked = False
        self.modules = {entry.module_id: entry for entry in MODULES if access.module_allowed(entry.module_id)}
        if not self.modules:
            raise ValueError("The signed-in employee has no modules to open.")
        self.pages: dict[str, QWidget] = {}
        self.items: dict[str, QTreeWidgetItem] = {}
        self.active_module_id: str | None = None
        self.back_history: list[str] = []
        self.forward_history: list[str] = []
        self.setWindowTitle("Open ERP | Qt Client Migration")
        self.resize(1300, 800)
        self.setMinimumSize(1000, 600)
        self.settings = settings if settings is not None else QSettings("OpenERP", "QtClient")
        saved_mode = self.settings.value("appearance/theme", DARK)
        self.theme_mode = saved_mode if saved_mode in PALETTES else DARK
        self.apply_theme(self.theme_mode)

        toolbar = QToolBar("Navigation")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        self.back_action = QAction("Back", self)
        self.back_action.setShortcut(QKeySequence("Alt+Left"))
        self.back_action.triggered.connect(self.go_back)
        toolbar.addAction(self.back_action)
        self.forward_action = QAction("Forward", self)
        self.forward_action.setShortcut(QKeySequence("Alt+Right"))
        self.forward_action.triggered.connect(self.go_forward)
        toolbar.addAction(self.forward_action)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(session.label if session is not None else
                                 "Qt migration  |  Shell only - no workspace connected"))
        if session is not None:
            sign_out = QAction("Sign Out", self)
            sign_out.triggered.connect(self.close)
            toolbar.addAction(sign_out)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel("Appearance"))
        self.theme_selector = QComboBox()
        self.theme_selector.setAccessibleName("Light or dark appearance")
        self.theme_selector.addItem("Dark", DARK)
        self.theme_selector.addItem("Light", LIGHT)
        self.theme_selector.setCurrentIndex(self.theme_selector.findData(self.theme_mode))
        self.theme_selector.currentIndexChanged.connect(self._theme_selected)
        toolbar.addWidget(self.theme_selector)

        root = QWidget()
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(260)
        sidebar_layout = QVBoxLayout(sidebar)
        brand = QLabel("Open ERP")
        brand.setObjectName("brand")
        sidebar_layout.addWidget(brand)
        self.navigation = QTreeWidget()
        self.navigation.setHeaderHidden(True)
        self.navigation.setAccessibleName("Open ERP modules")
        self.navigation.setIndentation(10)
        for group in GROUPS:
            entries = [entry for entry in self.modules.values() if entry.group == group]
            if not entries:
                continue
            header = QTreeWidgetItem(self.navigation, [group])
            header.setFlags(header.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            font = header.font(0)
            font.setBold(True)
            header.setFont(0, font)
            for entry in entries:
                item = QTreeWidgetItem(header, [entry.label])
                item.setData(0, Qt.ItemDataRole.UserRole, entry.module_id)
                self.items[entry.module_id] = item
            header.setExpanded(True)
        self.navigation.currentItemChanged.connect(self._selected)
        sidebar_layout.addWidget(self.navigation)
        layout.addWidget(sidebar)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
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
        if event.type() in (
            QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel, QEvent.Type.MouseMove,
        ) and isinstance(watched, QWidget) and (watched is self or self.isAncestorOf(watched)):
            self.last_activity = monotonic()
        return super().eventFilter(watched, event)

    def check_session(self) -> None:
        if self.session is None or self.session.server_session is None:
            return
        if self.session_request is not None and self.session_request.running:
            return
        if monotonic() - self.last_activity >= get_timeout_minutes() * 60:
            self.lock_session(ValueError("Server session locked after inactivity. Sign in again to continue."))
            return
        self.session_request = Request(
            self, self.session.client.current_user, self.check_identity, self.lock_session,
        )

    def check_identity(self, identity: dict) -> None:
        session = self.session.server_session
        if (identity.get("id"), identity.get("username"), identity.get("is_admin"), identity.get("role")) != (
            session.account_id, session.username, session.is_admin, session.role,
        ):
            self.lock_session(ValueError("Your server account access changed. Sign in again."))

    def lock_session(self, error: Exception) -> None:
        self.session_timer.stop()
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
        self.session_timer.stop()
        app = QApplication.instance()
        app.removeEventFilter(self)
        super().closeEvent(event)

    def apply_theme(self, mode: str) -> None:
        colors = PALETTES[mode]
        self.theme_mode = mode
        palette = QPalette()
        for role, color in (
            (QPalette.ColorRole.Window, "bg"), (QPalette.ColorRole.WindowText, "fg"),
            (QPalette.ColorRole.Base, "field"), (QPalette.ColorRole.AlternateBase, "readonly_field"),
            (QPalette.ColorRole.Text, "fg"), (QPalette.ColorRole.Button, "button"),
            (QPalette.ColorRole.ButtonText, "fg"), (QPalette.ColorRole.Highlight, "select_bg"),
            (QPalette.ColorRole.HighlightedText, "select_fg"),
            (QPalette.ColorRole.ToolTipBase, "field"), (QPalette.ColorRole.ToolTipText, "fg"),
            (QPalette.ColorRole.PlaceholderText, "hint"),
        ):
            palette.setColor(role, QColor(colors[color]))
        for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
            palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(colors["disabled_fg"]))
        self.setPalette(palette)
        style = STYLE
        for role, color in colors.items():
            style = style.replace(f"@{role}", color)
        self.setStyleSheet(style)

    def _theme_selected(self) -> None:
        mode = self.theme_selector.currentData()
        self.apply_theme(mode)
        self.settings.setValue("appearance/theme", mode)
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.statusBar().showMessage("Appearance changed, but the preference could not be saved.")

    def _selected(self, current: QTreeWidgetItem | None, previous: QTreeWidgetItem | None) -> None:
        if current is not None:
            module_id = current.data(0, Qt.ItemDataRole.UserRole)
            if module_id:
                self.open_module(module_id)

    def _show_module(self, module_id: str) -> None:
        if module_id not in self.pages:
            self.pages[module_id] = self._build_page(module_id)
            self.stack.addWidget(self.pages[module_id])
        self.active_module_id = module_id
        self.stack.setCurrentWidget(self.pages[module_id])
        self.navigation.blockSignals(True)
        try:
            self.navigation.setCurrentItem(self.items[module_id])
        finally:
            self.navigation.blockSignals(False)
        self.back_action.setEnabled(bool(self.back_history))
        self.forward_action.setEnabled(bool(self.forward_history))

    def _build_page(self, module_id: str) -> QWidget:
        if module_id == "part_builder":
            from .part_builder import PartBuilderPage

            return PartBuilderPage(self.session.client if self.session is not None else None)
        elif module_id == "quote_builder":
            from .quote_builder import QuoteBuilderPage

            return QuoteBuilderPage(self.session.client if self.session is not None else None)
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
