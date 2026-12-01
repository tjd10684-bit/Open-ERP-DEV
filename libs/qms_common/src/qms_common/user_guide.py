"""Shared read-only, copyable viewer for the bundled plain-text user guide."""

import logging
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.gui_helpers import center_window
from qms_common.theme import add_theme_listener

logger = logging.getLogger(__name__)
GUIDE_PATH = Path(__file__).resolve().parent / "assets" / "user-guide.txt"


def show_user_guide(parent: tk.Misc, topic: str = "") -> tk.Toplevel | None:
    try:
        content = GUIDE_PATH.read_text(encoding="utf-8")
        if topic and topic not in content:
            raise ValueError(f"The help topic {topic!r} was not found.")
    except (OSError, ValueError) as error:
        logger.error("Could not open user guide: %s", error)
        messagebox.showerror("User Guide", f"Could not open the user guide:\n{error}", parent=parent)
        return None
    window = tk.Toplevel(parent)
    window.title("Open ERP User Guide")
    window.transient(parent.winfo_toplevel())
    window.geometry("780x580")
    window.minsize(400, 300)
    frame = ttk.Frame(window, padding=12)
    frame.pack(fill=tk.BOTH, expand=True)
    actions = ttk.Frame(frame)
    actions.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
    text = tk.Text(frame, wrap=tk.WORD, font="TkDefaultFont", padx=8, pady=8)
    scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=text.yview)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)
    text.pack(fill=tk.BOTH, expand=True)
    text.configure(yscrollcommand=scroll.set)
    text.insert("1.0", content)
    text.configure(state=tk.DISABLED)

    search_row = ttk.Frame(frame)
    search_row.pack(side=tk.TOP, fill=tk.X, pady=(0, 8), before=text)
    ttk.Label(search_row, text="Search:").pack(side=tk.LEFT)
    search_var = tk.StringVar(window)
    search_entry = ttk.Entry(search_row, textvariable=search_var)
    search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 6))
    match_label = ttk.Label(search_row, text="", style="Hint.TLabel")
    match_label.pack(side=tk.LEFT, padx=(0, 6))
    next_button = ttk.Button(search_row, text="Next")
    prev_button = ttk.Button(search_row, text="Previous")
    next_button.pack(side=tk.RIGHT)
    prev_button.pack(side=tk.RIGHT, padx=(0, 4))

    matches: list[str] = []
    current: list[int] = [-1]

    def refresh_matches(*_args) -> None:
        matches.clear()
        current[0] = -1
        text.tag_remove("guide_match", "1.0", tk.END)
        text.tag_remove("guide_current", "1.0", tk.END)
        needle = search_var.get().strip()
        if not needle:
            match_label.configure(text="")
            return
        start = "1.0"
        while True:
            found = text.search(needle, start, stopindex=tk.END, nocase=True)
            if not found:
                break
            end = f"{found}+{len(needle)}c"
            matches.append(found)
            text.tag_add("guide_match", found, end)
            start = end
        match_label.configure(text=f"{len(matches)} found" if matches else "No matches")
        if matches:
            show_match(0)

    def show_match(index: int) -> None:
        current[0] = index
        text.tag_remove("guide_current", "1.0", tk.END)
        start = matches[index]
        text.tag_add("guide_current", start, f"{start}+{len(search_var.get().strip())}c")
        text.see(start)
        match_label.configure(text=f"{index + 1} of {len(matches)}")

    def step(delta: int) -> None:
        if matches:
            show_match((current[0] + delta) % len(matches))

    next_button.configure(command=lambda: step(1))
    prev_button.configure(command=lambda: step(-1))
    search_var.trace_add("write", refresh_matches)
    search_entry.bind("<Return>", lambda _event: step(1))
    search_entry.bind("<Shift-Return>", lambda _event: step(-1))
    text.tag_configure("guide_match", background="#8a6d1a", foreground="#ffffff")
    text.tag_configure("guide_current", background="#c25d1e", foreground="#ffffff")
    text.tag_raise("guide_current", "guide_match")
    text.tag_raise(tk.SEL)

    def copy_all() -> None:
        window.clipboard_clear()
        window.clipboard_append(content)

    def select_all(_event=None) -> str:
        text.tag_add(tk.SEL, "1.0", "end-1c")
        return "break"

    ttk.Label(actions, text="Select text and press Ctrl+C to copy.").pack(side=tk.LEFT)
    ttk.Button(actions, text="Copy All", command=copy_all).pack(side=tk.RIGHT, padx=6)
    ttk.Button(actions, text="Close", command=window.destroy).pack(side=tk.RIGHT)
    text.bind("<Control-a>", select_all)
    add_theme_listener(text, lambda colors: text.configure(bg=colors["field"], fg=colors["fg"]))
    window.bind("<Escape>", lambda _event: window.destroy())
    center_window(window, parent)
    if topic:
        position = text.search(topic, "1.0", exact=True)
        text.yview(position)
    search_entry.focus_set()
    return window
