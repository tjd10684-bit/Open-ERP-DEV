from datetime import date

import pytest

from crystal_ball.forecast_model import comparison_values, demand_outlook, grouped_outlooks
from crystal_ball.projection_model import HistoryEntry, OrderRecord, PartRecord


def order(identity, due, quantity):
    return OrderRecord(identity, identity, "2021-12-01", quantity, due_date=due)


def test_same_month_three_year_average_uses_due_dates_not_received_dates():
    part = PartRecord("Acme", "A", "", orders=[
        order("1", "2022-02-01", 12),
        order("2", "2023-02-28", 18),
        order("3", "2024-02-29", 30),
        order("4", "2025-02-01", 7),
        order("5", "2025-03-01", 50),
    ])
    result = demand_outlook([part], 2025, date(2025, 1, 1))
    assert result.history_years == (2022, 2023, 2024)
    assert len(result.months) == 12
    february = result.months[1]
    assert february.historical == (12, 18, 30)
    assert february.baseline == 20
    assert february.recorded == 7
    assert february.additional == 13
    assert february.outlook == 20
    assert result.months[2].recorded == 50
    assert result.months[2].additional == 0
    assert result.months[2].outlook == 50
    assert result.months[0].outlook == 0


def test_additional_demand_is_monthly_baseline_minus_recorded_for_the_selected_scope():
    a = PartRecord("Acme", "A", "", orders=[
        order("old-a", "2024-01-01", 30), order("new-a", "2025-01-01", 50),
    ])
    b = PartRecord("Acme", "B", "", orders=[order("old-b", "2024-01-01", 60)])
    month = demand_outlook([a, b], 2025, date(2025, 1, 1)).months[0]
    assert month.baseline == 30
    assert month.recorded == 50
    assert month.additional == 0
    assert month.outlook == 50


def test_annual_only_and_undated_records_are_excluded_and_missing_years_flagged():
    part = PartRecord("Acme", "A", "", history={
        2023: HistoryEntry(2023, 120),
        2025: HistoryEntry(2025, 30),
    }, orders=[order("missing", "", 90), order("valid", "2024-04-01", 9)])
    result = demand_outlook([part], 2025, date(2025, 2, 1))
    assert sum(m.baseline for m in result.months) == 3
    assert sum(m.recorded for m in result.months) == 0
    warnings = "\n".join(result.warnings)
    assert "150 annual-summary units" in warnings
    assert "2022, 2023" in warnings
    assert "1 order lines excluded" in warnings
    assert "completeness is not verified" in warnings


def test_unfinished_baseline_empty_scope_and_invalid_dates():
    result = demand_outlook([], 2027, date(2026, 10, 15))
    assert all(m.outlook == 0 for m in result.months)
    assert "unfinished or future year(s): 2026" in "\n".join(result.warnings)
    assert "No parts match" in "\n".join(result.warnings)
    with pytest.raises(ValueError, match="three preceding"):
        demand_outlook([], 0, date.today())
    part = PartRecord("Acme", "A", "", orders=[order("BAD", "2024-02-30", 1)])
    with pytest.raises(ValueError, match="PO BAD has an invalid due date"):
        demand_outlook([part], 2025, date.today())


def test_outlook_preserves_inputs_and_does_not_use_later_years():
    part = PartRecord("Acme", "A", "", orders=[
        order("old", "2021-01-01", 900), order("future", "2026-01-01", 600),
        order("target", "2025-01-01", 4),
    ])
    before = list(part.orders)
    result = demand_outlook([part], 2025, date(2026, 1, 1))
    assert sum(m.baseline for m in result.months) == 0
    assert sum(m.recorded for m in result.months) == 4
    assert part.orders == before


def test_fractional_baseline_is_not_rounded_before_computing_outlook():
    part = PartRecord("Acme", "A", "", orders=[order("old", "2024-12-01", 1)])
    month = demand_outlook([part], 2025, date(2025, 1, 1)).months[11]
    assert month.baseline == pytest.approx(1 / 3)
    assert month.additional == pytest.approx(1 / 3)
    assert month.outlook == pytest.approx(1 / 3)


def test_group_rankings_keep_customer_part_revision_identity_and_independent_estimates():
    parts = [
        PartRecord(" Acme ", "Repeat", "A", orders=[order("a", "2024-01-01", 30)]),
        PartRecord("acme", "repeat", "a", orders=[order("b", "2025-01-01", 40)]),
        PartRecord("Acme", "Repeat", "B", orders=[order("c", "2024-01-01", 60)]),
        PartRecord("Beta", "Repeat", "A", orders=[order("d", "2025-01-01", 45)]),
        PartRecord("Summary", "Only", "", history={2024: HistoryEntry(2024, 90)}),
    ]
    today = date(2025, 1, 1)
    customers = grouped_outlooks(parts, 2025, today, by="customer")
    assert [g.key for g in customers] == [("beta",), ("acme",), ("summary",)]
    assert customers[1].outlook.baseline == 30
    assert customers[1].outlook.recorded == 40
    assert customers[1].outlook.additional == 0
    assert "90 annual-summary" in "\n".join(customers[2].outlook.warnings)
    groups = grouped_outlooks(parts, 2025, today, by="part")
    assert [g.key for g in groups[:3]] == [
        ("beta", "repeat", "a"), ("acme", "repeat", "a"), ("acme", "repeat", "b"),
    ]
    assert groups[1].outlook.recorded == 40
    assert groups[2].outlook.additional == 20
    assert sum(g.outlook.total for g in groups) > demand_outlook(parts, 2025, today).total


def test_grouping_empty_input_ties_and_invalid_dates():
    today = date(2025, 1, 1)
    assert grouped_outlooks([], 2025, today, by="part") == []
    parts = [PartRecord("Beta", "A", ""), PartRecord("Acme", "Z", "")]
    assert [g.customer for g in grouped_outlooks(parts, 2025, today, by="customer")] == ["Acme", "Beta"]
    parts[0].orders.append(order("BAD", "2024-02-30", 1))
    with pytest.raises(ValueError, match="PO BAD"):
        grouped_outlooks(parts, 2025, today, by="customer")


def test_customer_comparison_units_and_percentage_use_total_outlook_not_baseline():
    part = PartRecord("Acme", "A", "", orders=[
        order("old", "2024-01-01", 30), order("known", "2025-02-01", 30),
    ])
    result = demand_outlook([part], 2025, date(2025, 1, 1))
    assert comparison_values(result) == (10, 30, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    shares = comparison_values(result, percent=True)
    assert shares[:2] == (25, 75)
    assert sum(shares) == pytest.approx(100)
    assert comparison_values(demand_outlook([], 2025, date.today()), percent=True) == (0,) * 12
