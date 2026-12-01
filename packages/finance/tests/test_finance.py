import csv
import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from expense_tracker.expense_model import ZERO
from expense_tracker.reporting import ExpenseRow
from finance.finance_model import (
    Adjustment, BudgetItem, FinanceData, Revenue, Scenario, forecast,
)
from finance.persistence import ScenarioStore, load_data
from finance.reporting import details, export_details, export_table, grouped
from master_schedule.schedule_model import BLANKET, InvoiceRef, ScheduleRow
from qms_common.database import DatabaseError

D = Decimal
TODAY = date(2026, 10, 2)


def revenue(**kwargs):
    values = dict(entity_id="i1", invoice_number="TEST-1", customer="Synthetic",
                  invoice_date="2026-01-01", paid_date="", terms="NET30", amount=D("100"))
    values.update(kwargs)
    return Revenue(**values)


def expense(**kwargs):
    values = dict(
        purchase_id="p1", line_id="l1", expense_date="2026-01-05", supplier_id="s1", supplier="Test supplier",
        reference="TEST", notes="", line="1", supplier_part="", description="Test",
        pricing_mode="Flat Amount", quantity=None, price=D("20"), amount=D("20"),
        category_id="cat-office", category="OFFICE",
    )
    values.update(kwargs)
    return ExpenseRow(**values)


def schedule(**kwargs):
    values = dict(line_id="line", purchase_order_id="po", po_number="TEST-PO", customer="Synthetic",
                  part_number="TEST-PART", revision="A", quantity=10, due_date="2026-11-15", quoted_price=25)
    values.update(kwargs)
    return ScheduleRow(**values)


def data(revenues=None, expenses=None, schedules=None):
    return FinanceData(revenues or [], expenses or [], schedules or [],
                       [{"id": "cat-office", "name": "OFFICE"}])


def test_default_scenario_prefills_exact_workbook_assumptions_only(selected_database):
    summaries = ScenarioStore.list_summaries()
    assert len(summaries) == 1
    scenario = ScenarioStore.load(summaries[0]["id"])
    assert scenario.name == "Base Plan"
    assert scenario.tax_percent == D(40)
    assert sum(b.monthly_equivalent for b in scenario.budgets) == 0
    assert [(b.name, b.monthly_equivalent) for b in scenario.budgets] == [
        ("Website", 0), ("Email", 0), ("Software", 0),
        ("Rent", 0), ("Salary", 0), ("Employee", 0),
    ]
    assert not scenario.adjustments
    assert scenario.monthly_revenue == scenario.monthly_purchases == 0
    with sqlite3.connect(selected_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM expense_purchases").fetchone()[0] == 0
    assert ScenarioStore.load(scenario.entity_id) == scenario


def test_scenario_round_trip_and_duplicate_names(selected_database):
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    scenario.year = 2027
    scenario.start_month = 4
    scenario.monthly_revenue = D("1200.25")
    scenario.include_schedule = False
    scenario.budgets[0].starts = "2027-04-02"
    scenario.budgets[0].ends = "2027-12-30"
    scenario.adjustments = [Adjustment("Expected new order", 7, "Revenue", D("10000"))]
    ScenarioStore.save(scenario)
    assert ScenarioStore.load(scenario.entity_id) == scenario
    duplicate = replace(scenario, entity_id="other", name="base plan")
    with pytest.raises(ValueError, match="already exists"):
        ScenarioStore.save(duplicate)


def test_scenario_edit_preserves_existing_actuals_and_atomic_children(transactions, selected_database):
    from expense_tracker.persistence import ExpenseStore
    from invoicing.persistence import InvoiceStore
    purchase, po, invoice, _ = transactions
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    first = scenario.budgets[0].entity_id
    scenario.budgets.reverse()
    scenario.budgets.pop()
    ScenarioStore.save(scenario)
    assert ScenarioStore.load(scenario.entity_id).budgets == scenario.budgets
    assert ExpenseStore.load(purchase.entity_id) == purchase
    assert InvoiceStore.load(invoice.entity_id).total == 100
    assert first not in [b.entity_id for b in ScenarioStore.load(scenario.entity_id).budgets]


def test_actual_revenue_expenses_and_partial_schedule_come_from_sources(transactions):
    purchase, po, invoice, _ = transactions
    loaded = load_data()
    result = loaded.actuals(2026, as_of=TODAY)[0]
    assert result.revenue == D(100)
    assert result.expenses == D(58)
    assert result.net == D(42)
    assert result.margin == D(42)
    assert result.invoice_count == result.expense_count == 1
    assert len(loaded.expenses) == 4
    scenario = Scenario(year=2026, start_month=11)
    projected = forecast(loaded, scenario, TODAY)
    assert projected.months[10].scheduled == D(150)
    assert projected.months[10].revenue == D(150)
    assert projected.pipeline[0]["quantity"] == 6


@pytest.mark.parametrize("field,value", [
    ("name", ""), ("year", 0), ("start_month", 0), ("start_month", 14),
    ("tax_percent", D("-1")), ("tax_percent", D("101")), ("tax_percent", D("NaN")),
    ("monthly_revenue", D("-1")), ("monthly_purchases", D("1.001")),
])
def test_invalid_scenarios_rejected(field, value):
    scenario = Scenario()
    setattr(scenario, field, value)
    with pytest.raises(ValueError):
        scenario.validate()


def test_adjustment_before_forecast_rejected():
    with pytest.raises(ValueError, match="before the forecast"):
        Scenario(year=2026, start_month=11, adjustments=[Adjustment("Bad timing", 10, amount=D(5))]).validate()


def test_budget_bases_dates_and_validation():
    item = BudgetItem(name="Website", category_id="x", basis="Annual", amount=D(300))
    assert item.monthly_equivalent == D(25)
    item.basis = "Hourly"
    item.amount, item.hours_per_week, item.weeks_per_month = D(20), D(10), D(4)
    assert item.monthly_equivalent == D(800)
    item.weeks_per_month = D(52) / 12
    assert item.monthly_equivalent == D("866.67")
    item.starts, item.ends = "2026-11-15", "2026-11-20"
    assert item.applies(2026, 11)
    assert not item.applies(2026, 10)
    item.ends = "2026-10-20"
    with pytest.raises(ValueError, match="must not be after"):
        item.validate()


def test_actual_history_excludes_future_and_no_records_not_margin_zero():
    loaded = data(
        [revenue(), revenue(entity_id="future", invoice_date="2026-12-01", amount=D(200))],
        [expense()],
    )
    actual = loaded.actuals(2026, as_of=TODAY)
    assert actual[0].net == D(80)
    assert actual[1].margin is None
    assert actual[11].revenue == 0
    assert loaded.actuals(2025, as_of=TODAY)[0].revenue == 0


@pytest.mark.parametrize("terms,invoice_date,expected", [
    ("NET30", "2026-10-01", "Not Due"),
    ("NET30", "2026-09-01", "1-30 Days"),
    ("NET30", "2026-08-01", "31-60 Days"),
    ("NET30", "2026-07-01", "61-90 Days"),
    ("NET30", "2026-01-01", "90+ Days"),
    ("???", "2026-01-01", "Due Date Unknown"),
    ("2/10 NET 30", "2026-09-01", "1-30 Days"),
])
def test_aging_buckets_and_unknown_terms_remain_visible(terms, invoice_date, expected):
    row = revenue(terms=terms, invoice_date=invoice_date)
    assert row.aging(TODAY) == expected
    assert row.outstanding(TODAY)


def test_receivables_asof_paid_and_future_dates():
    loaded = data([
        revenue(entity_id="unpaid"), revenue(entity_id="paid", paid_date="2026-02-01"),
        revenue(entity_id="future-paid", paid_date="2026-12-01"),
        revenue(entity_id="future-invoice", invoice_date="2026-12-01"),
    ])
    assert {r.entity_id for r in loaded.receivables(TODAY)} == {"unpaid", "future-paid"}


@pytest.mark.parametrize("days,expected", [
    (0, "Not Due"), (1, "1-30 Days"), (30, "1-30 Days"),
    (31, "31-60 Days"), (60, "31-60 Days"), (61, "61-90 Days"),
    (90, "61-90 Days"), (91, "90+ Days"),
])
def test_aging_exact_boundaries(days, expected):
    row = revenue(invoice_date=(TODAY - timedelta(days=days + 30)).isoformat())
    assert row.aging(TODAY) == expected


def test_scheduled_forecast_exclusions_partial_shipments_and_no_double_revenue():
    partial = schedule(invoices=[InvoiceRef("inv", "INV", "2026-09-01", "NET30", "", 4, 30)])
    loaded = data(schedules=[
        partial, schedule(line_id="blanket", manual_status=BLANKET),
        schedule(line_id="unpriced", quoted_price=None),
        schedule(line_id="closed", closed=True), schedule(line_id="old", due_date="2026-09-01"),
        schedule(line_id="nextyear", due_date="2027-01-01"),
        schedule(line_id="invalid", due_date="bad"),
        schedule(line_id="complete", invoices=[InvoiceRef("i", "I", "2026-01-01", "NET30", "", 10, 25)]),
    ])
    result = forecast(loaded, Scenario(year=2026, start_month=11), TODAY)
    assert result.months[10].scheduled == D(180)  # six remaining at latest frozen invoice price
    assert len(result.pipeline) == 6
    assert any("Unpriced" in note for note in result.warnings)
    assert any("Blanket" in note for note in result.warnings)
    assert any("invalid due" in note for note in result.warnings)
    disabled = forecast(loaded, Scenario(year=2026, start_month=11, include_schedule=False), TODAY)
    assert sum(month.scheduled for month in disabled.months) == 0


def test_forecast_actual_costs_are_not_charged_budget_again_and_future_budget_is_envelope():
    loaded = data([revenue()], [
        expense(amount=D(200), expense_date="2026-01-05"),
        expense(line_id="nov", amount=D(30), expense_date="2026-11-05"),
    ])
    scenario = Scenario(
        year=2026, start_month=11,
        budgets=[BudgetItem("Office", "cat-office", amount=D(100))],
    )
    result = forecast(loaded, scenario, TODAY)
    assert result.months[0].expenses == D(200)
    assert result.months[0].overhead == 0
    assert result.months[10].purchases == D(30)
    assert result.months[10].overhead == D(70)
    assert result.months[10].expenses == D(100)
    assert result.months[11].expenses == D(100)
    assert result.tax_reserve == 0  # no implied refund on negative net


def test_forecast_adjustments_baselines_recorded_future_revenue_and_reserve():
    loaded = data([
        revenue(), revenue(entity_id="future", invoice_date="2026-11-15", amount=D(50)),
    ])
    scenario = Scenario(
        year=2026, start_month=11, monthly_revenue=D(100), monthly_purchases=D(20),
        adjustments=[Adjustment("Expected sale", 11, amount=D(1000)),
                     Adjustment("Planned repair", 12, "Expense", D(50))],
        tax_percent=D(40),
    )
    result = forecast(loaded, scenario, TODAY)
    assert result.months[10].revenue == D(1150)
    assert result.months[11].expenses == D(70)
    assert result.net == D(1260)
    assert result.tax_reserve == D(504)


def test_all_actual_scenario_and_empty_data():
    scenario = Scenario(year=2026, start_month=13, budgets=[BudgetItem("Test", "cat-office", amount=D(100))])
    result = forecast(data([revenue()]), scenario, TODAY)
    assert not any(row.forecast for row in result.months)
    assert result.net == D(100)
    assert forecast(data(), Scenario(year=2026), TODAY).net == 0
    assert "No records" in data().coverage()


def test_source_validation_is_explicit(transactions, selected_database):
    with sqlite3.connect(selected_database) as connection:
        connection.execute("UPDATE invoices SET date='bad'")
    with pytest.raises(DatabaseError, match="Invoice date"):
        load_data()


def test_breakdown_reconciles_and_receivables_not_limited_by_year():
    loaded = data([revenue(invoice_date="2025-12-01")], [expense(), expense(line_id="2", category="MATERIALS")])
    rows = details(loaded, "Expenses", 2026, [1], TODAY)
    assert sum(sum((r.amount for r in items), ZERO) for _, items in grouped(rows, "Category")) == D(40)
    assert sum(sum((r.amount for r in items), ZERO) for _, items in grouped(rows, "Supplier")) == D(40)
    assert details(loaded, "Revenue", 2026, [1], TODAY) == []
    assert len(details(loaded, "Receivables", 2026, [1], TODAY)) == 1


def test_csv_detail_matches_filter_and_negative_net_remains_numeric(tmp_path):
    loaded = data(expenses=[expense(description="=SUM(A1:A9)")])
    rows = details(loaded, "Expenses", 2026, [1], TODAY)
    path = tmp_path / "finance.csv"
    export_details(path, rows)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        result = list(csv.DictReader(stream))
    assert result[0]["Amount"] == "20.00"
    assert result[0]["Description"].startswith("'=")
    export_table(path, ["Net"], [["-10.00"], ["-SUM(A1:A9)"], ["\t=1+1"], ["@SUM(A1:A9)"]])
    with path.open(encoding="utf-8-sig", newline="") as stream:
        values = [row["Net"] for row in csv.DictReader(stream)]
    assert values == ["-10.00", "'-SUM(A1:A9)", "'\t=1+1", "'@SUM(A1:A9)"]


def test_failed_scenario_child_write_rolls_back_existing_plan(selected_database):
    original = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    copied = replace(original, entity_id="other", name="Other")
    from qms_common.database import open_connection
    with open_connection() as connection:
        from finance.persistence import ensure_schema
        ensure_schema(connection)
        connection.execute(
            """INSERT INTO finance_scenarios SELECT ?,?,year,start_month,tax_percent,
            monthly_revenue,monthly_purchases,include_schedule,created_at,updated_at
            FROM finance_scenarios WHERE id=?""",
            (copied.entity_id, copied.name, original.entity_id),
        )
    original.name = "Changed"
    copied.budgets = [replace(original.budgets[0], entity_id="reserved")]
    ScenarioStore.save(copied)
    original.budgets[-1].entity_id = "reserved"
    with pytest.raises(DatabaseError):
        ScenarioStore.save(original)
    reloaded = ScenarioStore.load(original.entity_id)
    assert reloaded.name == "Base Plan"
    assert len(reloaded.budgets) == 6


def test_load_data_reads_one_consistent_snapshot(transactions, selected_database, monkeypatch):
    import expense_tracker.persistence as expenses
    import finance.persistence as finance
    import master_schedule.persistence as schedule

    opened = []
    for module in (finance, expenses, schedule):
        original = module.open_connection
        monkeypatch.setattr(module, "open_connection", lambda *a, _o=original, **k: opened.append(1) or _o(*a, **k))
    loaded = load_data()
    assert len(opened) == 1
    assert loaded.revenues and loaded.expenses and loaded.schedule
