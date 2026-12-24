"""Decimal management reporting and explicit, non-accounting forecast assumptions."""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from uuid import uuid4

from expense_tracker.expense_model import ZERO, iso_date, money, number
from expense_tracker.reporting import ExpenseRow
from invoicing.invoice_model import aging_bucket, invoice_due_date
from master_schedule.schedule_model import InvoiceRef, ScheduleRow

REVENUE_BASES = ("Invoice Date", "PO Received Date", "PO Line Due Date",
                 "Expected Payment Date", "Invoice Payment Due Date", "Reconciled Cash")
ORDER_BASES = REVENUE_BASES[1:4]


@dataclass(frozen=True)
class Revenue:
    entity_id: str
    invoice_number: str
    customer: str
    invoice_date: str
    paid_date: str
    terms: str
    amount: Decimal
    po_number: str = ""

    @property
    def due_date(self) -> str | None:
        return invoice_due_date(self.invoice_date, self.terms)

    def outstanding(self, as_of: date) -> bool:
        return self.invoice_date <= as_of.isoformat() and (
            not self.paid_date or self.paid_date > as_of.isoformat()
        )

    def aging(self, as_of: date) -> str:
        return aging_bucket(self.due_date, as_of)


@dataclass(frozen=True)
class OrderRevenue:
    purchase_order_id: str
    line_id: str
    po_number: str
    customer: str
    part: str
    received_date: str
    due_date: str
    terms: str
    billed: Decimal
    planned: Decimal | None
    blanket: bool = False
    assumed_terms: bool = False
    blanket_remaining: int | None = None


@dataclass(frozen=True)
class TimedRevenue:
    source: str
    entity_id: str
    record_id: str
    record_date: str
    party: str
    reference: str
    description: str
    amount: Decimal
    due_date: str = ""
    aging: str = ""
    assumed_terms: bool = False
    reporting_year: int | None = None


@dataclass(frozen=True)
class CashEntry:
    source: str
    entity_id: str
    bank_id: str
    record_date: str
    party: str
    reference: str
    description: str
    amount: Decimal
    expense: bool = False


@dataclass
class BudgetItem:
    name: str = ""
    category_id: str = ""
    basis: str = "Monthly"
    amount: Decimal = ZERO
    hours_per_week: Decimal = Decimal("10")
    weeks_per_month: Decimal = Decimal("4")
    starts: str = ""
    ends: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def validate(self) -> None:
        if not self.name.strip() or not self.category_id:
            raise ValueError("Budget items need a name and expense category.")
        if self.basis not in ("Monthly", "Annual", "Hourly"):
            raise ValueError("Choose Monthly, Annual or Hourly budgeting.")
        number(self.amount, "Budget amount")
        if self.basis == "Hourly":
            number(self.hours_per_week, "Hours / week", positive=True)
            number(self.weeks_per_month, "Weeks / month", positive=True)
        for label, value in (("Start date", self.starts), ("End date", self.ends)):
            if value:
                iso_date(value, label)
        if self.starts and self.ends and self.starts > self.ends:
            raise ValueError("Budget start date must not be after end date.")
        number(self.monthly_equivalent, "Monthly budget")

    @property
    def monthly_equivalent(self) -> Decimal:
        if self.basis == "Monthly":
            value = self.amount
        elif self.basis == "Annual":
            value = self.amount / 12
        elif self.basis == "Hourly":
            value = self.amount * self.hours_per_week * self.weeks_per_month
        else:
            raise ValueError("Unknown budget basis.")
        return money(value, "Monthly budget")

    def applies(self, year: int, month: int) -> bool:
        first = date(year, month, 1).isoformat()
        last = date(year, month, calendar.monthrange(year, month)[1]).isoformat()
        return (not self.starts or self.starts <= last) and (not self.ends or self.ends >= first)


@dataclass
class Adjustment:
    name: str = ""
    month: int = 1
    kind: str = "Revenue"
    amount: Decimal = ZERO
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("An adjustment needs a description.")
        if self.kind not in ("Revenue", "Expense") or not 1 <= self.month <= 12:
            raise ValueError("Choose Revenue or Expense and a month from 1 to 12.")
        if money(self.amount) != self.amount:
            raise ValueError("Adjustment amount must have at most two decimal places.")


@dataclass
class Scenario:
    name: str = "Base Plan"
    year: int = field(default_factory=lambda: date.today().year)
    start_month: int = field(default_factory=lambda: min(date.today().month + 1, 13))
    tax_percent: Decimal = Decimal("40")
    monthly_revenue: Decimal = ZERO
    monthly_purchases: Decimal = ZERO
    include_schedule: bool = True
    budgets: list[BudgetItem] = field(default_factory=list)
    adjustments: list[Adjustment] = field(default_factory=list)
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    updated_at: str = field(default="", compare=False)

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("Scenario name is required.")
        if not 1900 <= self.year <= 9998 or not 1 <= self.start_month <= 13:
            raise ValueError("Year must be 1900-9998; forecast start must be 1-13 (13 = all actual).")
        if not 0 <= number(self.tax_percent, "Tax reserve %") <= 100:
            raise ValueError("Tax reserve must be between 0 and 100 percent.")
        for label, value in (("Monthly additional revenue", self.monthly_revenue),
                             ("Monthly variable purchases", self.monthly_purchases)):
            if money(value, label) != value:
                raise ValueError(f"{label} must have at most two decimal places.")
        ids = [item.entity_id for item in [*self.budgets, *self.adjustments]]
        if len(ids) != len(set(ids)):
            raise ValueError("Scenario item identities must be unique.")
        for item in self.budgets:
            item.validate()
        for item in self.adjustments:
            item.validate()
            if item.month < self.start_month:
                raise ValueError(f"Adjustment {item.name!r} is before the forecast start.")


@dataclass(frozen=True)
class MonthResult:
    month: int
    revenue: Decimal
    expenses: Decimal
    invoice_count: int = 0
    expense_count: int = 0
    forecast: bool = False
    scheduled: Decimal = ZERO
    added_revenue: Decimal = ZERO
    purchases: Decimal = ZERO
    overhead: Decimal = ZERO

    @property
    def net(self) -> Decimal:
        return self.revenue - self.expenses

    @property
    def margin(self) -> Decimal | None:
        return self.net / self.revenue * 100 if self.revenue else None


@dataclass
class FinanceData:
    revenues: list[Revenue]
    expenses: list[ExpenseRow]
    schedule: list[ScheduleRow]
    categories: list[dict]
    orders: list[OrderRevenue] = field(default_factory=list)
    historical_orders: list[TimedRevenue] = field(default_factory=list)
    other_income: list[TimedRevenue] = field(default_factory=list)
    cash_entries: list[CashEntry] = field(default_factory=list)
    cash_warnings: list[tuple[str, str]] = field(default_factory=list)

    def reconciliation_warnings(self, year: int, months: list[int], as_of: date) -> list[str]:
        keys = {f"{year:04d}-{month:02d}" for month in months}
        warnings = [
            text for when, text in self.cash_warnings
            if not when or (when[:7] in keys and when <= as_of.isoformat())
        ]
        return list(dict.fromkeys(warnings))


    def historical_values(
        self, year: int, months: list[int], as_of: date, basis: str = "PO Received Date",
    ) -> list[TimedRevenue]:
        """Select both year and month from source dates, not workbook reporting years."""
        if basis not in REVENUE_BASES:
            raise ValueError("Choose a valid revenue timing basis.")
        if basis == "Reconciled Cash":
            return []
        rows = []
        for row in self.historical_orders:
            if row.record_date > as_of.isoformat():
                continue
            when = row.due_date if basis == "PO Line Due Date" else row.record_date
            if not when:
                raise ValueError(f"Historical PO {row.reference} has no due date.")
            selected = date.fromisoformat(when)
            if selected.year != year or selected.month not in months:
                continue
            timing = "PO Line Due Date" if basis == "PO Line Due Date" else "PO Received Date"
            rows.append(replace(
                row, record_date=when,
                description=f"{row.description} | Historical timing: {timing}"
                + (f" | Source workbook year {row.reporting_year} (reference only)" if row.reporting_year else ""),
            ))
        return rows

    def timed_revenue(self, basis: str, as_of: date) -> tuple[list[TimedRevenue], list[str]]:
        if basis not in REVENUE_BASES:
            raise ValueError("Choose a valid revenue timing basis.")
        if basis == "Reconciled Cash":
            return [
                TimedRevenue(r.source, r.entity_id, r.bank_id, r.record_date, r.party,
                             r.reference, r.description, r.amount)
                for r in self.cash_entries if not r.expense and r.record_date <= as_of.isoformat()
            ], [text for when, text in self.cash_warnings if not when or when <= as_of.isoformat()]
        rows, warnings = [
            row for row in self.other_income if row.record_date <= as_of.isoformat()
        ], []
        if basis not in ORDER_BASES:
            for row in self.revenues:
                if row.invoice_date > as_of.isoformat():
                    continue
                when = row.invoice_date if basis == "Invoice Date" else row.due_date
                if when is None:
                    warnings.append(f"Invoice {row.invoice_number}: unknown payment terms; excluded.")
                    continue
                rows.append(TimedRevenue(
                    "Invoice", row.entity_id, row.entity_id, when, row.customer, row.invoice_number,
                    f"Customer PO {row.po_number} | {basis}", row.amount, row.due_date or "",
                    row.aging(as_of) if row.outstanding(as_of) else "Paid",
                ))
            return rows, warnings
        for row in self.orders:
            label = f"PO {row.po_number} / {row.part}"
            if row.blanket:
                if row.blanket_remaining is None:
                    warnings.append(f"{label}: legacy blanket balance has no linked release calculation; excluded.")
                    continue
                if row.blanket_remaining == 0 and not row.billed:
                    continue
            try:
                received = date.fromisoformat(row.received_date)
            except ValueError:
                warnings.append(f"{label}: missing/invalid received date; excluded.")
                continue
            if received > as_of:
                continue
            when = row.received_date
            if basis != "PO Received Date":
                try:
                    when = date.fromisoformat(row.due_date).isoformat()
                except ValueError:
                    warnings.append(f"{label}: missing/invalid line due date; excluded.")
                    continue
                if basis == "Expected Payment Date":
                    when = invoice_due_date(when, row.terms)
                    if when is None:
                        warnings.append(f"{label}: unknown payment terms; excluded.")
                        continue
            if row.planned is None:
                warnings.append(f"{label}: unpriced remaining work excluded; only billed value included.")
                if not row.billed:
                    continue
            amount = row.billed + (row.planned if row.planned is not None else ZERO)
            description = (
                f"{row.part} | Billed {row.billed:.2f}; planned "
                f"{row.planned:.2f}" if row.planned is not None else
                f"{row.part} | Billed {row.billed:.2f}; remaining work unpriced"
            )
            if basis == "Expected Payment Date":
                description += f" | PO due + {row.terms}"
                if row.assumed_terms:
                    description += " (assumed: no saved terms)"
            if row.blanket:
                description += (
                    f" | Unreleased blanket remainder: {row.blanket_remaining} pieces; "
                    "assumed due on blanket line due date"
                )
            rows.append(TimedRevenue(
                "PO", row.purchase_order_id, row.line_id, when, row.customer, row.po_number,
                f"{description} | {basis}", amount, row.due_date,
                assumed_terms=row.assumed_terms,
            ))
        return rows, warnings

    def actuals(self, year: int, end_month: int = 12, as_of: date | None = None) -> list[MonthResult]:
        return self.overview(year, "Invoice Date", end_month, as_of)

    def overview(self, year: int, basis: str, end_month: int = 12,
                 as_of: date | None = None) -> list[MonthResult]:
        as_of = as_of or date.today()
        revenue, _warnings = self.timed_revenue(basis, as_of)
        results = []
        for month in range(1, end_month + 1):
            key = f"{year:04d}-{month:02d}"
            invoices = [r for r in revenue if r.record_date.startswith(key)]
            if basis == "Reconciled Cash":
                expenses = [r for r in self.cash_entries if r.expense and r.record_date.startswith(key)
                            and r.record_date <= as_of.isoformat()]
                expense_count = len({r.entity_id for r in expenses})
            else:
                expenses = [r for r in self.expenses if r.expense_date.startswith(key)
                            and r.expense_date <= as_of.isoformat()]
                expense_count = len({r.purchase_id for r in expenses})
            results.append(MonthResult(
                month, sum((r.amount for r in invoices), ZERO), sum((r.amount for r in expenses), ZERO),
                sum(r.source != "Bank Other Income" for r in invoices), expense_count,
            ))
        return results

    def receivables(self, as_of: date | None = None) -> list[Revenue]:
        as_of = as_of or date.today()
        return [r for r in self.revenues if r.outstanding(as_of)]

    def coverage(self) -> str:
        def span(dates: list[str]) -> str:
            return f"{min(dates)} through {max(dates)}" if dates else "No records"
        historical = (
            f"Historical orders (separate): {span([r.record_date for r in self.historical_orders])}. "
            if self.historical_orders else ""
        )
        return (
            f"Invoice records: {span([r.invoice_date for r in self.revenues])}  |  "
            f"Expense records: {span([r.expense_date for r in self.expenses])}. "
            f"{historical}"
            "Coverage does not establish completeness; unrecorded history is not included."
        )


@dataclass
class Forecast:
    months: list[MonthResult]
    warnings: list[str]
    pipeline: list[dict]
    tax_reserve: Decimal

    @property
    def net(self) -> Decimal:
        return sum((month.net for month in self.months), ZERO)


def scenario_from_dict(payload: dict) -> Scenario:
    data = dict(payload)
    data["tax_percent"] = Decimal(data["tax_percent"])
    data["monthly_revenue"] = Decimal(data["monthly_revenue"])
    data["monthly_purchases"] = Decimal(data["monthly_purchases"])
    data["budgets"] = [
        BudgetItem(
            **{
                **item,
                "amount": Decimal(item["amount"]),
                "hours_per_week": Decimal(item["hours_per_week"]),
                "weeks_per_month": Decimal(item["weeks_per_month"]),
            }
        )
        for item in data.get("budgets", [])
    ]
    data["adjustments"] = [
        Adjustment(**{**item, "amount": Decimal(item["amount"])})
        for item in data.get("adjustments", [])
    ]
    return Scenario(**data)


def finance_data_from_dict(payload: dict) -> FinanceData:
    return FinanceData(
        revenues=[Revenue(**{**row, "amount": Decimal(row["amount"])}) for row in payload["revenues"]],
        expenses=[
            ExpenseRow(**{
                **row,
                "quantity": Decimal(row["quantity"]) if row.get("quantity") is not None else None,
                "price": Decimal(row["price"]),
                "amount": Decimal(row["amount"]),
            })
            for row in payload["expenses"]
        ],
        schedule=[
            ScheduleRow(**{
                **row,
                "invoices": [InvoiceRef(**invoice) for invoice in row.get("invoices", [])],
            })
            for row in payload["schedule"]
        ],
        categories=payload["categories"],
        orders=[
            OrderRevenue(**{
                **row,
                "billed": Decimal(row["billed"]),
                "planned": Decimal(row["planned"]) if row.get("planned") is not None else None,
            })
            for row in payload.get("orders", [])
        ],
        historical_orders=[
            TimedRevenue(**{**row, "amount": Decimal(row["amount"])})
            for row in payload.get("historical_orders", [])
        ],
        other_income=[
            TimedRevenue(**{**row, "amount": Decimal(row["amount"])})
            for row in payload.get("other_income", [])
        ],
        cash_entries=[
            CashEntry(**{**row, "amount": Decimal(row["amount"])})
            for row in payload.get("cash_entries", [])
        ],
        cash_warnings=[tuple(row) for row in payload.get("cash_warnings", [])],
    )


def forecast(data: FinanceData, scenario: Scenario, as_of: date | None = None) -> Forecast:
    scenario.validate()
    as_of = as_of or date.today()
    actuals = data.actuals(scenario.year, as_of=as_of)
    warnings = []
    scheduled = {month: ZERO for month in range(1, 13)}
    pipeline = []
    for row in data.schedule:
        remaining = max(row.quantity - row.quantity_invoiced, 0)
        if row.closed or not remaining:
            continue
        price = None if row.unit_price is None else number(str(row.unit_price), "Scheduled unit price")
        value = money(price * remaining) if price is not None else None
        due = None
        if row.due_date:
            try:
                due = date.fromisoformat(row.due_date)
            except ValueError:
                warnings.append(f"PO {row.po_number} / {row.part_number}: invalid due date {row.due_date!r}.")
        reason = ""
        if row.is_blanket_balance:
            reason = "Blanket balance (excluded)"
        elif price is None:
            reason = "Unpriced work (excluded)"
        elif due is None:
            reason = "Due date unknown (excluded)"
        elif due.year != scenario.year:
            reason = "Outside scenario year"
        elif due.month < scenario.start_month:
            reason = "Before forecast start (not shifted automatically)"
        elif not scenario.include_schedule:
            reason = "Scheduled revenue disabled"
        else:
            reason = "Included by due month"
            scheduled[due.month] += value
        pipeline.append({
            "po": row.po_number, "customer": row.customer, "part": row.part_number,
            "revision": row.revision, "quantity": remaining, "due": row.due_date,
            "value": value, "reason": reason,
        })
    for reason in ("Blanket balance (excluded)", "Unpriced work (excluded)",
                   "Due date unknown (excluded)", "Before forecast start (not shifted automatically)"):
        count = sum(item["reason"] == reason for item in pipeline)
        if count:
            warnings.append(f"{count} open line(s): {reason}.")
    months = []
    for actual in actuals:
        if actual.month < scenario.start_month:
            months.append(actual)
            continue
        key = f"{scenario.year:04d}-{actual.month:02d}"
        # Recorded future expenses/invoices are not silently lost or counted twice.
        invoices = [r for r in data.revenues if r.invoice_date.startswith(key)]
        expenses = [r for r in data.expenses if r.expense_date.startswith(key)]
        recorded_revenue = sum((r.amount for r in invoices), ZERO) + sum(
            (r.amount for r in data.other_income if r.record_date.startswith(key)), ZERO
        )
        recorded_expenses = sum((r.amount for r in expenses), ZERO)
        added_revenue = scenario.monthly_revenue + sum(
            (a.amount for a in scenario.adjustments if a.month == actual.month and a.kind == "Revenue"), ZERO
        )
        variable = scenario.monthly_purchases + sum(
            (a.amount for a in scenario.adjustments if a.month == actual.month and a.kind == "Expense"), ZERO
        )
        budgets = [b for b in scenario.budgets if b.applies(scenario.year, actual.month)]
        budget_by_category: dict[str, Decimal] = {}
        for item in budgets:
            budget_by_category[item.category_id] = budget_by_category.get(item.category_id, ZERO) + item.monthly_equivalent
        # Forecast full-month category envelopes; recorded costs consume, not add to, that envelope.
        overhead = sum((
            max(value - sum((r.amount for r in expenses if r.category_id == category), ZERO), ZERO)
            for category, value in budget_by_category.items()
        ), ZERO)
        if actual.month <= as_of.month and scenario.year == as_of.year:
            warnings.append(f"{calendar.month_abbr[actual.month]} forecast uses a full-month budget; "
                            "recorded costs consume matching category budgets. No daily proration.")
        months.append(MonthResult(
            actual.month, recorded_revenue + scheduled[actual.month] + added_revenue,
            recorded_expenses + variable + overhead, len(invoices),
            len({r.purchase_id for r in expenses}), True, scheduled[actual.month],
            added_revenue, recorded_expenses + variable, overhead,
        ))
    net = sum((month.net for month in months), ZERO)
    return Forecast(months, warnings, pipeline, money(max(net, ZERO) * scenario.tax_percent / 100))
