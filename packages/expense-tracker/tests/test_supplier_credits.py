import csv
import json
import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from expense_tracker.expense_model import CreditAllocation, ExpenseLine, Purchase
from expense_tracker.persistence import ExpenseStore, ensure_schema
from expense_tracker.reporting import breakdown, expense_rows, export_csv
from finance.persistence import load_data
from finance.tax import load_report
from master_front_end.recovery import restore_database_from_exports
from qms_common import database


def record(references, amount="100", **kwargs):
    suppliers, categories = references
    return Purchase(supplier_id=suppliers["McMaster-Carr"], expense_date="2026-01-05",
                    lines=[ExpenseLine(category_id=categories["TOOLING"], description="Synthetic tooling",
                                       quantity=Decimal(1), price=Decimal(amount))], **kwargs)


def test_credit_roundtrip_signed_reports_tax_and_duplicate(references, tmp_path):
    purchase = record(references)
    ExpenseStore.save(purchase)
    credit = record(references, "20", kind="Supplier Credit", tax=Decimal("1.20"),
                    shipping=Decimal("2.00"), receipt="300 FINANCE/RECEIPTS/2026/credit.pdf",
                    credit_allocations=[CreditAllocation(purchase.entity_id, Decimal("20"))])
    ExpenseStore.save(credit)
    assert ExpenseStore.load(credit.entity_id) == credit
    assert credit.total == Decimal("23.20")
    assert credit.signed_total == Decimal("-23.20")
    assert credit.duplicate().kind == "Supplier Credit"
    assert credit.duplicate().credit_allocations == []
    assert credit.duplicate().receipt == ""
    rows = expense_rows(ExpenseStore.all_purchases(), ExpenseStore.references("suppliers"),
                        ExpenseStore.references("categories"))
    assert sum(r.amount for r in rows) == Decimal("76.80")
    assert sum(v for _, v in breakdown(rows, "supplier")) == Decimal("76.80")
    path = tmp_path / "credits.csv"
    export_csv(path, rows)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        values = list(csv.DictReader(stream))
    assert any(r["Record Type"] == "Supplier Credit" and r["Amount"] == "-20.00" for r in values)
    assert sum(r.amount for r in load_data().expenses) == Decimal("76.80")
    tax = load_report(2026, date(2026, 12, 31))
    assert sum(tax.totals.values()) == Decimal("76.80")
    assert any(r.receipt == credit.receipt for r in tax.rows if r.expense.amount < 0)
    assert ExpenseStore.credit_status(credit.entity_id)["remaining"] == Decimal("23.20")


@pytest.mark.parametrize("change", ["supplier", "kind", "total", "date", "duplicate", "negative"])
def test_invalid_allocations_roll_back(references, change):
    purchase = record(references)
    ExpenseStore.save(purchase)
    credit = record(references, "20", kind="Supplier Credit",
                    credit_allocations=[CreditAllocation(purchase.entity_id, Decimal("10"),
                                                         "Applied to Purchase", "2026-01-06")])
    if change == "supplier":
        credit.supplier_id = references[0]["Amazon"]
    elif change == "kind":
        credit.kind = "Expense"
    elif change == "total":
        credit.credit_allocations[0].amount = Decimal("21")
    elif change == "date":
        credit.credit_allocations[0].applied_date = "2026-01-01"
    elif change == "duplicate":
        credit.credit_allocations *= 2
    else:
        credit.credit_allocations[0].amount = Decimal("-1")
    with pytest.raises(ValueError):
        ExpenseStore.save(credit)
    assert ExpenseStore.load(credit.entity_id) is None
    assert len(ExpenseStore.all_purchases()) == 1


def test_applications_capacity_multiple_purchases_and_guards(references):
    first, second = record(references, "10"), record(references, "20")
    ExpenseStore.save(first)
    ExpenseStore.save(second)
    credit = record(references, "25", kind="Supplier Credit", credit_allocations=[
        CreditAllocation(first.entity_id, Decimal("10"), "Applied to Purchase", "2026-01-06"),
        CreditAllocation(second.entity_id, Decimal("15"), "Applied to Purchase", "2026-01-06"),
    ])
    ExpenseStore.save(credit)
    status = ExpenseStore.credit_status(credit.entity_id)
    assert status["applied"] == 25 and status["remaining"] == 0
    other = record(references, "1", kind="Supplier Credit", credit_allocations=[
        CreditAllocation(first.entity_id, Decimal("1"), "Applied to Purchase", "2026-01-06")])
    with pytest.raises(ValueError, match="unpaid/unmatched"):
        ExpenseStore.save(other)
    first.expense_date = "2026-01-07"
    with pytest.raises(ValueError, match="application date"):
        ExpenseStore.save(first)
    first.expense_date = "2026-01-05"
    first.lines[0].price = Decimal("5")
    with pytest.raises(ValueError, match="exceed"):
        ExpenseStore.save(first)
    second.supplier_id = references[0]["Amazon"]
    with pytest.raises(ValueError, match="supplier"):
        ExpenseStore.save(second)
    credit.kind = "Expense"
    credit.credit_allocations = []
    with pytest.raises(ValueError, match="cannot change"):
        ExpenseStore.save(credit)


def test_legacy_schema_defaults_to_expenses_and_upgrade_idempotent(selected_database):
    with database.open_connection() as c:
        c.execute("CREATE TABLE expense_purchases (id TEXT PRIMARY KEY, supplier_id TEXT NOT NULL, "
                  "expense_date TEXT, reference TEXT, notes TEXT, tax TEXT, shipping TEXT, "
                  "created_at TEXT, updated_at TEXT)")
        c.execute("INSERT INTO expense_purchases VALUES ('old','supplier','2026-01-01','','',NULL,NULL,'','')")
        ensure_schema(c)
        assert c.execute("SELECT kind,receipt,paid_from FROM expense_purchases").fetchone()[:] == (
            "Expense", "", "Business account")
        ensure_schema(c)
        assert not c.execute("SELECT * FROM expense_credit_allocations").fetchall()


def test_credit_recovery_and_incomplete_snapshot_rejected(references, selected_database, tmp_path):
    purchase = record(references)
    ExpenseStore.save(purchase)
    credit = record(references, "20", kind="Supplier Credit", credit_allocations=[
        CreditAllocation(purchase.entity_id, Decimal("20"), "Applied to Purchase", "2026-01-06")])
    ExpenseStore.save(credit)
    snapshot = database.create_recovery_snapshot(selected_database)
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with sqlite3.connect(target) as c:
        assert c.execute("SELECT kind FROM expense_purchases WHERE id=?", (credit.entity_id,)).fetchone()[0] == "Supplier Credit"
        assert c.execute("SELECT amount FROM expense_credit_allocations").fetchone()[0] == "20"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
    path = snapshot / "expense_tracker.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["tables"].pop("expense_credit_allocations")
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(database.DatabaseError, match="credit allocations"):
        restore_database_from_exports(tmp_path / "incomplete.sqlite3", snapshot)


def test_legacy_expense_export_without_kind_or_credit_table_restores(references, selected_database, tmp_path):
    purchase = record(references)
    ExpenseStore.save(purchase)
    snapshot = database.create_recovery_snapshot(selected_database)
    path = snapshot / "expense_tracker.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["tables"].pop("expense_credit_allocations")
    for row in payload["tables"]["expense_purchases"]:
        row.pop("kind")
    path.write_text(json.dumps(payload), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "legacy.sqlite3", snapshot)
    with sqlite3.connect(target) as c:
        assert c.execute("SELECT kind FROM expense_purchases").fetchone()[0] == "Expense"


def test_invalid_credit_settlement_export_rejected(references, selected_database, tmp_path):
    purchase = record(references)
    ExpenseStore.save(purchase)
    credit = record(references, "20", kind="Supplier Credit", credit_allocations=[
        CreditAllocation(purchase.entity_id, Decimal("20"), "Applied to Purchase", "2026-01-06")])
    ExpenseStore.save(credit)
    snapshot = database.create_recovery_snapshot(selected_database)
    path = snapshot / "expense_tracker.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["tables"]["expense_credit_allocations"][0]["amount"] = "21"
    path.write_text(json.dumps(payload), encoding="utf-8")
    target = tmp_path / "invalid.sqlite3"
    with pytest.raises(database.DatabaseError, match="supplier credits are invalid"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()
