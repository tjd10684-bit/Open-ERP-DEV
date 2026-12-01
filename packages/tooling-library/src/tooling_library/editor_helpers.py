"""Shared widgets and unsaved-change handling for tooling editors."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import TYPE_CHECKING

from qms_common.database import DatabaseError
from qms_common.gui_helpers import center_window
from qms_common.unsaved_changes import confirm_unsaved_changes

if TYPE_CHECKING:
    from .gui import ToolingLibraryFrame

_ERRORS = (DatabaseError, OSError, ValueError)
_TITLE = "Tooling Library"


def _scrolled_tree(parent: tk.Misc, columns: tuple[tuple[str, str, int], ...], *, height: int,
                   selectmode: str = "extended") -> ttk.Treeview:
    frame = ttk.Frame(parent)
    frame.pack(fill=tk.BOTH, expand=True)
    tree = ttk.Treeview(frame, columns=[name for name, _label, _width in columns], show="headings",
                        height=height, selectmode=selectmode)
    for name, label, width in columns:
        tree.heading(name, text=label)
        tree.column(name, width=width, minwidth=40, stretch=False)
    vertical = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
    horizontal = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, command=tree.xview)
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    tree.grid(row=0, column=0, sticky=tk.NSEW)
    vertical.grid(row=0, column=1, sticky=tk.NS)
    horizontal.grid(row=1, column=0, sticky=tk.EW)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    return tree


def _price(text: str) -> float | None:
    value = text.strip().replace("$", "").replace(",", "")
    if not value:
        return None
    try:
        price = float(value)
    except ValueError:
        raise ValueError("Price must be a dollar amount.") from None
    if price < 0:
        raise ValueError("Price can't be negative.")
    return price


def _dialog(parent: tk.Misc, title: str) -> tk.Toplevel:
    window = tk.Toplevel(parent)
    window.title(title)
    window.transient(parent.winfo_toplevel())
    return window


def _run(window: tk.Toplevel, parent: tk.Misc) -> None:
    center_window(window, parent.winfo_toplevel())
    window.grab_set()
    window.wait_window()


class _EditorTab(ttk.Frame):
    """Shared unsaved-change handling for catalog, assembly and churn editors."""

    noun = "record"

    def __init__(self, parent: tk.Misc, library: ToolingLibraryFrame) -> None:
        super().__init__(parent, padding=8)
        self.library = library
        self.persisted = False
        self.saved = ""
        self._selecting = False

    def form_state(self) -> str:
        raise NotImplementedError

    def has_unsaved_changes(self) -> bool:
        return self.form_state() != self.saved

    def confirm_discard(self) -> bool:
        if not self.has_unsaved_changes():
            return True
        return confirm_unsaved_changes(
            self, _TITLE, self.noun, self.save, lambda: not self.has_unsaved_changes()
        )

    def session_save(self) -> None:
        self.save()

    def save(self) -> bool:
        raise NotImplementedError

    def _list_selected(self, tree: ttk.Treeview, current_id: str, load) -> None:
        if self._selecting:
            return
        selected = tree.selection()
        if len(selected) != 1 or selected[0] == current_id:
            return
        if not self.confirm_discard():
            self._selecting = True
            try:
                tree.selection_set(current_id) if tree.exists(current_id) else tree.selection_remove(*selected)
            finally:
                self.after_idle(lambda: setattr(self, "_selecting", False))
            return
        load(selected[0])
