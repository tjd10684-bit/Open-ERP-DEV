"""Saved-build pricing snapshots. Reading an analysis never initializes or edits ERP records."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

from part_builder.operation_rates import OperationRates
from part_builder.persistence import PartBuildStore
from po_builder.persistence import historical_unit_prices
from po_builder.po_model import order_display_number
from qms_common.database import open_connection, table_exists
from qms_common.document_store import (
    PATH_LIMIT, DocumentStoreError, current_document_root, ensure_folder, sanitize_component,
)
from qms_common.record_folders import PART_BUILD, locate_record_folder, relative_folder
from quote_builder.margin import (
    DEFAULT_LIMITS, MARGIN_FILLS, MarginLimits, load_margin_limits, margin, margin_band, margin_text,
)

from .inflation import CPI_SOURCE, CPI_SOURCE_URL, dollar_base_year, inflation_factor
from .projection_model import part_key

PRICING_FOLDER = "PRICING ANALYSIS"
SCOPE_NOTES = (
    "Current saved build cost, not audited historical job cost. Unsaved Part Builder changes are excluded.",
    "Includes recorded PO lines due anywhere in the selected year, including future due and closed lines. "
    "Blanket headers are excluded; stored yearly history (years before PO Builder records) appears only "
    "in the chart.",
    "Build cost may include service markups; freight, tax, scrap and other unrecorded costs are not assumed.",
)
CHART_TITLE = "Quantity (bars) and selling price (lines) by year"
CHART_NOTE = (
    "Bars: quantity due each year (faded part = stored yearly history). Lines: weighted selling price and "
    "that price less the current build cost; a year with any unpriced quantity has no points."
)
CHART_LEGEND = (("price", "Weighted price"), ("profit", "Price - build cost"))
CHART_LEGEND_WIDTH = 104  # left gutter for the legend and the $0 label when the chart has both lines
STEP_COLUMNS = ("Step", "Op Type", "Description / Work Instruction", "Min", "Cost / part")
NO_CHART_DATA = "No quantities to chart"
CHART_YEARS = 14  # matches the Projections chart: up to 14 years, never fewer than 5
CHART_MIN_YEARS = 5
# The owner's planning rule of thumb for a year of average inflation (Edgar pricing research), not a CPI
# figure. Inflation-adjusted analyses add it to the Proposed pricing build cost only.
PROPOSED_INFLATION = Decimal("0.03")
CPI_SERIES_NOTE = f"Source series CUUR0000SA0, annual period M13: {CPI_SOURCE_URL}"


def number(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"Invalid pricing number: {value}") from error
    if not result.is_finite() or result < 0:
        raise ValueError(f"Pricing numbers must be finite and nonnegative: {value}")
    return result


def proposed_price(text: str) -> Decimal | None:
    if not text.strip():
        return None
    value = number(text.strip())
    if value == 0:
        raise ValueError("Proposed price must be greater than zero, or left blank.")
    return value


def profit_per_part(price: Decimal | None, cost: Decimal | None) -> Decimal | None:
    return None if price is None or cost is None else price - cost


@dataclass(frozen=True)
class PricingOrder:
    line_id: str
    purchase_order_id: str
    po_number: str
    received: str
    due: str
    quantity: int
    unit_price: Decimal | None
    price_source: str = ""  # Invoice, Imported or PO; blank when the line has no selling price

    @property
    def extended(self) -> Decimal | None:
        return self.unit_price * self.quantity if self.unit_price is not None else None


@dataclass(frozen=True)
class PricingYear:
    """One chart year: PO-line quantity plus any stored yearly history, and what it sold for."""

    year: int
    po_quantity: int
    history_quantity: int = 0
    sales: Decimal | None = None  # None when any of the year's quantity has no selling price
    cpi_factor: Decimal | None = None  # CPI(base year) / CPI(year) in an inflation-adjusted analysis
    cpi_missing: bool = False  # adjusted analysis, completed year without annual CPI

    @property
    def quantity(self) -> int:
        return self.po_quantity + self.history_quantity

    @property
    def weighted_price(self) -> Decimal | None:
        """As charged."""
        return self.sales / self.quantity if self.sales is not None and self.quantity else None

    @property
    def adjusted_price(self) -> Decimal | None:
        """The weighted price in the analysis's dollars; as charged unless the year was CPI-adjusted."""
        return self.restate(self.weighted_price)

    def restate(self, price: Decimal | None) -> Decimal | None:
        """A price charged in this year, in the analysis's dollars; None when the year has no CPI."""
        if price is None or self.cpi_missing:
            return None
        return price * self.cpi_factor if self.cpi_factor is not None else price


@dataclass(frozen=True)
class CostRow:
    """One build step (in traveler order), unlinked expense or tooling-churn line of one part.

    A step's ``unit_cost`` already includes the Additional Expense linked to it, so every cost is
    shown once and the rows add up to the Part Builder part cost.
    """

    build_id: str
    part_number: str
    revision: str
    quantity_per_assembly: int
    kind: str  # operation, charge, note, sub_component, expense or tooling
    step: int | None
    op_type: str
    description: str
    minutes: Decimal | None
    rate_per_minute: Decimal | None
    line_charge: Decimal | None
    unit_cost: Decimal
    basis: str = ""
    rate_missing: bool = False
    inputs: dict = field(default_factory=dict)

    @property
    def contribution(self) -> Decimal:
        return self.unit_cost * self.quantity_per_assembly


@dataclass(frozen=True)
class PricingAnalysis:
    customer: str
    part_number: str
    revision: str
    build_id: str | None
    build_version: str | None
    year: int
    captured_at: str
    build_cost: Decimal | None
    costs: tuple[CostRow, ...]
    orders: tuple[PricingOrder, ...]
    warnings: tuple[str, ...] = ()
    years: tuple[PricingYear, ...] = ()
    proposed: Decimal | None = None
    saved_at: str | None = None
    base_year: int | None = None  # inflation-adjusted to these dollars; None means as charged (nominal)
    margin_limits: MarginLimits = DEFAULT_LIMITS  # the shop's Database > Margin Colors when read

    @property
    def quantity(self) -> int:
        return sum(order.quantity for order in self.orders)

    @property
    def order_count(self) -> int:
        return len({order.purchase_order_id for order in self.orders})

    @property
    def average_quantity(self) -> Decimal | None:
        return Decimal(self.quantity) / self.order_count if self.order_count else None

    @property
    def sales(self) -> Decimal | None:
        if not self.orders or any(order.unit_price is None for order in self.orders):
            return None
        return sum((order.extended for order in self.orders if order.extended is not None), Decimal(0))

    @property
    def weighted_price(self) -> Decimal | None:
        """As charged on the selected year's PO lines."""
        return self.sales / self.quantity if self.sales is not None and self.quantity else None

    @property
    def adjusted_price(self) -> Decimal | None:
        """The weighted price in the analysis's dollars; the current margin compares this with build cost."""
        entry = next((item for item in self.years if item.year == self.year), None)
        return self.weighted_price if entry is None else entry.restate(self.weighted_price)

    @property
    def proposed_build_cost(self) -> Decimal | None:
        """The proposed margin's cost: the build cost, plus PROPOSED_INFLATION when inflation-adjusted."""
        if self.build_cost is None or self.base_year is None:
            return self.build_cost
        return self.build_cost * (1 + PROPOSED_INFLATION)

    def to_dict(self) -> dict:
        def encoded(value):
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, dict):
                return {key: encoded(item) for key, item in value.items()}
            if isinstance(value, (tuple, list)):
                return [encoded(item) for item in value]
            return value

        current_margin = margin(self.adjusted_price, self.build_cost)
        proposed_margin = margin(self.proposed, self.proposed_build_cost)
        fields = asdict(self)
        limits = fields.pop("margin_limits")
        return encoded({
            "schema_version": 1,
            "report_type": "pricing_analysis",
            **fields,
            "basis": "customer_po_lines_due_in_year",
            "price_source": "invoice_line_items.price_each, else historical_order_line_prices.unit_price, "
                            "else purchase_order_line_items.unit_price",
            "cost_source": "saved_part_builder_with_current_operation_rates",
            "decimal_encoding": "Calculated monetary values are decimal strings; margins are fractions.",
            "scope_notes": SCOPE_NOTES,
            "inflation_adjusted": self.base_year is not None,
            "dollar_basis": dollar_basis(self),
            "cpi": None if self.base_year is None else {
                "source": CPI_SOURCE, "series": "CUUR0000SA0", "period": "M13", "url": CPI_SOURCE_URL,
                "base_year": self.base_year, "note": cpi_note(self.base_year),
            },
            "years": [
                {**asdict(item), "quantity": item.quantity, "weighted_price": item.weighted_price,
                 "adjusted_weighted_price": item.adjusted_price,
                 "price_less_build_cost": profit_per_part(item.adjusted_price, self.build_cost)}
                for item in self.years
            ],
            "quantity": self.quantity,
            "order_count": self.order_count,
            "average_quantity": self.average_quantity,
            "sales": self.sales,
            "weighted_price": self.weighted_price,
            "adjusted_weighted_price": self.adjusted_price,
            "nominal_current_margin": margin(self.weighted_price, self.build_cost),
            "current_margin": current_margin,
            "current_profit_per_part": profit_per_part(self.adjusted_price, self.build_cost),
            "proposed_build_cost": self.proposed_build_cost,
            "proposed_cost_inflation": None if self.base_year is None else PROPOSED_INFLATION,
            "proposed_margin": proposed_margin,
            "proposed_profit_per_part": profit_per_part(self.proposed, self.proposed_build_cost),
            "current_band": margin_band(current_margin, self.margin_limits),
            "proposed_band": margin_band(proposed_margin, self.margin_limits),
            "margin_thresholds": limits,
        })


def load_analysis(customer: str, part_number: str, revision: str, year: int) -> PricingAnalysis:
    """Read PO quantities and prices, plus the saved build cost when it can be priced.

    Quantity and selling-price figures never depend on Part Builder; when the build is missing,
    ambiguous or cannot be costed, the analysis still loads with ``build_cost`` set to None.
    """
    if not 1900 <= year <= 2999:
        raise ValueError("Select a four-digit analysis year.")
    key = part_key(customer, part_number, revision)
    warnings: list[str] = []
    build = None
    rows: tuple[CostRow, ...] = ()
    build_cost: Decimal | None = None
    with open_connection() as connection:
        if not connection.in_transaction:
            connection.execute("BEGIN")
        matches = [
            row for row in connection.execute(
                "SELECT id, customer, part_number, revision, status FROM part_builds"
            )
            if part_key(row["customer"], row["part_number"], row["revision"]) == key
        ]
        # Obsolete duplicates do not compete with the Active build; an Obsolete-only part still prices.
        active = [row for row in matches if row["status"] == "Active"]
        candidates = active or matches
        if len(candidates) == 1:
            build = PartBuildStore.load(candidates[0]["id"], connection=connection, prepare=False)
        if build is None:
            found = "0" if len(candidates) <= 1 else f"{len(candidates)} {'Active' if active else 'Obsolete'}"
            warnings.append(
                "Build cost unavailable: pricing requires exactly one saved Part Builder record for this "
                "customer, part and revision (an Active record is used ahead of Obsolete ones). "
                f"Found {found}; save or resolve the part in Part Builder first."
            )
        else:
            try:
                rows, build_cost = _cost_rows(build, connection, warnings)
            except (RuntimeError, ValueError) as error:
                warnings.append(f"Build cost unavailable: {error}")
        lines = _order_lines(connection, key, year, warnings)
        history = _stored_history(connection, key)
    orders = [line for line in lines if date.fromisoformat(line.due).year == year]
    return PricingAnalysis(
        build.customer if build else customer, build.part_number if build else part_number,
        build.revision if build else revision, build.entity_id if build else None,
        build.loaded_version if build else None, year, datetime.now().astimezone().isoformat(),
        build_cost, rows,
        tuple(sorted(orders, key=lambda order: (order.received, order.po_number, order.due, order.line_id))),
        tuple(warnings), _yearly(lines, history, year), margin_limits=load_margin_limits(),
    )


def _cost_rows(build, connection, warnings: list[str]) -> tuple[tuple[CostRow, ...], Decimal]:
    """Mirror ``PartBuild.part_cost`` one line at a time so each step shows what it costs."""
    rates = OperationRates.from_connection(connection)
    requirements = build.component_requirements(
        lambda entity_id: PartBuildStore.load(entity_id, connection=connection, prepare=False)
    )
    names = {component.entity_id: f"{component.part_number} REV {component.revision}"
             for component, _quantity in requirements}
    rows: list[CostRow] = []
    total = 0.0
    for component, quantity in requirements:
        total += (component.own_value_add_cost(rates) + component.own_non_value_add_cost(rates)) * quantity

        def add(kind, step, op_type, description, cost, *, minutes=None, rate=None, charge=None,
                basis="", rate_missing=False, inputs=None, component=component, quantity=quantity):
            rows.append(CostRow(
                component.entity_id, component.part_number, component.revision, quantity, kind, step, op_type,
                description, None if minutes is None else number(minutes), None if rate is None else number(rate),
                None if charge is None else number(charge), number(cost), basis, rate_missing, inputs or {},
            ))

        steps = {operation.entity_id for operation in component.operation_lines}
        linked_ids = {expense.linked_operation_id for expense in component.expense_lines
                      if expense.linked_operation_id is not None}
        for position, operation in enumerate(component.operation_lines, 1):
            label = f"{component.part_number} / Op {position}"
            linked = [expense for expense in component.expense_lines
                      if expense.linked_operation_id == operation.entity_id and not expense.is_sub_component]
            inputs = {"step": asdict(operation), "linked_expenses": [asdict(expense) for expense in linked]}
            if operation.is_sub_component:
                child = next((expense for expense in component.expense_lines
                              if expense.linked_operation_id == operation.entity_id and expense.is_sub_component),
                             None)
                child_name = names.get(child.component_build_id, "the component") if child else "the component"
                units = child.component_quantity if child else 0
                add("sub_component", position, operation.op_type.strip(), operation.description,
                    0.0, basis=f"{units} x {child_name}; itemized below", inputs=inputs)
                continue
            kind = operation.step_kind
            if kind == "note":
                add("note", position, "Note", operation.description, 0.0, inputs=inputs)
                continue
            if kind == "charge":
                add("charge", position, "Charge", operation.description, operation.op_total(rates),
                    charge=operation.line_charge, basis="Line charge", inputs=inputs)
                continue
            rate = rates.get_rate(operation.op_type)
            timed = not operation.is_purchase_stock
            parts: list[str] = []
            if rate is None:
                parts.append("No saved rate for this Op Type")
                warnings.append(
                    f'{label}: Op Type "{operation.op_type}" is not in Operation Rates. Like Part Builder, its '
                    "time is costed at $0/min and the step counts as non-value-add. Add the rate or choose a "
                    "listed Op Type in Part Builder."
                )
            if operation.is_service(rates):
                parts.append("Service minimums priced per quantity in Quote Builder")
                warnings.append(
                    f"{label}: service minimums need a quote quantity "
                    "and are not included in the quantity-independent build cost."
                )
            if operation.is_value_add(rates):
                own = operation.raw_op_total(rates)
                parts.append("Min x $/Min + line charge")
            elif operation.entity_id in linked_ids:
                own = 0.0
            else:
                own = operation.op_total(rates)
                markup = rate.markup if rate is not None else 1.0
                if timed and not operation.is_service(rates):
                    parts.append("(Min x $/Min + line charge)" + (f" x{markup:.2f} markup" if markup != 1.0 else ""))
            for expense in linked:
                parts.append(f"Linked expense: {_expense_basis(expense, rates)}")
            add("operation", position, operation.op_type.strip(), operation.description,
                own + sum(expense.total_cost(rates) for expense in linked),
                minutes=operation.total_minutes if timed else None,
                rate=operation.cost_per_min(rates) if timed and rate is not None else None,
                charge=operation.line_charge if timed else None,
                basis="; ".join(parts), rate_missing=rate is None, inputs=inputs)
        for expense in component.expense_lines:
            if expense.is_sub_component or expense.linked_operation_id in steps:
                continue
            cost = expense.total_cost(rates)
            if cost == 0:
                warnings.append(f"{component.part_number} / {expense.name}: zero expense; verify it is intentional.")
            add("expense", None, "Expense", expense.name, cost, basis=_expense_basis(expense, rates),
                inputs=asdict(expense))
        for profile in component.tooling_churn:
            minutes = component.minutes_for_type(profile.op_type)
            add("tooling", None, "Tooling churn", f"{profile.op_type} {profile.notes}".strip(),
                profile.cost(minutes), minutes=minutes,
                basis=f"{profile.assigned_percent():.2f}% of wear estimate assigned", inputs=profile.to_dict())
    if not math.isfinite(total) or total < 0:
        raise ValueError("The saved build cost is invalid.")
    build_cost = sum((row.contribution for row in rows), Decimal(0))
    if abs(float(build_cost) - total) > 1e-6:
        raise ValueError("The itemized steps do not add up to the Part Builder part cost.")
    return tuple(rows), build_cost


def _expense_basis(expense, rates) -> str:
    """Describe an Additional Expense the way Part Builder's expense list does."""
    markup = expense.markup_factor(rates)
    if expense.is_purchased_component:
        text = (f"{expense.assembly_quantity:g} of {expense.package_quantity:g} "
                f"@ {money(number(expense.cost_per_package))}/pkg")
    elif expense.is_container_stock:
        container = "plate" if expense.stock_kind == "plate" else "bar"
        text = (f"{expense.parts_per_container:g} parts/{container} "
                f"@ {money(number(expense.cost_per_container))}/{container}")
    else:
        return f"Flat {money(number(expense.raw_cost()))}"
    return text + (f" x{markup:.2f} markup" if markup != 1.0 else "")


def _order_lines(connection, key, year: int, warnings: list[str]) -> list[PricingOrder]:
    """Every dated PO line of the part, priced like Crystal Ball's order list but never from a quote.

    Each line's selling price is what was invoiced for it, else its validated imported price,
    else the PO Unit $. Price and quantity problems are reported for ``year``'s lines only; other
    years feed the chart, where an unpriced line simply leaves its year without a price point.
    """
    matched = []
    for row in connection.execute(
        """SELECT li.id, li.purchase_order_id, li.part_number, li.revision, li.quantity,
                  li.unit_price, li.due_date, po.customer, po.po_number, po.date_received,
                  po.order_type, po.release_number, parent.po_number AS blanket_po_number
           FROM purchase_order_line_items li
           JOIN purchase_orders po ON po.id = li.purchase_order_id
           LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id
           WHERE po.order_type <> 'Blanket'"""
    ):
        if part_key(row["customer"], row["part_number"], row["revision"]) != key:
            continue
        due = row["due_date"] or ""
        if not due:
            warnings.append(f"PO {row['po_number']}: missing due date; line excluded.")
            continue
        selected = date.fromisoformat(due).year == year
        units = row["quantity"]
        if units <= 0 or int(units) != units:
            if selected:
                raise ValueError(f"PO {row['po_number']}: quantity must be a positive whole number.")
            continue
        matched.append((row, selected))
    invoiced: dict[str, list[tuple[Decimal, int]]] = {}
    if matched and table_exists(connection, "invoice_line_items"):
        ids = {row["id"] for row, _selected in matched}
        for row in connection.execute(
            "SELECT purchase_order_line_item_id, price_each, quantity_invoiced FROM invoice_line_items "
            "WHERE purchase_order_line_item_id != ''"
        ):
            if row[0] in ids:
                invoiced.setdefault(row[0], []).append(
                    (Decimal(str(row["price_each"])), row["quantity_invoiced"])
                )
    imported = (
        historical_unit_prices(connection)
        if matched and table_exists(connection, "historical_order_line_prices") else {}
    )
    orders: list[PricingOrder] = []
    for row, selected in matched:
        invoices = invoiced.get(row["id"], [])
        invoice_quantity = sum(quantity for _price, quantity in invoices)
        if invoice_quantity:
            price, source = sum(price * quantity for price, quantity in invoices) / invoice_quantity, "Invoice"
        elif row["id"] in imported:
            price, source = imported[row["id"]], "Imported"
        elif row["unit_price"] is not None:
            price, source = row["unit_price"], "PO"
        else:
            price, source = None, ""
        try:
            price = None if price is None else number(price)
        except ValueError as error:
            if selected:
                warnings.append(f"PO {row['po_number']}: {error}; line price ignored.")
            price, source = None, ""
        if price is None and selected:
            warnings.append(
                f"PO {row['po_number']}: missing selling price (no invoice, imported price or PO Unit $); "
                "weighted average unavailable."
            )
        orders.append(PricingOrder(
            row["id"], row["purchase_order_id"],
            order_display_number(row["blanket_po_number"] or row["po_number"],
                                 row["order_type"], row["release_number"]),
            row["date_received"] or "", row["due_date"], int(row["quantity"]), price, source,
        ))
    return orders


def _stored_history(connection, key) -> dict[int, tuple[int, Decimal | None]]:
    """Crystal Ball's stored yearly totals for the part: ``{year: (quantity, revenue or None)}``."""
    if not (table_exists(connection, "crystal_ball_history") and table_exists(connection, "crystal_ball_parts")):
        return {}
    history: dict[int, tuple[int, Decimal | None]] = {}
    for row in connection.execute(
        """SELECT p.customer, p.part_number, p.revision, h.year, h.quantity, h.revenue
           FROM crystal_ball_history h JOIN crystal_ball_parts p ON p.id = h.part_id"""
    ):
        if part_key(row["customer"], row["part_number"], row["revision"]) != key:
            continue
        try:
            revenue = None if row["revenue"] is None else number(row["revenue"])
        except ValueError:
            revenue = None
        history[row["year"]] = (int(row["quantity"]), revenue)
    return history


def _yearly(lines: list[PricingOrder], history: dict[int, tuple[int, Decimal | None]],
            year: int) -> tuple[PricingYear, ...]:
    """The years the Projections chart would show for this part, ending at ``year``."""
    by_year: dict[int, list[PricingOrder]] = {}
    for line in lines:
        by_year.setdefault(date.fromisoformat(line.due).year, []).append(line)
    known = {item for item, (quantity, _revenue) in history.items() if quantity} | set(by_year)
    first = max(min(known | {year - (CHART_MIN_YEARS - 1)}), year - (CHART_YEARS - 1))
    years = []
    for item in range(first, year + 1):
        po_lines = by_year.get(item, [])
        stored, revenue = history.get(item, (0, None))
        po_quantity = sum(line.quantity for line in po_lines)
        priced = (po_quantity + stored > 0 and all(line.unit_price is not None for line in po_lines)
                  and (not stored or revenue is not None))
        sales = (sum((line.extended for line in po_lines), Decimal(0)) + (revenue if stored else Decimal(0))
                 if priced else None)
        years.append(PricingYear(item, po_quantity, stored, sales))
    return tuple(years)


def adjust_for_inflation(analysis: PricingAnalysis, today: date) -> PricingAnalysis:
    """Restate completed years' selling prices in last year's dollars, using the Rankings CPI-U rules.

    Price x CPI(base year) / CPI(price year). Years after the base year stay as charged because their
    annual CPI is not published; a completed year without CPI gets no adjusted price, never a guess.
    Quantities, build cost, the proposed price and the PO line prices are never CPI-adjusted; the
    proposed margin's cost adds PROPOSED_INFLATION instead (see PricingAnalysis.proposed_build_cost).
    """
    base_year = dollar_base_year(today)
    years = []
    for item in analysis.years:
        factor, missing = None, False
        if item.year <= base_year:
            try:
                factor = Decimal(str(inflation_factor(item.year, base_year)))
            except ValueError:
                missing = True
        years.append(replace(item, cpi_factor=factor, cpi_missing=missing))
    return replace(analysis, years=tuple(years), base_year=base_year)


def in_dollars(analysis: PricingAnalysis, *, adjusted: bool, today: date) -> PricingAnalysis:
    """``analysis`` as charged, or CPI-adjusted when asked; if CPI cannot be read, as charged with a warning."""
    if not adjusted:
        return analysis
    try:
        return adjust_for_inflation(analysis, today)
    except ValueError as error:
        return replace(analysis, warnings=(
            *analysis.warnings, f"Inflation adjustment unavailable; showing nominal dollars: {error}",
        ))


def dollar_basis(analysis: PricingAnalysis) -> str:
    return "Nominal dollars" if analysis.base_year is None else f"{analysis.base_year} dollars (CPI-U)"


def cpi_note(base_year: int) -> str:
    return (
        f"Inflation-adjusted to {base_year} dollars using {CPI_SOURCE}: price x CPI({base_year}) / CPI(year). "
        f"Prices after {base_year} stay as charged because their annual CPI is not published yet; a year "
        "without CPI has no adjusted price. Quantities, build cost, the proposed price and PO line prices "
        "are never CPI-adjusted. Proposed pricing adds "
        f"{PROPOSED_INFLATION:.0%} to the build cost for a year of average inflation (a planning assumption, "
        "not a CPI figure). CPI measures consumer purchasing power, not this shop's manufacturing costs."
    )


def proposed_heading(analysis: PricingAnalysis) -> str:
    """The Proposed pricing box title; the only place it says the inflation allowance was added."""
    if analysis.base_year is None:
        return "Proposed pricing"
    return f"Proposed pricing (+{PROPOSED_INFLATION:.0%} inflation)"


def current_heading(analysis: PricingAnalysis) -> str:
    """The Current pricing box title, naming the dollars only when the selected year was CPI-adjusted."""
    if analysis.base_year is None or analysis.year > analysis.base_year:
        return "Current pricing"
    return f"Current pricing ({analysis.base_year} dollars)"


def price_text(analysis: PricingAnalysis) -> str:
    """The Current pricing weighted price, in the analysis's dollars (see current_heading)."""
    if analysis.adjusted_price is None and analysis.weighted_price is not None:
        return f"Weighted price: unavailable (no {analysis.year} CPI)"
    return f"Weighted price: {money(analysis.adjusted_price)}"


def chart_needs_note(years: tuple[PricingYear, ...]) -> bool:
    """True when the chart shows stored history or a year whose quantity has no price point."""
    return any(item.history_quantity or (item.quantity and item.weighted_price is None) for item in years)


def chart_note(analysis: PricingAnalysis) -> str:
    """Text under the chart, or "" when the bars and line need no explanation."""
    notes = [CHART_NOTE] if chart_needs_note(analysis.years) else []
    if analysis.base_year is not None:
        text = f"Prices in {analysis.base_year} dollars (CPI-U)"
        later = [item.year for item in analysis.years if item.year > analysis.base_year]
        if later:
            text += f"; {later[0]}{' and later' if len(later) > 1 else ''} as charged (no annual CPI yet)"
        missing = [str(item.year) for item in analysis.years
                   if item.cpi_missing and item.weighted_price is not None]
        if missing:
            text += f"; no CPI for {', '.join(missing)}, so no price point"
        notes.append(text + ".")
    return " ".join(notes)


def chart_layout(years: tuple[PricingYear, ...], width: float, height: float,
                 build_cost: Decimal | None = None) -> dict[str, list]:
    """Screen-independent geometry (origin top left) for the quantity and selling price chart.

    Quantity bars sit in the lower part like the Projections chart; the weighted selling price is a
    line in a band above them, scaled between its lowest and highest year so changes stay visible.
    Prices are in the analysis's dollars (``adjusted_price``), so CPI-adjusted years plot in base-year
    dollars. Price labels are skipped (except the lowest, highest and selected year) when years are crowded.

    With a ``build_cost``, a second line shows each year's price less that (current) build cost. Both
    lines share one dollar scale, so the gap between them is the build cost; profit labels sit below
    their points, a dashed zero line marks break-even when any year sold below cost, and a left gutter
    holds the legend.
    """
    layout: dict[str, list] = {"bars": [], "quantities": [], "years": [], "points": [], "segments": [],
                               "profit_points": [], "profit_segments": [], "zero": [], "legend": []}
    if not years or width < 80 or height < 90:
        return layout
    prices = [item.adjusted_price for item in years if item.adjusted_price is not None]
    profits = [price - build_cost for price in prices] if build_cost is not None else []
    left = CHART_LEGEND_WIDTH if profits else 8
    right = 8
    base = height - 18
    price_top = 16.0
    price_bottom = price_top + (base - price_top) * (0.35 if profits else 0.3)
    bar_top = price_bottom + (28 if profits else 24)  # room for profit labels below the lowest point
    slot = (width - left - right) / len(years)
    half = max(slot * 0.6, 4) / 2
    tallest = max([item.quantity for item in years] + [1])
    low, high = (min(prices), max(prices)) if prices else (Decimal(0), Decimal(0))
    scale_low, scale_high = min([low, *profits]), max([high, *profits])
    crowded = slot < 44

    def bar_y(quantity: int) -> float:
        return base - (base - bar_top) * quantity / tallest

    def line_y(value: Decimal) -> float:
        if scale_high == scale_low:
            return (price_top + price_bottom) / 2
        return price_bottom - float((value - scale_low) / (scale_high - scale_low)) * (price_bottom - price_top)

    previous = None
    for index, item in enumerate(years):
        center = left + slot * (index + 0.5)
        if item.po_quantity:
            layout["bars"].append((center - half, bar_y(item.po_quantity), center + half, base, "po"))
        if item.history_quantity:
            layout["bars"].append(
                (center - half, bar_y(item.quantity), center + half, bar_y(item.po_quantity), "history")
            )
        if item.quantity:
            layout["quantities"].append((center, bar_y(item.quantity) - 2, f"{item.quantity:,}"))
        layout["years"].append((center, height - 3, f"'{item.year % 100:02d}", index == len(years) - 1))
        price = item.adjusted_price
        if price is None:
            previous = None
            continue
        y = line_y(price)
        # Price less a fixed cost has its low and high in the same years, so one rule labels both lines.
        labeled = not crowded or index == len(years) - 1 or price in (low, high)
        layout["points"].append((center, y, money(price) if labeled else ""))
        if previous is not None:
            layout["segments"].append((previous[0], previous[1], center, y))
        if profits:
            profit = price - build_cost
            profit_y = line_y(profit)
            layout["profit_points"].append((center, profit_y, money(profit) if labeled else ""))
            if previous is not None:
                layout["profit_segments"].append((previous[0], previous[2], center, profit_y))
            previous = (center, y, profit_y)
        else:
            previous = (center, y, None)
    if profits:
        if scale_low < 0:
            zero = line_y(Decimal(0))
            layout["zero"].append((left, zero, width - right, zero))
        layout["legend"] = [
            (8, height - 20 + 12 * row, kind, text) for row, (kind, text) in enumerate(CHART_LEGEND)
        ]
    return layout


def step_table(analysis: PricingAnalysis) -> list[tuple[str, tuple[str, ...]]]:
    """Rows for the screen and PDF: ``(kind, values)`` matching :data:`STEP_COLUMNS`.

    Multi-part assemblies get a ``component`` heading row (with the part's subtotal) before each
    part's steps, so Cost / part still adds up to the total.
    """
    table: list[tuple[str, tuple[str, ...]]] = []
    grouped = len({row.build_id for row in analysis.costs}) > 1
    current = None
    for row in analysis.costs:
        if grouped and row.build_id != current:
            current = row.build_id
            subtotal = sum((item.contribution for item in analysis.costs if item.build_id == current), Decimal(0))
            quantity = ("finished part" if row.build_id == analysis.build_id
                        else f"{row.quantity_per_assembly} per finished part")
            table.append(("component", (
                "", "Part", f"{row.part_number} REV {row.revision} ({quantity}) - subtotal {money(subtotal)}",
                "", "",
            )))
        table.append((row.kind, (
            "" if row.step is None else str(row.step),
            row.op_type,
            row.description,
            "" if row.minutes is None else f"{float(row.minutes):g}",
            "" if row.kind == "note" else "See below" if row.kind == "sub_component" else money(row.contribution),
        )))
    if analysis.build_cost is not None and analysis.costs:
        table.append(("total", ("", "", "Total build cost", "", money(analysis.build_cost))))
    return table


def money(value: Decimal | None) -> str:
    if value is None:
        return "Unavailable"
    text = f"${abs(value):,.2f}"
    return f"-{text}" if value < 0 and text != "$0.00" else text


def _pdf_chart(years: tuple[PricingYear, ...], width: float, height: float, build_cost: Decimal | None = None):
    from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String
    from reportlab.lib import colors

    bar, stored, price, profit, text, hint = (colors.HexColor(value) for value in (
        "#245b75", "#9fc3d4", "#7a4b00", "#7755a0", "#1e1e1e", "#666666"))
    layout = chart_layout(years, width, height, build_cost)
    drawing = Drawing(width, height)
    drawing.add(Rect(0, 0, width, height, strokeColor=colors.HexColor("#a8a8a8"), strokeWidth=0.5,
                     fillColor=None))
    if not layout["bars"]:
        drawing.add(String(width / 2, height / 2, NO_CHART_DATA, fontSize=9, textAnchor="middle",
                           fillColor=colors.HexColor("#666666")))
    for x0, y0, x1, y1, kind in layout["bars"]:
        drawing.add(Rect(x0, height - y1, x1 - x0, y1 - y0, strokeColor=None,
                         fillColor=bar if kind == "po" else stored))
    for x, y, label in layout["quantities"]:
        drawing.add(String(x, height - y + 2, label, fontName="Helvetica", fontSize=7, textAnchor="middle",
                           fillColor=text))
    for x, y, label, selected in layout["years"]:
        drawing.add(String(x, height - y + 2, label, fontSize=8, textAnchor="middle", fillColor=text,
                           fontName="Helvetica-Bold" if selected else "Helvetica"))
    for x0, y0, x1, y1 in layout["zero"]:
        drawing.add(Line(x0, height - y0, x1, height - y1, strokeColor=hint, strokeWidth=0.75,
                         strokeDashArray=[3, 2]))
        drawing.add(String(x0 - 3, height - y0 - 2.5, "$0", fontName="Helvetica", fontSize=7, textAnchor="end",
                           fillColor=hint))
    for color, segments, points, label_offset in (
        (price, layout["segments"], layout["points"], 5),
        (profit, layout["profit_segments"], layout["profit_points"], -11),
    ):
        for x0, y0, x1, y1 in segments:
            drawing.add(Line(x0, height - y0, x1, height - y1, strokeColor=color, strokeWidth=1.5))
        for x, y, label in points:
            drawing.add(Circle(x, height - y, 2.5, fillColor=color, strokeColor=color))
            if label:
                drawing.add(String(x, height - y + label_offset, label, fontName="Helvetica", fontSize=7,
                                   textAnchor="middle", fillColor=color))
    for x, y, kind, label in layout["legend"]:
        color = price if kind == "price" else profit
        drawing.add(Line(x, height - y, x + 12, height - y, strokeColor=color, strokeWidth=1.5))
        drawing.add(Circle(x + 6, height - y, 2.5, fillColor=color, strokeColor=color))
        drawing.add(String(x + 16, height - y - 2.5, label, fontName="Helvetica", fontSize=7, fillColor=color))
    return drawing


def write_pdf(analysis: PricingAnalysis, path: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Flowable, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()

    def paragraph(text: object):
        return Paragraph(escape(str(text)), styles["BodyText"])

    def cell(item: object):
        return item if isinstance(item, Flowable) else paragraph(item)

    def table(headers, values, widths=None):
        result = Table([[paragraph(item) for item in headers],
                        *[[cell(item) for item in row] for row in values]],
                       colWidths=widths, repeatRows=1, hAlign="LEFT")
        result.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e5e7eb")),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        return result

    current = margin(analysis.adjusted_price, analysis.build_cost)
    proposed = margin(analysis.proposed, analysis.proposed_build_cost)
    limits = analysis.margin_limits
    # Wide enough for two-decimal limits such as "33.33-66.67%" on one line; fills the 228pt cell.
    key = Table([["Margin", *(paragraph(text) for _band, text in limits.key)]], colWidths=[40, 52, 72, 52],
                hAlign="LEFT")
    key.setStyle(TableStyle([
        ("BACKGROUND", (index, 0), (index, 0), colors.HexColor(MARGIN_FILLS[band]))
        for index, (band, _text) in enumerate(limits.key, 1)
    ] + [("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
         ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
         ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    summary = table(
        ["Quantity", current_heading(analysis), proposed_heading(analysis)],
        [
            [f"Total: {analysis.quantity} on {analysis.order_count} POs",
             f"Build cost: {money(analysis.build_cost)}", f"Build cost: {money(analysis.proposed_build_cost)}"],
            [f"Average order: {analysis.average_quantity:.2f}" if analysis.average_quantity is not None
             else "Average order: unavailable",
             price_text(analysis), f"Proposed price: {money(analysis.proposed)}"],
            ["", f"Profit per part: {money(profit_per_part(analysis.adjusted_price, analysis.build_cost))}",
             f"Profit per part: {money(profit_per_part(analysis.proposed, analysis.proposed_build_cost))}"],
            [key, f"Margin: {margin_text(current)}", f"Margin: {margin_text(proposed)}"],
        ], [228, 228, 264],
    )
    for column, value in ((1, current), (2, proposed)):
        summary.setStyle(TableStyle([
            ("BACKGROUND", (column, 4), (column, 4), colors.HexColor(MARGIN_FILLS[margin_band(value, limits)])),
        ]))
    steps = step_table(analysis)
    process = table(STEP_COLUMNS, [values for _kind, values in steps], [36, 110, 420, 50, 70])
    for index, (kind, _values) in enumerate(steps, 1):
        if kind in ("component", "total"):
            process.setStyle(TableStyle([
                ("BACKGROUND", (0, index), (-1, index), colors.HexColor("#f3f4f6")),
            ]))
    chart = []
    if analysis.years:
        note = chart_note(analysis)
        chart = [Spacer(1, 12), KeepTogether([
            Paragraph(escape(f"{CHART_TITLE} | {dollar_basis(analysis)}"), styles["Heading2"]),
            _pdf_chart(analysis.years, 720, 170, analysis.build_cost),
            *([paragraph(note)] if note else []),
        ])]
    cpi = () if analysis.base_year is None else (cpi_note(analysis.base_year), CPI_SERIES_NOTE)
    story = [
        Paragraph(escape(f"{analysis.part_number} REV {analysis.revision} - {analysis.year} PRICING ANALYSIS"),
                  styles["Title"]),
        paragraph(f"{analysis.customer} | Data read {analysis.captured_at} | Saved {analysis.saved_at or '-'}"),
        paragraph("Basis: customer PO lines due in the selected year. Selling price per line: invoiced price, "
                  "else imported price, else PO Unit $. Current saved build cost, not historical actual cost."),
        paragraph(f"Dollar basis: {dollar_basis(analysis)}"
                  + ("; the PO line table shows prices as charged." if cpi else ".")),
        Spacer(1, 10), summary, Spacer(1, 12),
        Paragraph("Build steps (traveler order)", styles["Heading2"]),
        process,
        paragraph("Each step's cost includes the Additional Expense linked to it. Sub Component steps are "
                  "itemized under each component part, multiplied by its quantity per finished part."),
        *chart,
        Spacer(1, 12), Paragraph(f"Customer PO lines due in {analysis.year}", styles["Heading2"]),
        table(["PO", "Qty", "Unit price", "Extended price"],
              [[row.po_number, row.quantity, money(row.unit_price), money(row.extended)]
               for row in analysis.orders], [130, 60, 100, 110]),
        Spacer(1, 12), Paragraph("Scope and warnings", styles["Heading2"]),
        *[paragraph(warning) for warning in (*analysis.warnings, *SCOPE_NOTES, *cpi)],
        paragraph("Margins use underlying unrounded numbers; displayed money is rounded to cents. "
                  "This is a historical snapshot, not an instruction to change a selling price or build."),
    ]
    SimpleDocTemplate(str(path), pagesize=landscape(letter), leftMargin=36, rightMargin=36,
                      topMargin=30, bottomMargin=30).build(story)


def stamped_analysis(analysis: PricingAnalysis) -> PricingAnalysis:
    """``analysis`` marked as saved now; only a priced, saved Part Builder record can be saved."""
    if analysis.build_id is None or analysis.build_cost is None:
        raise ValueError("Pricing can only be saved for a part with a priced, saved Part Builder record.")
    return replace(analysis, saved_at=datetime.now().astimezone().isoformat())


def analysis_stem(analysis: PricingAnalysis) -> str:
    """The saved pair's file name without its suffix or version number, such as ``P-1 ANALYSIS (2026.12.29)``."""
    stamp = datetime.fromisoformat(str(analysis.saved_at)).strftime("%Y.%m.%d")
    return sanitize_component(f"{analysis.part_number} ANALYSIS ({stamp})")


def analysis_json(analysis: PricingAnalysis) -> bytes:
    return (json.dumps(analysis.to_dict(), indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")


def save_analysis(analysis: PricingAnalysis, *, part_folder: Path | None = None) -> tuple[Path, Path]:
    """Keep both files or report failure. Exclusive creation never overwrites earlier history."""
    analysis = stamped_analysis(analysis)
    root = current_document_root()
    if part_folder is None:
        folder = locate_record_folder(root, PART_BUILD, analysis.build_id)
        if folder is None:
            from part_builder.folders import ensure_part_build_folder
            with open_connection() as connection:
                build = PartBuildStore.load(analysis.build_id, connection=connection, prepare=False)
            if build is None or part_key(build.customer, build.part_number, build.revision) != part_key(
                analysis.customer, analysis.part_number, analysis.revision
            ):
                raise DocumentStoreError("The analysis part no longer matches a saved Part Builder record.")
            folder = ensure_part_build_folder(root, build)
    else:
        folder = Path(part_folder)
        if not folder.is_dir():
            raise DocumentStoreError("The Part Builder folder prepared by the API host is not available here.")
    destination = ensure_folder(root, relative_folder(root, folder) / PRICING_FOLDER)
    stem = analysis_stem(analysis)
    with TemporaryDirectory(prefix=".pricing-", dir=destination) as temporary:
        staged = Path(temporary) / "report.pdf"
        write_pdf(analysis, staged)
        pdf_bytes = staged.read_bytes()
        json_bytes = analysis_json(analysis)
        for index in range(1, 10000):
            suffix = "" if index == 1 else f"-{index:02d}"
            pdf = destination / f"{stem}{suffix}.pdf"
            sidecar = pdf.with_suffix(".json")
            if len(str(sidecar)) > PATH_LIMIT or len(str(pdf)) > PATH_LIMIT:
                raise DocumentStoreError("The pricing analysis path exceeds the Windows path limit.")
            if pdf.exists() or sidecar.exists():
                continue
            created: list[Path] = []
            try:
                # Claim the complete pair before writing, including collisions from concurrent saves.
                with pdf.open("xb") as pdf_file:
                    created.append(pdf)
                    with sidecar.open("xb") as json_file:
                        created.append(sidecar)
                        pdf_file.write(pdf_bytes)
                        json_file.write(json_bytes)
                        for handle in (pdf_file, json_file):
                            handle.flush()
                            os.fsync(handle.fileno())
                return pdf, sidecar
            except BaseException as error:
                for path in reversed(created):
                    path.unlink()
                if isinstance(error, FileExistsError):
                    continue
                raise
    raise DocumentStoreError("Too many pricing reports with this date; no report was saved.")
