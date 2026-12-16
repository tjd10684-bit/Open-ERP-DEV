"""Embeddable content for Invoicing.

Split out of ``__main__`` so the master front end (or any other host window) can embed this
module's screen inside its own window/menu, while ``__main__.main()`` still launches this
module standalone exactly as before.
"""

from __future__ import annotations

from tkinter import Menu, Widget

from .gui import InvoicingFrame, TravelerLookups


def build_content(
    parent: Widget, store=None, purchase_order_store=None, customer_store=None,
    quote_store=None, part_build_store=None, operation_rates=None, quote_settings_store=None,
    *, traveler_lookups: TravelerLookups | None = None,
) -> InvoicingFrame:
    """Build this module's screen inside ``parent``.

    Returns the ``InvoicingFrame`` widget; callers are responsible for packing/gridding it.
    The optional stores replace the local database stores (the shell passes API-backed ones).
    """
    return InvoicingFrame(
        parent,
        store=store,
        purchase_order_store=purchase_order_store,
        customer_store=customer_store,
        quote_store=quote_store,
        part_build_store=part_build_store,
        operation_rates=operation_rates,
        quote_settings_store=quote_settings_store,
        traveler_lookups=traveler_lookups,
    )


def add_menu(menu_bar: Menu, dialog_parent: Widget) -> None:
    """Add this module's menu to an existing menu bar owned by the host window.

    Invoicing has no module-specific dialogs yet, so this only reserves the menu slot.
    """
    invoicing_menu = Menu(menu_bar, tearoff=False)
    invoicing_menu.add_command(label="(No additional settings yet)", state="disabled")
    menu_bar.add_cascade(label="Invoice Builder", menu=invoicing_menu)
