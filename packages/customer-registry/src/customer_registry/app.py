"""Embeddable content for Contact Registry.

Split out of ``__main__`` so the master front end (or any other host window) can embed this
module's screen inside its own window/menu, while ``__main__.main()`` still launches this
module standalone exactly as before.
"""

from __future__ import annotations

from tkinter import Menu, Widget

from .gui import CustomerRegistryFrame


def build_content(parent: Widget, store=None) -> CustomerRegistryFrame:
    """Build this module's screen inside ``parent``.

    ``store`` replaces the local ``CustomerStore`` (e.g. with the API-backed store).
    Returns the ``CustomerRegistryFrame`` widget; callers are responsible for packing/gridding it.
    """
    return CustomerRegistryFrame(parent) if store is None else CustomerRegistryFrame(parent, store)


def add_menu(menu_bar: Menu, dialog_parent: Widget) -> None:
    """Add this module's menu to an existing menu bar owned by the host window.

    Contact Registry has no module-specific dialogs yet, so this only reserves the menu slot.
    """
    customer_registry_menu = Menu(menu_bar, tearoff=False)
    customer_registry_menu.add_command(label="(No additional settings yet)", state="disabled")
    menu_bar.add_cascade(label="Contact Registry", menu=customer_registry_menu)
