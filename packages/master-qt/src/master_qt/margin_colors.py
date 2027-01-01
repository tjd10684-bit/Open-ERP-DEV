"""Company Settings: the shop-wide limits behind Quote Builder and Pricing colors."""

from __future__ import annotations

from decimal import Decimal

from PySide6.QtWidgets import (
    QDoubleSpinBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from quote_builder.margin import DEFAULT_LIMITS, MARGIN_FILLS, MarginLimits

from .widgets import hint, warning_label


class MarginColorsForm(QGroupBox):
    def __init__(self) -> None:
        super().__init__("Margin Colors")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 18, 12, 12)
        layout.addWidget(hint(
            "Margin is (price - build cost) / price. These limits set the colors in Quote Builder's "
            "Margin column and on the Crystal Ball Pricing tab for everyone using this database."
        ))
        fields = QGridLayout()
        self.red = self._percent(fields, 0, "Red below", DEFAULT_LIMITS.red_below)
        self.green = self._percent(fields, 1, "Green above", DEFAULT_LIMITS.green_above)
        fields.setColumnStretch(2, 1)
        defaults = QPushButton("Use Defaults")
        defaults.clicked.connect(lambda: self.set_limits(DEFAULT_LIMITS))
        fields.addWidget(defaults, 0, 3)
        layout.addLayout(fields)
        preview = QHBoxLayout()
        preview.addWidget(QLabel("Margin"))
        self.chips: list[QLabel] = []
        for band, _text in DEFAULT_LIMITS.key:
            chip = QLabel()
            chip.setStyleSheet(f"background: {MARGIN_FILLS[band]}; color: #111827; padding: 2px 8px;")
            self.chips.append(chip)
            preview.addWidget(chip)
        preview.addStretch(1)
        layout.addLayout(preview)
        self.problem = warning_label()
        layout.addWidget(self.problem)
        layout.addWidget(hint(
            "Open screens on this computer update when you save. Other computers use the new limits "
            "the next time they open a quote or a pricing analysis. The colors themselves don't change."
        ))
        self.preview()

    def _percent(self, grid: QGridLayout, row: int, label: str, value: Decimal) -> QDoubleSpinBox:
        grid.addWidget(QLabel(label), row, 0)
        box = QDoubleSpinBox()
        box.setAccessibleName(label)
        box.setRange(0, 100)
        box.setDecimals(2)
        box.setSuffix(" %")
        box.setValue(float(value * 100))
        box.valueChanged.connect(lambda _value: self.preview())
        grid.addWidget(box, row, 1)
        return box

    def limits(self) -> MarginLimits:
        limits = MarginLimits(*(Decimal(str(round(box.value(), 2))) / 100 for box in (self.red, self.green)))
        limits.validate()
        return limits

    def preview(self) -> None:
        """Show the key for valid limits; otherwise keep the last valid key and say what is wrong."""
        try:
            limits = self.limits()
        except ValueError as error:
            self.problem.setText(str(error))
            return
        self.problem.clear()
        for chip, (_band, text) in zip(self.chips, limits.key):
            chip.setText(text)

    def set_limits(self, limits: MarginLimits) -> None:
        self.red.setValue(float(limits.red_below * 100))
        self.green.setValue(float(limits.green_above * 100))
