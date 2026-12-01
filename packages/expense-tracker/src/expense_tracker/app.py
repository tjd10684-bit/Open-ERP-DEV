"""Embeddable Expense Tracker content and module ribbon menu."""

from tkinter import Menu, Widget

from .gui import ExpenseTrackerFrame


def build_content(parent: Widget) -> ExpenseTrackerFrame:
    return ExpenseTrackerFrame(parent)


def add_menu(menu_bar: Menu, dialog_parent: Widget, frame: ExpenseTrackerFrame) -> None:
    menu = Menu(menu_bar, tearoff=False)
    menu.add_command(label="Manage Suppliers / Payees...", command=lambda: frame.manage_references("suppliers"))
    menu.add_command(label="Manage Categories...", command=lambda: frame.manage_references("categories"))
    menu_bar.add_cascade(label="Expense Tracker", menu=menu)
