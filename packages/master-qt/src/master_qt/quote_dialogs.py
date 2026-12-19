"""Workspace settings and read-only pricing details for Quote Builder."""

from math import isfinite

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QPlainTextEdit, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from part_builder.part_model import ASSEMBLY_PRICING_POLICIES
from quote_builder.quote_model import MARKUP_REFERENCE_PERCENTAGES, QuantityTier, Quote

from .editing import run_editor_request
from .requests import Request
from .widgets import RecordPicker, hint, tree


def rounding_increment(value: str | float) -> float:
    message = "Enter a finite rounding increment of at least $0.01."
    try:
        amount = float(value)
    except ValueError as error:
        raise ValueError(message) from error
    if not isfinite(amount) or amount < .01:
        raise ValueError(message)
    return amount


class QuoteSettingsDialog(QDialog):
    def __init__(self, parent: QWidget, client: ApiClient, increment: float, messages: tuple[str, ...]) -> None:
        super().__init__(parent)
        self.client = client
        self.increment = increment
        self.request: Request | None = None
        self.setWindowTitle("Quote Builder Settings")
        self.resize(570, 420)
        layout = QVBoxLayout(self)
        layout.addWidget(hint("These settings apply to the whole workspace. Saved quote lines keep their prices."))
        form = QFormLayout()
        self.rounding = QLineEdit(str(increment))
        form.addRow("Price Each rounding increment ($)", self.rounding)
        layout.addLayout(form)
        layout.addWidget(hint("Prices round up to the next multiple of this amount, for example 0.25 or 0.50."))
        layout.addWidget(hint("Quote closing messages: one per line. Each PDF uses one at random. Clear for none."))
        self.messages = QPlainTextEdit("\n".join(messages))
        self.messages.setAccessibleName("Quote closing messages")
        layout.addWidget(self.messages, 1)
        self.error = hint()
        self.error.setObjectName("warning")
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self) -> None:
        if self.request and self.request.running:
            return
        try:
            increment = rounding_increment(self.rounding.text())
        except ValueError as error:
            self.error.setText(str(error))
            self.rounding.setFocus()
            return
        messages = self.messages.toPlainText()

        def saved(_result: None) -> None:
            self.increment = increment
            QDialog.accept(self)

        self.error.clear()
        if self.request:
            self.request.deleteLater()
        self.request = run_editor_request(
            self, lambda: self.client.save_quote_settings(increment, messages), saved,
            lambda error: self.error.setText(str(error)),
        )

    def reject(self) -> None:
        if not self.request or not self.request.running:
            super().reject()


def choose_markup(parent: QWidget, quote: Quote, index: int, increment: float) -> float | None:
    tier = quote.quantity_tiers[index]
    rows = [
        {"id": str(markup), "markup": f"{markup:g}%", "price": f"${quote.price_for_markup(index, markup, increment):,.2f}"}
        for markup in MARKUP_REFERENCE_PERCENTAGES
    ]
    picker = RecordPicker(
        parent, rows, title="Markup Reference", columns=(("Markup", "markup"), ("Price Each", "price")),
        prompt=f"Quantity {tier.quantity}   |   Current markup {tier.markup_percent:g}%   |   Applies to this tier only.",
        action="Apply Markup",
    )
    picker.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
    picker.resize(520, 480)
    if tier.markup_percent in MARKUP_REFERENCE_PERCENTAGES:
        picker.table.selectRow(MARKUP_REFERENCE_PERCENTAGES.index(tier.markup_percent))
    selected = picker.selected_id if picker.exec() else None
    picker.deleteLater()
    return float(selected) if selected is not None else None


def show_assembly(parent: QWidget, quote: Quote, quantity: int, increment: float) -> None:
    dialog = QDialog(parent)
    dialog.setWindowTitle("Assembly Cost Breakdown")
    dialog.resize(900, 470)
    layout = QVBoxLayout(dialog)
    tier = QuantityTier(quantity, quote.markup_percent_for_quantity(quantity))
    policy = quote.assembly_pricing_policy
    layout.addWidget(hint(
        f"{quantity} assemblies | {ASSEMBLY_PRICING_POLICIES[policy]}. Contributions are per finished assembly. "
        "Only the final price is rounded. Expand a part to see its staged costs."
    ))
    comparison = "   |   ".join(
        f"{label}: ${quote.price_tier(tier, increment, policy=key):,.2f}"
        for key, label in ASSEMBLY_PRICING_POLICIES.items()
    )
    layout.addWidget(hint(comparison))
    view = tree((
        ("part", "Part / Revision / Cost detail", 370), ("units", "Per assembly", 110),
        ("required", "Required", 90), ("markup", "VA markup", 110), ("price", "Contribution", 140),
    ), flat=False)
    view.setSortingEnabled(False)
    layout.addWidget(view, 1)
    for cost, required, markup, contribution in quote.assembly_breakdown(tier):
        row = QTreeWidgetItem(view, [
            f"{cost.part_number} Rev {cost.revision}", str(cost.quantity_per_assembly), str(required),
            f"{markup:g}%", f"${contribution:,.4f}",
        ])
        QTreeWidgetItem(row, [f"Value add each: ${cost.value_add_cost:,.4f}"])
        QTreeWidgetItem(row, [f"Other charges each: ${cost.other_cost:,.4f}"])
        for service in cost.service_operations:
            minimum = "not applied" if policy == "commodity" else f"${service.min_charge:g}"
            QTreeWidgetItem(row, [
                f"{service.op_type}: min/job {minimum}, min/each ${service.min_cost:g}, markup x{service.markup:g}"
            ])
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()
    dialog.deleteLater()
