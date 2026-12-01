"""Small themed hover hints that do not consume form space."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk


class Tooltip:
    def __init__(self, widget: tk.Misc, text: str) -> None:
        self.widget = widget
        self.text = text
        self.window: tk.Toplevel | None = None
        self._after_id: str | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        for event in ("<Leave>", "<ButtonPress>", "<FocusOut>", "<Unmap>", "<Destroy>"):
            widget.bind(event, self.hide, add="+")

    def _schedule(self, _event: tk.Event | None = None) -> None:
        self.hide()
        self._after_id = self.widget.after(500, self.show)

    def show(self) -> None:
        self._after_id = None
        if self.window is not None or not self.widget.winfo_viewable():
            return
        window = self.window = tk.Toplevel(self.widget)
        window.withdraw()
        window.overrideredirect(True)
        ttk.Label(
            window, text=self.text, wraplength=400, justify=tk.LEFT,
            padding=8, relief=tk.SOLID, borderwidth=1,
        ).pack()
        window.update_idletasks()
        x = min(self.widget.winfo_rootx(), window.winfo_screenwidth() - window.winfo_reqwidth())
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 5
        if y + window.winfo_reqheight() > window.winfo_screenheight():
            y = self.widget.winfo_rooty() - window.winfo_reqheight() - 5
        window.geometry(f"+{max(0, x)}+{max(0, y)}")
        window.deiconify()

    def hide(self, _event: tk.Event | None = None) -> None:
        if self._after_id is not None:
            self.widget.after_cancel(self._after_id)
            self._after_id = None
        if self.window is not None:
            self.window.destroy()
            self.window = None
