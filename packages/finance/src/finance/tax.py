"""Schedule C preparation buckets, not a deduction or tax-liability calculator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from expense_tracker.expense_model import ZERO, iso_date
from expense_tracker.persistence import ExpenseStore
from expense_tracker.reporting import ExpenseRow, expense_rows
from qms_common.database import open_connection

from .persistence import ensure_schema
from .reporting import export_table

TAX_CATEGORIES = (
    "Unmapped / accountant review",
    "Advertising",
    "Car and truck expenses - review business use",
    "Commissions and fees",
    "Contract labor",
    "Employee benefits",
    "Insurance",
    "Interest",
    "Legal and professional services",
    "Office expenses",
    "Pension and profit-sharing plans",
    "Rent - equipment",
    "Rent - buildings",
    "Repairs and maintenance",
    "Supplies and small tools - review capitalization",
    "Taxes and licenses",
    "Travel",
    "Business meals - review limits",
    "Utilities",
    "Wages",
    "Other expenses - software and subscriptions",
    "Other expenses - bank and processing fees",
    "Inventory / manufacturing costs - COGS review",
    "Equipment / improvements - asset review",
    "Purchase sales tax / freight - allocation review",
    "Donations - accountant review",
    "Personal / owner draws / transfers - not operating expenses",
    "Nondeductible expenses - accountant review",
)
UNMAPPED = TAX_CATEGORIES[0]
DATE_WARNING = (
    "Schedule C preparation - cash basis ASSUMPTION: expense date is treated as payment date; "
    "payment is not verified. Check unpaid bills and actual payment dates before filing."
)
SCOPE_WARNING = (
    "Expense review only, not a tax return or deduction total. Full selected calendar year through today; "
    "the Finance period and revenue-timing controls do not apply. Budgets, forecasts, invoices and "
    "historical orders are excluded. Income, inventory/WIP, depreciation, payroll and missing records "
    "must be reconciled separately. Amounts are recorded costs net of supplier credits, before "
    "deduction limits; no meals/business-use limits applied. "
    "Category mappings apply to every year; mixed-use categories require source review."
    " Supplier credits reduce recorded costs on the credit issue date, not the bank refund date. "
    "Review prior-year expense recoveries and credit settlements with the accountant."
)


@dataclass(frozen=True)
class TaxRow:
    expense: ExpenseRow
    tax_category: str
    receipt: str


@dataclass
class TaxReport:
    year: int
    through: str
    categories: list[dict]
    mappings: dict[str, str]
    rows: list[TaxRow]

    @property
    def totals(self) -> dict[str, Decimal]:
        totals: dict[str, Decimal] = {}
        for row in self.rows:
            totals[row.tax_category] = totals.get(row.tax_category, ZERO) + row.expense.amount
        return totals


def save_mapping(category_id: str, tax_category: str) -> None:
    if tax_category not in TAX_CATEGORIES:
        raise ValueError("Choose a supported tax preparation category.")
    with open_connection() as connection:
        ensure_schema(connection)
        if not connection.execute("SELECT 1 FROM expense_categories WHERE id=?", (category_id,)).fetchone():
            raise ValueError("The expense category no longer exists.")
        connection.execute(
            """INSERT INTO finance_tax_mappings VALUES (?,?,?)
            ON CONFLICT(category_id) DO UPDATE SET tax_category=excluded.tax_category,
            updated_at=excluded.updated_at""",
            (category_id, tax_category, datetime.now(timezone.utc).isoformat()),
        )


def load_report(year: int, today: date) -> TaxReport:
    if not 1900 <= year <= 9998:
        raise ValueError("Tax year must be between 1900 and 9998.")
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        connection.execute("BEGIN")
        categories = ExpenseStore.references("categories", connection=connection)
        suppliers = ExpenseStore.references("suppliers", connection=connection)
        purchases = ExpenseStore.all_purchases(connection=connection)
        mappings = dict(connection.execute("SELECT category_id,tax_category FROM finance_tax_mappings"))
    invalid = set(mappings.values()) - set(TAX_CATEGORIES)
    if invalid:
        raise ValueError("Unknown saved tax categories need review: " + ", ".join(sorted(invalid)))
    through = min(today, date(year, 12, 31)).isoformat()
    receipts = {purchase.entity_id: purchase.receipt for purchase in purchases}
    rows = []
    for expense in expense_rows(purchases, suppliers, categories):
        recorded = iso_date(expense.expense_date, "Expense date")
        if recorded[:4] == str(year) and recorded <= through:
            rows.append(TaxRow(expense, mappings.get(expense.category_id, UNMAPPED),
                               receipts[expense.purchase_id]))
    rows.sort(key=lambda row: (row.expense.expense_date, row.expense.purchase_id, row.expense.line))
    return TaxReport(year, through, categories, mappings, rows)


def export_report(path: Path, report: TaxReport) -> None:
    """One accountant-ready CSV with explicit assumptions, summary and reconcilable detail."""
    headers = ["Record Type", "Tax Year", "Through", "Tax Preparation Category", "Expense Category",
               "Assumed Paid Date", "Supplier", "Reference", "Description", "Gross Amount",
               "Purchase ID", "Line ID", "Receipt Link", "Notes / Assumptions"]
    context = [DATE_WARNING, SCOPE_WARNING, "Summary and detail repeat the same costs; do not add them together."]
    rows = [["NOTICE", str(report.year), report.through, "", "", "", "", "", "", "", "", "", "", note]
            for note in context]
    for category in report.categories:
        rows.append(["MAPPING", str(report.year), report.through,
                     report.mappings.get(category["id"], UNMAPPED), category["name"], "", "", "", "",
                     "", "", "", "", "Category ID: " + category["id"]])
    for category, amount in sorted(report.totals.items()):
        rows.append(["SUMMARY", str(report.year), report.through, category, "", "", "", "", "",
                     f"{amount:.2f}", "", "", "", "Gross costs, not allowed deductions"])
    for row in report.rows:
        expense = row.expense
        rows.append(["DETAIL", str(report.year), report.through, row.tax_category, expense.category,
                     expense.expense_date, expense.supplier, expense.reference,
                     expense.description or expense.supplier_part, f"{expense.amount:.2f}",
                     expense.purchase_id, expense.line_id, row.receipt,
                     expense.notes])
    export_table(path, headers, rows)
