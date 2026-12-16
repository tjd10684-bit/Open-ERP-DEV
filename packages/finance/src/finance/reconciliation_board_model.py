"""Reconciliation board data, derived from the existing allocation ledger."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from expense_tracker.expense_model import OWNER_FUNDS, iso_date
from invoicing.persistence import OWNER_ACCOUNT
from master_schedule.persistence import ensure_schema as ensure_schedule_schema
from qms_common.database import open_connection

from .reconciliation import (
    active_payee_rules, allocation_effect, amount, ensure_schema, month_report, party_key, payee_hint,
    period_report, source_record,
)

PAYMENT_DAYS = 7


def payment_scan(row) -> str:
    """Invoice Builder copies one scan per invoice as '<paid date> - <invoice> - <original name>'."""
    link = (row["payment_document"] or "").strip().replace("\\", "/")
    if not link:
        return ""
    folder, _, name = link.rpartition("/")
    prefix = f'{row["paid_date"]} - {row["invoice_number"]} - '
    return f"{folder}/{name.removeprefix(prefix)}".casefold()


def load_board(period_id: str = "", *, account_id=None, year=None, month=None) -> dict:
    with open_connection() as c:
        ensure_schema(c)
        ensure_schedule_schema(c)
        c.commit()
        c.execute("BEGIN")
        report = month_report(c, account_id, year, month) if account_id else period_report(c, period_id)
        allocations = defaultdict(list)
        for row in c.execute("SELECT * FROM finance_bank_allocations"):
            allocations[(row["source"], row["source_id"])].append(dict(row))
        visible_ids = {entry["id"] for entry in report["entries"]}
        period = report["period"]
        suppliers = dict(c.execute("SELECT id,name FROM expense_suppliers"))
        first_bank_date = c.execute(
            "SELECT MIN(date) FROM finance_bank_transactions WHERE account_id=?", (report["account"]["id"],)
        ).fetchone()[0] or ""
        outside_expenses = {}
        payments = defaultdict(list)
        cards = {"Expense": [], "Invoice": []}
        for kind, table in (("Expense", "expense_purchases"), ("Invoice", "invoices")):
            for row in c.execute(f"SELECT * FROM {table}").fetchall():
                identity = row["id"]
                linked = allocations[(kind, identity)]
                if kind == "Expense" and row["paid_from"] == OWNER_FUNDS and not linked:
                    continue
                if kind == "Invoice" and row["paid_date"] and row["payment_method"] == OWNER_ACCOUNT and not linked:
                    continue
                in_period = any(item["transaction_id"] in visible_ids for item in linked)
                total, fingerprint, when, reference, description = source_record(c, kind, identity)
                used = sum((amount(item["amount"]) for item in linked), Decimal("0"))
                stale = any(item["source_hash"] != fingerprint for item in linked) or used > abs(total)
                # A paid date is not a bank match: paid invoices stay from their paid date until matched,
                # except those paid before this account's bank records begin.
                if kind == "Invoice" and row["paid_date"] and not in_period and (
                    (used >= abs(total) and not stale)
                    or not first_bank_date <= iso_date(row["paid_date"]) <= period["ends"]
                ):
                    continue
                expense_date = iso_date(row["expense_date"]) if kind == "Expense" else ""
                # Earlier expenses stay on the board until fully matched; banks often post days later.
                carried = kind == "Expense" and expense_date < period["starts"] and (used < abs(total) or stale)
                if kind == "Expense" and not carried and not period["starts"] <= expense_date <= period["ends"]:
                    if in_period:
                        outside_expenses[identity] = {
                            "date": row["expense_date"], "reference": row["reference"],
                            "supplier": suppliers.get(row["supplier_id"], row["supplier_id"]),
                        }
                    continue
                if kind == "Expense" and used >= abs(total) and not in_period and not carried:
                    continue
                state = ("changed" if stale else "open" if not used else
                         "partial" if used < abs(total) else "matched")
                cards[kind].append({
                    "kind": kind, "id": identity, "date": when, "reference": reference,
                    "description": description, "total": total, "used": used,
                    "remaining": max(Decimal("0"), abs(total) - used), "state": state,
                    "hash": fingerprint,
                    "paid_date": row["paid_date"] if kind == "Invoice" else "",
                    "po": row["customer_po_number"] if kind == "Invoice" else "",
                    "party": party_key("Supplier", row["supplier_id"]) if kind == "Expense"
                    else party_key("Customer", row["customer"]),
                })
                if kind == "Invoice" and row["paid_date"] and payment_scan(row):
                    payments[(iso_date(row["paid_date"]), payment_scan(row))].append(cards[kind][-1])
        known = {(kind, item["id"]) for kind, items in cards.items() for item in items}
        for entry in report["entries"]:
            entry["outside_expense_links"] = []
            for allocation in entry["allocations"]:
                key = (allocation["source"], allocation["source_id"])
                if key[0] == "Expense" and key[1] in outside_expenses:
                    entry["outside_expense_links"].append({
                        **outside_expenses[key[1]], "id": key[1], "amount": allocation["amount"],
                    })
                    continue
                if key not in known:
                    cards[key[0]].append({
                        "kind": key[0], "id": key[1], "date": "", "reference": key[1],
                        "description": "Linked record is missing", "total": Decimal("0"),
                        "used": Decimal("0"), "remaining": Decimal("0"), "state": "changed",
                        "paid_date": "", "po": "", "hash": "", "party": None,
                    })
                    known.add(key)
        exceptions = [dict(row) for row in c.execute("""
            SELECT l.id, p.po_number, p.customer, l.part_number, l.quantity,
                   COALESCE(SUM(i.quantity_invoiced), 0) AS invoiced
            FROM shop_board_cards b
            JOIN purchase_order_line_items l ON l.id=b.line_id
            JOIN purchase_orders p ON p.id=l.purchase_order_id
            LEFT JOIN invoice_line_items i ON i.purchase_order_line_item_id=l.id
              AND i.invoice_id IN (SELECT id FROM invoices WHERE purchase_order_id=p.id)
            WHERE b.location='Delivered'
            GROUP BY l.id,p.po_number,p.customer,l.part_number,l.quantity
            HAVING COALESCE(SUM(i.quantity_invoiced), 0) < l.quantity
        """)]
        by_amount = defaultdict(list)
        for card in cards["Expense"] + cards["Invoice"]:
            if card["state"] == "changed" or card["remaining"] <= 0:
                continue
            direction = ("debit" if card["kind"] == "Expense" and card["total"] > 0 else
                         "credit" if (card["kind"] == "Invoice" and card["total"] > 0)
                         or (card["kind"] == "Expense" and card["total"] < 0) else None)
            if direction:
                by_amount[(direction, card["remaining"])].append(card)
        # Invoices sharing a paid date and payment scan were paid together; suggest them for one deposit.
        combined = []
        for (paid_date, _scan), group in payments.items():
            group = [card for card in group
                     if card["state"] != "changed" and card["remaining"] > 0 and card["total"] > 0]
            if len(group) > 1:
                combined.append((date.fromisoformat(paid_date),
                                 sum((card["remaining"] for card in group), Decimal("0")), group))
        suggestions = []
        payee_rules = active_payee_rules(c)
        for entry in report["entries"]:
            if entry["status"] not in ("Unresolved", "Partial match"):
                continue
            value = amount(entry["amount"])
            allocated = sum((allocation_effect(c, item["source"], item["source_id"],
                                               amount(item["amount"]), value)
                             for item in entry["allocations"]), Decimal("0"))
            remaining = abs(value) - allocated
            if remaining <= 0:
                continue
            linked = {(item["source"], item["source_id"]) for item in entry["allocations"]}
            direction = "debit" if value < 0 else "credit"
            matches = list(by_amount[(direction, remaining)])
            if direction == "credit":
                posted = date.fromisoformat(entry["date"])
                for paid_date, total, group in combined:
                    if total == remaining and abs((posted - paid_date).days) <= PAYMENT_DAYS:
                        matches += group
            # A payee hint raises an amount match to "strong" and rules out records for other payees.
            hint = payee_hint(payee_rules, entry["description"])
            for card in matches:
                if hint is not None and card["party"] != hint:
                    continue
                if (card["kind"], card["id"]) not in linked:
                    linked.add((card["kind"], card["id"]))
                    suggestions.append({"bank_id": entry["id"], "source": card["kind"], "source_id": card["id"],
                                        "confidence": "amount" if hint is None else "strong"})
    for kind in cards:
        cards[kind].sort(key=lambda card: (card["date"], card["reference"], card["id"]))
    return {"report": report, "expenses": cards["Expense"], "invoices": cards["Invoice"],
            "delivery_exceptions": exceptions, "suggestions": suggestions}
