"""A drawer that slides in over a page from its right edge, opened by a tab that stays on that edge.

Use it for side material such as a record's files: the drawer covers the right of the page instead of
pushing the fields around, and Escape, the tab or a close button slides it away again.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPainterPath, QShortcut
from PySide6.QtWidgets import QAbstractButton, QFrame, QVBoxLayout, QWidget

import qtawesome  # after PySide6, so QtAwesome's qtpy layer binds to the same Qt

from .widgets import SlideAnimation, colors_for

TAB_WIDTH = 30
TAB_TOP = 56
_PAD = 10
_ICON = 16
_GAP = 8


class EdgeTab(QAbstractButton):
    """A tab on a page's right edge: an icon, a sideways title and an optional count badge.

    It is checked while its drawer is open. Colours follow the light or dark theme.
    """

    def __init__(self, text: str, glyph: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.glyph = glyph
        self.count: int | None = None
        self.setText(text)
        self.setCheckable(True)
        self.setAccessibleName(text)
        self.setToolTip(f"Show or hide {text.lower()}.")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.resize(self.sizeHint())

    def set_count(self, count: int | None) -> None:
        """Show `count` in the badge; None or 0 hides it."""
        self.count = count or None
        self.setAccessibleDescription(f"{count} on file" if self.count else "")
        self.update()

    def sizeHint(self) -> QSize:
        metrics = self.fontMetrics()
        # The badge's room is always kept, so the tab does not jump when a count appears.
        height = _PAD + _ICON + _GAP + metrics.horizontalAdvance(self.text()) + _GAP + metrics.height() + 2 + _PAD
        return QSize(TAB_WIDTH, height)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.FontChange:
            self.resize(self.sizeHint())
        super().changeEvent(event)

    def paintEvent(self, _event) -> None:
        colors = colors_for(self)
        enabled = self.isEnabled()
        checked = self.isChecked()
        if checked:
            fill, ink = colors["select_bg"], colors["select_fg"]
        else:
            fill = colors["button_active"] if enabled and self.underMouse() else colors["button"]
            ink = colors["fg"] if enabled else colors["disabled_fg"]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Rounded on the left only; the right side sits against the page edge or the open drawer.
        box = QRectF(self.rect()).adjusted(0.5, 0.5, 0, -0.5)
        radius = 6.0
        path = QPainterPath()
        path.moveTo(box.right(), box.top())
        path.lineTo(box.left() + radius, box.top())
        path.quadTo(box.left(), box.top(), box.left(), box.top() + radius)
        path.lineTo(box.left(), box.bottom() - radius)
        path.quadTo(box.left(), box.bottom(), box.left() + radius, box.bottom())
        path.lineTo(box.right(), box.bottom())
        painter.fillPath(path, QColor(fill))
        painter.setPen(QColor(colors["select_bg"] if checked else colors["border"]))
        painter.drawPath(path)

        centre = self.width() / 2
        qtawesome.icon(self.glyph, color=ink).paint(
            painter, QRect(round(centre - _ICON / 2), _PAD, _ICON, _ICON),
        )
        metrics = self.fontMetrics()
        advance = metrics.horizontalAdvance(self.text())
        painter.setPen(QColor(ink))
        painter.save()
        # Read bottom to top, centred across the tab.
        painter.translate(centre, _PAD + _ICON + _GAP + advance)
        painter.rotate(-90)
        painter.drawText(QPointF(0, (metrics.ascent() - metrics.descent()) / 2), self.text())
        painter.restore()

        if self.count:
            label = str(self.count)
            height = metrics.height() + 2
            width = max(height, metrics.horizontalAdvance(label) + 8)
            badge = QRectF(centre - width / 2, _PAD + _ICON + _GAP + advance + _GAP, width, height)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors["bg"] if checked else colors["select_bg"]))
            painter.drawRoundedRect(badge, height / 2, height / 2)
            painter.setPen(QColor(colors["fg"] if checked else colors["select_fg"]))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        painter.end()


class SideFlyout(QFrame):
    """Slide `content` in over the right side of `host`, on top of what the host shows, so nothing moves.

    The tab stays on the host's right edge and rides on the drawer's left edge as it opens. Keep the
    host's own content `TAB_WIDTH` clear of its right edge so the tab never covers a field.
    """

    def __init__(
        self, host: QWidget, content: QWidget, title: str, glyph: str, *, width: int = 380,
    ) -> None:
        super().__init__(host)
        self.setObjectName("sideFlyout")
        self.host = host
        self.preferred_width = width
        self._expanded = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 12, 12)
        if not content.objectName():
            content.setObjectName("sideFlyoutBody")
        layout.addWidget(content)
        self.tab = EdgeTab(title, glyph, host)
        self.tab.toggled.connect(self.set_expanded)
        self.animation = SlideAnimation(self)
        self.animation.valueChanged.connect(self._place)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, lambda: self.set_expanded(False))
        host.installEventFilter(self)
        self.hide()
        self._place(0.0)

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool, animate: bool = True) -> None:
        if expanded == self._expanded:
            return
        self._expanded = expanded
        self.tab.setChecked(expanded)
        self.animation.set_expanded(expanded, animate and self.host.isVisible())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.host and event.type() == QEvent.Type.Resize:
            self._place(self.animation.currentValue())
        return super().eventFilter(watched, event)

    def _place(self, progress) -> None:
        progress = float(progress or 0.0)
        area = self.host.rect()
        width = max(0, min(self.preferred_width, area.width() - self.tab.width()))
        left = area.width() - round(width * progress)
        self.setGeometry(left, 0, width, area.height())
        self.tab.move(left - self.tab.width(), max(0, min(TAB_TOP, area.height() - self.tab.height())))
        if progress > 0:
            self.show()
            self.raise_()
        else:
            self.hide()
        self.tab.show()
        self.tab.raise_()
