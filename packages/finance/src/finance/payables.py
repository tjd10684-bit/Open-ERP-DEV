"""Accounts-payable aging over explicitly designated vendor bills."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

from expense_tracker.expense_model import OWNER_FUNDS
from expense_tracker.persistence import ExpenseStore

from .reconciliation import amount, source_record


def accounts_payable(connection: sqlite3.Connection, as_of: str) -> list[dict]:
    try:
        if date.fromisoformat(as_of).isoformat() != as_of:
            raise ValueError
    except ValueError as error:
        raise ValueError("Accounts payable needs an as-of date in YYYY-MM-DD format.") from error

    suppliers = {
        row["id"]: row["name"]
        for row in ExpenseStore.references("suppliers", connection=connection)
    }
    purchases = ExpenseStore.all_purchases(connection=connection)
    rows = []
    for purchase in purchases:
        if not purchase.is_bill or purchase.kind != "Expense" or purchase.paid_from == OWNER_FUNDS:
            continue
        total, fingerprint, _source_date, reference, _description = source_record(
            connection, "Expense", purchase.entity_id
        )
        allocations = connection.execute(
            "SELECT amount,source_hash FROM finance_bank_allocations "
            "WHERE source='Expense' AND source_id=?",
            (purchase.entity_id,),
        ).fetchall()
        used = sum((amount(row["amount"]) for row in allocations), Decimal(0))
        stale = any(row["source_hash"] != fingerprint for row in allocations)
        overpaid = used > total
        paid = Decimal(0) if stale or overpaid else used
        remaining = total - paid
        if remaining <= 0:
            continue
        due_date = purchase.due_date
        if stale or overpaid:
            aging = "Payment match needs review"
            days_past_due = None
        elif not due_date:
            aging = "No due date"
            days_past_due = None
        else:
            days_past_due = (date.fromisoformat(as_of) - date.fromisoformat(due_date)).days
            if days_past_due <= 0:
                aging = "Current"
            elif days_past_due <= 30:
                aging = "1-30 days"
            elif days_past_due <= 60:
                aging = "31-60 days"
            elif days_past_due <= 90:
                aging = "61-90 days"
            else:
                aging = "Over 90 days"
        rows.append({
            "supplier": suppliers.get(purchase.supplier_id, purchase.supplier_id),
            "reference": reference or purchase.entity_id,
            "bill_date": purchase.expense_date,
            "due_date": due_date,
            "total": total,
            "paid": paid,
            "balance": remaining,
            "aging": aging,
            "days_past_due": days_past_due,
        })
    return sorted(rows, key=lambda row: (
        row["due_date"] or "9999-12-31", row["supplier"].casefold(), row["reference"].casefold(),
    ))
