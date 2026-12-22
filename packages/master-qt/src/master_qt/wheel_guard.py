"""Keep the mouse wheel from changing drop-downs and number boxes the user has not clicked into.

Scrolling a page passes the pointer over many boxes; without this, each one under it would change
its value. A box reacts to the wheel only once it has focus (clicked or tabbed into); otherwise the
wheel scrolls the page. Time Tracker's own time fields follow the same rule.
"""

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox

GUARDED = (QComboBox, QAbstractSpinBox)


class WheelGuard(QObject):
    """Application-wide event filter for drop-downs and number (spin) boxes."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind == QEvent.Type.Wheel and isinstance(watched, GUARDED) and not watched.hasFocus():
            # An ignored wheel event moves on to the parent widgets, so the page scrolls instead.
            event.ignore()
            return True
        if kind == QEvent.Type.Polish and isinstance(watched, GUARDED) \
                and watched.focusPolicy() == Qt.FocusPolicy.WheelFocus:
            # Otherwise turning the wheel over a box would focus it before this filter runs.
            watched.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        return False


def install_wheel_guard(app: QApplication) -> WheelGuard:
    guard = WheelGuard(app)
    app.installEventFilter(guard)
    return guard
