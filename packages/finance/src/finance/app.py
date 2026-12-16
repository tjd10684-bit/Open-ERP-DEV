"""Embeddable Finance reporting and planning."""

from tkinter import Menu, Widget

from .gui import FinanceFrame


def build_content(
    parent: Widget,
    on_open_source=None,
    *,
    period_actor: str = "",
    can_reopen_periods: bool = True,
    store=None,
    reconciliation_store=None,
    expense_store=None,
) -> FinanceFrame:
    return FinanceFrame(
        parent, on_open_source=on_open_source, period_actor=period_actor,
        can_reopen_periods=can_reopen_periods,
        store=store, reconciliation_store=reconciliation_store, expense_store=expense_store,
    )


def add_menu(menu_bar: Menu, dialog_parent: Widget, frame: FinanceFrame) -> None:
    menu = Menu(menu_bar, tearoff=False)
    menu.add_command(label="Refresh Reports", command=frame.refresh)
    menu.add_command(label="New Planning Scenario...", command=frame.new_scenario)
    menu.add_command(label="Save Planning Scenario", command=frame.save_scenario)
    menu.add_command(label="Export Current Tab...", command=frame.export_current)
    menu_bar.add_cascade(label="Finance", menu=menu)
