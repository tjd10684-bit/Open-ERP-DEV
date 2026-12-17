"""Read-only Qt Quote Builder using saved quotes and existing pricing rules."""

from dataclasses import dataclass
from decimal import Decimal
from math import isfinite

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QSpinBox,
    QSizePolicy, QSplitter, QTableWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from quote_builder.margin import margin, margin_text
from quote_builder.quote_model import QUANTITY_PRESETS, Quote

from .requests import Request
from .widgets import RecordPicker, table


@dataclass
class QuoteDetails:
    quote: Quote
    salesperson: str
    tiers: list[list[str]]
    lines: list[list[str]]


def read_quote(client: ApiClient, entity_id: str) -> QuoteDetails:
    quote = client.quote(entity_id)
    if quote is None:
        raise ValueError("This quote no longer exists. Open the quote list again.")
    if quote.date_requested and not QDate.fromString(quote.date_requested, "yyyy-MM-dd").isValid():
        raise ValueError("This quote has an invalid requested date.")
    increment = client.quote_settings()["rounding_increment"]
    if not isfinite(increment) or increment <= 0:
        raise ValueError("The quote rounding increment must be finite and greater than zero.")
    salesperson = ""
    if quote.salesperson_id:
        employees = client.employee_choices(include_inactive=True)
        employee = next((employee for employee in employees if employee.entity_id == quote.salesperson_id), None)
        salesperson = employee.name if employee is not None else f"Unknown employee ({quote.salesperson_id})"
    tiers = []
    for tier in quote.quantity_tiers:
        price = quote.price_tier(tier, increment)
        value = margin(Decimal(str(price)), quote.tier_cost(tier))
        tiers.append([str(tier.quantity), f"{tier.markup_percent:g}", f"{price:.2f}", margin_text(value)])
    lines = [[
        line.part_number, line.revision, str(line.quantity), f"{line.price_each:.2f}",
        f"{line.extended_price:.2f}",
        "No Quote" if line.is_no_quote else "Override" if line.price_overridden else "Calculated",
        line.no_quote_reason,
    ] for line in quote.line_items]
    return QuoteDetails(quote, salesperson, tiers, lines)


class QuoteBuilderPage(QScrollArea):
    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.request: Request | None = None
        self.quote: Quote | None = None
        self.picker: RecordPicker | None = None
        self.actions: dict[str, QPushButton] = {}
        self.fields: dict[str, QLineEdit] = {}
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)
        toolbar = QHBoxLayout()
        for name in ("New Quote", "Open...", "Save", "Settings...", "Follow-up..."):
            toolbar.addWidget(self.unavailable_button(name))
        toolbar.addStretch()
        self.actions["Open..."].setEnabled(client is not None)
        self.actions["Open..."].clicked.connect(self.open_quotes)
        layout.addLayout(toolbar)
        self.notice = self.hint(
            "Read-only API connection. Open a saved quote. Saving and editing are disabled."
            if client is not None else "No workspace connected. Quote Builder layout only."
        )
        layout.addWidget(self.notice)

        header = QGroupBox("Customer / Quote Info")
        grid = QGridLayout(header)
        grid.setContentsMargins(12, 18, 12, 12)
        grid.setHorizontalSpacing(12)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        for name, key, row, column in (
            ("Customer", "customer", 0, 0), ("Cust Code", "customer_code", 0, 2),
            ("Quote #", "quote_number", 1, 0), ("Requested By", "requested_by", 2, 0),
            ("Salesperson", "salesperson", 3, 0), ("Lead Time (weeks)", "lead_time", 3, 2),
        ):
            grid.addWidget(QLabel(name), row, column)
            grid.addWidget(self.field(key, name), row, column + 1)
        self.requested_date = QDateEdit()
        self.requested_date.setCalendarPopup(True)
        self.requested_date.setDisplayFormat("yyyy-MM-dd")
        self.requested_date.setSpecialValueText("Not specified")
        self.requested_date.setDate(self.requested_date.minimumDate())
        self.requested_date.setEnabled(False)
        self.requested_date.setAccessibleName("Date requested")
        grid.addWidget(QLabel("Date Req'd"), 1, 2)
        grid.addWidget(self.requested_date, 1, 3)
        grid.addWidget(self.hint("Default for new quotes: two business days from today."), 2, 2, 1, 2)
        grid.addWidget(self.unavailable_button("Employee Registry..."), 4, 1, 1, 3,
                       Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(header)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        part = QGroupBox("Part Build")
        part_layout = QVBoxLayout(part)
        part_layout.setContentsMargins(12, 18, 12, 12)
        part_layout.addWidget(self.unavailable_button("Load Part Build..."))
        self.part_source = self.hint("No quote loaded.")
        part_layout.addWidget(self.part_source)
        part_fields = QFormLayout()
        part_fields.addRow("Part #", self.field("part_number", "Part number"))
        part_fields.addRow("Revision", self.field("revision", "Revision"))
        part_layout.addLayout(part_fields)
        self.value_add = QLabel("Value Add Cost: --")
        self.other_cost = self.hint("Other Charges: --")
        self.build_cost = self.hint("Total Build Cost: --")
        for widget in (self.value_add, self.other_cost, self.build_cost):
            widget.setWordWrap(True)
            part_layout.addWidget(widget)
        part_layout.addWidget(self.unavailable_button("Quote History..."))
        part_layout.addWidget(self.unavailable_button("Assembly Breakdown..."))
        part_layout.addStretch()
        self.splitter.addWidget(part)

        pricing = QGroupBox("Quantity & Pricing")
        pricing_layout = QVBoxLayout(pricing)
        pricing_layout.setContentsMargins(12, 18, 12, 12)
        self.pricing = table(["Quantity", "Markup %", "Price Each", "Margin"])
        pricing_layout.addWidget(self.pricing)
        pricing_layout.addLayout(self.button_grid(("Add Tier...", "Edit Tier...", "Remove Tier", "Markup Reference...")))
        preset = QHBoxLayout()
        preset.addWidget(self.hint("Quantity / markup preset:"))
        self.preset = QComboBox()
        self.preset.addItems(list(QUANTITY_PRESETS))
        self.preset.setCurrentText("Standard")
        self.preset.setEnabled(False)
        preset.addWidget(self.preset)
        pricing_layout.addLayout(preset)
        pricing_layout.addWidget(self.unavailable_button("Apply Preset"))
        preview = QFormLayout()
        self.quantity = QSpinBox()
        self.quantity.setRange(1, 1_000_000)
        self.quantity.setEnabled(False)
        preview.addRow("Quantity", self.quantity)
        pricing_layout.addLayout(preview)
        pricing_layout.addWidget(self.hint("Quantity preview is not migrated yet."))
        pricing_layout.addWidget(self.unavailable_button("Add to Quote"))
        self.splitter.addWidget(pricing)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 2)
        layout.addWidget(self.splitter)

        lines = QGroupBox("Quote Lines")
        lines_layout = QVBoxLayout(lines)
        lines_layout.setContentsMargins(12, 18, 12, 12)
        self.lines = table(["Part #", "Revision", "Qty", "Price Each", "Ext Price", "Pricing", "No Quote Reason"],
                           multiple=True)
        lines_layout.addWidget(self.lines)
        lines_layout.addLayout(self.button_grid((
            "Remove Line", "Override Price...", "Restore Calculated", "Sort Lines", "Generate Quote",
        )))
        layout.addWidget(lines)
        self.setWidget(body)

    def resizeEvent(self, event) -> None:
        self.splitter.setOrientation(
            Qt.Orientation.Vertical if event.size().width() < 850 else Qt.Orientation.Horizontal
        )
        super().resizeEvent(event)

    @staticmethod
    def hint(text: str) -> QLabel:
        widget = QLabel(text)
        widget.setObjectName("hint")
        widget.setWordWrap(True)
        return widget

    def field(self, key: str, name: str) -> QLineEdit:
        field = QLineEdit()
        field.setAccessibleName(name)
        field.setReadOnly(True)
        field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field.setEnabled(self.client is not None)
        self.fields[key] = field
        return field

    def unavailable_button(self, name: str) -> QPushButton:
        button = QPushButton(name)
        button.setEnabled(False)
        button.setToolTip("Not yet migrated. This screen is read-only.")
        self.actions[name] = button
        return button

    def button_grid(self, names: tuple[str, ...]) -> QGridLayout:
        grid = QGridLayout()
        for index, name in enumerate(names):
            grid.addWidget(self.unavailable_button(name), index // 2, index % 2)
        return grid

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def open_quotes(self) -> None:
        if self.client is None or self.busy:
            return
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading saved quotes...")
        self.request = Request(self, self.client.quote_summaries, self.show_picker, self.failed)

    def show_picker(self, summaries: list[dict[str, str]]) -> None:
        self.actions["Open..."].setEnabled(True)
        self.notice.setText("Read-only API connection. Saving is disabled.")
        self.picker = RecordPicker(self, summaries, title="Open Quote", columns=(
            ("Quote #", "quote_number"), ("Customer", "customer"), ("Part #", "part_number"),
            ("Revision", "revision"), ("Updated", "updated_at"),
        ))
        if self.picker.exec() == QDialog.DialogCode.Accepted and self.picker.selected_id is not None:
            self.load_quote(self.picker.selected_id)

    def load_quote(self, entity_id: str) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading quote and saved pricing...")
        self.request = Request(self, lambda: read_quote(client, entity_id), self.show_quote, self.failed)

    def failed(self, error: Exception) -> None:
        self.actions["Open..."].setEnabled(self.client is not None)
        self.notice.setText(f"Could not load Quote Builder data: {error}")

    def show_quote(self, details: QuoteDetails) -> None:
        quote = details.quote
        self.quote = quote
        for key, value in (
            ("customer", quote.customer), ("customer_code", quote.customer_code),
            ("quote_number", quote.quote_number), ("requested_by", quote.requested_by),
            ("salesperson", details.salesperson), ("lead_time", str(quote.lead_time_weeks)),
            ("part_number", quote.part_number), ("revision", quote.revision),
        ):
            self.fields[key].setText(value)
        self.requested_date.setDate(QDate.fromString(quote.date_requested, "yyyy-MM-dd")
                                   if quote.date_requested else self.requested_date.minimumDate())
        self.part_source.setText(quote.part_build_path or (
            f"Part build ID {quote.part_build_id[:8]}" if quote.part_build_id else "No part build linked."
        ))
        if quote.value_add_cost_snapshot is None and (quote.part_build_id or quote.part_build_path):
            self.value_add.setText(f"Legacy Cost Snapshot (treated as Value Add): ${quote.pricing_value_add_cost:.2f}")
            self.other_cost.setText("Other Charges: unavailable in this legacy quote")
        else:
            self.value_add.setText(f"Value Add Cost: ${quote.pricing_value_add_cost:.2f}")
            self.other_cost.setText(f"Other Charges: ${quote.pricing_non_value_add_cost:.2f}")
        self.build_cost.setText(f"Total Build Cost: ${quote.pricing_value_add_cost + quote.pricing_non_value_add_cost:.2f}")
        for widget, rows in ((self.pricing, details.tiers), (self.lines, details.lines)):
            widget.setRowCount(len(rows))
            for row_index, row in enumerate(rows):
                for column, value in enumerate(row):
                    widget.setItem(row_index, column, QTableWidgetItem(value))
        self.notice.setText(f"Quote {quote.quote_number} | Read-only API data. Saving is disabled.")
        self.actions["Open..."].setEnabled(True)
