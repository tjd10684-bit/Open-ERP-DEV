"""Database > Margin Colors (administrators): the shop-wide limits behind Quote Builder and Pricing colors."""

from __future__ import annotations

from decimal import Decimal

from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QDoubleSpinBox, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from quote_builder.margin import DEFAULT_LIMITS, MARGIN_FILLS, MarginLimits

from .requests import RequestOwner
from .widgets import hint, warning_label

TITLE = "Margin Colors"


class MarginColorsDialog(RequestOwner, QDialog):
    def __init__(self, parent: QWidget, client: ApiClient, limits: MarginLimits) -> None:
        super().__init__(parent)
        self.client = client
        self.saved: MarginLimits | None = None
        self.setWindowTitle(TITLE)
        layout = QVBoxLayout(self)
        layout.addWidget(hint(
            "Margin is (price - build cost) / price. These limits set the colors in Quote Builder's "
            "Margin column and on the Crystal Ball Pricing tab for everyone using this database."
        ))
        fields = QGridLayout()
        self.red = self._percent(fields, 0, "Red below", limits.red_below)
        self.green = self._percent(fields, 1, "Green above", limits.green_above)
        fields.setColumnStretch(2, 1)
        layout.addLayout(fields)
        preview = QHBoxLayout()
        preview.addWidget(QLabel("Margin"))
        self.chips: list[QLabel] = []
        for band, _text in limits.key:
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
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        defaults = buttons.addButton("Use Defaults", QDialogButtonBox.ButtonRole.ResetRole)
        defaults.clicked.connect(self.use_defaults)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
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

    def use_defaults(self) -> None:
        self.red.setValue(float(DEFAULT_LIMITS.red_below * 100))
        self.green.setValue(float(DEFAULT_LIMITS.green_above * 100))

    def accept(self) -> None:
        if self.busy:
            return
        try:
            limits = self.limits()
        except ValueError as error:
            self.problem.setText(str(error))
            return

        def saved(_result: None) -> None:
            self.saved = limits
            QDialog.accept(self)

        self.launch(lambda: self.client.save_margin_limits(limits), saved,
                    lambda error: self.problem.setText(f"Could not save the margin limits:\n{error}"), freeze=True)

    def reject(self) -> None:
        if not self.busy:
            super().reject()
