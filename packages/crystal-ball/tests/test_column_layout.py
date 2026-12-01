import tkinter as tk

import pytest

from crystal_ball import gui
from crystal_ball.projection_model import HistoryEntry, PartRecord


@pytest.fixture
def screen(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    parts = [PartRecord("Example Shop", "AXLE", "B", stock=3, history={2025: HistoryEntry(2025, 5)})]
    monkeypatch.setattr(gui.CrystalBallStore, "load_parts", lambda: parts)
    root = tk.Tk()
    root.geometry("1050x780")
    frame = gui.CrystalBallFrame(root)
    frame.pack(fill=tk.BOTH, expand=True)
    frame.year_var.set("2025")
    root.update()
    yield frame
    root.destroy()


def heading_x(tree, column):
    slot = f"#{tree['displaycolumns'].index(column) + 1}"
    points = [x for x in range(tree.winfo_width()) if tree.identify_region(x, 7) == "heading"
              and tree.identify_column(x) == slot]
    assert points, f"{column} heading is not visible"
    return points[len(points) // 2]


def swap_first_two(tree):
    tree.update()
    before = tree["displaycolumns"]
    start, end = [heading_x(tree, column) for column in before[:2]]
    tree.event_generate("<ButtonPress-1>", x=start, y=7)
    tree.event_generate("<B1-Motion>", x=end, y=7)
    tree.event_generate("<ButtonRelease-1>", x=end, y=7)
    tree.update()
    assert tree["displaycolumns"] == (before[1], before[0], *before[2:])
    return tree["displaycolumns"]


def test_projection_drag_footer_sort_row_action_and_independent_reset(screen, monkeypatch):
    tree = screen.tree
    row, = tree.get_children()
    tree.selection_set(row)
    stock_edits = []
    monkeypatch.setattr(screen, "_update_stock", lambda: stock_edits.append(tree.selection()))
    order = swap_first_two(tree)
    assert tree.selection() == (row,) and screen._sort_column == "short"
    assert screen.totals_tree["displaycolumns"] == order
    assert screen.totals_tree.bbox("totals", "customer")[0] == tree.bbox(row, "customer")[0]
    x = heading_x(tree, "part")
    tree.event_generate("<ButtonPress-1>", x=x, y=7)
    tree.event_generate("<ButtonRelease-1>", x=x, y=7)
    assert screen._sort_column == "part" and not stock_edits
    x, y, width, height = tree.bbox(row, "part")
    for _ in range(2):
        tree.event_generate("<ButtonPress-1>", x=x + width // 2, y=y + height // 2)
        tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2)
    assert stock_edits == [(row,)]
    orders = swap_first_two(screen.order_tree)
    screen.notebook.select(1)
    ranks = swap_first_two(screen.rank_tree)

    reopened = gui.CrystalBallFrame(screen.winfo_toplevel())
    assert reopened.tree["displaycolumns"] == reopened.totals_tree["displaycolumns"] == order
    assert reopened.order_tree["displaycolumns"] == orders and reopened.rank_tree["displaycolumns"] == ranks
    screen.notebook.select(0)
    screen.update()
    menus = []
    monkeypatch.setattr(tk.Menu, "tk_popup", lambda menu, *_: menus.append(menu))
    tree.event_generate("<Button-3>", x=heading_x(tree, "part"), y=7)
    menus.pop().invoke("Reset Column Order")
    assert tree["displaycolumns"] == screen.totals_tree["displaycolumns"] == tree["columns"]
    assert screen.order_tree["displaycolumns"] == orders


def test_forecast_layouts_survive_view_and_year_changes(screen):
    def forecast(view):
        screen.forecast_view.set(view)
        screen.forecast_view.event_generate("<<ComboboxSelected>>")
        screen.update()

    screen.notebook.select(2)
    forecast("Demand Outlook")
    months = swap_first_two(screen.forecast_tree)
    forecast("Customer Outlook")
    groups = screen.forecast_group_tree
    customers = swap_first_two(groups)
    assert "part" not in customers
    forecast("Part Demand")
    assert groups["displaycolumns"] == groups["columns"] and "part" in groups["columns"]
    swap_first_two(groups)
    forecast("Customer Outlook")
    assert groups["displaycolumns"] == customers and screen.forecast_tree["displaycolumns"] == months
    forecast("Customer Comparison")
    comparison = screen.customer_comparison
    checked = comparison._visible_selected()
    swap_first_two(comparison.customers)
    assert comparison._visible_selected() == checked
    monthly = swap_first_two(comparison.totals)
    comparison.view.set("Multi-Year Trend")
    comparison._change_view()
    trend = swap_first_two(comparison.totals)
    comparison.horizon.set("1")
    comparison._render()
    shorter = comparison.totals["displaycolumns"]
    assert shorter == tuple(c for c in trend if c in comparison.totals["columns"]) and len(shorter) < len(trend)
    comparison.view.set("Monthly Outlook")
    comparison._change_view()
    assert comparison.totals["displaycolumns"] == monthly


def test_history_dialog_remembers_order_and_edits_by_year(screen, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    history = gui._HistoryDialog(screen, screen._parts[0])
    order = swap_first_two(history._tree)
    history._tree.selection_set("2025")
    history._tree.update()
    assert (history._year_var.get(), history._qty_var.get()) == ("2025", "5")
    history._dialog.destroy()
    reopened = gui._HistoryDialog(screen, screen._parts[0])
    assert reopened._tree["displaycolumns"] == order
