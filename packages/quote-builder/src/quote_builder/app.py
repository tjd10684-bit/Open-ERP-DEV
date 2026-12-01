"""Embeddable Quote Builder content and its shared employee-registry menu."""

from __future__ import annotations

from tkinter import Menu, Widget

from employee_registry.gui import show_registry
from qms_common.cpi_updates import add_update_command

from .gui import QuoteBuilderFrame


def build_content(parent: Widget) -> QuoteBuilderFrame:
    """Build this module's screen inside ``parent``."""
    return QuoteBuilderFrame(parent)


def add_menu(menu_bar: Menu, dialog_parent: Widget) -> None:
    """Offer shared employee profiles from the Quote Builder ribbon."""
    menu = Menu(menu_bar, tearoff=False)
    menu.add_command(label="Employee Registry...", command=lambda: show_registry(dialog_parent))
    add_update_command(menu, dialog_parent)
    menu_bar.add_cascade(label="Quote Builder", menu=menu)
