"""QPainter charts that replace the Tk canvas drawings.

Subclasses implement ``draw`` with the active Light/Dark palette, so a theme change only needs a
repaint. Qt Charts is deprecated and Qt Graphs needs QML, so plain painting keeps the client portable.
"""

from collections.abc import Sequence

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QToolTip, QWidget

from .widgets import colors_for

HOVER_RADIUS = 12


def pen(color: str, width: float = 1, dash: Sequence[float] = ()) -> QPen:
    """A pen whose dash lengths are pixels, as on a Tk canvas (Qt measures them in pen widths)."""
    result = QPen(QColor(color), width)
    if dash:
        result.setCapStyle(Qt.PenCapStyle.FlatCap)
        result.setDashPattern([length / max(width, 1) for length in dash])
    return result


def text(painter: QPainter, x: float, y: float, value: str, color: str, anchor: str = "center", *,
         size: float | None = None, bold: bool = False, width: float | None = None) -> QRectF:
    """Draw text with a Tk-style anchor (n, se, center, ...) at (x, y); ``width`` wraps it."""
    font = QFont(painter.font())
    if size is not None:
        font.setPointSizeF(size)
    font.setBold(bold)
    painter.save()
    painter.setFont(font)
    painter.setPen(QColor(color))
    wrap = Qt.TextFlag.TextWordWrap.value if width else 0
    measured = painter.boundingRect(QRectF(0, 0, width or 100000, 100000), wrap, value)
    horizontal = anchor[-1] if anchor[-1] in "ew" else ""
    vertical = anchor[0] if anchor[0] in "ns" else ""
    left = {"w": x, "e": x - measured.width()}.get(horizontal, x - measured.width() / 2)
    top = {"n": y, "s": y - measured.height()}.get(vertical, y - measured.height() / 2)
    justify = {"w": Qt.AlignmentFlag.AlignLeft, "e": Qt.AlignmentFlag.AlignRight}.get(
        horizontal, Qt.AlignmentFlag.AlignHCenter)
    target = QRectF(left, top, measured.width(), measured.height())
    painter.drawText(target, justify.value | wrap, value)
    painter.restore()
    return target


class ChartView(QWidget):
    """A themed drawing surface with Tk-canvas-like helpers and point tooltips."""

    def __init__(self, minimum_height: int = 180, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(minimum_height)
        self.setMouseTracking(True)
        self.hover_points: list[tuple[float, float, str]] = []

    def paintEvent(self, event: QPaintEvent) -> None:
        colors = colors_for(self)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(colors["field"]))
        painter.setPen(QColor(colors["border"]))
        painter.drawRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5))
        self.hover_points = []
        self.draw(painter, colors, self.width(), self.height())
        painter.end()

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        raise NotImplementedError

    def message(self, painter: QPainter, colors: dict[str, str], value: str) -> None:
        text(painter, self.width() / 2, self.height() / 2, value, colors["fg"],
             width=max(self.width() - 30, 100))

    def add_hover(self, x: float, y: float, value: str) -> None:
        self.hover_points.append((x, y, value))

    def hover_text(self, position: QPointF) -> str | None:
        if not self.hover_points:
            return None
        x, y, value = min(self.hover_points,
                          key=lambda point: (point[0] - position.x()) ** 2 + (point[1] - position.y()) ** 2)
        if (x - position.x()) ** 2 + (y - position.y()) ** 2 > HOVER_RADIUS ** 2:
            return None
        return value

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        value = self.hover_text(event.position())
        if value is None:
            QToolTip.hideText()
        else:
            QToolTip.showText(event.globalPosition().toPoint(), value, self)
        super().mouseMoveEvent(event)

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Leave:
            QToolTip.hideText()
        return super().event(event)
