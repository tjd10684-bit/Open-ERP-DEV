"""Qt Quote Builder using the connected workspace and frozen pricing snapshots."""

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from math import isfinite

from PySide6.QtCore import QDate, QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QContextMenuEvent, QFocusEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QCompleter, QDialog, QFormLayout, QFrame, QGridLayout, QGroupBox,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QSpinBox,
    QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)
import qtawesome

from customer_registry.customer_model import Customer
from customer_registry.folders import ensure_quotes_folder
from erp_api.client import ApiClient, RemoteOperationRates
from master_front_end.access import ADMIN_PERMISSION, FULL_ACCESS, Access
from part_builder.part_model import ASSEMBLY_PRICING_POLICIES, PartBuild
from qms_common.inflation import UPDATE_LABEL
from qms_common.database import DatabaseError
from qms_common.number_input import positive_whole_number
from quote_builder.followup import OPEN, STATUSES, FollowUp, default_follow_up_date
from quote_builder.margin import MARGIN_FILLS, MarginLimits, margin, margin_band, margin_text
from quote_builder.quote_model import QUANTITY_PRESETS, QuantityTier, Quote
from quote_builder.report_generator import default_report_filename, generate_report

from .editing import BuilderPage, RefreshCombo, add_buttons, edit_fields
from .cpi import update_cpi
from .date_field import DateField, ISO_DATE_FORMAT
from .generated_files import complete_generated_files, confirm_generated_replacement, generated_destination
from .part_search import PartCompleter, load_active_part, pick_active_part
from .quote_dialogs import QuoteSettingsDialog, choose_markup, rounding_increment, show_assembly
from .quote_history import QuoteHistoryDialog
from .requests import api_context
from .widgets import RecordPicker, hint, table


@dataclass
class QuoteDetails:
    quote: Quote
    salesperson: str
    increment: float
    limits: MarginLimits
    customers: list[dict[str, str]]


def read_quote(client: ApiClient, entity_id: str | None = None) -> QuoteDetails:
    settings = client.quote_settings()
    if entity_id is None:
        quote = Quote(salesperson_id=settings["default_salesperson_id"])
    else:
        quote = client.quote(entity_id)
        if quote is None:
            raise ValueError("This quote no longer exists. Open the quote list again.")
    if quote.date_requested and not QDate.fromString(quote.date_requested, "yyyy-MM-dd").isValid():
        raise ValueError("This quote has an invalid requested date.")
    if quote.assembly_costs and quote.assembly_pricing_policy not in ASSEMBLY_PRICING_POLICIES:
        raise ValueError("This quote has an unsupported assembly pricing policy.")
    increment = rounding_increment(settings["rounding_increment"])
    salesperson = ""
    if quote.salesperson_id:
        employees = client.employee_choices(include_inactive=True)
        employee = next((employee for employee in employees if employee.entity_id == quote.salesperson_id), None)
        salesperson = employee.name if employee is not None else f"Unknown employee ({quote.salesperson_id})"
    return QuoteDetails(
        quote, salesperson, increment, client.crystal_ball_margin_limits(),
        client.customer_summaries(customers_only=True, active_only=True),
    )


def record_sent(client: ApiClient, key: str, sent: date) -> str:
    """A failed reminder must not turn a successful PDF or quote save into a failed write."""
    try:
        client.mark_quote_sent(key, sent)
    except (DatabaseError, OSError, ValueError) as error:
        return f"Could not record the follow-up: {error}\nSave again to retry or use Follow-up to set it manually."
    return ""


def selected_row(view: QTableWidget) -> int | None:
    rows = view.selectionModel().selectedRows()
    return rows[0].row() if len(rows) == 1 else None


def set_choices(combo: QComboBox, choices: Iterable[tuple[str, str]]) -> None:
    # Registry refreshes must not replace typed names or mark a saved quote as edited.
    name = combo.currentText()
    with QSignalBlocker(combo), QSignalBlocker(combo.lineEdit()):
        combo.clear()
        for label, code in choices:
            combo.addItem(label, code)
        combo.setCurrentIndex(combo.findText(name))
        combo.setEditText(name)


class QuoteBuilderPage(BuilderPage):
    session_key = "quote_builder.quote"
    cpi_updated = Signal()

    def __init__(
        self, client: ApiClient | None = None, *, access: Access = FULL_ACCESS,
        open_employees: Callable[[], bool] | None = None, cpi_available: bool = True,
    ) -> None:
        super().__init__(client)
        self.access = access
        self.cpi_available = cpi_available
        self.open_employees = open_employees
        self.quote: Quote | None = None
        self.pending_open: tuple[str, bool] | None = None
        self.pending_sent_date: date | None = None
        self.saved_customer = ""
        self.registry_code = ""
        self.actions: dict[str, QPushButton] = {}
        self.fields: dict[str, QLineEdit] = {}
        self.setWidgetResizable(True)
        self.setFrameShape(self.Shape.NoFrame)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)
        toolbar = QHBoxLayout()
        for name in ("New Quote", "Open...", "Save", "Settings...", "Follow-up..."):
            toolbar.addWidget(self.unavailable_button(name))
        toolbar.addStretch()
        layout.addLayout(toolbar)
        self.notice = hint(
            "Loading quote settings..."
            if client is not None else "No workspace connected. Quote Builder layout only."
        )
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.notice)

        self.customer_combo = RefreshCombo(
            (lambda: client.customer_summaries(customers_only=True, active_only=True)) if client else None,
            self._customers, self.notice.setText, editable=True,
        )
        self.requested_by_combo = RefreshCombo(None, self._contacts, self.notice.setText, editable=True)
        for combo in (self.customer_combo, self.requested_by_combo):
            combo.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
            combo.setEnabled(False)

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
        self.requested_date = DateField()
        self.requested_date.setEnabled(False)
        self.requested_date.setAccessibleName("Date requested")
        grid.addWidget(QLabel("Date Req'd"), 1, 2)
        grid.addWidget(self.requested_date, 1, 3)
        grid.addWidget(hint("Default for new quotes: two business days from today."), 2, 2, 1, 2)
        grid.addWidget(self.unavailable_button("Choose Salesperson..."), 4, 1, 1, 3,
                       Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(header)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        part = QGroupBox("Part Build")
        part_layout = QVBoxLayout(part)
        part_layout.setContentsMargins(12, 18, 12, 12)
        part_layout.addWidget(self.unavailable_button("Load Part Build..."))
        self.part_source = hint("No quote loaded.")
        part_layout.addWidget(self.part_source)
        part_fields = QFormLayout()
        part_fields.addRow("Part #", self.field("part_number", "Part number"))
        part_fields.addRow("Revision", self.field("revision", "Revision"))
        self.part_completer = PartCompleter(
            self, self.fields["part_number"], self.customer_combo.currentText,
            lambda key: load_active_part(self, key, self.stage),
        )
        part_layout.addLayout(part_fields)
        self.value_add = QLabel("Value Add Cost: --")
        self.other_cost = hint("Other Charges: --")
        self.build_cost = hint("Total Build Cost: --")
        for widget in (self.value_add, self.other_cost, self.build_cost):
            widget.setWordWrap(True)
            part_layout.addWidget(widget)
        part_layout.addWidget(self.unavailable_button("Quote History..."))
        part_layout.addWidget(self.unavailable_button("Assembly Breakdown..."))
        part_layout.addStretch()
        self.splitter.addWidget(part)

        pricing = QGroupBox("Quantity && Pricing")
        pricing_layout = QVBoxLayout(pricing)
        pricing_layout.setContentsMargins(12, 6, 12, 12)
        tier_hint = hint("Right-click a row to manage tiers.")
        tier_hint.setAlignment(Qt.AlignmentFlag.AlignRight)
        pricing_layout.addWidget(tier_hint)
        self.pricing = table(["Quantity", "Markup %", "Price Each", "Margin"])
        self.pricing.verticalHeader().setDefaultSectionSize(self.pricing.fontMetrics().height() + 8)
        pricing_layout.addWidget(self.pricing, 1)

        controls = QGridLayout()
        controls.setColumnStretch(0, 1)
        controls.setColumnStretch(2, 2)
        controls.setColumnStretch(4, 1)
        for column in (1, 3):
            divider = QFrame()
            divider.setFrameShape(QFrame.Shape.VLine)
            controls.addWidget(divider, 0, column, 2, 1)
        quantity_row = QHBoxLayout()
        self.quantity = QSpinBox()
        self.quantity.setRange(1, 1_000_000)
        self.quantity.setObjectName("quoteQuantity")
        self.quantity.setAccessibleName("Quantity")
        self.quantity.setToolTip("Type a quantity or use the arrows.")
        self.quantity.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.quantity.setEnabled(False)
        quantity_row.addWidget(QLabel("Qty"))
        quantity_row.addWidget(self.quantity)
        controls.addLayout(quantity_row, 0, 0)
        add = self.unavailable_button("Add to Quote")
        add.setObjectName("primaryAction")
        controls.addWidget(add, 1, 0)
        controls.addWidget(self.unavailable_button("Markup Reference..."), 0, 2)
        self.preview = QLabel("Load a part to preview a price.")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setWordWrap(True)
        # Fit markup and unit price together, with room for the total below in narrow panes.
        metrics = self.preview.fontMetrics()
        self.preview.setMinimumSize(metrics.horizontalAdvance("100% markup  |  $9,999.99 each"), 2 * metrics.height())
        controls.addWidget(self.preview, 1, 2)
        controls.addWidget(self.unavailable_button("Apply Preset"), 0, 4)
        self.preset = QComboBox()
        self.preset.setAccessibleName("Quantity / markup preset")
        self.preset.addItems(list(QUANTITY_PRESETS))
        self.preset.setCurrentText("Standard")
        self.preset.setEnabled(False)
        controls.addWidget(self.preset, 1, 4)
        pricing_layout.addLayout(controls)
        self.splitter.addWidget(pricing)
        # Qt clamps each starting size to the pane's minimum before scaling the pair.
        self.splitter.setSizes([self.splitter.minimumSizeHint().width()] * 2)
        layout.addWidget(self.splitter)

        lines = QGroupBox("Quote Lines")
        lines_layout = QVBoxLayout(lines)
        lines_layout.setContentsMargins(12, 18, 12, 12)
        self.lines = table(["Part #", "Revision", "Qty", "Price Each", "Ext Price", "Pricing", "No Quote Reason"],
                           multiple=True)
        lines_layout.addWidget(self.lines)
        lines_layout.addLayout(self.button_grid((
            "Remove Line", "Override Price...", "Restore Calculated", "Sort Lines", "Generate Quote", "No Quote...",
        )))
        layout.addWidget(lines)
        self.setWidget(body)
        if client:
            self.pricing.installEventFilter(self)
            self.pricing.viewport().installEventFilter(self)
            self.quantity.installEventFilter(self)
            for name, action in (("New Quote", self.new), ("Open...", self.open_quotes), ("Settings...", self.settings)):
                self.actions[name].setEnabled(True)
                self.actions[name].setToolTip("")
                self.actions[name].clicked.connect(action)
            self.actions["Save"].setObjectName("primaryAction")
            QShortcut(QKeySequence.StandardKey.Save, self, self.actions["Save"].click,
                      context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
            self.customer_combo.activated.connect(self._choose_customer)
            self.fields["customer"].textChanged.connect(self._customer_changed)
            self.fields["part_number"].textEdited.connect(self._part_search_edited)
            self.quantity.valueChanged.connect(self.update_preview)
            self.pricing.itemSelectionChanged.connect(self.select_tier)
            self.lines.itemSelectionChanged.connect(self.line_actions)
            self.requested_date.textChanged.connect(self.mark_dirty)
            for key in ("customer", "customer_code", "quote_number", "requested_by", "lead_time"):
                self.fields[key].textChanged.connect(self.mark_dirty)
            self.editor_actions = {
                "Save": self.save, "Choose Salesperson...": self.salesperson,
                "Load Part Build...": lambda: pick_active_part(self, self.customer_combo.currentText(), self.stage),
                "Quote History...": self.history, "Assembly Breakdown...": self.assembly_breakdown,
                "Markup Reference...": self.markup_reference,
                "Apply Preset": self.apply_preset, "Add to Quote": self.add_line,
                "Remove Line": self.remove_lines, "Override Price...": self.override,
                "No Quote...": lambda: self.override(no_quote=True),
                "Restore Calculated": self.restore, "Sort Lines": self.sort_lines, "Follow-up...": self.follow_up,
                "Generate Quote": self.generate,
            }
            for name, action in self.editor_actions.items():
                self.actions[name].setToolTip("")
                self.actions[name].clicked.connect(lambda checked=False, fn=action: fn())
            self.new()

    def _customers(self, rows: list[dict[str, str]]) -> None:
        set_choices(self.customer_combo, ((row["name"], row["customer_code"]) for row in rows))

    def _choose_customer(self, index: int) -> None:
        self.registry_code = self.customer_combo.itemData(index)
        self.fields["customer_code"].setText(self.registry_code)

    def _customer_changed(self, text: str) -> None:
        name = text.strip()
        code = self.fields["customer_code"]
        if self.registry_code and code.text() == self.registry_code:
            code.clear()
        self.registry_code = ""
        set_choices(self.requested_by_combo, ())
        self.requested_by_combo.load = (lambda: (name, self.client.customer_by_name(name))) if name else None

    def _contacts(self, result: tuple[str, Customer | None]) -> None:
        name, customer = result
        if name != self.fields["customer"].text().strip():
            return
        if customer and customer.is_customer and not customer.inactive:
            names = dict.fromkeys(
                contact.name.strip() for contact in customer.contacts if not contact.inactive and contact.name.strip()
            )
            set_choices(self.requested_by_combo, ((name, "") for name in names))
        else:
            set_choices(self.requested_by_combo, ())

    def new(self) -> None:
        if self.client is None or not self.confirm_close():
            return

        def created(details: QuoteDetails) -> None:
            self.show_quote(details, new=True)
            # Master Schedule can request a specific quote while this page is first being built.
            if self.pending_open:
                key, follow_up = self.pending_open
                self.pending_open = None
                self.load_quote(key, follow_up=follow_up)

        self.run(lambda: read_quote(self.client), created)

    def settings(self) -> None:
        def edit(settings):
            dialog = QuoteSettingsDialog(self, self.client, settings["rounding_increment"], settings["closing_messages"])
            if dialog.exec():
                self.increment = dialog.increment
                if self.quote:
                    self.render_prices()
                self.notice.setText("Quote settings saved. Existing quote lines have not been repriced.")
            dialog.deleteLater()

        self.run(self.client.quote_settings, edit)

    def draft(self) -> Quote:
        draft = deepcopy(self.quote)
        for key in ("customer", "customer_code", "quote_number", "requested_by"):
            setattr(draft, key, self.fields[key].text().strip())
        draft.lead_time_weeks = positive_whole_number(self.fields["lead_time"].text(), "Lead time")
        requested = self.requested_date.text().strip()
        requested_date = self.requested_date.date()
        if requested and not requested_date.isValid():
            raise ValueError("Date requested must use YYYY-MM-DD format.")
        draft.date_requested = requested_date.toString(ISO_DATE_FORMAT) if requested else ""
        return draft

    def has_unsaved_changes(self) -> bool:
        return self.dirty

    def session_title(self) -> str:
        return f"Quote - {self.fields['quote_number'].text().strip() or 'new quote'}"

    def session_draft(self) -> dict:
        if self.quote is None:
            raise ValueError("There is no quote to recover.")
        return {
            "entity_id": None if self.is_new else self.quote.entity_id,
            "quote": self.quote.to_dict(),
            "fields": {
                **{key: self.fields[key].text() for key in ("customer", "customer_code", "quote_number",
                                                              "requested_by")},
                "date_requested": self.requested_date.text(),
                "salesperson_id": self.quote.salesperson_id,
                "lead_time_weeks": self.fields["lead_time"].text(),
                "quantity_preset": self.preset.currentText(),
                "line_item_quantity": self.quantity.value(),
                "part_number_search": self.fields["part_number"].text(),
            },
            "saved_customer": self.saved_customer,
            "salesperson_label": self.fields["salesperson"].text(),
            "pending_sent_date": self.pending_sent_date.isoformat() if self.pending_sent_date else None,
        }

    def session_restore(self, draft: dict) -> None:
        if self.client is None or self.quote is None:
            raise ValueError("Connect to a workspace and wait for Quote Builder to load before restoring a draft.")
        if self.busy:
            raise RuntimeError("Wait for Quote Builder to finish before restoring the draft.")
        if "saved_customer" not in draft:
            raise ValueError("This draft does not contain the original customer needed for safe recovery.")
        quote = Quote.from_dict(draft["quote"])
        fields = draft["fields"]
        if draft["entity_id"] and draft["entity_id"] != quote.entity_id:
            raise ValueError("The quote draft has inconsistent record identifiers.")
        pending = date.fromisoformat(draft["pending_sent_date"]) if draft["pending_sent_date"] else None
        self._display(quote, new=not draft["entity_id"])
        for key in ("customer", "customer_code", "quote_number", "requested_by"):
            self.fields[key].setText(fields[key])
        self.fields["lead_time"].setText(fields["lead_time_weeks"])
        self.fields["salesperson"].setText(draft["salesperson_label"])
        self.requested_date.setText(fields["date_requested"])
        self.preset.setCurrentText(fields["quantity_preset"])
        self.quantity.setValue(fields["line_item_quantity"])
        if not quote.part_number:
            self.fields["part_number"].setText(fields.get("part_number_search", ""))
        self.saved_customer = draft["saved_customer"]
        self.pending_sent_date = pending
        self.mark_dirty()
        self.notice.setText("Recovered draft - check it, then Save.")

    def save(self) -> None:
        try:
            draft = self.draft()
            if not draft.quote_number:
                raise ValueError("Quote # is required.")
        except ValueError as error:
            self.failed(error)
            return
        new = self.is_new
        pending = self.pending_sent_date

        def write():
            quote = self.client.save_quote(draft, as_new=new)
            warning = record_sent(self.client, quote.entity_id, pending) if pending else ""
            return quote, warning

        def saved(result):
            quote, warning = result
            self.saved_customer = quote.customer
            if not warning:
                self.pending_sent_date = None
            self._display(quote, new=False)
            message = f"Saved quote {quote.quote_number}."
            self.notice.setText(f"{message} {warning}".strip())
            self.changed.emit()
            if warning:
                QMessageBox.warning(self, "Quote Follow-up", f"{message}\n{warning}")

        self.run(write, saved)

    def salesperson(self) -> None:
        def select(people):
            labels = {person.entity_id: person.name for person in people}
            rows = [{"id": "", "name": "(No salesperson)", "number": ""}]
            rows.extend({"id": person.entity_id, "name": person.name, "number": person.employee_number}
                        for person in people)
            picker = RecordPicker(self, rows, title="Choose Salesperson", columns=(
                ("Employee", "name"), ("Employee #", "number"),
            ))
            if picker.exec() and picker.selected_id is not None and picker.selected_id != self.quote.salesperson_id:
                self.quote.salesperson_id = picker.selected_id
                self.fields["salesperson"].setText(labels[picker.selected_id] if picker.selected_id else "")
                self.mark_dirty()
            picker.deleteLater()

        self.run(lambda: self.client.employee_choices(include_inactive=False), select)

    def _part_search_edited(self) -> None:
        self.mark_dirty()
        if not self.quote.part_number:
            return
        self.quote.clear_staged_part()
        self.fields["revision"].clear()
        self.part_source.setText("Choose a saved part from the suggestions or Load Part Build.")
        self.value_add.setText("Value Add Cost: --")
        self.other_cost.setText("Other Charges: --")
        self.build_cost.setText("Total Build Cost: --")
        self.render_prices()

    def stage(self, part: PartBuild) -> None:
        try:
            draft = self.draft()
        except ValueError as error:
            self.failed(error)
            return
        if draft.customer and part.customer and draft.customer.casefold() != part.customer.casefold():
            self.failed(ValueError("Choose a part for this customer."))
            return
        draft.customer = draft.customer or part.customer
        if not draft.customer_code and draft.customer:
            index = self.customer_combo.findText(draft.customer, Qt.MatchFlag.MatchFixedString)
            if index >= 0:
                draft.customer_code = self.customer_combo.itemData(index)

        def calculate():
            increment = rounding_increment(self.client.quote_settings()["rounding_increment"])
            rates = RemoteOperationRates(self.client)
            with rates.snapshot():
                draft.stage_part_build(part, rates, load=self.client.part_build)
            return draft, increment

        def staged(result):
            quote, self.increment = result
            self._display(quote, new=self.is_new)
            self.mark_dirty()

        self.run(calculate, staged)

    def update_preview(self) -> None:
        available = bool(self.quote and self.quote.part_number and self.quote.quantity_tiers)
        self.actions["Add to Quote"].setEnabled(available)
        self.actions["Assembly Breakdown..."].setEnabled(available and bool(self.quote.assembly_costs))
        if available:
            markup, price, total = self.quote.price_line_item(self.quantity.value(), self.increment)
            self.preview.setText(f"{markup:g}% markup &nbsp; | &nbsp; ${price:,.2f} each &nbsp; | &nbsp; "
                                 f"<b>${total:,.2f} total</b>")
        else:
            self.preview.setText("Load a part and enter a tier to preview a price.")

    def select_tier(self) -> None:
        index = selected_row(self.pricing)
        self.actions["Markup Reference..."].setEnabled(index is not None)
        if index is not None:
            self.quantity.setValue(self.quote.quantity_tiers[index].quantity)

    def eventFilter(self, watched, event: QEvent) -> bool:
        if isinstance(event, QFocusEvent) and event.type() == QEvent.Type.FocusIn and watched is self.quantity:
            if event.reason() == Qt.FocusReason.MouseFocusReason:
                # Select after the click has positioned the caret, so typing replaces the tier quantity.
                QTimer.singleShot(0, self.quantity, self.quantity.selectAll)
        if isinstance(event, QContextMenuEvent) and watched in (self.pricing, self.pricing.viewport()):
            self.tier_menu(event)
            return True
        return super().eventFilter(watched, event)

    def tier_menu(self, event: QContextMenuEvent) -> None:
        if self.quote is None or self.busy:
            return
        viewport = self.pricing.viewport()
        position = event.globalPos()
        if event.reason() == QContextMenuEvent.Reason.Keyboard:
            row = selected_row(self.pricing)
            item = self.pricing.item(row, 0) if row is not None else None
            anchor = self.pricing.visualItemRect(item) if item else viewport.rect()
            position = viewport.mapToGlobal(anchor.center())
        else:
            item = self.pricing.itemAt(viewport.mapFromGlobal(position))
            if item is not None:
                self.pricing.selectRow(item.row())
        menu = QMenu(self)
        color = self.pricing.palette().text().color()
        menu.addAction(qtawesome.icon("mdi6.plus", color=color), "Add Tier...", lambda: self.edit_tier())
        menu.addAction(qtawesome.icon("mdi6.pencil", color=color), "Edit Tier...",
                       lambda: self.edit_tier(True)).setEnabled(item is not None)
        menu.addSeparator()
        menu.addAction(qtawesome.icon("mdi6.delete-outline", color=color), "Remove Tier",
                       self.remove_tier).setEnabled(item is not None)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(position)

    def line_actions(self) -> None:
        rows = self.lines.selectionModel().selectedRows()
        self.actions["Remove Line"].setEnabled(bool(rows))
        overridden = any(self.quote.line_items[i.row()].price_overridden for i in rows)
        self.actions["Restore Calculated"].setEnabled(overridden)
        self.actions["Override Price..."].setEnabled(len(rows) == 1)
        self.actions["No Quote..."].setEnabled(len(rows) == 1)
        self.actions["Sort Lines"].setEnabled(self.lines.rowCount() > 1)
        self.actions["Generate Quote"].setEnabled(self.lines.rowCount() > 0)

    def history(self) -> None:
        rows = self.lines.selectionModel().selectedRows()
        number = self.quote.line_items[rows[0].row()].part_number if rows else self.fields["part_number"].text().strip()
        QuoteHistoryDialog(self, self.client, number).open()

    def markup_reference(self) -> None:
        index = selected_row(self.pricing)
        if index is None:
            self.notice.setText("Select a tier to preview markups.")
            return
        markup = choose_markup(self, self.quote, index, self.increment)
        tier = self.quote.quantity_tiers[index]
        if markup is not None and tier.markup_percent != markup:
            tier.markup_percent = markup
            self.reprice()

    def assembly_breakdown(self) -> None:
        show_assembly(self, self.quote, self.quantity.value(), self.increment)

    def reprice(self) -> None:
        self.render_prices()
        self.mark_dirty()

    def edit_tier(self, edit: bool = False) -> None:
        tiers = self.quote.quantity_tiers
        index = selected_row(self.pricing) if edit else len(tiers)
        if index is None:
            self.notice.setText("Select a tier to edit.")
            return
        tier = deepcopy(tiers[index]) if edit else QuantityTier()
        values = edit_fields(self, "Pricing Tier", {"Quantity": str(tier.quantity), "Markup %": str(tier.markup_percent)})
        if values:
            try:
                tier.quantity = positive_whole_number(values[0], "Quantity")
                tier.markup_percent = float(values[1])
                if not isfinite(tier.markup_percent) or tier.markup_percent < 0:
                    raise ValueError("Enter a finite, nonnegative markup.")
                if any(other.quantity == tier.quantity for i, other in enumerate(tiers) if i != index):
                    raise ValueError("This quantity already has a tier.")
            except ValueError as error:
                self.failed(error)
                return
            tiers[index:index + 1] = [tier]
            tiers.sort(key=lambda item: item.quantity)
            self.reprice()
            self.pricing.selectRow(tiers.index(tier))

    def remove_tier(self) -> None:
        index = selected_row(self.pricing)
        if index is not None:
            self.pricing.clearSelection()
            self.quote.quantity_tiers.pop(index)
            self.reprice()

    def apply_preset(self) -> None:
        self.pricing.clearSelection()
        self.quote.apply_quantity_preset(self.preset.currentText())
        self.reprice()

    def add_line(self) -> None:
        self.quote.add_line_item(self.quantity.value(), self.increment)
        self.reprice()

    def remove_lines(self) -> None:
        rows = sorted((index.row() for index in self.lines.selectionModel().selectedRows()), reverse=True)
        if len(rows) > 1 and QMessageBox.question(
            self, "Remove Lines", f"Remove the {len(rows)} selected quote lines?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        if rows:
            self.lines.clearSelection()
            for row in rows:
                self.quote.line_items.pop(row)
            self.reprice()

    def override(self, *, no_quote: bool = False) -> None:
        index = selected_row(self.lines)
        if index is None:
            self.notice.setText("Select a line to override.")
            return
        item = self.quote.line_items[index]
        price = "0"
        if not no_quote:
            values = edit_fields(self, "Override Price", {"Price each (0 = No Quote)": str(item.price_each)})
            if not values:
                return
            price = values[0]
        updated = replace(item)
        try:
            updated.override_price(price)
        except ValueError as error:
            self.failed(error)
            return
        if updated.is_no_quote:
            reason, accepted = QInputDialog.getText(
                self, "No Quote Reason",
                f"Why is {item.part_number or 'this part'} (line {index + 1}) not being quoted?\n"
                "The customer will see this reason on the quote PDF.",
                text=item.no_quote_reason,
            )
            if not accepted:
                return
            updated.no_quote_reason = reason.strip()
        self.quote.line_items[index] = updated
        self.reprice()

    def restore(self) -> None:
        for index in self.lines.selectionModel().selectedRows():
            self.quote.line_items[index.row()].restore_price()
        self.reprice()

    def sort_lines(self) -> None:
        self.lines.clearSelection()
        self.quote.line_items.sort(key=lambda line: (line.part_number.casefold(), line.revision, line.quantity))
        self.reprice()

    def generate(self) -> None:
        title = "Generate Quote"
        today = date.today()
        try:
            draft = self.draft()
            if not draft.line_items:
                raise ValueError("Add at least one quote line before generating a PDF.")
            if not self.is_new and draft.customer != self.saved_customer:
                raise ValueError("Save the customer change first so the PDF uses the correct address.")
            with api_context(self.client):
                destination = generated_destination(
                    self, title, lambda root: ensure_quotes_folder(root, draft.customer, today),
                    default_report_filename(draft), extension=".pdf", filter="PDF (*.pdf)",
                )
            if destination is None:
                return
            target, managed = destination
            if target.suffix.lower() != ".pdf":
                raise ValueError("Choose a PDF filename ending in .pdf.")
        except (OSError, RuntimeError, ValueError) as error:
            self.failed(error)
            return
        if not confirm_generated_replacement(self, "Replace Quote", [target]):
            return
        new = self.is_new
        sent = self.pending_sent_date or today

        def write():
            with api_context(self.client):
                path = generate_report(
                    draft, target, self.client.company_profile(),
                    closing_messages=self.client.quote_settings()["closing_messages"],
                )
            warning = "" if new else record_sent(self.client, draft.entity_id, sent)
            return path, warning

        def written(result):
            path, warning = result
            self.pending_sent_date = sent if new or warning else None
            if not new and not warning:
                self.changed.emit()
            location = f"ERP copy saved: {path}" if managed else f"Saved outside ERP: {path}"
            details = "Save this quote to start its follow-up reminder." if new else warning
            copies = complete_generated_files(
                self, "Quote Generated", [path], downloads_subfolder="Open ERP - Quotes",
                erp_message=location, details=details,
            )
            if not copies:
                location += " (Downloads copy failed.)"
            self.notice.setText(f"{location} {details}".strip())

        self.notice.setText("Generating quote PDF...")
        self.run(write, written)

    def follow_up(self) -> None:
        key = self.quote.entity_id

        def edit(record: FollowUp) -> None:
            dialog = QDialog(self)
            dialog.setWindowTitle("Quote Follow-up")
            form = QFormLayout(dialog)
            sent = DateField(record.sent_date or (self.pending_sent_date or date.today()).isoformat())
            due = DateField(record.follow_up_date)
            status = QComboBox()
            status.addItems(STATUSES)
            if record.sent_date:
                status.addItem("Not sent")
            else:
                form.addRow(hint("No sent date recorded. Confirm to mark this quote sent."))
            status.setCurrentText(record.status)

            def status_changed(value: str) -> None:
                sent.setEnabled(value != "Not sent")
                due.setEnabled(value == OPEN)
                if value != OPEN:
                    due.clear()
                elif not due.text():
                    due.setText(default_follow_up_date(self.pending_sent_date or date.today()))

            status.currentTextChanged.connect(status_changed)
            status_changed(record.status)
            form.addRow("Sent", sent)
            form.addRow("Follow up", due)
            form.addRow("Status", status)
            add_buttons(dialog, form)
            if dialog.exec():
                if status.currentText() == "Not sent":
                    if QMessageBox.question(
                        self, "Quote Follow-up", "Mark this quote as not sent and remove its reminder?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
                    ) == QMessageBox.StandardButton.Yes:
                        self.run(lambda: self.client.clear_quote_follow_up(key), saved)
                else:
                    values = dict(sent_date=sent.text(), follow_up_date=due.text(), status=status.currentText())
                    self.run(lambda: self.client.save_quote_follow_up(key, **values), saved)
            dialog.deleteLater()

        def saved(record: FollowUp | None) -> None:
            self.pending_sent_date = None
            self.notice.setText(
                f"Saved follow-up: {record.status} {record.follow_up_date}".rstrip()
                if record else "Quote marked not sent. Reminder removed."
            )
            self.changed.emit()

        self.run(lambda: self.client.quote_follow_up(key), edit)

    def resizeEvent(self, event) -> None:
        self.splitter.setOrientation(
            Qt.Orientation.Vertical if event.size().width() < 850 else Qt.Orientation.Horizontal
        )
        super().resizeEvent(event)

    def field(self, key: str, name: str) -> QWidget:
        combo = {"customer": self.customer_combo, "requested_by": self.requested_by_combo}.get(key)
        field = combo.lineEdit() if combo else QLineEdit()
        control = combo or field
        control.setAccessibleName(name)
        field.setAccessibleName(name)
        field.setReadOnly(True)
        control.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field.setEnabled(self.client is not None)
        self.fields[key] = field
        return control

    def unavailable_button(self, name: str) -> QPushButton:
        button = QPushButton(name)
        button.setEnabled(False)
        button.setToolTip("Open or create a quote." if self.client else "Connect to a workspace to use Quote Builder.")
        self.actions[name] = button
        return button

    def button_grid(self, names: tuple[str, ...]) -> QGridLayout:
        grid = QGridLayout()
        for index, name in enumerate(names):
            grid.addWidget(self.unavailable_button(name), index // 2, index % 2)
        return grid

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Quote Builder", self)
        employees = menu.addAction("Employee Registry...")
        employees.setEnabled(self.client is not None and self.open_employees is not None)
        if self.open_employees:
            employees.triggered.connect(self.open_employees)
        cpi = menu.addAction(UPDATE_LABEL)
        cpi.setEnabled(self.client is not None and self.cpi_available and self.access.allows(ADMIN_PERMISSION))
        if not self.cpi_available:
            cpi.setToolTip("Not available on a private server workspace yet.")
        cpi.triggered.connect(self.update_cpi)
        return menu

    def update_cpi(self) -> None:
        if not self.client or not self.cpi_available or not self.access.allows(ADMIN_PERMISSION) or self.busy:
            return

        def finished(year: int) -> None:
            self.notice.setText(f"Workspace CPI data updated through {year}.")
            self.refresh_cpi_views()
            self.cpi_updated.emit()

        self.notice.setText("Checking published annual CPI data...")
        self.run(lambda: update_cpi(self.client, self.access.employee_name, manual=True), finished)

    def refresh_cpi_views(self) -> None:
        for dialog in self.findChildren(QuoteHistoryDialog):
            if dialog.isVisible() and dialog.adjusted.isChecked():
                dialog.load(queue=True)

    def open_quotes(self) -> None:
        if self.client is None or self.busy:
            return
        self.notice.setText("Loading saved quotes...")
        self.run(self.client.quote_summaries, self.show_picker)

    def show_picker(self, summaries: list[dict[str, str]]) -> None:
        self.notice.clear()
        picker = RecordPicker(self, summaries, title="Open Quote", columns=(
            ("Quote #", "quote_number"), ("Customer", "customer"), ("Part #", "part_number"),
            ("Revision", "revision"), ("Updated", "updated_at"),
        ))
        if picker.exec() == QDialog.DialogCode.Accepted and picker.selected_id is not None:
            self.load_quote(picker.selected_id)
        picker.deleteLater()

    def load_quote(self, entity_id: str, *, follow_up: bool = False) -> None:
        if self.busy and self.quote is None:
            self.pending_open = (entity_id, follow_up)
            return
        if self.client is None or not self.confirm_close():
            return
        client = self.client
        self.notice.setText("Loading quote and saved pricing...")

        def loaded(details):
            self.show_quote(details)
            if follow_up:
                self.follow_up()

        self.run(lambda: read_quote(client, entity_id), loaded)

    def failed(self, error: Exception) -> None:
        self.pending_open = None
        self.notice.setText(f"Quote Builder: {error}")
        self.ensureWidgetVisible(self.notice)

    def show_quote(self, details: QuoteDetails, *, new: bool = False) -> None:
        self.pending_sent_date = None
        self.saved_customer = details.quote.customer
        self.increment = details.increment
        self.margin_limits = details.limits
        self._customers(details.customers)
        self.fields["salesperson"].setText(details.salesperson)
        self._display(details.quote, new=new)

    def _display(self, quote: Quote, *, new: bool) -> None:
        self.quote = quote
        for key in ("customer", "customer_code", "quote_number", "requested_by", "lead_time", "part_number"):
            self.fields[key].setReadOnly(False)
        for name in self.editor_actions:
            self.actions[name].setEnabled(name != "Follow-up..." or not new)
        for control in (self.requested_date, self.quantity, self.preset, self.customer_combo, self.requested_by_combo):
            control.setEnabled(True)
        for key, value in (
            ("customer", quote.customer), ("customer_code", quote.customer_code),
            ("quote_number", quote.quote_number), ("requested_by", quote.requested_by),
            ("lead_time", str(quote.lead_time_weeks)),
            ("part_number", quote.part_number), ("revision", quote.revision),
        ):
            self.fields[key].setText(value)
        index = self.customer_combo.findText(quote.customer, Qt.MatchFlag.MatchFixedString)
        self.registry_code = self.customer_combo.itemData(index) if index >= 0 else ""
        self.requested_date.setDate(QDate.fromString(quote.date_requested, ISO_DATE_FORMAT)
                                    if quote.date_requested else None)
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
        self.pricing.clearSelection()
        self.lines.clearSelection()
        self.render_prices()
        self.select_tier()
        self.notice.setText("New quote" if new else f"Quote {quote.quote_number}")
        self.is_new, self.dirty = new, False

    def apply_margin_limits(self, limits: MarginLimits) -> None:
        """Recolor with limits just saved in Database > Margin Colors."""
        self.margin_limits = limits
        if self.quote is not None:
            self.render_prices()

    def render_prices(self) -> None:
        quote = self.quote
        self.pricing.setMinimumHeight(
            self.pricing.horizontalHeader().sizeHint().height() + 2 * self.pricing.frameWidth()
            + len(QUANTITY_PRESETS["Standard"]) * self.pricing.verticalHeader().defaultSectionSize()
        )
        self.pricing.setRowCount(len(quote.quantity_tiers))
        for row, tier in enumerate(quote.quantity_tiers):
            price = quote.price_tier(tier, self.increment)
            value = margin(Decimal(str(price)), quote.tier_cost(tier))
            cells = (str(tier.quantity), f"{tier.markup_percent:g}", f"{price:.2f}", margin_text(value))
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if value is not None:
                    item.setBackground(QColor(MARGIN_FILLS[margin_band(value, self.margin_limits)]))
                    item.setForeground(QColor("#111827"))
                self.pricing.setItem(row, column, item)
        self.lines.setRowCount(len(quote.line_items))
        for row, line in enumerate(quote.line_items):
            cells = (
                line.part_number, line.revision, str(line.quantity), f"{line.price_each:.2f}",
                f"{line.extended_price:.2f}",
                "No Quote" if line.is_no_quote else "Override" if line.price_overridden else "Calculated",
                line.no_quote_reason,
            )
            for column, text in enumerate(cells):
                self.lines.setItem(row, column, QTableWidgetItem(text))
        self.line_actions()
        self.update_preview()
