import csv
import json
import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from expense_tracker.expense_model import ExpenseLine
from expense_tracker.persistence import ExpenseStore
from finance.tax import DATE_WARNING, UNMAPPED, export_report, load_report, save_mapping
from master_front_end.recovery import restore_database_from_exports
from qms_common import database


def test_all_costs_including_separate_charges_start_unmapped(transactions):
    purchase, _, _, categories = transactions
    report = load_report(2026, date(2026, 10, 26))
    assert len(report.rows) == 4
    assert report.totals == {UNMAPPED: Decimal("58")}
    assert {row.expense.purchase_id for row in report.rows} == {purchase.entity_id}
    assert {row.expense.category for row in report.rows} == {"MATERIALS", "OFFICE", "TAX", "SHIPPING"}
    assert all(row.receipt == "" for row in report.rows)
    assert not report.mappings


def test_saved_mapping_uses_category_uuid_and_does_not_change_purchase(transactions):
    purchase, _, _, categories = transactions
    before = ExpenseStore.load(purchase.entity_id)
    bucket = "Inventory / manufacturing costs - COGS review"
    save_mapping(categories["MATERIALS"], bucket)
    ExpenseStore.save_reference("categories", "Renamed raw stock", entity_id=categories["MATERIALS"], active=False)
    report = load_report(2026, date(2026, 10, 26))
    assert report.totals == {bucket: Decimal("40"), UNMAPPED: Decimal("18")}
    assert ExpenseStore.load(purchase.entity_id) == before
    assert report.mappings[categories["MATERIALS"]] == bucket
    save_mapping(categories["MATERIALS"], UNMAPPED)
    assert load_report(2026, date(2026, 10, 26)).totals == {UNMAPPED: Decimal("58")}


def test_year_boundaries_future_costs_and_exact_cent_rounding(transactions):
    purchase, _, _, categories = transactions
    for day in ("2025-12-31", "2026-12-31", "2027-01-01"):
        extra = purchase.duplicate()
        extra.expense_date = day
        extra.tax = extra.shipping = None
        extra.lines = [ExpenseLine(category_id=categories["OFFICE"], description="Boundary",
                                   price=Decimal(".335"), quantity=Decimal("3"))]
        ExpenseStore.save(extra)
    assert sum(load_report(2025, date(2026, 10, 26)).totals.values()) == Decimal("1.01")
    assert sum(load_report(2026, date(2026, 10, 26)).totals.values()) == Decimal("58")
    assert not load_report(2027, date(2026, 10, 26)).rows
    assert sum(load_report(2026, date(2027, 1, 2)).totals.values()) == Decimal("59.01")


@pytest.mark.parametrize("year", [1899, 9999])
def test_invalid_year_is_explicit(selected_database, year):
    with pytest.raises(ValueError, match="Tax year"):
        load_report(year, date(2026, 1, 1))


def test_invalid_mapping_is_not_persisted(transactions):
    _, _, _, categories = transactions
    with pytest.raises(ValueError, match="supported"):
        save_mapping(categories["OFFICE"], "Made up tax deduction")
    with pytest.raises(ValueError, match="no longer exists"):
        save_mapping("missing", "Advertising")
    assert not load_report(2026, date(2026, 10, 26)).mappings


def test_export_reconciles_and_retains_context_receipts_and_safe_text(transactions, tmp_path):
    purchase, _, _, categories = transactions
    purchase.reference = "=HYPERLINK(\"bad\")"
    purchase.notes = "@unsafe"
    purchase.receipt = "receipts/example.pdf"
    ExpenseStore.save(purchase)
    save_mapping(categories["OFFICE"], "Office expenses")
    report = load_report(2026, date(2026, 10, 26))
    target = tmp_path / "tax.csv"
    export_report(target, report)
    with target.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    summary = [row for row in rows if row["Record Type"] == "SUMMARY"]
    detail = [row for row in rows if row["Record Type"] == "DETAIL"]
    assert sum(Decimal(row["Gross Amount"]) for row in summary) == Decimal("58")
    assert sum(Decimal(row["Gross Amount"]) for row in detail) == Decimal("58")
    assert rows[0]["Notes / Assumptions"] == DATE_WARNING
    assert all(row["Reference"].startswith("'=") for row in detail)
    assert all(row["Notes / Assumptions"].startswith("'@") for row in detail)
    assert all(row["Receipt Link"] == purchase.receipt for row in detail)
    assert all(row["Assumed Paid Date"] == purchase.expense_date for row in detail)
    assert all(row["Purchase ID"] == purchase.entity_id for row in detail)


def test_mapping_snapshot_json_recovery_and_older_snapshot_compatibility(
    transactions, selected_database, tmp_path, monkeypatch,
):
    _, _, _, categories = transactions
    save_mapping(categories["OFFICE"], "Office expenses")
    snapshot = database.create_recovery_snapshot(selected_database)
    payload = json.loads((snapshot / "finance.json").read_text(encoding="utf-8"))
    assert payload["tables"]["finance_tax_mappings"][0]["category_id"] == categories["OFFICE"]
    target = tmp_path / "restored.sqlite3"
    restore_database_from_exports(target, snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assert load_report(2026, date(2026, 10, 26)).mappings[categories["OFFICE"]] == "Office expenses"
    # Pre-tax-page Finance snapshots did not contain the optional mapping table.
    payload["tables"].pop("finance_tax_mappings")
    (snapshot / "finance.json").write_text(json.dumps(payload), encoding="utf-8")
    old_target = tmp_path / "old-restored.sqlite3"
    restore_database_from_exports(old_target, snapshot)
    monkeypatch.setattr(database, "_database_path", old_target)
    assert not load_report(2026, date(2026, 10, 26)).mappings
    with sqlite3.connect(old_target) as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


def test_tax_report_first_open_initializes_schema(selected_database):
    report = load_report(2026, date(2026, 10, 26))
    assert report.rows == []
    assert report.totals == {}


def test_unknown_saved_mapping_is_not_silently_treated_as_deductible(transactions):
    load_report(2026, date(2026, 10, 26))
    with database.open_connection() as connection:
        category = transactions[3]["OFFICE"]
        connection.execute("INSERT INTO finance_tax_mappings VALUES (?,?,?)", (category, "invalid", "2026-01-01"))
    with pytest.raises(ValueError, match="Unknown saved tax categories"):
        load_report(2026, date(2026, 10, 26))
