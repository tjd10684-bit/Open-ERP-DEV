import tkinter as tk
from tkinter import ttk

from qms_common.tooltip import Tooltip


def test_hover_hint_shows_without_focus_and_hides_on_leave_and_destroy():
    root = tk.Tk()
    try:
        entry = ttk.Entry(root)
        entry.pack()
        root.update()
        tooltip = Tooltip(entry, "Helpful date information")
        entry.event_generate("<Enter>")
        assert tooltip._after_id is not None
        entry.event_generate("<Leave>")
        assert tooltip._after_id is None
        tooltip.show()
        root.update()
        assert tooltip.window is not None and tooltip.window.winfo_viewable()
        assert tooltip.window.winfo_children()[0].cget("text") == tooltip.text
        entry.event_generate("<ButtonPress-1>")
        assert tooltip.window is None
        tooltip._schedule()
        entry.destroy()
        assert tooltip.window is None and tooltip._after_id is None
    finally:
        root.destroy()
