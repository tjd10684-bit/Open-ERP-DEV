"""Drawing entry, numeric review and manual limits for the characteristic editor."""

from decimal import Decimal
import math

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QComboBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QWidget

from inspection_front_end.modules.drawing_callouts import parse_callout
from inspection_front_end.modules.excel_storage import ATTRIBUTE_MEASUREMENT_TYPES, Characteristic
from inspection_front_end.modules.lookup_lists import UNIT_OPTIONS

from .formatting import parse_number
from .symbol_picker import SymbolButton
from .toggle_switch import ToggleSwitch
from .widgets import hint


class ToleranceBand(QWidget):
    """Show the acceptable interval and the nominal tick, including offset fits."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(13)
        self.setAccessibleName("Tolerance band with nominal marker")
        self.setToolTip("Green: acceptable range. The vertical line marks nominal.")
        self.limits = (0.0, 0.0, 0.0)

    def paintEvent(self, event) -> None:
        lower, nominal, upper = self.limits
        left, right = min(lower, nominal), max(upper, nominal)

        def x(value):
            if left == right:
                return self.width() // 2
            return round(self.width() * (.18 + .64 * (value - left) / (right - left)))

        painter = QPainter(self)
        painter.fillRect(0, 3, self.width(), 7, QColor("#bc6060"))
        painter.fillRect(x(lower), 3, max(1, x(upper) - x(lower)), 7, QColor("#339771"))
        painter.fillRect(x(nominal) - 1, 0, 2, self.height(), self.palette().windowText())
        painter.end()


class DimensionEditor(QGroupBox):
    def __init__(self, characteristic: Characteristic) -> None:
        super().__init__("Measurement")
        grid = QGridLayout(self)
        grid.setVerticalSpacing(4)
        self.callout = QLineEdit()
        self.callout.setAccessibleName("Drawing Callout")
        self.callout.setPlaceholderText("1.250 ±.005   ·   1.205 +.005/-.000   ·   Ø60 mm H7")
        self.callout.setToolTip(
            "ISO fits above 0 through 500 mm: H, h, JS or js grades 6–9, plus G7 and g6.\n"
            "Uppercase is a hole; lowercase is a shaft. Check the limits before saving."
        )
        self.callout.setClearButtonEnabled(True)
        self.symbols = SymbolButton(self.callout)
        row = QHBoxLayout()
        row.addWidget(self.callout, 1)
        row.addWidget(self.symbols)
        grid.addWidget(QLabel("Drawing Callout"), 0, 0, 1, 4)
        grid.addLayout(row, 1, 0, 1, 4)
        self.status = hint()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.manual = ToggleSwitch("Manual limits")
        grid.addWidget(self.status, 2, 0, 1, 3)
        grid.addWidget(self.manual, 2, 3)
        self.fields = {}
        self.labels = []
        for index, (key, name) in enumerate((
            ("nominal", "Nominal"), ("plus_tolerance", "+ Tolerance"), ("minus_tolerance", "− Tolerance"),
        )):
            field = QLineEdit()
            field.setAccessibleName(name)
            self.fields[key] = field
            self.labels.append(QLabel(name))
            grid.addWidget(self.labels[-1], 3, index)
            grid.addWidget(field, 4, index)
            grid.setColumnStretch(index, 1)
        self.units = QComboBox()
        self.units.setAccessibleName("Units")
        self.units.setEditable(True)
        self.units.addItems(UNIT_OPTIONS)
        grid.addWidget(QLabel("Units"), 3, 3)
        grid.addWidget(self.units, 4, 3)
        self.limits = QLabel()
        self.limits.setTextFormat(Qt.TextFormat.PlainText)
        self.limits.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.limits.setWordWrap(True)
        self.band = ToleranceBand()
        grid.addWidget(self.limits, 5, 0, 1, 4)
        grid.addWidget(self.band, 6, 0, 1, 4)
        self.callout.textChanged.connect(self._interpret)
        self.manual.toggled.connect(self._manual_changed)
        for field in self.fields.values():
            field.textChanged.connect(self._preview)
        self.units.currentTextChanged.connect(self._units_changed)
        self.restore(characteristic, characteristic.drawing_callout, characteristic.manual_limits)

    def _units_changed(self, units: str) -> None:
        if self.units.isEnabled():
            self.preferred_units = units
        self._preview()

    def restore(self, characteristic: Characteristic, text: str, manual: bool) -> None:
        self.original = characteristic
        self.offset = False
        self.problem = ""
        self.preferred_units = characteristic.units
        self.saved_numbers = tuple("" if n is None else str(n) for n in (
            characteristic.nominal, characteristic.plus_tolerance, characteristic.minus_tolerance,
        ))
        self.blank_numbers = ("", "", "") if characteristic.drawing_callout else self.saved_numbers
        self.was_blank = False
        self.units.setCurrentText(characteristic.units)
        with QSignalBlocker(self.callout):
            self.callout.setText(text)
        self._interpret()
        self.manual.setChecked(manual and bool(self.problem))

    def _interpret(self) -> None:
        text = self.callout.text().strip()
        if self.was_blank:
            self.blank_numbers = tuple(field.text() for field in self.fields.values())
        self.was_blank = not text
        saved = bool(text) and text == self.original.drawing_callout
        self.problem = ""
        self.offset = False
        with QSignalBlocker(self.manual):
            self.manual.setChecked(False)
        self.units.setEnabled(True)
        self.units.setCurrentText(self.preferred_units)
        numbers = ("", "", "")
        if not text:
            numbers = self.blank_numbers
            self.status.setText("Enter a callout or fill in the numbers below.")
        elif saved:
            # Never recalculate approved workbook values just because a reference was updated.
            numbers = self.saved_numbers
            if not self.original.manual_limits:
                try:
                    explicit_units = parse_callout(text).units
                except ValueError:
                    # Historical notation may not be understood by this version.
                    explicit_units = self.original.units
                if explicit_units:
                    self.units.setEnabled(False)
                    self.units.setCurrentText(self.original.units)
            self.offset = not self.original.manual_limits and any((n or 0) < 0 for n in (
                self.original.plus_tolerance, self.original.minus_tolerance,
            ))
            if self.offset and self.original.minus_tolerance is not None:
                numbers = (*numbers[:2], str(-self.original.minus_tolerance))
            self.status.setText("Saved limits · edit the callout to recalculate.")
            if self.original.manual_limits:
                self.problem = "Reference only · limits entered manually."
        else:
            try:
                result = parse_callout(text)
            except ValueError as error:
                self.problem = str(error)
            else:
                self.offset = result.plus < 0 or result.minus < 0
                minus = -result.minus if self.offset else result.minus
                numbers = tuple(format(n, ".3f" if result.units == "mm" and n == round(n, 3) else "f")
                                for n in (result.nominal, result.plus, minus))
                self.status.setText(result.kind)
                if result.units:
                    self.units.setEnabled(False)
                    self.units.setCurrentText(result.units)
        names = ("Upper deviation", "Lower deviation") if self.offset else ("+ Tolerance", "− Tolerance")
        for label, key, name in zip(self.labels[1:], ("plus_tolerance", "minus_tolerance"), names):
            label.setText(name)
            self.fields[key].setAccessibleName(name)
        self.manual.setVisible(bool(self.problem))
        if saved and self.original.manual_limits:
            self.manual.setChecked(True)
        for field, number in zip(self.fields.values(), numbers):
            with QSignalBlocker(field):
                field.setText(number)
        self._manual_changed()

    def _manual_changed(self) -> None:
        if self.problem:
            self.status.setText("Reference only · enter and verify limits manually."
                                if self.manual.isChecked() else self.problem)
        for field in self.fields.values():
            field.setReadOnly(bool(self.callout.text().strip()) and not self.manual.isChecked())
        self._preview()

    def values(self, kind: str) -> tuple[float | None, float | None, float | None]:
        if self.problem and not self.manual.isChecked():
            raise ValueError(self.problem)
        nominal, plus, minus = (
            parse_number(field.text(), field.accessibleName(), blank=None, negative=True)
            for field in self.fields.values()
        )
        if kind not in ATTRIBUTE_MEASUREMENT_TYPES and None in (nominal, plus, minus):
            raise ValueError("Enter nominal and both tolerances, including any zero amounts.")
        if self.offset and minus is not None:
            minus = -minus
        elif (plus or 0) < 0 or (minus or 0) < 0:
            raise ValueError("Enter tolerances as positive amounts.")
        if nominal is not None and plus is not None and minus is not None:
            lower, upper = nominal - minus, nominal + plus
            if not math.isfinite(upper - lower) or lower > upper:
                raise ValueError("Invalid measurement limits.")
        return nominal, plus, minus

    def _preview(self) -> None:
        try:
            nominal, plus, minus = self.values("direct")
        except ValueError:
            self.limits.clear()
            self.band.hide()
            return
        assert nominal is not None and plus is not None and minus is not None
        self.band.limits = nominal - minus, nominal, nominal + plus
        self.band.show()
        self.band.update()
        n, p, m = (Decimal(str(value)) for value in (nominal, plus, minus))
        digits = max(3, min(6, max(-v.as_tuple().exponent for v in (n, p, m))))
        self.limits.setText(
            f"Lower: {n - m:.{digits}f}      Upper: {n + p:.{digits}f}      "
            f"Total: {p + m:.{digits}f} {self.units.currentText()}"
        )
