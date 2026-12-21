"""Time Tracker widgets: the Sunday-first month grid with weekly totals and the 12-hour time picker."""

from __future__ import annotations

import calendar
from datetime import date, timedelta

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeyEvent, QMouseEvent, QPainter, QPaintEvent, QWheelEvent
from PySide6.QtWidgets import QComboBox, QGridLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QWidget

from time_tracker.persistence import hours_text, parse_timestamp, week_number

from .charts import pen, text
from .widgets import colors_for

HEADINGS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Week total")
HEADER_HEIGHT = 26


def week_text(day: date, shown_year: int) -> str:
    year, number = week_number(day)
    return f"Week {number}" + (f" ({year})" if year != shown_year else "")


class MonthGrid(QWidget):
    """Tk's canvas calendar: day cells with worked hours and a Sunday-Saturday week total column."""

    day_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(190)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Work calendar")
        self.month = date.today().replace(day=1)
        self.selected = date.today()
        self.totals: dict[date, int] = {}
        self.weeks = self._weeks()

    def _weeks(self) -> list[list[date]]:
        return calendar.Calendar(firstweekday=6).monthdatescalendar(self.month.year, self.month.month)

    def show_month(self, month: date, selected: date, totals: dict[date, int]) -> None:
        self.month, self.selected, self.totals = month, selected, totals
        self.weeks = self._weeks()
        self.setAccessibleDescription(f"Selected {selected:%A, %B %d, %Y}")
        self.update()

    def week_labels(self) -> list[str]:
        return [week_text(week[0], self.month.year) for week in self.weeks]

    def week_totals(self) -> list[str]:
        return [hours_text(sum(self.totals.get(day, 0) for day in week)) for week in self.weeks]

    def _cell_size(self) -> tuple[float, float]:
        return self.width() / 8, max(1.0, (self.height() - HEADER_HEIGHT) / len(self.weeks))

    def day_rect(self, day: date) -> QRectF | None:
        width, height = self._cell_size()
        for row, week in enumerate(self.weeks):
            if day in week:
                return QRectF(week.index(day) * width, HEADER_HEIGHT + row * height, width, height)
        return None

    def day_at(self, point: QPointF) -> date | None:
        if point.y() < HEADER_HEIGHT:
            return None
        width, height = self._cell_size()
        column, row = int(point.x() / max(1.0, width)), int((point.y() - HEADER_HEIGHT) / height)
        if 0 <= column < 7 and 0 <= row < len(self.weeks):
            return self.weeks[row][column]
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        day = self.day_at(event.position())
        if day is not None and event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            self.day_requested.emit(day)
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        days = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1, Qt.Key.Key_Up: -7, Qt.Key.Key_Down: 7}.get(event.key())
        months = {Qt.Key.Key_PageUp: -1, Qt.Key.Key_PageDown: 1}.get(event.key())
        try:
            if days is not None:
                self.day_requested.emit(self.selected + timedelta(days=days))
            elif months is not None:
                index = self.selected.year * 12 + self.selected.month - 1 + months
                year, month = divmod(index, 12)
                last = calendar.monthrange(year, month + 1)[1]
                self.day_requested.emit(date(year, month + 1, min(self.selected.day, last)))
            else:
                super().keyPressEvent(event)
        except (OverflowError, ValueError):
            pass  # Ran off the supported calendar range.

    def paintEvent(self, _event: QPaintEvent) -> None:
        colors = colors_for(self)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(colors["field"]))
        width, height = self._cell_size()
        for column, name in enumerate(HEADINGS):
            text(painter, (column + .5) * width, HEADER_HEIGHT / 2, name, colors["fg"])
        today = date.today()
        # Hours share the day number's line when a row is too short to stack them.
        stacked = height >= 2 * self.fontMetrics().height() + 8
        for row, week in enumerate(self.weeks):
            y = HEADER_HEIGHT + row * height
            for column, day in enumerate(week):
                x = column * width
                selected = day == self.selected
                rect = QRectF(x, y, width, height)
                painter.fillRect(rect, QColor(colors["select_bg"] if selected else colors["field"]))
                painter.setPen(pen(colors["border"]))
                painter.drawRect(rect)
                foreground = colors["select_fg"] if selected else (
                    colors["fg"] if day.month == self.month.month else colors["hint"])
                text(painter, x + 7, y + 4, f"{day.day} *" if day == today else str(day.day), foreground,
                     "nw", bold=day == today)
                if self.totals.get(day):
                    hours = hours_text(self.totals[day])
                    if stacked:
                        text(painter, x + 7, y + height - 6, hours, foreground, "sw")
                    else:
                        text(painter, x + width - 7, y + 4, hours, foreground, "ne")
                if selected and self.hasFocus():
                    painter.setPen(pen(colors["select_fg"], 1, (3, 2)))
                    painter.drawRect(rect.adjusted(3, 3, -3, -3))
            rect = QRectF(7 * width, y, width, height)
            painter.setPen(pen(colors["border"]))
            painter.drawRect(rect)
            middle = y + height / 2
            text(painter, rect.center().x(), middle - 1, week_text(week[0], self.month.year), colors["hint"], "s")
            text(painter, rect.center().x(), middle + 1, hours_text(sum(self.totals.get(d, 0) for d in week)),
                 colors["fg"], "n")
        painter.end()


class _StepField(QLineEdit):
    step_requested = Signal(int)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.step_requested.emit(1 if event.key() == Qt.Key.Key_Up else -1)
        else:
            super().keyPressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        # Only a focused field reacts, so scrolling the page never changes a time by accident.
        if self.hasFocus() and event.angleDelta().y():
            self.step_requested.emit(1 if event.angleDelta().y() > 0 else -1)
            event.accept()
        else:
            event.ignore()


class _PeriodBox(QComboBox):
    def wheelEvent(self, event: QWheelEvent) -> None:
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class TimePicker(QWidget):
    """Large hour, minute and AM/PM columns with step buttons, like Tk's Clock-style entry."""

    changed = Signal()

    def __init__(
        self, hour: str = "09", minute: str = "00", period: str = "AM", parent: QWidget | None = None,
        *, label: str = "Time",
    ) -> None:
        super().__init__(parent)
        self.hour = _StepField(hour)
        self.minute = _StepField(minute)
        self.period = _PeriodBox()
        self.period.addItems(("AM", "PM"))
        self.period.setCurrentText(period)
        self.period.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.up_buttons: dict[str, QPushButton] = {}
        self.down_buttons: dict[str, QPushButton] = {}
        big = QFont(self.font())
        big.setPointSize(28)
        big.setBold(True)
        medium = QFont(big)
        medium.setPointSize(22)
        width = QFontMetrics(big).horizontalAdvance("00") + 34
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setVerticalSpacing(6)
        for column, (key, control) in enumerate((("hour", self.hour), ("minute", self.minute),
                                                 ("period", self.period))):
            layout.setColumnStretch(column * 2, 1)
            control.setFont(medium if key == "period" else big)
            control.setAccessibleName(f"{label} {key}")
            if key == "period":
                control.setMinimumWidth(width + 24)
                control.currentTextChanged.connect(lambda *_: self.changed.emit())
            else:
                control.setFixedWidth(width)
                control.setAlignment(Qt.AlignmentFlag.AlignCenter)
                control.textChanged.connect(lambda *_: self.changed.emit())
                control.editingFinished.connect(lambda k=key: self.normalize(k))
                control.step_requested.connect(lambda direction, k=key: self.step(k, direction))
            for row, (symbol, direction, buttons) in ((0, ("▲", 1, self.up_buttons)),
                                                      (2, ("▼", -1, self.down_buttons))):
                button = QPushButton(symbol)
                button.setAccessibleName(f"{label} {key} {'up' if direction > 0 else 'down'}")
                button.clicked.connect(lambda _checked=False, k=key, d=direction: self.step(k, d))
                buttons[key] = button
                layout.addWidget(button, row, column * 2)
            layout.addWidget(control, 1, column * 2, Qt.AlignmentFlag.AlignHCenter)
            if column < 2:
                separator = QLabel(":" if column == 0 else " ")
                separator.setFont(medium)
                layout.addWidget(separator, 1, column * 2 + 1)

    def normalize(self, key: str) -> None:
        field = self.hour if key == "hour" else self.minute
        value = field.text()
        if len(value) <= 2 and value.isascii() and value.isdigit():
            number = int(value)
            if (key == "hour" and 1 <= number <= 12) or (key == "minute" and 0 <= number <= 59):
                field.setText(f"{number:02d}")

    def step(self, key: str, direction: int) -> None:
        try:
            self.time_text()
        except ValueError as error:
            QMessageBox.warning(self, "Time", str(error))
            return
        if key == "period":
            self.period.setCurrentText("PM" if self.period.currentText() == "AM" else "AM")
            return
        field = self.hour if key == "hour" else self.minute
        minimum, span = (1, 12) if key == "hour" else (0, 60)
        field.setText(f"{(int(field.text()) - minimum + direction) % span + minimum:02d}")

    def time_text(self) -> str:
        hour, minute, period = self.hour.text(), self.minute.text(), self.period.currentText()
        if not (hour.isascii() and hour.isdigit() and minute.isascii() and minute.isdigit()
                and len(hour) <= 2 and len(minute) <= 2
                and 1 <= int(hour) <= 12 and 0 <= int(minute) <= 59 and period in ("AM", "PM")):
            raise ValueError("Enter hour 1-12, minute 00-59, and AM or PM.")
        return f"{int(hour) % 12 + (12 if period == 'PM' else 0):02d}:{int(minute):02d}"

    def set_time(self, timestamp: str) -> None:
        value = parse_timestamp(timestamp)
        self.hour.setText(f"{value.hour % 12 or 12:02d}")
        self.minute.setText(f"{value.minute:02d}")
        self.period.setCurrentText("AM" if value.hour < 12 else "PM")

    def snapshot(self) -> dict[str, str]:
        return {"hour": self.hour.text(), "minute": self.minute.text(), "period": self.period.currentText()}

    def restore(self, values: dict[str, str]) -> None:
        self.hour.setText(values["hour"])
        self.minute.setText(values["minute"])
        self.period.setCurrentText(values["period"])
