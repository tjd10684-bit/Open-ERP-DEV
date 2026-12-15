"""Embeddable content for Job Traveler.

Split out of ``__main__`` so the master front end (or any other host window) can embed this
module's screen inside its own window/menu, while ``__main__.main()`` still launches this
module standalone exactly as before.
"""

from __future__ import annotations

from tkinter import Menu, Widget

from .review_screen import POReviewFrame


def build_content(parent: Widget, **options) -> POReviewFrame:
    """Build this module's screen inside ``parent``.

    Returns the PO-driven review widget; callers are responsible for packing/gridding it.
    """
    return POReviewFrame(parent, **options)


def add_menu(menu_bar: Menu, dialog_parent: Widget) -> None:
    """Add this module's menu to an existing menu bar owned by the host window.

    Job Traveler has no module-specific dialogs yet, so this only reserves the menu slot.
    """
    job_traveler_menu = Menu(menu_bar, tearoff=False)
    job_traveler_menu.add_command(label="(No additional settings yet)", state="disabled")
    menu_bar.add_cascade(label="Job Builder", menu=job_traveler_menu)
