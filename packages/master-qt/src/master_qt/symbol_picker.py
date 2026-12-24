"""Drawing symbol palette for an editable Qt line field."""

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QGridLayout, QLabel, QLineEdit, QMenu, QToolButton, QWidget, QWidgetAction

from .app_settings import app_settings


GROUPS = {
    "Common": {
        "Ø": "Diameter", "±": "Plus or minus", "°": "Degrees", "□": "Square", "℄": "Centerline", "⌖": "Position",
        "⌴": "Counterbore", "⌵": "Countersink", "↧": "Depth", "R": "Radius", "SR": "Spherical radius",
        "SØ": "Spherical diameter", "µ": "Micro", "Δ": "Delta", "×": "Multiply", "≤": "Less than or equal",
        "≥": "Greater than or equal", "≈": "Approximately equal", "№": "Number", "²": "Squared", "³": "Cubed",
        "¼": "One quarter", "½": "One half", "¾": "Three quarters",
    },
    "Geometric tolerancing": {
        "⏤": "Straightness", "▱": "Flatness", "○": "Circularity", "⌭": "Cylindricity",
        "⌒": "Profile of a line", "⌓": "Profile of a surface", "∥": "Parallelism", "⊥": "Perpendicularity",
        "∠": "Angularity", "◎": "Concentricity", "⌯": "Symmetry", "↗": "Circular runout",
        "Ⓜ": "Maximum material condition", "Ⓛ": "Least material condition", "Ⓟ": "Projected tolerance zone",
        "Ⓕ": "Free state", "Ⓔ": "Envelope requirement", "Ⓡ": "Reciprocity requirement",
    },
    "Drawing modifiers": {
        "TYP": "Typical", "REF": "Reference", "MIN": "Minimum", "MAX": "Maximum", "THRU": "Through",
        "EQ": "Equal", "CZ": "Common zone", "CF": "Continuous feature", "UZ": "Unequally disposed zone",
        "CR": "Controlled radius", "DAT": "Datum", "BSC": "Basic",
    },
}
_SYMBOLS = {symbol: name for group in GROUPS.values() for symbol, name in group.items()}
_RECENT = "drawing/recent_symbols"


class _SymbolMenu(QMenu):
    """The grid is a single menu action, so handle navigation within it here."""

    def eventFilter(self, watched, event) -> bool:
        if event.type() != QEvent.Type.KeyPress:
            return super().eventFilter(watched, event)
        key = event.key()
        steps = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1, Qt.Key.Key_Up: -6, Qt.Key.Key_Down: 6}
        if key in steps:
            buttons = self.findChildren(QToolButton)
            buttons[(buttons.index(watched) + steps[key]) % len(buttons)].setFocus()
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            watched.click()
            return True
        return super().eventFilter(watched, event)


class SymbolButton(QToolButton):
    """Insert at the cursor (or replace the selection) without losing the edit position."""

    def __init__(self, field: QLineEdit) -> None:
        super().__init__()
        self.field = field
        self.setObjectName("iconButton")
        self.setText("Ø ▾")
        self.setAccessibleName(f"Insert symbol in {field.accessibleName()}")
        self.setToolTip("Insert drawing symbol (Ctrl+Space)")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clicked.connect(self.open_palette)
        shortcut = QShortcut(QKeySequence("Ctrl+Space"), field, self.open_palette)
        shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)

    def open_palette(self) -> None:
        settings = app_settings()
        recent = [s for s in settings.value(_RECENT, [], type=list) if isinstance(s, str) and s in _SYMBOLS]
        menu = _SymbolMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        action = QWidgetAction(menu)
        panel = QWidget()
        grid = QGridLayout(panel)
        grid.setSpacing(2)
        groups = {"Recent": {s: _SYMBOLS[s] for s in recent}, **GROUPS}

        def insert(symbol: str) -> None:
            menu.close()
            self.field.setFocus()
            self.field.insert(symbol)
            settings.setValue(_RECENT, [symbol, *(s for s in recent if s != symbol)][:6])

        row = 0
        for title, symbols in groups.items():
            if not symbols:
                continue
            grid.addWidget(QLabel(title), row, 0, 1, 6)
            row += 1
            for index, (symbol, name) in enumerate(symbols.items()):
                button = QToolButton()
                button.installEventFilter(menu)
                button.setText(symbol)
                button.setAccessibleName(name)
                button.setToolTip(name)
                button.setFixedSize(46, 32)
                size = 19 if len(symbol) == 1 else 12
                button.setStyleSheet(f"QToolButton {{ padding: 0; font-size: {size}px; }}"
                                     "QToolButton:focus { border: 2px solid palette(highlight); }")
                button.clicked.connect(lambda checked=False, s=symbol: insert(s))
                grid.addWidget(button, row + index // 6, index % 6)
            row += (len(symbols) + 5) // 6
        action.setDefaultWidget(panel)
        menu.addAction(action)
        menu.popup(self.mapToGlobal(QPoint(self.width() - menu.sizeHint().width(), self.height())))
        panel.findChild(QToolButton).setFocus()
