"""Embeddable content for Crystal Ball (see ``invoicing.app`` for the pattern)."""

from __future__ import annotations

from tkinter import Menu, Widget
from qms_common.cpi_updates import add_update_command

from .gui import CrystalBallDataStore, CrystalBallFrame


def build_content(parent: Widget, store: CrystalBallDataStore | None = None) -> CrystalBallFrame:
    """Build this module's screen inside ``parent``; callers pack/grid the returned frame."""
    return CrystalBallFrame(parent, store=store)


def add_menu(menu_bar: Menu, dialog_parent: Widget, frame: CrystalBallFrame | None = None) -> None:
    crystal_menu = Menu(menu_bar, tearoff=False)
    if frame is None:
        crystal_menu.add_command(label="(No additional settings yet)", state="disabled")
    else:
        crystal_menu.add_command(label="Combine / Set Revision...", command=frame.combine_revisions)
    add_update_command(crystal_menu, dialog_parent)
    menu_bar.add_cascade(label="Crystal Ball", menu=crystal_menu)
