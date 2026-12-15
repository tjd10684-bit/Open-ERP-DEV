"""Embeddable content for Part Builder.

Split out of ``__main__`` so the master front end (or any other host window) can embed this
module's screen inside its own window/menu, while ``__main__.main()`` still launches this
module standalone exactly as before.
"""

from __future__ import annotations

from functools import partial
from tkinter import Menu, Widget

from .gui import PartBuilderFrame, open_manage_operation_rates_dialog


def build_content(parent: Widget, **options) -> PartBuilderFrame:
    """Build this module's screen inside ``parent``.

    Returns the ``PartBuilderFrame`` widget; callers are responsible for packing/gridding it.
    """
    return PartBuilderFrame(parent, **options)


def add_menu(menu_bar: Menu, dialog_parent: Widget, frame: PartBuilderFrame) -> None:
    """Add this module's menu to an existing menu bar owned by the host window."""
    part_builder_menu = Menu(menu_bar, tearoff=False)
    part_builder_menu.add_command(
        label="Manage Operation Rates...",
        command=partial(open_manage_operation_rates_dialog, dialog_parent, frame.rates),
    )
    part_builder_menu.add_separator()
    part_builder_menu.add_checkbutton(
        label="Show obsolete in part search", variable=frame.show_obsolete_var,
        command=frame.part_search.suggestions.hide,
    )
    part_builder_menu.add_command(
        label="Delete Part Build...", command=frame._delete_part_build,
        state="disabled",
    )
    part_builder_menu.configure(postcommand=lambda: part_builder_menu.entryconfigure(
        "Delete Part Build...",
        state="normal" if frame.current_build_id and frame.delete_enabled else "disabled",
    ))
    menu_bar.add_cascade(label="Part Builder", menu=part_builder_menu)
