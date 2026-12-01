"""Small dialog for entering a hand count of parts on the shelf."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.gui_helpers import center_window


def parse_count(text: str) -> int | None:
    """A whole number of parts, or ``None`` for a blank entry (clears the count)."""
    cleaned = text.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        count = int(cleaned)
    except ValueError:
        raise ValueError("Enter a whole number, or leave it blank to clear the count.") from None
    if count < 0:
        raise ValueError("Stock can't be negative.")
    return count


class StockDialog:
    """Modal count entry; ``accepted`` is True and ``count`` set (``None`` = clear) after OK."""

    def __init__(self, parent: tk.Misc, title: str, prompt: str, current: int | None) -> None:
        self.accepted = False
        self.count: int | None = None
        self._dialog = tk.Toplevel(parent)
        self._dialog.title(title)
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=prompt, justify=tk.LEFT).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Label(frame, text="Stock").grid(row=1, column=0, sticky="w", padx=(0, 8))
        self._var = tk.StringVar(value="" if current is None else str(current))
        self.entry = ttk.Entry(frame, textvariable=self._var, width=16)
        self.entry.grid(row=1, column=1, sticky="w")
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="OK", command=self.accept).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._dialog.bind("<Return>", lambda _event: self.accept())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        self.entry.focus_set()
        self.entry.select_range(0, tk.END)
        self._dialog.grab_set()

    def wait(self) -> "StockDialog":
        self._dialog.wait_window()
        return self

    def accept(self) -> None:
        try:
            self.count = parse_count(self._var.get())
        except ValueError as error:
            messagebox.showerror("Update Stock", str(error), parent=self._dialog)
            return
        self.accepted = True
        self._dialog.destroy()
