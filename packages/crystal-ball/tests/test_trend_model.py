from datetime import date

import pytest

from crystal_ball.projection_model import HistoryEntry, OrderRecord, PartRecord
from crystal_ball.projection_model import REVENUE
from crystal_ball.inflation import CPI_ANNUAL, dollar_base_year, inflation_factor
from crystal_ball.trend_model import AVERAGE_PRICE, annual_trend


def test_linear_fit_annual_summaries_due_dates_projection_and_index():
    part = PartRecord("Acme", "A", "", history={
        2021: HistoryEntry(2021, 100), 2022: HistoryEntry(2022, 120),
        2023: HistoryEntry(2023, 130),
    }, orders=[
        OrderRecord("a", "PO", "2022-12-01", 10, due_date="2023-01-01"),
        OrderRecord("b", "PO2", "2023-12-01", 70, due_date="2024-01-01"),
    ])
    trend = annual_trend([part], (2021, 2022, 2023), 3, date(2024, 1, 1))
    assert trend.actual == (100, 120, 140)
    assert trend.slope == 20
    assert trend.fitted == (100, 120, 140)
    assert trend.projected == (160, 180, 200)
    assert trend.recorded == (70, 0, 0)
    assert trend.scaled(trend.projected, indexed=True) == (160, 180, 200)
    assert trend.future_years == (2024, 2025, 2026)


def test_excluded_and_missing_years_do_not_distort_fit():
    part = PartRecord("Acme", "A", "", history={
        2021: HistoryEntry(2021, 10), 2022: HistoryEntry(2022, 900),
        2023: HistoryEntry(2023, 30),
    })
    trend = annual_trend([part], (2021, 2023, 2024), 1, date(2025, 1, 1))
    assert trend.actual == (10, 30, 0)
    assert trend.slope == 10
    assert trend.projected == (50,)
    assert "2024" in "\n".join(trend.warnings)
    assert trend.scaled(trend.actual, indexed=True) == (100, 300, 0)


def test_declining_projection_clamped_no_fit_and_zero_index():
    part = PartRecord("Acme", "A", "", history={
        2021: HistoryEntry(2021, 10), 2022: HistoryEntry(2022, 2),
    })
    trend = annual_trend([part], (2021, 2022), 2, date(2023, 1, 1))
    assert trend.slope == -8
    assert trend.projected == (0, 0)
    assert "limited to zero" in "\n".join(trend.warnings)
    empty = annual_trend([], (2021, 2022), 3, date.today())
    assert empty.slope is None
    assert empty.projected == ()
    assert empty.scaled(empty.actual, indexed=True) == ()
    single = annual_trend([part], (2021,), 1, date.today())
    assert single.slope is None


def test_validation_and_unfinished_warning():
    with pytest.raises(ValueError, match="historical years"):
        annual_trend([], (), 3, date.today())
    with pytest.raises(ValueError, match="horizon"):
        annual_trend([], (2021, 2022), 4, date.today())
    assert "unfinished" in "\n".join(annual_trend([], (2025, 2026), 1, date(2026, 1, 1)).warnings)
    part = PartRecord("A", "B", "", orders=[OrderRecord("bad", "BAD", "", 1, due_date="2025-02-30")])
    with pytest.raises(ValueError, match="PO BAD"):
        annual_trend([part], (2021, 2022), 3, date.today())


def test_least_squares_uses_all_evidence_and_explicit_zero_years():
    part = PartRecord("Acme", "A", "", history={
        2021: HistoryEntry(2021, 100), 2022: HistoryEntry(2022, 100),
        2023: HistoryEntry(2023, 160),
    })
    trend = annual_trend([part], (2021, 2022, 2023), 1, date.today())
    assert trend.slope == 30
    assert trend.fitted == (90, 120, 150)
    assert trend.projected == (180,)
    zero = PartRecord("Acme", "B", "", history={
        2021: HistoryEntry(2021, 0), 2022: HistoryEntry(2022, 20),
    })
    trend = annual_trend([zero], (2021, 2022), 1, date.today())
    assert trend.slope == 20
    assert trend.projected == (40,)
    assert trend.index_base is None


def test_revenue_trend_uses_known_values_and_future_calendar_years():
    part = PartRecord("Acme", "A", "", history={
        2023: HistoryEntry(2023, 10, 100), 2024: HistoryEntry(2024, 10, 200),
        2025: HistoryEntry(2025, 10, 300),
    }, orders=[
        OrderRecord("future", "PO", "", 5, unit_price=100, due_date="2027-01-01"),
        OrderRecord("unpriced", "PO2", "", 999, due_date="2025-01-01"),
    ])
    trend = annual_trend([part], (2023, 2024, 2025), 3, date(2026, 10, 15),
                         by=REVENUE, projection_start_year=2027)
    assert trend.actual == (100, 200, 300)
    assert trend.slope == 100
    assert trend.future_years == (2027, 2028, 2029)
    assert trend.projected == (500, 600, 700)
    assert trend.recorded == (500, 0, 0)
    assert "1 unpriced" in "\n".join(trend.warnings)
    assert "not accounting revenue" in "\n".join(trend.warnings)


def test_unpriced_year_not_used_as_zero_dollars_but_explicit_zero_is_evidence():
    part = PartRecord("Acme", "A", "", history={
        2023: HistoryEntry(2023, 10, None), 2024: HistoryEntry(2024, 10, 0),
        2025: HistoryEntry(2025, 10, 100),
    })
    trend = annual_trend([part], (2023, 2024, 2025), 3, date(2026, 1, 1), by=REVENUE)
    assert trend.slope == 100
    assert trend.projected == (200, 300, 400)
    assert "No recorded evidence; excluded from fit: 2023" in "\n".join(trend.warnings)


def test_trend_rejects_invalid_metric_or_projection_start():
    with pytest.raises(ValueError, match="quantity or revenue"):
        annual_trend([], (2023, 2024), 3, date.today(), by="profit")
    with pytest.raises(ValueError, match="Projection years"):
        annual_trend([], (2023, 2024), 3, date.today(), projection_start_year=2024)


def test_cpi_source_values_conversion_and_missing_coverage():
    assert CPI_ANNUAL[2021] == 270.970
    assert CPI_ANNUAL[2025] == 321.943
    assert dollar_base_year(date(2026, 10, 15)) == 2025
    assert inflation_factor(2021, 2025) == pytest.approx(321.943 / 270.970)
    assert inflation_factor(2025, 2025) == 1
    with pytest.raises(ValueError, match="1999 is unavailable"):
        inflation_factor(1999, 2025)
    with pytest.raises(ValueError, match="2026 is unavailable"):
        dollar_base_year(date(2027, 1, 1))


@pytest.mark.parametrize("metric", [REVENUE, AVERAGE_PRICE])
def test_constant_purchasing_power_is_flat_after_adjustment(metric):
    part = PartRecord("Acme", "A", "", history={
        year: HistoryEntry(year, 10, CPI_ANNUAL[year] * 10)
        for year in (2021, 2023, 2025)
    }, orders=[OrderRecord("future", "PO", "", 10, unit_price=500, due_date="2027-01-01")])
    nominal = annual_trend([part], (2021, 2023, 2025), 3, date(2026, 10, 15),
                           by=metric, projection_start_year=2027)
    adjusted = annual_trend([part], (2021, 2023, 2025), 3, date(2026, 10, 15),
                            by=metric, projection_start_year=2027, inflation_adjusted=True)
    expected = 321.943 * (10 if metric == REVENUE else 1)
    assert nominal.slope > 0
    assert adjusted.actual == pytest.approx((expected,) * 3)
    assert adjusted.slope == pytest.approx(0, abs=1e-10)
    assert adjusted.projected == pytest.approx((expected,) * 3)
    assert adjusted.future_years == (2027, 2028, 2029)
    assert adjusted.recorded == ()
    assert nominal.recorded == ((5000, 0, 0) if metric == REVENUE else (500, 0, 0))
    assert "2025 dollars" in "\n".join(adjusted.warnings)
    assert "CUUR0000SA0" in "\n".join(adjusted.warnings)
    assert "future inflation" in "\n".join(adjusted.warnings)
    assert part.history[2021].revenue == CPI_ANNUAL[2021] * 10


def test_average_price_uses_only_priced_quantity_and_weights_order_sizes():
    part = PartRecord("Acme", "A", "", history={
        2023: HistoryEntry(2023, 10, 100),
        2024: HistoryEntry(2024, 1000, None),
        2025: HistoryEntry(2025, 0, 100),
    }, orders=[
        OrderRecord("a", "PO", "", 30, unit_price=20, due_date="2023-01-01"),
        OrderRecord("b", "PO", "", 1000, due_date="2023-01-01"),
        OrderRecord("c", "PO", "", 10, unit_price=0, due_date="2025-01-01"),
        OrderRecord("d", "PO", "", 5, unit_price=20, due_date="2027-01-01"),
        OrderRecord("e", "PO", "", 5000, due_date="2027-01-01"),
    ])
    trend = annual_trend([part], (2023, 2024, 2025), 3, date(2026, 10, 15),
                         by=AVERAGE_PRICE, projection_start_year=2027)
    assert trend.actual == (17.5, 0, 0)
    assert trend.slope == -8.75
    assert trend.projected == (0, 0, 0)
    assert trend.recorded == (20, 0, 0)
    warnings = "\n".join(trend.warnings)
    assert "2 unpriced" in warnings
    assert "1 nonpositive-quantity" in warnings
    assert "excluded from fit: 2024" in warnings


def test_adjusted_fit_rejects_missing_cpi_but_allows_missing_evidence_and_exclusions():
    part = PartRecord("Acme", "A", "", history={
        1999: HistoryEntry(1999, 1, 1),
        2025: HistoryEntry(2025, 10, 100),
        2026: HistoryEntry(2026, 10, 100),
    })
    for years, match in [((1999, 2025), "1999 is unavailable"),
                         ((2025, 2026), "2026 is unavailable")]:
        with pytest.raises(ValueError, match=match):
            annual_trend([part], years, 3, date(2026, 10, 15),
                         by=REVENUE, inflation_adjusted=True)
    trend = annual_trend([part], (1998, 2024, 2025), 3, date(2026, 10, 15),
                         by=REVENUE, inflation_adjusted=True)
    assert trend.actual == (0, 0, 100)
    assert trend.slope is None
    with pytest.raises(ValueError, match="not quantity"):
        annual_trend([part], (2024, 2025), 3, date(2026, 10, 15), inflation_adjusted=True)


def test_future_annual_summary_is_not_a_recorded_order_marker():
    part = PartRecord("Acme", "A", "", history={2027: HistoryEntry(2027, 100, 200)})
    trend = annual_trend([part], (2024, 2025), 3, date(2026, 10, 15),
                         by=REVENUE, projection_start_year=2027)
    assert trend.recorded == (0, 0, 0)
