"""Reusable ISO date input with an integrated calendar popup."""

from __future__ import annotations

from PySide6.QtCore import QDate, QEvent, QPoint, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFont, QPalette, QTextCharFormat
from PySide6.QtWidgets import (
    QCalendarWidget, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLineEdit,
    QMessageBox, QPushButton, QToolButton, QVBoxLayout, QWidget,
)

import qtawesome

from .widgets import colors_for

ISO_DATE_FORMAT = "yyyy-MM-dd"


def parse_iso_date(value: str) -> QDate:
    """Parse YYYY-MM-DD or the Tk date picker's accepted slash/dot variants."""
    normalized = value.strip().replace("/", "-").replace(".", "-")
    return QDate.fromString(normalized, "yyyy-M-d")


class _CalendarPopup(QFrame):
    def __init__(self, owner: DateField, clearable: bool) -> None:
        super().__init__(owner, Qt.WindowType.Popup)
        self.owner = owner
        self.setObjectName("dateCalendarPopup")
        self.calendar = QCalendarWidget()
        self.calendar.setFirstDayOfWeek(Qt.DayOfWeek.Sunday)
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        self.calendar.setHorizontalHeaderFormat(QCalendarWidget.HorizontalHeaderFormat.ShortDayNames)
        self.calendar.setGridVisible(False)
        self.calendar.clicked.connect(self._select)
        self.calendar.activated.connect(self._select)

        footer = QHBoxLayout()
        today = QPushButton("Today")
        today.clicked.connect(lambda: self._select(QDate.currentDate()))
        footer.addWidget(today)
        footer.addStretch()
        if clearable:
            clear = QPushButton("Clear")
            clear.clicked.connect(self._clear)
            footer.addWidget(clear)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)
        layout.addWidget(self.calendar)
        layout.addLayout(footer)

    def apply_theme(self) -> None:
        colors = colors_for(self.owner)
        header = QTextCharFormat()
        header.setBackground(QColor(colors["heading"]))
        header.setForeground(QColor(colors["hint"]))
        self.calendar.setHeaderTextFormat(header)
        weekday = QTextCharFormat()
        weekday.setForeground(QColor(colors["fg"]))
        for day in range(1, 8):
            self.calendar.setWeekdayTextFormat(Qt.DayOfWeek(day), weekday)
        today = QTextCharFormat()
        today.setFontWeight(QFont.Weight.Bold)
        today.setForeground(QColor(colors["select_bg"]))
        self.calendar.setDateTextFormat(QDate.currentDate(), today)
        for name, glyph in (
            ("qt_calendar_prevmonth", "mdi6.chevron-left"),
            ("qt_calendar_nextmonth", "mdi6.chevron-right"),
        ):
            button = self.calendar.findChild(QToolButton, name)
            if button is not None:
                button.setIcon(qtawesome.icon(glyph, color=colors["fg"]))

    def _select(self, value: QDate) -> None:
        self.owner.setDate(value)
        self.close()
        self.owner.chosen.emit()

    def _clear(self) -> None:
        self.owner.clear()
        self.close()
        self.owner.chosen.emit()


class DateField(QLineEdit):
    """An editable ISO date field with an inline button and themed calendar popup.

    It remains a QLineEdit so existing text-based persistence and validation keep working.
    ``chosen`` fires when a date is picked or cleared in the calendar; typed dates finish with
    ``editingFinished`` as usual.
    """

    chosen = Signal()

    def __init__(
        self, value: str = "", *, clearable: bool = True, parent: QWidget | None = None,
    ) -> None:
        super().__init__(value, parent)
        self.clearable = clearable
        self._popup: _CalendarPopup | None = None
        self.setPlaceholderText("YYYY-MM-DD")
        self._calendar_action = QAction(self)
        self._calendar_action.setToolTip("Choose date (Alt+Down)")
        self._calendar_action.triggered.connect(self.open_calendar)
        self.addAction(self._calendar_action, QLineEdit.ActionPosition.TrailingPosition)
        self._refresh_calendar_icon()
        self.editingFinished.connect(self._normalize)

    def date(self) -> QDate:
        return parse_iso_date(self.text())

    def iso_text(self) -> str:
        parsed = self.date()
        return parsed.toString(ISO_DATE_FORMAT) if parsed.isValid() else self.text().strip()

    def setDate(self, value: QDate | None) -> None:
        self.setText(value.toString(ISO_DATE_FORMAT) if value is not None and value.isValid() else "")

    def open_calendar(self) -> None:
        popup = _CalendarPopup(self, self.clearable)
        popup.apply_theme()
        selected = self.date()
        popup.calendar.setSelectedDate(selected if selected.isValid() else QDate.currentDate())
        popup.adjustSize()
        screen = self.screen()
        available = screen.availableGeometry() if screen is not None else self.geometry()
        below = self.mapToGlobal(QPoint(0, self.height() + 2))
        y = below.y()
        if y + popup.height() > available.bottom() + 1:
            above = self.mapToGlobal(QPoint(0, -popup.height() - 2)).y()
            y = max(available.top(), above)
        right_limit = max(available.left(), available.right() - popup.width() + 1)
        x = min(max(below.x(), available.left()), right_limit)
        popup.move(x, y)
        self._popup = popup
        popup.destroyed.connect(lambda: setattr(self, "_popup", None))
        popup.show()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Down and event.modifiers() & Qt.KeyboardModifier.AltModifier:
            self.open_calendar()
            return
        steps = {
            Qt.Key.Key_Up: (1, 0), Qt.Key.Key_Down: (-1, 0),
            Qt.Key.Key_PageUp: (0, 1), Qt.Key.Key_PageDown: (0, -1),
        }
        if event.key() in steps:
            current = self.date()
            if current.isValid():
                days, months = steps[event.key()]
                self.setDate(current.addDays(days).addMonths(months))
            else:
                self.setDate(QDate.currentDate())
            return
        super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.PaletteChange:
            self._refresh_calendar_icon()
        super().changeEvent(event)

    def _refresh_calendar_icon(self) -> None:
        palette = self.palette()
        color = palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Text).name()
        disabled = palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text).name()
        self._calendar_action.setIcon(
            qtawesome.icon("mdi6.calendar-month-outline", color=color, color_disabled=disabled)
        )

    def _normalize(self) -> None:
        parsed = self.date()
        if parsed.isValid():
            value = parsed.toString(ISO_DATE_FORMAT)
            if self.text() != value:
                self.setText(value)


def date_input_dialog(
    parent: QWidget, title: str, initial: str = "", *, allow_blank: bool = False,
) -> str | None:
    """Ask for a date using the same editable field and calendar as the rest of the client."""
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    form = QFormLayout(dialog)
    field = DateField(initial, clearable=allow_blank)
    form.addRow("Date", field)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    result: str | None = None
    while True:
        if not dialog.exec():
            break
        value = field.text().strip()
        parsed = parse_iso_date(value)
        if not value and allow_blank:
            result = ""
            break
        if parsed.isValid():
            result = parsed.toString(ISO_DATE_FORMAT)
            break
        QMessageBox.warning(dialog, title, "Enter a valid date in YYYY-MM-DD format.")
        field.setFocus()
    dialog.deleteLater()
    return result
