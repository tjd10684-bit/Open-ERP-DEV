from datetime import date
from types import SimpleNamespace
import tkinter as tk

import pytest

from crystal_ball import gui
from crystal_ball import ranking_trend
from crystal_ball.inflation import CPI_ANNUAL
from crystal_ball.projection_model import (
    HistoryEntry, OrderRecord, PartRecord, QUANTITY, REVENUE, rank_parts, year_fraction_elapsed,
)
from crystal_ball.trend_model import AVERAGE_PRICE
from qms_common.theme import DARK, PALETTES


TODAY = date(2026, 10, 15)


class FixedDate(date):
    @classmethod
    def today(cls):
        return TODAY


@pytest.fixture
def screen(monkeypatch):
    monkeypatch.setattr(gui, "date", FixedDate)
    monkeypatch.setattr(ranking_trend, "date", FixedDate)
    last = TODAY.year - 1
    parts = [
        PartRecord("Acme", "Growing", "A", history={
            year: HistoryEntry(year, quantity, quantity * 2)
            for year, quantity in zip(range(last - 2, last + 1), (10, 20, 30))
        }, orders=[OrderRecord("current-growing", "PO-CURRENT", "", 10, 2.5,
                               due_date=f"{TODAY.year}-10-01")]),
        PartRecord("Beta", "Declining", "B", history={
            year: HistoryEntry(year, quantity, quantity * 10)
            for year, quantity in zip(range(last - 2, last + 1), (60, 50, 40))
        }, orders=[OrderRecord("current", "PO-CURRENT", "", 20, 3, due_date=f"{TODAY.year}-10-01")]),
    ]
    monkeypatch.setattr(gui.CrystalBallStore, "load_parts", lambda: parts)
    root = tk.Tk()
    root.geometry("1100x850")
    frame = gui.CrystalBallFrame(root)
    frame.pack(fill=tk.BOTH, expand=True)
    frame.year_var.set(str(last))
    frame.notebook.select(1)
    root.update()
    yield frame, parts
    root.destroy()


def select_part(frame, part):
    frame.rank_tree.selection_set(gui._part_iid(part))
    frame._select_ranked_part()
    frame.update()


def choose(switch, label):
    """Click a dollar-basis pill segment the way a user would."""
    width = switch.winfo_width() / len(ranking_trend.DOLLAR_OPTIONS)
    switch.event_generate("<Button-1>", x=int((ranking_trend.DOLLAR_OPTIONS.index(label) + .5) * width),
                          y=switch.winfo_height() // 2)


def test_rankings_retain_metrics_and_show_selected_part_three_year_projection(screen):
    frame, parts = screen
    expected = rank_parts(parts, frame.year, by=QUANTITY, top_n=20)
    assert frame.rank_tree.get_children() == tuple(gui._part_iid(row.part) for row in expected)
    chart = frame.ranking_trend
    assert chart.part.part_number == "Declining"
    assert int(chart.end_year.get()) < TODAY.year
    assert chart.trend.slope == -10
    assert chart.trend.future_years == tuple(range(TODAY.year + 1, TODAY.year + 4))
    assert chart.trend.projected == (20, 10, 0)
    assert chart.chart.find_withtag("actual")
    current = next(point for point in chart._hover_points if point[2] == TODAY.year)
    assert current[4] == "Current-year pace"
    assert current[3] == pytest.approx(20 / year_fraction_elapsed(TODAY))
    assert "Current-year dollar values are nominal and are not CPI-adjusted." in chart._notes_text
    current_lines = [
        item for item in chart.chart.find_withtag("current")
        if chart.chart.type(item) == "line"
    ]
    assert current_lines and chart.chart.itemcget(current_lines[0], "dash")
    assert chart.chart.find_withtag("projected")
    assert "Declining" in chart.title.cget("text")
    select_part(frame, parts[0])
    assert chart.trend.slope == 10
    assert chart.trend.projected == (50, 60, 70)
    assert "Growing" in chart.title.cget("text")
    frame.rank_by_var.set("Revenue")
    assert chart.by == REVENUE and chart.part.key == parts[0].key
    assert chart.trend.projected == (100, 120, 140)
    assert "$" in chart.title.cget("text")


def test_fit_controls_exclusions_empty_selection_and_theme(screen, monkeypatch):
    frame, parts = screen
    chart = frame.ranking_trend
    select_part(frame, parts[0])
    last = TODAY.year - 1
    chart.start_year.set(str(last - 2))
    chart.end_year.set(str(last))
    chart._excluded = {last - 1}
    chart.render()
    assert chart.trend.years == (last - 2, last)
    assert chart.trend.slope == 10
    before = chart.trend
    monkeypatch.setattr("crystal_ball.ranking_trend.palette", lambda: PALETTES[DARK])
    frame.winfo_toplevel().geometry("900x650")
    frame.update()
    chart.draw()
    assert chart.chart.cget("bg") == PALETTES[DARK]["field"]
    assert chart.trend == before
    assert chart.chart.winfo_height() >= 90
    chart.start_year.set(str(last))
    chart.render()
    assert chart.trend.slope is None
    assert not chart.chart.find_withtag("projected")
    chart._excluded.add(last)
    chart.render()
    assert chart.trend is None and "unavailable" in chart.title.cget("text")
    frame.customer_var.set("Missing")
    assert not frame.rank_tree.get_children()
    assert chart.part is None and chart.trend is None
    assert not chart.chart.find_withtag("actual")


def test_chart_price_and_inflation_controls_do_not_change_rankings(screen):
    frame, parts = screen
    chart = frame.ranking_trend
    rows = frame.rank_tree.get_children()
    select_part(frame, parts[0])
    chart.metric_var.set("Average price / part")
    chart._change_metric()
    assert chart.by == AVERAGE_PRICE
    assert chart.trend.actual[-3:] == (2, 2, 2)
    assert chart.trend.projected == (2, 2, 2)
    assert chart._value(2) == "$2.00"
    current = next(point for point in chart._hover_points if point[2] == TODAY.year)
    assert current[3] == pytest.approx(2.5)
    chart._hover(SimpleNamespace(x=current[0], y=current[1]))
    tooltip = next(
        chart.chart.itemcget(item, "text") for item in chart.chart.find_withtag("tooltip")
        if chart.chart.type(item) == "text"
    )
    assert "Nominal (not CPI-adjusted): $2.50" in tooltip
    chart.chart.delete("tooltip")
    assert not chart.chart.find_withtag("recorded")
    assert "Nominal dollars" in chart.title.cget("text")
    choose(chart.dollars_switch, ranking_trend.CPI_ADJUSTED)
    frame.update()
    last = TODAY.year - 1
    assert chart.trend.actual[-3] == pytest.approx(2 * CPI_ANNUAL[last] / CPI_ANNUAL[last - 2])
    assert chart.trend.actual[-1] == 2
    current = next(point for point in chart._hover_points if point[2] == TODAY.year)
    assert current[3] == pytest.approx(2.5)
    chart._hover(SimpleNamespace(x=current[0], y=current[1]))
    tooltip = next(
        chart.chart.itemcget(item, "text") for item in chart.chart.find_withtag("tooltip")
        if chart.chart.type(item) == "text"
    )
    assert "Nominal (not CPI-adjusted): $2.50" in tooltip
    chart.chart.delete("tooltip")
    assert f"{last} dollars (CPI-U)" in chart.title.cget("text")
    assert chart.trend.slope < 0
    assert not chart.chart.find_withtag("recorded")
    assert frame.rank_tree.get_children() == rows
    assert frame.rank_by_var.get() == "Quantity"
    select_part(frame, parts[1])
    assert chart.by == AVERAGE_PRICE and chart.adjusted
    chart.metric_var.set("Total sales dollars")
    chart._change_metric()
    assert chart.by == REVENUE
    assert chart.trend.actual[-1] == 400
    chart.metric_var.set("Order quantity")
    chart._change_metric()
    assert chart.trend.actual[-3:] == (60, 50, 40)
    assert chart.trend.slope == -10
    # Greyed out for quantities: the pill keeps its choice and ignores clicks until a dollar metric returns.
    assert not chart.dollars_switch.enabled and str(chart.dollars_switch.cget("takefocus")) == "0"
    choose(chart.dollars_switch, ranking_trend.NOMINAL)
    assert chart.adjusted
    chart.metric_var.set("Total sales dollars")
    chart._change_metric()
    assert chart.dollars_switch.enabled and f"{last} dollars (CPI-U)" in chart.title.cget("text")
    choose(chart.dollars_switch, ranking_trend.NOMINAL)
    assert not chart.adjusted and "Nominal dollars" in chart.title.cget("text")


def test_unavailable_cpi_is_visible_and_clears_chart(screen):
    frame, parts = screen
    select_part(frame, parts[0])
    chart = frame.ranking_trend
    last = TODAY.year - 1
    parts[0].history[1999] = HistoryEntry(1999, 1, 1)
    chart.start_year.set("1999")
    chart.end_year.set(str(last))
    chart.metric_var.set("Total sales dollars")
    chart._change_metric()
    choose(chart.dollars_switch, ranking_trend.CPI_ADJUSTED)
    frame.update()
    assert chart.trend is None
    assert "1999 is unavailable" in chart.title.cget("text")
    assert not chart.chart.find_withtag("actual")
    chart._excluded.add(1999)
    chart.render()
    assert chart.trend is not None
    choose(chart.dollars_switch, ranking_trend.NOMINAL)
    assert "Nominal dollars" in chart.title.cget("text")


def test_hover_shows_nominal_and_adjusted_prices_and_stays_in_canvas(screen):
    frame, parts = screen
    chart = frame.ranking_trend
    select_part(frame, parts[0])
    chart.start_year.set("2023")
    chart.metric_var.set("Average price / part")
    chart._change_metric()
    for basis in ranking_trend.DOLLAR_OPTIONS:
        chart.dollars_var.set(basis)
        chart.render()
        point = next(point for point in chart._hover_points
                     if point[2] == 2023 and point[4] == "Recorded history")
        chart.chart.event_generate("<Motion>", x=int(point[0]), y=int(point[1]))
        frame.update()
        items = chart.chart.find_withtag("tooltip")
        text = next(chart.chart.itemcget(item, "text") for item in items
                    if chart.chart.type(item) == "text")
        assert "Nominal: $2.00" in text
        assert f"Inflation-adjusted (2025 dollars): ${2 * CPI_ANNUAL[2025] / CPI_ANNUAL[2023]:.2f}" in text
        left, top, right, bottom = chart.chart.bbox("tooltip")
        assert 0 <= left < right <= chart.chart.winfo_width()
        assert 0 <= top < bottom <= chart.chart.winfo_height()
        chart.chart.event_generate("<Leave>")
        assert not chart.chart.find_withtag("tooltip")
    point = next(point for point in chart._hover_points if point[2] == 2029 and point[4] == "Projection")
    chart._hover(SimpleNamespace(x=point[0], y=point[1]))
    assert any("Constant 2025 dollars" in chart.chart.itemcget(item, "text")
               for item in chart.chart.find_withtag("tooltip") if chart.chart.type(item) == "text")
    chart.draw()
    assert not chart.chart.find_withtag("tooltip")


def test_y_axis_fits_nonzero_price_range_and_flat_series(screen):
    frame, parts = screen
    chart = frame.ranking_trend
    select_part(frame, parts[0])
    chart.metric_var.set("Average price / part")
    chart._change_metric()
    assert 0 < chart.y_limits[0] < 2 < chart.y_limits[1] < 3
    assert not any(point[2] < 2023 and point[4] == "Recorded history" for point in chart._hover_points)
    chart.dollars_var.set(ranking_trend.CPI_ADJUSTED)
    chart.render()
    assert chart.y_limits[0] > 0
    values = (*chart.trend.actual[-3:], *chart.trend.fitted, *chart.trend.projected)
    assert chart.y_limits[0] < min(values) <= max(values) < chart.y_limits[1]
    chart.metric_var.set("Order quantity")
    chart._change_metric()
    for entry in parts[0].history.values():
        entry.quantity = 0
    chart.render()
    assert chart.y_limits[0] == 0 < chart.y_limits[1]


def test_chart_notes_remain_accessible_in_separate_dialog(screen):
    frame, _parts = screen
    chart = frame.ranking_trend
    chart.show_notes()
    frame.update()
    dialog = next(child for child in chart.winfo_children() if isinstance(child, tk.Toplevel))
    text = next(child for child in dialog.winfo_children() if isinstance(child, tk.Text))
    assert "Y-axis fits visible data" in text.get("1.0", tk.END)
    assert text.cget("state") == tk.DISABLED
    dialog.destroy()
