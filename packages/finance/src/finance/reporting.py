"""Shared breakdown and CSV datasets for Finance views."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from expense_tracker.expense_model import ZERO

from .finance_model import FinanceData, Revenue


@dataclass(frozen=True)
class Detail:
    source: str
    entity_id: str
    record_date: str
    party: str
    reference: str
    description: str
    category: str
    amount: Decimal
    due_date: str = ""
    aging: str = ""


def revenue_detail(row: Revenue, today: date) -> Detail:
    return Detail(
        "Invoice", row.entity_id, row.invoice_date, row.customer, row.invoice_number,
        f"Customer PO {row.po_number}", "", row.amount, row.due_date or "",
        row.aging(today) if row.outstanding(today) else "Paid",
    )


def details(data: FinanceData, view: str, year: int, months: list[int], today: date,
            revenue_basis: str = "Invoice Date") -> list[Detail]:
    if view == "Receivables":
        return [revenue_detail(row, today) for row in data.receivables(today)]
    if view in ("Revenue", "Historical Orders"):
        if view == "Historical Orders":
            rows = data.historical_values(year, months, today, revenue_basis)
        else:
            rows, _warnings = data.timed_revenue(revenue_basis, today)
        return [
            Detail(row.source, row.entity_id, row.record_date, row.party, row.reference,
                   row.description, "", row.amount, row.due_date, row.aging)
            for row in rows if date.fromisoformat(row.record_date).year == year
            and date.fromisoformat(row.record_date).month in months
        ]
    if view == "Expenses":
        if revenue_basis == "Reconciled Cash":
            return [
                Detail(r.source, r.entity_id, r.record_date, r.party, r.reference, r.description,
                       "Matched cash payment - deduction unreviewed" if r.bank_id
                       else "Owner-paid expense - deduction unreviewed", r.amount)
                for r in data.cash_entries if r.expense and r.record_date <= today.isoformat()
                and date.fromisoformat(r.record_date).year == year
                and date.fromisoformat(r.record_date).month in months
            ]
        return [
            Detail("Expense", row.purchase_id, row.expense_date, row.supplier, row.reference,
                   row.description or row.supplier_part, row.category, row.amount)
            for row in data.expenses if date.fromisoformat(row.expense_date).year == year
            and date.fromisoformat(row.expense_date).month in months and row.expense_date <= today.isoformat()
        ]
    raise ValueError("Unknown Finance breakdown view.")


def grouped(rows: list[Detail], group: str) -> list[tuple[str, list[Detail]]]:
    if group not in ("Category", "Supplier", "Customer", "Aging"):
        raise ValueError("Unknown Finance grouping.")
    field = "category" if group == "Category" else "aging" if group == "Aging" else "party"
    groups: dict[str, list[Detail]] = {}
    for row in rows:
        key = getattr(row, field)
        groups.setdefault(key, []).append(row)
    return sorted(groups.items(), key=lambda item: (-sum((r.amount for r in item[1]), ZERO), item[0].casefold()))


def export_table(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with Path(path).open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(headers)
        for row in rows:
            writer.writerow([
                "'" + value if value.lstrip().startswith(("=", "+", "-", "@"))
                and re.fullmatch(r"-?\d+(?:\.\d+)?", value) is None else value
                for value in row
            ])


def export_details(path: Path, rows: list[Detail], warnings: list[str] | None = None) -> None:
    export_table(path, ["Source", "Record ID", "Date", "Customer / Supplier", "Reference",
                        "Description", "Category", "Amount", "Due Date", "Aging"], [
        [row.source, row.entity_id, row.record_date, row.party, row.reference, row.description,
         row.category, f"{row.amount:.2f}", row.due_date, row.aging]
        for row in rows
    ] + [
        ["WARNING", "", "", "", "", warning, "", "", "", ""] for warning in (warnings or [])
    ])
