from datetime import date
from decimal import Decimal
import json
import sqlite3
import tkinter as tk

import pytest

from crystal_ball.persistence import CrystalBallStore
from finance import gui
from finance.finance_model import REVENUE_BASES, Scenario, forecast
from finance.persistence import load_data
from finance.reporting import details, export_details
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from master_front_end.recovery import restore_database_from_exports
from po_builder.persistence import PurchaseOrderStore, historical_unit_prices
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import DatabaseError, create_recovery_snapshot, open_connection
from qms_common.theme import DARK, LIGHT, apply_theme, palette


@pytest.fixture
def historical(transactions):
    po = PurchaseOrder(po_number="OLD-2025", customer="Historical Customer", date_received="2025-02-03")
    po.add_line_item("OLD-PART", "A", 3, "2025-03-10")
    PurchaseOrderStore.save(po)
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    with open_connection() as connection:
        connection.execute(
            "INSERT INTO historical_order_line_prices "
            "(line_id,purchase_order_id,unit_price,source_total,batch_id,source_reference) VALUES (?,?,?,?,?,?)",
            (po.line_items[0].entity_id, po.entity_id, "12.50", "39.00", "BATCH", "MASTER 2025 row 2"),
        )
    return po


def test_historical_prices_feed_crystal_ball_but_not_accounting_or_forecasts(historical):
    parts = CrystalBallStore.load_parts()
    part = next(p for p in parts if p.part_number == "OLD-PART")
    assert part.revenue(2025) == pytest.approx(37.50)
    assert part.orders[0].unit_price == 12.50
    data = load_data()
    assert len(data.revenues) == 1  # Only the real synthetic invoice from transactions.
    assert all(r.po_number != "OLD-2025" for r in data.receivables(date(2026, 10, 15)))
    assert all(r.po_number != "OLD-2025" for r in data.orders)
    assert all(r.po_number != "OLD-2025" for r in data.schedule)
    for basis in REVENUE_BASES:
        assert not any(r.reference == "OLD-2025" for r in data.timed_revenue(basis, date(2026, 10, 15))[0])
    assert sum(r.revenue for r in data.actuals(2025)) == 0
    result = forecast(data, Scenario(year=2025, start_month=1), date(2026, 10, 15))
    assert sum(r.revenue for r in result.months) == 0
    assert result.tax_reserve == 0
    rows = data.historical_values(2025, [2], date(2026, 10, 15))
    assert len(rows) == 1
    assert rows[0].amount == Decimal("37.50")
    assert "not evidence" in rows[0].description
    assert data.historical_values(2025, [3], date(2026, 10, 15)) == []
    assert data.historical_values(2025, [2], date(2025, 2, 1)) == []


def test_historical_breakdown_export_and_price_survives_po_save(historical, tmp_path):
    PurchaseOrderStore.save(historical)
    data = load_data()
    rows = details(data, "Historical Orders", 2025, [2], date(2026, 10, 15))
    assert len(rows) == 1
    assert rows[0].amount == Decimal("37.50")
    assert rows[0].source == "PO"
    path = tmp_path / "history.csv"
    export_details(path, rows)
    assert "Historical order value" in path.read_text(encoding="utf-8-sig")
    assert "37.50" in path.read_text(encoding="utf-8-sig")
    historical.line_items.clear()
    historical.add_line_item("Replacement", "", 1, "2025-03-10")
    PurchaseOrderStore.save(historical)
    with open_connection() as connection:
        assert not historical_unit_prices(connection)


def test_historical_prices_recover_from_json_exports(historical, selected_database, tmp_path, monkeypatch):
    snapshot = create_recovery_snapshot(selected_database)
    export = json.loads((snapshot / "po_builder.json").read_text())
    assert export["tables"]["historical_order_line_prices"][0]["unit_price"] == "12.50"
    target = tmp_path / "recovered.sqlite3"
    restore_database_from_exports(target, snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assert load_data().historical_orders[0].amount == Decimal("37.50")
    with sqlite3.connect(target) as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "invalid"])
def test_invalid_historical_price_fails_explicitly(historical, value):
    with open_connection() as connection:
        connection.execute("UPDATE historical_order_line_prices SET unit_price=?", (value,))
    with pytest.raises(DatabaseError, match="Invalid historical unit price"):
        load_data()
    with pytest.raises(DatabaseError, match="Invalid historical unit price"):
        CrystalBallStore.load_parts()


def test_real_invoice_price_takes_precedence_over_imported_estimate(historical):
    invoice = Invoice(
        invoice_number="REAL-OLD", date="2025-03-12", customer=historical.customer,
        purchase_order_id=historical.entity_id, customer_po_number=historical.po_number,
    )
    invoice.add_line_item(historical.line_items[0].entity_id, "OLD-PART", "A", 3, 20)
    InvoiceStore.save(invoice)
    part = next(p for p in CrystalBallStore.load_parts() if p.part_number == "OLD-PART")
    assert part.revenue(2025) == 60
    data = load_data()
    assert sum(r.revenue for r in data.actuals(2025)) == Decimal("60")
    assert data.historical_orders[0].amount == Decimal("37.50")


def test_workbook_year_preserves_dates_and_historical_timing_choices(historical):
    historical.date_received = "2023-10-04"
    historical.line_items[0].due_date = "2024-03-10"
    PurchaseOrderStore.save(historical)
    with open_connection() as connection:
        connection.execute("UPDATE historical_order_line_prices SET reporting_year=2024")
    part = next(p for p in CrystalBallStore.load_parts() if p.part_number == "OLD-PART")
    assert part.quantity(2024) == 3
    assert part.quantity(2023) == 0
    assert part.revenue(2024) == 37.50
    assert part.orders[0].order_date == "2023-10-04"
    assert 2024 in part.data_years()
    data = load_data()
    received = data.historical_values(2023, [10], date(2026, 1, 1), "PO Received Date")
    due = data.historical_values(2024, [3], date(2026, 1, 1), "PO Line Due Date")
    assert received[0].record_date == "2023-10-04"
    assert due[0].record_date == "2024-03-10"
    assert due[0].due_date == "2024-03-10"
    assert due[0].amount == received[0].amount == Decimal("37.50")
    assert "Received 2023-10-04; due 2024-03-10" in due[0].description
    assert data.historical_values(2024, [10], date(2026, 1, 1)) == []
    assert data.historical_values(2023, [3], date(2026, 1, 1), "PO Line Due Date") == []
    rows = details(data, "Historical Orders", 2023, [10], date(2026, 1, 1), "PO Received Date")
    assert len(rows) == 1
    assert rows[0].record_date == "2023-10-04"
    assert data.historical_values(2024, [3], date(2026, 1, 1), "Expected Payment Date") == []


@pytest.mark.parametrize("reporting_year", [None, 2024, 2025, 2022])
@pytest.mark.parametrize("basis", REVENUE_BASES)
def test_cross_year_periods_follow_selected_source_date(historical, reporting_year, basis, tmp_path):
    historical.date_received = "2024-12-17"
    historical.line_items[0].due_date = "2025-02-12"
    PurchaseOrderStore.save(historical)
    with open_connection() as connection:
        connection.execute(
            "UPDATE historical_order_line_prices SET reporting_year=?", (reporting_year,)
        )
    part = next(p for p in CrystalBallStore.load_parts() if p.part_number == "OLD-PART")
    assert part.quantity(2024) == 0
    assert part.quantity(2025) == 3
    assert part.orders[0].order_date == "2024-12-17"
    assert part.orders[0].due_date == "2025-02-12"
    data = load_data()
    due_basis = basis == "PO Line Due Date"
    year, month = (2025, 2) if due_basis else (2024, 12)
    today = date(2026, 1, 1)
    rows = data.historical_values(year, [month], today, basis)
    if basis == "Reconciled Cash":
        assert rows == []
        assert details(data, "Historical Orders", year, [month], today, basis) == []
        return
    assert len(rows) == 1
    assert rows[0].record_date == ("2025-02-12" if due_basis else "2024-12-17")
    assert rows[0].amount == Decimal("37.50")
    assert data.historical_values(2024 if due_basis else 2025, [month], today, basis) == []
    assert data.historical_values(year, [12 if due_basis else 2], today, basis) == []
    assert data.historical_values(year, [month], date(2024, 12, 16), basis) == []
    exported = details(data, "Historical Orders", year, [month], today, basis)
    assert len(exported) == 1
    assert exported[0].record_date == rows[0].record_date
    path = tmp_path / "cross-year.csv"
    export_details(path, exported)
    assert rows[0].record_date in path.read_text(encoding="utf-8-sig")


def test_reporting_year_and_both_dates_survive_recovery(historical, selected_database, tmp_path, monkeypatch):
    historical.date_received = "2023-10-04"
    historical.line_items[0].due_date = "2024-03-10"
    PurchaseOrderStore.save(historical)
    with open_connection() as connection:
        connection.execute("UPDATE historical_order_line_prices SET reporting_year=2024")
    target = tmp_path / "reporting-year.sqlite3"
    restore_database_from_exports(target, create_recovery_snapshot(selected_database))
    monkeypatch.setattr(database, "_database_path", target)
    part = next(p for p in CrystalBallStore.load_parts() if p.part_number == "OLD-PART")
    assert part.quantity(2024) == 3
    assert part.orders[0].order_date == "2023-10-04"
    assert load_data().historical_values(2024, [3], date(2026, 1, 1), "PO Line Due Date")[0].amount == Decimal("37.50")


def test_finance_displays_separate_historical_series_and_breakdown(historical, monkeypatch):
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: pytest.fail(str(args)))
    root = tk.Tk()
    root.geometry("1200x850")
    try:
        screen = gui.FinanceFrame(root)
        screen.pack(fill="both", expand=True)
        screen.year_var.set("2025")
        screen.period_var.set("Full Year")
        screen.refresh()
        root.update()
        assert "Historical order value (separate): $37.50" in screen.overview_summary.get()
        assert "not included in revenue" in screen.overview_note.get()
        series = screen.comparison_chart.series[-1]
        assert series[0] == "Historical Orders"
        assert series[1][1] == Decimal("37.50")
        assert series[2] == "historical"
        for theme in (DARK, LIGHT):
            apply_theme(root, theme)
            root.update()
            assert palette()["historical"] != palette()["charge"]
        columns = list(screen.month_tree["columns"])
        assert screen.month_tree.item("2", "values")[columns.index("historical")] == "$37.50"
        screen.view_var.set("Historical Orders")
        screen._change_view()
        assert len(screen._detail_rows) == 1
        assert "not invoiced revenue" in screen.breakdown_hint.get()
        screen.period_var.set("March")
        screen.refresh()
        assert screen._detail_rows == []
        screen.revenue_basis_var.set("PO Line Due Date")
        screen.refresh()
        assert len(screen._detail_rows) == 1
        assert screen._detail_rows[0].record_date == "2025-03-10"
        assert "Historical order value (separate): $37.50" in screen.overview_summary.get()
        assert screen.comparison_chart.series[-1][1] == [Decimal("37.50")]
    finally:
        root.destroy()


def test_finance_cross_year_chart_monthly_and_breakdown_follow_basis(historical, monkeypatch):
    historical.date_received = "2024-12-17"
    historical.line_items[0].due_date = "2025-02-12"
    PurchaseOrderStore.save(historical)
    with open_connection() as connection:
        connection.execute("UPDATE historical_order_line_prices SET reporting_year=2025")
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: pytest.fail(str(args)))
    root = tk.Tk()
    try:
        screen = gui.FinanceFrame(root)
        screen.pack(fill="both", expand=True)
        screen.period_var.set("Full Year")
        screen.view_var.set("Historical Orders")
        screen._change_view()
        for basis, year, month in (("PO Received Date", 2024, 12), ("PO Line Due Date", 2025, 2)):
            screen.year_var.set(str(year))
            screen.revenue_basis_var.set(basis)
            screen.refresh()
            root.update()
            assert "Historical order value (separate): $37.50" in screen.overview_summary.get()
            values = screen.comparison_chart.series[-1][1]
            assert values[month - 1] == Decimal("37.50")
            assert sum(values) == Decimal("37.50")
            columns = list(screen.month_tree["columns"])
            assert screen.month_tree.item(str(month), "values")[columns.index("historical")] == "$37.50"
            assert len(screen._detail_rows) == 1
            assert screen._detail_rows[0].record_date.startswith(str(year))
            screen.year_var.set(str(2025 if year == 2024 else 2024))
            screen.refresh()
            assert screen._detail_rows == []
            assert sum(screen.comparison_chart.series[-1][1]) == 0
    finally:
        root.destroy()
