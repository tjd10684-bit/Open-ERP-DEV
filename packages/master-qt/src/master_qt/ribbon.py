"""Top menu ribbon replicating the Tk shell's themed in-window menu strip."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QSizePolicy, QToolBar, QToolButton, QWidget


NOT_MIGRATED = "Not yet migrated to the Qt client."


def unavailable_action(menu: QMenu, text: str) -> QAction:
    """Add a disabled placeholder for a Tk menu command that Qt does not implement yet."""
    menu.setToolTipsVisible(True)
    # Tk menu labels are literal; Qt would treat "&" as a keyboard mnemonic marker.
    action = menu.addAction(text.replace("&", "&&"))
    action.setEnabled(False)
    action.setToolTip(NOT_MIGRATED)
    return action


class MenuRibbon(QToolBar):
    """Flat strip of buttons and drop-down menus; the active module may contribute one menu."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Menu Ribbon", parent)
        self.setObjectName("menuRibbon")
        self.setMovable(False)
        self.setFloatable(False)
        # Like Tk's ribbon, the strip cannot be hidden from a right-click menu.
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.module_button: QToolButton | None = None
        self.module_slot: QAction | None = None

    def add_menu(self, menu: QMenu) -> QToolButton:
        button = self._menu_button()
        self._attach(button, menu)
        self.addWidget(button)
        return button

    def add_module_menu_slot(self) -> None:
        """Reserve the position the active module's menu occupies, as Tk places it before Help."""
        self.module_button = self._menu_button()
        self.module_slot = self.addWidget(self.module_button)
        self.module_slot.setVisible(False)

    def set_module_menu(self, menu: QMenu | None) -> None:
        if menu is not None:
            self._attach(self.module_button, menu)
        self.module_slot.setVisible(menu is not None)

    def add_stretch(self) -> None:
        spacer = QWidget(self)
        spacer.setObjectName("ribbonSpacer")
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.addWidget(spacer)

    def _menu_button(self) -> QToolButton:
        button = QToolButton(self)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        return button

    @staticmethod
    def _attach(button: QToolButton, menu: QMenu) -> None:
        button.setText(menu.title())
        button.setAccessibleName(f"{menu.title()} menu")
        button.setMenu(menu)
