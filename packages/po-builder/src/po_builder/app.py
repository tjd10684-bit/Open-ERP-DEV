"""Embeddable content for PO Builder.

Split out of ``__main__`` so the master front end (or any other host window) can embed this
module's screen inside its own window/menu, while ``__main__.main()`` still launches this
module standalone exactly as before.
"""

from __future__ import annotations

from tkinter import Menu, Widget

from .gui import POBuilderFrame


def build_content(
    parent: Widget, store=None, deletion=None, customer_store=None, part_store=None, quote_store=None,
) -> POBuilderFrame:
    """Build this module's screen inside ``parent``.

    Returns the ``POBuilderFrame`` widget; callers are responsible for packing/gridding it.
    """
    return POBuilderFrame(
        parent,
        store=store,
        deletion=deletion,
        customer_store=customer_store,
        part_store=part_store,
        quote_store=quote_store,
    )


def add_menu(menu_bar: Menu, dialog_parent: Widget, frame: POBuilderFrame) -> None:
    """Add this module's menu to an existing menu bar owned by the host window."""
    po_builder_menu = Menu(menu_bar, tearoff=False)
    po_builder_menu.add_command(label="Delete PO...", command=frame.delete_po)
    po_builder_menu.configure(postcommand=lambda: po_builder_menu.entryconfigure(
        "Delete PO...", state="normal" if frame.current_po_id else "disabled",
    ))
    menu_bar.add_cascade(label="PO Builder", menu=po_builder_menu)
