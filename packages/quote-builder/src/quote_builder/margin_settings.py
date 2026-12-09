"""Database > Margin Colors (administrators): the shop-wide limits behind the margin colors.

Screens that show margin colors keep the limits they loaded and register with
``add_margin_limits_listener``; saving here recolors them at once on this computer. Other computers
read the new limits when they next open a quote or a pricing analysis.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
import sqlite3
import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton

from .margin import DEFAULT_LIMITS, MARGIN_FILLS, MarginLimits, limit_percent, load_margin_limits, save_margin_limits

TITLE = "Margin Colors"
_listeners: list[tuple[tk.Misc, Callable[[], None]]] = []


def add_margin_limits_listener(widget: tk.Misc, refresh: Callable[[], None]) -> None:
    """Call ``refresh`` whenever new limits are saved in this program, while ``widget`` exists."""
    _listeners.append((widget, refresh))


def notify_margin_limits_changed() -> None:
    alive = []
    for widget, refresh in _listeners:
        try:
            if not widget.winfo_exists():
                continue
            refresh()
        except tk.TclError:
            continue
        alive.append((widget, refresh))
    _listeners[:] = alive


class MarginLimitsDialog:
    def __init__(self, parent: tk.Misc) -> None:
        self.saved = False
        self.dialog = tk.Toplevel(parent)
        self.dialog.title(TITLE)
        self.dialog.transient(parent.winfo_toplevel())
        self.dialog.resizable(False, False)
        limits = load_margin_limits()
        frame = ttk.Frame(self.dialog, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame, wraplength=400, justify=tk.LEFT,
            text="Margin is (price - build cost) / price. These limits set the colors in Quote Builder's "
                 "Margin column and on the Crystal Ball Pricing tab for everyone using this database.",
        ).grid(row=0, column=0, sticky=tk.W, pady=(0, 8))
        self.red_var = tk.StringVar(self.dialog, value=limit_percent(limits.red_below))
        self.green_var = tk.StringVar(self.dialog, value=limit_percent(limits.green_above))
        fields = ttk.Frame(frame)  # its own grid, so the wrapped text above can't widen these columns
        fields.grid(row=1, column=0, sticky=tk.W)
        for row, (label, variable) in enumerate((("Red below", self.red_var), ("Green above", self.green_var))):
            ttk.Label(fields, text=label).grid(row=row, column=0, sticky=tk.W, pady=3)
            ttk.Spinbox(fields, from_=0, to=100, increment=1, width=7, textvariable=variable).grid(
                row=row, column=1, sticky=tk.W, padx=(12, 4))
            ttk.Label(fields, text="%").grid(row=row, column=2, sticky=tk.W)
        preview = ttk.Frame(frame)
        preview.grid(row=2, column=0, sticky=tk.W, pady=(10, 0))
        ttk.Label(preview, text="Margin").pack(side=tk.LEFT, padx=(0, 6))
        self.chips = [tk.Label(preview, bg=MARGIN_FILLS[band], fg="#111827", padx=8) for band, _text in limits.key]
        for chip in self.chips:
            chip.pack(side=tk.LEFT, padx=(0, 4))
        self.problem = ttk.Label(frame, text="", style="Warning.TLabel", wraplength=400, justify=tk.LEFT)
        self.problem.grid(row=3, column=0, sticky=tk.W, pady=(4, 0))
        ttk.Label(
            frame, style="Hint.TLabel", wraplength=400, justify=tk.LEFT,
            text="Open screens on this computer update when you save. Other computers use the new limits "
                 "the next time they open a quote or a pricing analysis. The colors themselves don't change.",
        ).grid(row=4, column=0, sticky=tk.W, pady=(4, 0))
        for variable in (self.red_var, self.green_var):
            variable.trace_add("write", lambda *_args: self._preview())
        self._preview()
        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, sticky=tk.EW, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=self.dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save", command=self._save).pack(side=tk.RIGHT, padx=(0, 8))
        ttk.Button(actions, text="Use Defaults", command=self._defaults).pack(side=tk.LEFT)
        self.dialog.bind("<Escape>", lambda _event: self.dialog.destroy())
        center_window(self.dialog, parent)
        self.dialog.grab_set()
        self.dialog.wait_window()

    def _limits(self) -> MarginLimits:
        try:
            red, green = (Decimal(variable.get().strip().rstrip("%").strip()) / 100
                          for variable in (self.red_var, self.green_var))
        except InvalidOperation:
            raise ValueError("Enter each limit as a percent, for example 25 or 22.5.") from None
        limits = MarginLimits(red, green)
        limits.validate()
        return limits

    def _preview(self) -> None:
        """Show the key for valid limits; otherwise keep the last valid key and say what is wrong."""
        try:
            limits = self._limits()
        except ValueError as error:
            self.problem.configure(text=str(error))
            return
        self.problem.configure(text="")
        for chip, (_band, text) in zip(self.chips, limits.key):
            chip.configure(text=text)

    def _defaults(self) -> None:
        self.red_var.set(limit_percent(DEFAULT_LIMITS.red_below))
        self.green_var.set(limit_percent(DEFAULT_LIMITS.green_above))

    def _save(self) -> None:
        try:
            limits = self._limits()
        except ValueError as error:
            messagebox.showerror(TITLE, str(error), parent=self.dialog)
            return
        try:
            save_margin_limits(limits)
        except (RuntimeError, OSError, sqlite3.Error) as error:
            messagebox.showerror(TITLE, f"Could not save the margin limits:\n{error}", parent=self.dialog)
            return
        self.saved = True
        self.dialog.destroy()
        notify_margin_limits_changed()
