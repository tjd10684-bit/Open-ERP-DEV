import tkinter as tk
from datetime import date

import pytest

from crystal_ball import gui
from crystal_ball.projection_model import HistoryEntry, OrderRecord, PartRecord


@pytest.fixture
def screen(monkeypatch):
    parts = [
        PartRecord("Acme", "Repeat", "", orders=[
            OrderRecord("old", "PO1", "2023-12-01", 30, due_date="2024-01-01"),
            OrderRecord("known", "PO2", "2024-12-01", 4, due_date="2025-01-01"),
        ]),
        PartRecord("Beta", "Other", "", orders=[
            OrderRecord("beta", "PO3", "2024-12-01", 7, due_date="2025-02-01"),
        ]),
        PartRecord("Acme", "Annual only", "", history={2023: HistoryEntry(2023, 100)}),
    ]
    monkeypatch.setattr(gui.CrystalBallStore, "load_parts", lambda: parts)
    root = tk.Tk()
    root.geometry("1100x850")
    frame = gui.CrystalBallFrame(root)
    frame.pack(fill=tk.BOTH, expand=True)
    frame.year_var.set("2025")
    root.update()
    yield frame
    root.destroy()


def test_forecasting_tab_chart_and_monthly_values(screen):
    assert [screen.notebook.tab(tab, "text") for tab in screen.notebook.tabs()] == [
        "Projections", "Rankings", "Forecasting", "Pricing",
    ]
    screen.notebook.select(2)
    screen.update()
    assert len(screen.forecast_tree.get_children()) == 12
    january = screen.forecast_tree.item(screen.forecast_tree.get_children()[0], "values")
    assert january == ("Jan", "0", "0", "30", "10.0", "4", "6.0", "10.0")
    assert screen.forecast_chart.find_withtag("recorded")
    assert screen.forecast_chart.find_withtag("additional")
    assert screen.forecast_chart.find_withtag("baseline")
    assert "Recorded 11" in screen.forecast_summary.cget("text")
    assert "100 annual-summary units" in screen.forecast_notes.cget("text")
    assert str(date.today().year + 1) in screen.year_combo["values"]


def test_forecast_filters_refresh_and_empty_scope(screen):
    screen.notebook.select(2)
    screen.update()
    screen.customer_var.set("Acme")
    assert sum(m.recorded for m in screen._demand_outlook.months) == 4
    screen.search_var.set("Repeat")
    screen._populate()  # what the typing delay does
    assert "annual-summary" not in screen.forecast_notes.cget("text")
    screen.only_short_var.set(True)
    screen.show_inactive_var.set(False)
    screen._populate()
    assert sum(m.recorded for m in screen._demand_outlook.months) == 4
    screen.search_var.set("No matching part")
    screen._populate()  # what the typing delay does
    assert all(m.outlook == 0 for m in screen._demand_outlook.months)
    assert "No parts match" in screen.forecast_notes.cget("text")
    screen.search_var.set("")
    screen._populate()  # what the typing delay does
    screen.year_var.set("2024")
    assert sum(m.recorded for m in screen._demand_outlook.months) == 30
    screen.refresh()
    assert sum(m.recorded for m in screen._demand_outlook.months) == 30


def test_chart_resizes_and_redraws_with_theme_without_changing_values(screen, monkeypatch):
    from qms_common.theme import DARK, PALETTES

    screen.notebook.select(2)
    root = screen.winfo_toplevel()
    root.geometry("900x650")
    root.update()
    before = screen._demand_outlook
    monkeypatch.setattr(gui, "palette", lambda: PALETTES[DARK])
    screen._draw_forecast()
    assert screen.forecast_chart.cget("bg") == PALETTES[DARK]["field"]
    assert screen.forecast_chart.find_withtag("baseline")
    assert screen._demand_outlook == before
    parent = screen.forecast_notes.master
    assert screen.forecast_notes.winfo_y() + screen.forecast_notes.winfo_height() <= parent.winfo_height()
    root.geometry("1200x850")
    root.update()
    assert screen.forecast_chart.find_withtag("baseline")


def test_small_fractional_demand_has_readable_chart_scale(screen):
    screen._parts = [PartRecord("Acme", "Low volume", "", orders=[
        OrderRecord("old", "PO1", "2023-12-01", 1, due_date="2024-01-01"),
    ])]
    screen.notebook.select(2)
    screen._populate()
    screen.update()
    ticks = [
        screen.forecast_chart.itemcget(item, "text")
        for item in screen.forecast_chart.find_withtag("scale")
    ]
    assert len(set(ticks)) > 1
    assert "0.0" in ticks
    assert "0.4" in ticks


def set_view(screen, name):
    screen.forecast_view.set(name)
    screen.forecast_view.event_generate("<<ComboboxSelected>>")
    screen.update()


def test_customer_rankings_selection_monthly_detail_and_refresh(screen):
    screen.notebook.select(2)
    set_view(screen, "Customer Outlook")
    assert [g.customer for g in screen._forecast_groups.values()] == ["Acme", "Beta"]
    assert "part" not in screen.forecast_group_tree["displaycolumns"]
    assert screen._demand_outlook.total == 10
    screen.forecast_group_tree.selection_set("2")
    screen.update()
    assert "Beta" in screen.forecast_summary.cget("text")
    assert screen._demand_outlook.recorded == 7
    assert screen._demand_outlook.months[1].recorded == 7
    assert "annual-summary" not in screen.forecast_notes.cget("text")
    screen.refresh()
    screen.update()
    assert "Beta" in screen.forecast_summary.cget("text")
    screen.customer_var.set("Acme")
    screen.update()
    assert len(screen._forecast_groups) == 1
    assert "Acme" in screen.forecast_summary.cget("text")
    screen.only_short_var.set(True)
    screen._populate()
    assert screen._demand_outlook.recorded == 4
    screen.year_var.set("2024")
    screen.update()
    assert screen._demand_outlook.recorded == 30
    assert screen.forecast_tree.heading("h2", "text") == "2023"


def test_part_rankings_identity_filters_empty_and_switch_back(screen):
    screen.notebook.select(2)
    set_view(screen, "Part Demand")
    assert "rev" in screen.forecast_group_tree["displaycolumns"]
    assert len(screen._forecast_groups) == 3
    assert "Repeat" in screen.forecast_summary.cget("text")
    screen.search_var.set("Annual")
    screen._populate()  # what the typing delay does
    screen.update()
    assert len(screen._forecast_groups) == 1
    assert screen._demand_outlook.total == 0
    assert "100 annual-summary" in screen.forecast_notes.cget("text")
    screen.search_var.set("no matches")
    screen._populate()  # what the typing delay does
    screen.update()
    assert screen.forecast_group_tree.get_children() == ()
    assert screen.forecast_tree.get_children()
    assert "No parts match" in screen.forecast_notes.cget("text")
    screen.search_var.set("")
    screen._populate()  # what the typing delay does
    set_view(screen, "Demand Outlook")
    assert str(screen.forecast_groups_frame) not in tuple(str(p) for p in screen.forecast_body.panes())
    assert screen._demand_outlook.recorded == 11
    assert screen._demand_outlook.total == 17
    set_view(screen, "Customer Outlook")
    assert str(screen.forecast_groups_frame) in tuple(str(p) for p in screen.forecast_body.panes())


def test_grouped_view_smaller_window_keeps_detail_warnings_accessible(screen):
    screen.notebook.select(2)
    set_view(screen, "Part Demand")
    root = screen.winfo_toplevel()
    root.geometry("900x650")
    root.update()
    screen.forecast_body.sashpos(0, 350)
    root.update()
    assert screen.forecast_group_tree.winfo_ismapped()
    assert screen.forecast_chart.winfo_height() >= 80
    parent = screen.forecast_notes.master
    assert screen.forecast_notes.winfo_y() + screen.forecast_notes.winfo_height() <= parent.winfo_height()


def test_customer_comparison_selection_modes_and_filter_scope(screen):
    screen.notebook.select(2)
    screen.customer_var.set("Acme")
    set_view(screen, "Customer Comparison")
    comparison = screen.customer_comparison
    assert len(comparison._visible_selected()) == 2
    assert len(comparison.chart.find_withtag("customer-line")) == 2
    assert len(comparison.totals.get_children()) == 2
    assert "Acme" in comparison.legend.get("1.0", tk.END)
    assert "Beta" in comparison.legend.get("1.0", tk.END)
    comparison.mode.set("% of annual outlook")
    comparison.mode.event_generate("<<ComboboxSelected>>")
    screen.update()
    rows = [comparison.totals.item(iid, "values") for iid in comparison.totals.get_children()]
    assert rows[0][4:7] == ("10.0", "100.0%", "0.0%")
    assert rows[1][4:7] == ("7.0", "0.0%", "100.0%")
    comparison._toggle("1")
    assert len(comparison._visible_selected()) == 1
    assert "at least two" in comparison.summary.cget("text")
    screen.refresh()
    assert len(comparison._visible_selected()) == 1
    screen.search_var.set("Other")
    screen._populate()  # what the typing delay does
    assert comparison._visible_selected() == []
    screen.search_var.set("")
    screen._populate()  # what the typing delay does
    assert len(comparison._visible_selected()) == 1
    comparison._clear()
    screen.refresh()
    assert comparison._visible_selected() == []
    assert comparison.chart.find_withtag("customer-line") == ()
    set_view(screen, "Demand Outlook")
    assert screen.forecast_body.winfo_ismapped()
    assert not comparison.winfo_ismapped()
    set_view(screen, "Customer Comparison")
    assert comparison._visible_selected() == []


def test_comparison_keyboard_toggle_zero_outlook_year_and_resize(screen, monkeypatch):
    screen.notebook.select(2)
    set_view(screen, "Customer Comparison")
    comparison = screen.customer_comparison
    comparison._clear()
    comparison.customers.focus("0")
    comparison._space(None)
    assert len(comparison._visible_selected()) == 1
    screen.year_var.set("2023")
    screen.update()
    assert comparison._visible_selected()[0].outlook.total == 0
    comparison.mode.set("% of annual outlook")
    comparison._render()
    assert "0.0%" in comparison.totals.item(comparison.totals.get_children()[0], "values")
    assert "no seasonal pattern" in comparison.notes.get("1.0", tk.END)
    from crystal_ball import customer_comparison
    from qms_common.theme import DARK, PALETTES
    monkeypatch.setattr(customer_comparison, "palette", lambda: PALETTES[DARK])
    root = screen.winfo_toplevel()
    root.geometry("900x650")
    root.update()
    comparison._draw()
    assert comparison.chart.cget("bg") == PALETTES[DARK]["field"]
    assert comparison.chart.winfo_height() >= 80
    assert comparison.notes.winfo_y() + comparison.notes.winfo_height() <= comparison.notes.master.winfo_height()


def test_comparison_supports_more_than_two_customers_and_mouse_toggle(screen):
    screen._parts.append(PartRecord("Gamma", "G", "", orders=[
        OrderRecord("gamma", "PO4", "2024-12-01", 12, due_date="2025-03-01"),
    ]))
    screen.notebook.select(2)
    set_view(screen, "Customer Comparison")
    comparison = screen.customer_comparison
    third = next(iid for iid, group in comparison._groups.items() if group.key not in comparison._selected)
    bounds = comparison.customers.bbox(third)
    assert bounds, (comparison.customers.winfo_geometry(), comparison.winfo_geometry())
    x, y, width, height = bounds
    comparison.customers.event_generate("<ButtonRelease-1>", x=x + 10, y=y + height // 2)
    screen.update()
    assert len(comparison._visible_selected()) == 3
    assert len(comparison.chart.find_withtag("customer-line")) == 3
    assert len(comparison.totals.get_children()) == 3
    screen.search_var.set("no matches")
    screen._populate()  # what the typing delay does
    screen.update()
    assert comparison.customers.get_children() == ()
    assert comparison.totals.get_children() == ()
    screen.search_var.set("")
    screen._populate()  # what the typing delay does
    screen.update()
    assert len(comparison._visible_selected()) == 3


def test_comparison_invalid_date_shows_error_without_stale_lines(screen, monkeypatch):
    screen.notebook.select(2)
    set_view(screen, "Customer Comparison")
    comparison = screen.customer_comparison
    errors = []
    from crystal_ball import customer_comparison
    monkeypatch.setattr(customer_comparison.messagebox, "showerror",
                        lambda title, message, **kwargs: errors.append(message))
    comparison.refresh([PartRecord("Bad", "Date", "", orders=[
        OrderRecord("bad", "BAD", "2024-12-01", 1, due_date="2025-02-30"),
    ])], 2025)
    assert len(errors) == 1
    assert "PO BAD" in errors[0]
    assert comparison.chart.find_withtag("customer-line") == ()
    assert comparison.totals.get_children() == ()
    assert comparison.summary.cget("text") == "Customer comparison unavailable"


def test_annual_trend_controls_fit_index_exclusion_and_return_to_monthly(screen):
    screen._parts[:] = [PartRecord("Acme", "A", "", history={
        2021: HistoryEntry(2021, 10), 2022: HistoryEntry(2022, 20),
        2023: HistoryEntry(2023, 30),
    }, orders=[OrderRecord("future", "PO", "2023-12-01", 5, due_date="2024-01-01")])]
    screen.notebook.select(2)
    set_view(screen, "Customer Comparison")
    comparison = screen.customer_comparison
    assert int(comparison.end_year.get()) < date.today().year
    comparison.start_year.set("2021")
    comparison.end_year.set("2023")
    comparison.view.set("Multi-Year Trend")
    comparison.view.event_generate("<<ComboboxSelected>>")
    screen.update()
    assert comparison.chart.find_withtag("annual-actual")
    assert comparison.chart.find_withtag("annual-fit")
    assert comparison.chart.find_withtag("annual-projected")
    assert len(comparison.chart.find_withtag("annual-recorded")) == 3
    row = comparison.totals.item(comparison.totals.get_children()[0], "values")
    assert row == ("Acme", "+10.0", "10", "20", "30", "40.0", "50.0", "60.0", "5", "0", "0")
    comparison.mode.set("Indexed growth (first year = 100)")
    comparison.mode.event_generate("<<ComboboxSelected>>")
    assert comparison._trends[("acme",)].scaled((10, 20, 30), indexed=True) == (100, 200, 300)
    comparison._excluded_years = {2022}
    comparison._render()
    assert comparison._trends[("acme",)].years == (2021, 2023)
    comparison._excluded_years = {2021, 2022, 2023}
    comparison._render()
    assert "unavailable" in comparison.summary.cget("text")
    assert not comparison.chart.find_withtag("annual-projected")
    comparison.view.set("Monthly Outlook")
    comparison._change_view()
    assert comparison.mode.get() == "Order units"
    assert "baseline" in comparison.totals["columns"]


def test_trend_year_exclusion_dialog_horizon_refresh_and_small_window(screen):
    screen.notebook.select(2)
    set_view(screen, "Customer Comparison")
    comparison = screen.customer_comparison
    comparison.start_year.set("2022")
    comparison.end_year.set("2024")
    comparison.view.set("Multi-Year Trend")
    comparison._change_view()
    comparison._choose_exclusions()
    dialog = next(child for child in comparison.winfo_children() if isinstance(child, tk.Toplevel))
    def descendants(widget):
        return [child for item in widget.winfo_children() for child in [item, *descendants(item)]]
    widgets = descendants(dialog)
    next(widget for widget in widgets if isinstance(widget, gui.ttk.Checkbutton)
         and widget.cget("text") == "2023").invoke()
    next(widget for widget in widgets if isinstance(widget, gui.ttk.Button)
         and widget.cget("text") == "Apply").invoke()
    assert comparison._excluded_years == {2023}
    comparison.horizon.set("1")
    comparison.horizon.event_generate("<<ComboboxSelected>>")
    screen.refresh()
    screen.update()
    assert comparison._excluded_years == {2023}
    assert all(trend.future_years == (2025,) for trend in comparison._trends.values())
    root = screen.winfo_toplevel()
    root.geometry("900x650")
    root.update()
    assert comparison.chart.winfo_height() >= 80
    assert comparison.customers.winfo_width() >= 100
    assert comparison.notes.winfo_y() + comparison.notes.winfo_height() <= comparison.notes.master.winfo_height()


def test_typing_redraws_once_after_a_pause_and_hidden_tabs_wait_until_shown(screen, monkeypatch):
    calls = []
    for name in ("_populate_rankings", "_populate_forecast"):
        original = getattr(screen, name)
        monkeypatch.setattr(screen, name, lambda original=original, name=name: calls.append(name) or original())
    screen.notebook.select(0)
    screen.update()
    calls.clear()
    monkeypatch.setattr(screen, "SEARCH_DELAY_MS", 1)
    populated = []
    original_populate = screen._populate
    monkeypatch.setattr(screen, "_populate", lambda: populated.append(1) or original_populate())
    for text in ("R", "Re", "Rep"):
        screen.search_var.set(text)
    assert populated == []
    screen.after(30, lambda: None)
    for _ in range(20):
        screen.update()
        if populated:
            break
        screen.after(5)
    assert populated == [1]
    assert len(screen.tree.get_children()) == 1
    assert calls == []  # hidden tabs are not rebuilt while Projections is showing

    screen.notebook.select(2)
    screen.update()
    assert calls == ["_populate_forecast"]
    assert sum(m.recorded for m in screen._demand_outlook.months) == 4  # Repeat only
    screen.notebook.select(1)
    screen.update()
    screen.notebook.select(2)
    screen.update()
    assert calls == ["_populate_forecast", "_populate_rankings"]  # already current: no rebuild
