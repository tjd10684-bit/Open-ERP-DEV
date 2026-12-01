from datetime import date

import pytest

from crystal_ball.projection_model import (
    QUANTITY,
    REVENUE,
    HistoryEntry,
    OrderRecord,
    PartRecord,
    filter_parts,
    rank_parts,
    summarize,
    year_fraction_elapsed,
)


def _order(order_date, quantity, price=None, po="PO"):
    return OrderRecord(line_id=f"{po}-{order_date}", po_number=po, order_date=order_date, quantity=quantity,
                       unit_price=price, due_date=order_date)


def _part(number="P1", customer="SAMPLETON", history=None, orders=(), stock=None):
    part = PartRecord(customer=customer, part_number=number, revision="A", stock=stock)
    for year, quantity in (history or {}).items():
        part.history[year] = HistoryEntry(year, quantity, quantity * 2.0)
    part.orders.extend(orders)
    return part


def test_quantity_and_revenue_add_history_and_orders():
    part = _part(history={2025: 100}, orders=[_order("2025-03-01", 50, 3.0), _order("2026-01-10", 20)])

    assert part.quantity(2025) == 150
    assert part.revenue(2025) == 200.0 + 150.0
    assert part.quantity(2026) == 20
    assert part.revenue(2026) == 0.0  # no known price


def test_due_year_drives_totals_rankings_and_activity_but_not_ordering_cadence():
    order = OrderRecord("line", "PO", "2024-12-17", 12, 5.0, due_date="2025-02-12")
    part = _part(orders=[order])
    assert part.quantity(2024) == 0
    assert part.quantity(2025) == 12
    assert part.revenue(2025) == 60
    assert part.data_years() == {2025}
    assert not part.is_active(2024)
    assert part.average(2026) == 4
    assert summarize([part], 2025, date(2026, 1, 1)).quantity == 12
    assert rank_parts([part], 2024) == []
    assert rank_parts([part], 2025)[0].value == 12
    assert part.last_order_date == "2024-12-17"
    assert part.typical_order_quantity == 12


def test_missing_due_date_does_not_fall_back_to_received_year():
    part = _part(orders=[OrderRecord("line", "PO", "2024-12-17", 12)])
    assert part.data_years() == set()
    assert part.quantity(2024) == 0
    assert part.last_order_date == "2024-12-17"
    assert part.typical_order_quantity == 12


def test_invalid_due_date_is_an_explicit_error():
    order = OrderRecord("line", "PO", "2024-12-17", 12, due_date="not-a-date")
    with pytest.raises(ValueError, match="PO PO has an invalid due date"):
        _ = order.year


def test_average_pace_delta_and_short():
    part = _part(history={2023: 300, 2024: 600, 2025: 900}, orders=[_order("2026-02-01", 100)], stock=50)
    today = date(2026, 7, 2)  # day 183 of 365

    assert part.average(2026) == 600
    assert part.pace(2026, today) == pytest.approx(100 / (183 / 365))
    assert part.pace(2025, today) == 900
    assert part.delta(2026, today) == pytest.approx(part.pace(2026, today) - 600)
    assert part.short(2026) == 600 - 100 - 50
    part.stock = 1000
    assert part.short(2026) == 0


def test_year_fraction_elapsed_bounds():
    assert year_fraction_elapsed(date(2026, 12, 31)) == 1.0
    assert year_fraction_elapsed(date(2024, 1, 1)) == pytest.approx(1 / 366)


def test_is_active_looks_back_three_years():
    assert _part(history={2023: 5}).is_active(2026)
    assert not _part(history={2022: 5}).is_active(2026)


def test_cadence_uses_recent_orders():
    part = _part(orders=[_order("2026-01-01", 100), _order("2026-03-02", 300), _order("2026-05-01", 200)])

    assert part.last_order_date == "2026-05-01"
    assert part.typical_order_quantity == 200
    assert part.typical_interval_days == 60
    assert part.next_expected_date == "2026-06-30"
    assert _part(orders=[_order("2026-01-01", 5)]).next_expected_date == ""


def test_filter_and_summary():
    parts = [
        _part("SHORT", history={2025: 300}),
        _part("STOCKED", history={2025: 300}, stock=500),
        _part("OLD", history={2020: 10}),
        _part("OTHER", customer="Riverside Tool", history={2025: 30}),
    ]

    assert [p.part_number for p in filter_parts(parts, 2026)] == ["SHORT", "STOCKED", "OTHER"]
    assert [p.part_number for p in filter_parts(parts, 2026, include_inactive=True, customer="sampleton")] == [
        "SHORT", "STOCKED", "OLD"
    ]
    assert [p.part_number for p in filter_parts(parts, 2026, only_short=True)] == ["SHORT", "OTHER"]
    assert [p.part_number for p in filter_parts(parts, 2026, search="stock")] == ["STOCKED"]
    summary = summarize(parts, 2025, date(2026, 6, 1))
    assert summary.quantity == 630
    assert summary.part_count == 4


def test_rankings_share_ties_and_report_movement():
    parts = [
        _part("A", history={2025: 100, 2024: 10}),
        _part("B", history={2025: 100, 2024: 50}),
        _part("C", history={2025: 40}),
        _part("D", history={2024: 999}),
    ]

    ranked = rank_parts(parts, 2025, by=QUANTITY)
    assert [(r.part.part_number, r.rank, r.movement) for r in ranked] == [
        ("A", 1, "↑2"), ("B", 1, "↑1"), ("C", 3, "new")
    ]
    assert [r.part.part_number for r in rank_parts(parts, 2025, by=REVENUE, top_n=1)] == ["A", "B"]
