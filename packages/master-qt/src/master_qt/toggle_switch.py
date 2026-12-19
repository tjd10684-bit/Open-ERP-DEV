"""Reusable pill-style on/off switch; Qt Widgets has no built-in one.

Use ``ToggleSwitch`` for boolean on/off settings. It is a drop-in replacement for ``QCheckBox``
with the same constructor, ``setChecked``/``isChecked``, and ``toggled``/``clicked`` signals::

    self.include_obsolete = ToggleSwitch("Include obsolete")
    self.include_obsolete.setToolTip("List obsolete parts too")
    self.include_obsolete.toggled.connect(self.reload_parts)

Inside the shell, its style sheet sets the colors from the shared Light/Dark theme, so every
screen and dialog it opens is themed automatically. Elsewhere the colors fall back to the
widget palette: Highlight for the on track, Mid for the off track, and HighlightedText for
the knob. Set ``onColor``, ``offColor`` or ``knobColor`` (or ``qproperty-onColor`` etc. in a
style sheet) only when a screen needs different colors; set an invalid ``QColor()`` to reset.
"""

from PySide6.QtCore import Property, QEasingCurve, QEvent, QRectF, QSize, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPalette, QPen
from PySide6.QtWidgets import QAbstractButton, QSizePolicy, QWidget


def _color_property(attribute: str, role: QPalette.ColorRole) -> Property:
    def getter(switch: "ToggleSwitch") -> QColor:
        color = getattr(switch, attribute)
        return QColor(color) if color is not None else switch.palette().color(role)

    def setter(switch: "ToggleSwitch", color: QColor) -> None:
        color = QColor(color)
        setattr(switch, attribute, color if color.isValid() else None)
        switch.update()

    def reset(switch: "ToggleSwitch") -> None:
        setattr(switch, attribute, None)
        switch.update()

    return Property(QColor, getter, setter, freset=reset)


class ToggleSwitch(QAbstractButton):
    TRACK_WIDTH = 38
    TRACK_HEIGHT = 20
    KNOB_MARGIN = 3
    LABEL_SPACING = 8
    FOCUS_MARGIN = 3
    ANIMATION_MS = 120
    DISABLED_OPACITY = 0.45

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._on_color: QColor | None = None
        self._off_color: QColor | None = None
        self._knob_color: QColor | None = None
        self._knob_position = 0.0
        self.setText(text)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.knob_animation = QVariantAnimation(self)
        self.knob_animation.setDuration(self.ANIMATION_MS)
        self.knob_animation.setEasingCurve(QEasingCurve.Type.InOutSine)
        self.knob_animation.valueChanged.connect(self._set_knob_position)
        self.toggled.connect(self._move_knob)

    onColor = _color_property("_on_color", QPalette.ColorRole.Highlight)
    offColor = _color_property("_off_color", QPalette.ColorRole.Mid)
    knobColor = _color_property("_knob_color", QPalette.ColorRole.HighlightedText)

    @property
    def knob_position(self) -> float:
        """0.0 when off, 1.0 when on, and in between while the knob slides."""
        return self._knob_position

    def _set_knob_position(self, position: float) -> None:
        self._knob_position = float(position)
        self.update()

    def _move_knob(self, checked: bool) -> None:
        target = 1.0 if checked else 0.0
        self.knob_animation.stop()
        if not self.isVisible():
            self._set_knob_position(target)
            return
        self.knob_animation.setStartValue(self._knob_position)
        self.knob_animation.setEndValue(target)
        self.knob_animation.start()

    def _label_width(self) -> int:
        return self.fontMetrics().horizontalAdvance(self.text()) + self.LABEL_SPACING if self.text() else 0

    def sizeHint(self) -> QSize:
        height = max(self.TRACK_HEIGHT, self.fontMetrics().height()) + 2 * self.FOCUS_MARGIN
        return QSize(self._label_width() + self.TRACK_WIDTH + 2 * self.FOCUS_MARGIN, height)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.FontChange:
            self.updateGeometry()
        super().changeEvent(event)

    def track_rect(self) -> QRectF:
        return QRectF(
            self._label_width() + self.FOCUS_MARGIN, (self.height() - self.TRACK_HEIGHT) / 2,
            self.TRACK_WIDTH, self.TRACK_HEIGHT,
        )

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = self.track_rect()
        if self.text():
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.drawText(
                QRectF(0, 0, track.left() - self.LABEL_SPACING, self.height()),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text(),
            )
        if not self.isEnabled():
            painter.setOpacity(self.DISABLED_OPACITY)
        on_color, off_color = self.onColor, self.offColor
        position = self._knob_position
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor.fromRgbF(*(
            off + (on - off) * position for off, on in zip(off_color.getRgbF(), on_color.getRgbF())
        )))
        radius = track.height() / 2
        painter.drawRoundedRect(track, radius, radius)
        diameter = track.height() - 2 * self.KNOB_MARGIN
        travel = track.width() - 2 * self.KNOB_MARGIN - diameter
        painter.setBrush(self.knobColor)
        painter.drawEllipse(QRectF(
            track.left() + self.KNOB_MARGIN + travel * position, track.top() + self.KNOB_MARGIN, diameter, diameter,
        ))
        if self.hasFocus() and self.window().testAttribute(Qt.WidgetAttribute.WA_KeyboardFocusChange):
            ring = track.adjusted(-2, -2, 2, 2)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(on_color, 1.5))
            painter.drawRoundedRect(ring, ring.height() / 2, ring.height() / 2)
