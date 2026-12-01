"""One filtered line dataset drives every overview total, breakdown and export."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from .expense_model import Purchase, ZERO, iso_date


def period_dates(period: str, today: date | None = None) -> tuple[str, str]:
    today = today or date.today()
    if period == "This Month":
        return today.replace(day=1).isoformat(), today.isoformat()
    if period == "Last Month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1).isoformat(), end.isoformat()
    if period == "This Year":
        return today.replace(month=1, day=1).isoformat(), today.isoformat()
    if period in ("All Dates", "Custom"):
        return "", ""
    raise ValueError("Unknown period.")


@dataclass(frozen=True)
class Filters:
    start: str = ""
    end: str = ""
    supplier_id: str = ""
    category_id: str = ""
    search: str = ""

    def validate(self) -> None:
        if self.start:
            iso_date(self.start, "From date")
        if self.end:
            iso_date(self.end, "To date")
        if self.start and self.end and self.start > self.end:
            raise ValueError("From date must not be after To date.")


@dataclass(frozen=True)
class ExpenseRow:
    purchase_id: str
    line_id: str
    expense_date: str
    supplier_id: str
    supplier: str
    reference: str
    notes: str
    line: str
    supplier_part: str
    description: str
    pricing_mode: str
    quantity: Decimal | None
    price: Decimal
    amount: Decimal
    category_id: str
    category: str
    kind: str = "Expense"


def expense_rows(
    purchases: list[Purchase], suppliers: list[dict], categories: list[dict],
) -> list[ExpenseRow]:
    supplier_names = {item["id"]: item["name"] for item in suppliers}
    category_names = {item["id"]: item["name"] for item in categories}
    charge_ids = {item["name"]: item["id"] for item in categories}
    rows = []
    for purchase in purchases:
        sign = Decimal("-1") if purchase.kind == "Supplier Credit" else Decimal("1")
        common = dict(
            purchase_id=purchase.entity_id, expense_date=purchase.expense_date,
            supplier_id=purchase.supplier_id, supplier=supplier_names[purchase.supplier_id],
            reference=purchase.reference, notes=purchase.notes, kind=purchase.kind,
        )
        for position, item in enumerate(purchase.lines, 1):
            rows.append(ExpenseRow(
                **common, line_id=item.entity_id, line=str(position), supplier_part=item.supplier_part,
                description=("Supplier credit: " if sign < 0 else "") + item.description,
                pricing_mode=item.pricing_mode, quantity=item.quantity,
                price=item.price, amount=sign * item.total,
                category_id=item.category_id, category=category_names[item.category_id],
            ))
        for category, value in (("TAX", purchase.tax), ("SHIPPING", purchase.shipping)):
            if value is not None:
                rows.append(ExpenseRow(
                    **common, line_id=f"{purchase.entity_id}:{category}", line=category,
                    supplier_part="", description=category.title(), pricing_mode="Flat Amount",
                    quantity=None, price=value, amount=sign * value,
                    category_id=charge_ids[category], category=category,
                ))
    return rows


def filtered_rows(rows: list[ExpenseRow], filters: Filters) -> list[ExpenseRow]:
    filters.validate()
    search = filters.search.strip().casefold()
    return [
        row for row in rows
        if (not filters.start or row.expense_date >= filters.start)
        and (not filters.end or row.expense_date <= filters.end)
        and (not filters.supplier_id or row.supplier_id == filters.supplier_id)
        and (not filters.category_id or row.category_id == filters.category_id)
        and (not search or search in " ".join((
            row.supplier, row.reference, row.notes, row.supplier_part, row.description, row.category,
        )).casefold())
    ]


def breakdown(rows: list[ExpenseRow], field: str) -> list[tuple[str, Decimal]]:
    if field not in ("category", "supplier", "month"):
        raise ValueError("Unknown breakdown.")
    totals: dict[str, Decimal] = {}
    for row in rows:
        key = row.expense_date[:7] if field == "month" else getattr(row, field)
        totals[key] = totals.get(key, ZERO) + row.amount
    return sorted(totals.items(), key=lambda item: item[0] if field == "month" else (-item[1], item[0]))


def export_csv(path: Path, rows: list[ExpenseRow]) -> None:
    headers = (
        "Purchase ID", "Line ID", "Date", "Supplier", "Purchase Reference", "Notes", "Line",
        "Supplier Part #", "Description", "Pricing Mode", "Quantity", "Unit Price / Flat Amount",
        "Amount", "Category", "Record Type",
    )
    with Path(path).open("w", newline="", encoding="utf-8-sig") as output:
        writer = csv.writer(output)
        writer.writerow(headers)
        for row in rows:
            values = (
                row.purchase_id, row.line_id, row.expense_date, row.supplier, row.reference,
                row.notes, row.line, row.supplier_part, row.description, row.pricing_mode,
                str(row.quantity) if row.quantity is not None else "", str(row.price),
                f"{row.amount:.2f}", row.category, row.kind,
            )
            # Spreadsheet exports must not interpret supplier text as executable formulas.
            writer.writerow([
                "'" + value if index not in (10, 11, 12)
                and value.lstrip().startswith(("=", "+", "-", "@")) else value
                for index, value in enumerate(values)
            ])
