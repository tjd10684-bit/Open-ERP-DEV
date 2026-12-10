import csv
import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from qms_common.database import DatabaseError
from expense_tracker.expense_model import (
    BUSINESS_FUNDS, DEFAULT_SUPPLIERS, OWNER_FUNDS, ExpenseLine, Purchase, iso_date, money, number,
)
from expense_tracker.persistence import ExpenseStore
from expense_tracker.reporting import Filters, breakdown, expense_rows, export_csv, filtered_rows, period_dates


def make_purchase(references, **kwargs):
    suppliers, categories = references
    return Purchase(
        supplier_id=suppliers["McMaster-Carr"], expense_date="2026-09-21", reference="00042",
        notes="Synthetic test receipt",
        lines=[
            ExpenseLine(category_id=categories["MATERIALS"], description="Test stock",
                        supplier_part="TEST-1", quantity=Decimal("2.5"), price=Decimal("10.125")),
            ExpenseLine(category_id=categories["OFFICE"], description="Test subscription",
                        pricing_mode="Flat Amount", quantity=None, price=Decimal("20")),
        ],
        tax=Decimal("3.17"), shipping=Decimal("0.00"), **kwargs,
    )


def test_schema_seeds_only_reference_lists_once(selected_database, references):
    assert len(ExpenseStore.references("suppliers")) == len(DEFAULT_SUPPLIERS)
    assert len(ExpenseStore.references("categories")) == 19
    assert ExpenseStore.all_purchases() == []
    assert references == (
        {row["name"]: row["id"] for row in ExpenseStore.references("suppliers")},
        {row["name"]: row["id"] for row in ExpenseStore.references("categories")},
    )


def test_supplier_choices_include_active_registry_suppliers_without_creating_payees(references):
    contact = Customer(name="MSI Viking", customer_code="MSV", is_customer=False, is_supplier=True)
    CustomerStore.save(contact)
    CustomerStore.save(Customer(name="Both", is_supplier=True))
    CustomerStore.save(Customer(name="Customer only"))
    CustomerStore.save(Customer(name="Inactive supplier", is_supplier=True, inactive=True))
    CustomerStore.save(Customer(name="   ", is_supplier=True))
    choices = ExpenseStore.supplier_choices()
    names = [row["name"] for row in choices]
    assert "MSI Viking" in names and "Both" in names
    assert "Customer only" not in names and "Inactive supplier" not in names
    assert "" not in names
    assert names == sorted(names, key=str.casefold)
    assert "MSV" in next(row for row in choices if row["name"] == "MSI Viking")["description"]
    assert {row["name"]: row["id"] for row in ExpenseStore.references("suppliers")} == references[0]
    assert CustomerStore.load(contact.entity_id) == contact


def test_supplier_choices_reuse_existing_names_and_respect_inactive_payees(references):
    supplier_id = references[0]["McMaster-Carr"]
    CustomerStore.save(Customer(name="mcmaster-carr", customer_code="MCM", is_supplier=True))
    CustomerStore.save(Customer(name="MCMASTER-CARR", is_supplier=True))
    matches = [row for row in ExpenseStore.supplier_choices() if row["name"].casefold() == "mcmaster-carr"]
    assert len(matches) == 1
    assert matches[0]["id"] == supplier_id
    assert "MCM" in matches[0]["description"]
    ExpenseStore.save_reference("suppliers", "McMaster-Carr", entity_id=supplier_id, active=False)
    assert not any(row["name"].casefold() == "mcmaster-carr" for row in ExpenseStore.supplier_choices())


def test_decimal_calculation_and_rounding(references):
    purchase = make_purchase(references)
    assert purchase.lines[0].total == Decimal("25.31")
    assert purchase.items_total == Decimal("45.31")
    assert purchase.total == Decimal("48.48")
    assert money("1.005") == Decimal("1.01")
    assert money("0.004") == Decimal("0.00")


@pytest.mark.parametrize("value", ["", "abc", "NaN", "Infinity", "-1", "1000000000001"])
def test_invalid_numbers_are_rejected(value):
    with pytest.raises(ValueError):
        number(value, "Amount")


def test_quantity_zero_rejected_but_fractional_quantity_supported(references):
    purchase = make_purchase(references)
    purchase.lines[0].quantity = Decimal(0)
    with pytest.raises(ValueError, match="greater than zero"):
        ExpenseStore.save(purchase)


def test_line_extension_limit_is_checked_before_save(references):
    purchase = make_purchase(references)
    purchase.lines[0].quantity = Decimal("1000000000000")
    with pytest.raises(ValueError, match="Line total is too large"):
        ExpenseStore.save(purchase)


@pytest.mark.parametrize("field,value", [
    ("supplier_id", ""), ("expense_date", "2026-02-30"), ("lines", []),
    ("tax", Decimal("-0.01")), ("shipping", Decimal("1.001")),
])
def test_invalid_purchases_not_saved(references, field, value):
    purchase = make_purchase(references)
    setattr(purchase, field, value)
    with pytest.raises(ValueError):
        ExpenseStore.save(purchase)
    assert ExpenseStore.all_purchases() == []


@pytest.mark.parametrize("field,value", [
    ("category_id", ""), ("price", Decimal("-1")), ("pricing_mode", "bad"),
    ("quantity", None),
])
def test_invalid_items_not_saved(references, field, value):
    purchase = make_purchase(references)
    setattr(purchase.lines[0], field, value)
    with pytest.raises(ValueError):
        ExpenseStore.save(purchase)


def test_blank_item_and_flat_quantity_rejected():
    with pytest.raises(ValueError, match="description"):
        ExpenseLine(category_id="x").validate()
    with pytest.raises(ValueError, match="must not have a quantity"):
        ExpenseLine(category_id="x", description="Test", pricing_mode="Flat Amount").validate()


def test_save_load_preserves_identity_precision_and_optional_charges(references):
    purchase = make_purchase(references)
    purchase.tax = None
    purchase.is_bill = True
    purchase.due_date = "2026-02-15"
    ExpenseStore.save(purchase)
    loaded = ExpenseStore.load(purchase.entity_id)
    assert loaded == purchase
    assert loaded.is_bill
    assert loaded.due_date == "2026-02-15"
    assert not loaded.duplicate().is_bill
    assert loaded.duplicate().due_date == ""
    assert loaded.tax is None
    assert loaded.shipping == Decimal(0)
    assert loaded.lines[0].price == Decimal("10.125")
    assert ExpenseStore.load("missing") is None


def test_edit_reorder_remove_and_created_time_preserved(selected_database, references):
    purchase = make_purchase(references)
    ExpenseStore.save(purchase)
    with sqlite3.connect(selected_database) as connection:
        created = connection.execute("SELECT created_at FROM expense_purchases").fetchone()[0]
    purchase.lines.reverse()
    purchase.lines[0].description = "Changed"
    ExpenseStore.save(purchase)
    assert ExpenseStore.load(purchase.entity_id).lines == purchase.lines
    purchase.lines.pop()
    ExpenseStore.save(purchase)
    with sqlite3.connect(selected_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM expense_lines").fetchone()[0] == 1
        assert connection.execute("SELECT created_at FROM expense_purchases").fetchone()[0] == created
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_failed_child_write_rolls_back_purchase_and_lines(references):
    original = make_purchase(references)
    ExpenseStore.save(original)
    other = original.duplicate()
    ExpenseStore.save(other)
    other.reference = "Do not persist"
    other.lines[0].entity_id = original.lines[0].entity_id
    with pytest.raises(DatabaseError):
        ExpenseStore.save(other)
    loaded = ExpenseStore.load(other.entity_id)
    assert loaded.reference == ""
    assert len(loaded.lines) == 2
    assert ExpenseStore.load(original.entity_id) == original


def test_duplicate_has_new_identities_and_no_reference(references):
    purchase = make_purchase(references)
    copy = purchase.duplicate()
    assert copy.entity_id != purchase.entity_id
    assert {line.entity_id for line in copy.lines}.isdisjoint(line.entity_id for line in purchase.lines)
    assert copy.reference == ""
    assert copy.expense_date == date.today().isoformat()
    assert copy.total == purchase.total
    copy.lines[0].description = "New"
    assert purchase.lines[0].description == "Test stock"


def test_paid_from_round_trips_resets_on_duplicate_and_is_expense_only(references):
    purchase = make_purchase(references, paid_from=OWNER_FUNDS)
    ExpenseStore.save(purchase)
    assert ExpenseStore.load(purchase.entity_id).paid_from == OWNER_FUNDS
    assert purchase.duplicate().paid_from == BUSINESS_FUNDS
    with pytest.raises(ValueError, match="Paid from"):
        make_purchase(references, paid_from="Cash").validate()
    with pytest.raises(ValueError, match="Only expenses"):
        make_purchase(references, kind="Supplier Credit", paid_from=OWNER_FUNDS).validate()


def test_bill_due_date_requires_an_expense_bill_with_a_valid_date(references):
    purchase = make_purchase(references)
    purchase.due_date = "2026-02-15"
    with pytest.raises(ValueError, match="Only bills"):
        purchase.validate()
    purchase.is_bill = True
    purchase.due_date = "2026-02-30"
    with pytest.raises(ValueError, match="Bill due date"):
        purchase.validate()
    purchase.kind = "Supplier Credit"
    purchase.due_date = "2026-02-15"
    with pytest.raises(ValueError, match="Only expenses"):
        purchase.validate()


def test_duplicate_warning_excludes_self_and_allows_multiple_dates(references):
    original = make_purchase(references)
    original.reference = "Order-A"
    ExpenseStore.save(original)
    assert ExpenseStore.duplicate_references(original) == []
    second = original.duplicate()
    second.reference = " order-a "
    assert len(ExpenseStore.duplicate_references(second)) == 1
    ExpenseStore.save(second)
    assert len(ExpenseStore.all_purchases()) == 2


def test_reference_rename_and_inactivation_preserve_history(references):
    purchase = make_purchase(references)
    ExpenseStore.save(purchase)
    suppliers, categories = references
    ExpenseStore.save_reference("suppliers", "Renamed supplier", entity_id=purchase.supplier_id, active=False)
    ExpenseStore.save_reference("categories", "Renamed material", entity_id=categories["MATERIALS"], active=False)
    ExpenseStore.save(purchase)
    assert ExpenseStore.load(purchase.entity_id) == purchase
    assert purchase.supplier_id not in [row["id"] for row in ExpenseStore.references("suppliers", active_only=True)]
    with pytest.raises(ValueError, match="active supplier"):
        ExpenseStore.save(purchase.duplicate())
    purchase.supplier_id = suppliers["Amazon"]
    fresh = purchase.duplicate()
    with pytest.raises(ValueError, match="active item category"):
        ExpenseStore.save(fresh)


def test_reference_validation_and_reserved_categories(references):
    _, categories = references
    with pytest.raises(ValueError, match="already exists"):
        ExpenseStore.save_reference("suppliers", "mcmaster-carr")
    with pytest.raises(ValueError, match="required"):
        ExpenseStore.save_reference("categories", "  ")
    for name in ("TAX", "SHIPPING"):
        with pytest.raises(ValueError, match="cannot"):
            ExpenseStore.save_reference("categories", name, entity_id=categories[name], active=False)
    purchase = make_purchase(references)
    purchase.lines[0].category_id = categories["TAX"]
    with pytest.raises(ValueError, match="Tax and Shipping"):
        ExpenseStore.save(purchase)


def test_filtered_totals_breakdowns_and_export_use_same_rows(references, tmp_path):
    purchase = make_purchase(references)
    ExpenseStore.save(purchase)
    rows = expense_rows(ExpenseStore.all_purchases(), ExpenseStore.references("suppliers"),
                        ExpenseStore.references("categories"))
    assert len(rows) == 4  # explicit zero shipping is preserved
    assert sum(row.amount for row in rows) == purchase.total
    filtered = filtered_rows(rows, Filters(category_id=references[1]["MATERIALS"]))
    assert len(filtered) == 1
    assert sum(row.amount for row in filtered) == Decimal("25.31")
    assert breakdown(filtered, "month") == [("2026-09", Decimal("25.31"))]
    assert breakdown(filtered, "supplier") == [("McMaster-Carr", Decimal("25.31"))]
    assert breakdown(filtered, "category") == [("MATERIALS", Decimal("25.31"))]
    destination = tmp_path / "filtered.csv"
    export_csv(destination, filtered)
    with destination.open(encoding="utf-8-sig", newline="") as stream:
        exported = list(csv.DictReader(stream))
    assert len(exported) == 1
    assert exported[0]["Amount"] == "25.31"
    assert exported[0]["Purchase Reference"] == "00042"
    assert exported[0]["Quantity"] == "2.5"


def test_search_and_date_supplier_filters(references):
    purchase = make_purchase(references)
    rows = expense_rows([purchase], ExpenseStore.references("suppliers"), ExpenseStore.references("categories"))
    assert len(filtered_rows(rows, Filters(search="test-1"))) == 1
    assert len(filtered_rows(rows, Filters(search="synthetic"))) == 4
    assert filtered_rows(rows, Filters(start="2026-09-22")) == []
    assert filtered_rows(rows, Filters(end="2026-09-20")) == []
    assert filtered_rows(rows, Filters(supplier_id=references[0]["Amazon"])) == []
    with pytest.raises(ValueError, match="must not be after"):
        filtered_rows(rows, Filters(start="2026-09-22", end="2026-09-20"))


def test_absent_charges_not_exported(references):
    purchase = make_purchase(references)
    purchase.tax = purchase.shipping = None
    assert len(expense_rows([purchase], ExpenseStore.references("suppliers"),
                           ExpenseStore.references("categories"))) == 2


def test_csv_text_is_literal_not_formula(references, tmp_path):
    purchase = make_purchase(references)
    purchase.lines[0].description = '=HYPERLINK("example")'
    rows = expense_rows([purchase], ExpenseStore.references("suppliers"), ExpenseStore.references("categories"))
    path = tmp_path / "literal.csv"
    export_csv(path, rows)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.DictReader(stream))[0]["Description"].startswith("'=")


def test_period_presets_leap_year_and_year_boundary():
    assert period_dates("Last Month", date(2024, 3, 1)) == ("2024-02-01", "2024-02-29")
    assert period_dates("Last Month", date(2026, 1, 2)) == ("2025-12-01", "2025-12-31")
    assert period_dates("This Year", date(2026, 10, 2)) == ("2026-01-01", "2026-10-02")
    assert period_dates("This Month", date(2026, 10, 2)) == ("2026-10-01", "2026-10-02")
    assert period_dates("All Dates") == ("", "")
    with pytest.raises(ValueError):
        iso_date("bad")


def test_receipt_column_is_added_to_older_databases_and_round_trips(selected_database, references):
    with sqlite3.connect(selected_database) as connection:
        ExpenseStore.references("suppliers")
        connection.execute("ALTER TABLE expense_purchases DROP COLUMN receipt")
    from expense_tracker.persistence import ensure_schema

    with sqlite3.connect(selected_database) as connection:
        ensure_schema(connection)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(expense_purchases)")}
    assert "receipt" in columns
    purchase = make_purchase(references, receipt="300 FINANCE/RECEIPTS/2026/r.pdf")
    ExpenseStore.save(purchase)
    assert ExpenseStore.load(purchase.entity_id).receipt == "300 FINANCE/RECEIPTS/2026/r.pdf"
    assert purchase.duplicate().receipt == ""


def test_saving_files_an_outside_receipt_in_the_finance_folder(references, tmp_path, monkeypatch):
    import tkinter as tk

    from expense_tracker import gui

    root_folder = tmp_path / "ERP"
    root_folder.mkdir()
    monkeypatch.setattr(gui, "_document_root", lambda: root_folder)
    receipt = tmp_path / "scan.pdf"
    receipt.write_text("receipt", encoding="utf-8")
    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.ExpenseTrackerFrame(root)
        screen.purchase = make_purchase(references)
        screen.supplier_var.set("McMaster-Carr")
        screen.receipt_var.set(str(receipt))

        link = screen._file_receipt()

        assert link == "300 FINANCE/RECEIPTS/2026/2026-09-21 - McMaster-Carr - scan.pdf"
        assert (root_folder / link).read_text(encoding="utf-8") == "receipt"
        assert receipt.exists()
        screen.receipt_var.set(link)
        assert screen._file_receipt() == link
        screen.receipt_var.set(str(root_folder / link))
        assert screen._file_receipt() == link
        screen.receipt_var.set(str(tmp_path / "missing.pdf"))
        with pytest.raises(ValueError, match="not found"):
            screen._file_receipt()
    finally:
        root.destroy()
