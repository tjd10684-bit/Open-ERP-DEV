"""Ctrl+S invokes an explicitly designated Save button in the current editor."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk


class SaveButton(ttk.Button):
    """A normal ttk button that also serves as its editor's Ctrl+S action."""

    def __init__(self, master: tk.Misc, **kwargs):
        super().__init__(master, **kwargs)
        root = self.nametowidget(".")
        if not hasattr(root, "_save_shortcut"):
            root._save_shortcut = _SaveShortcut(root)


def _visible_buttons(widget: tk.Misc) -> list[SaveButton]:
    if not widget.winfo_ismapped():
        return []
    if isinstance(widget, SaveButton):
        return [widget]
    return [
        button
        for child in widget.winfo_children()
        if not isinstance(child, tk.Toplevel)
        for button in _visible_buttons(child)
    ]


class _SaveShortcut:
    def __init__(self, root: tk.Misc):
        self.root = root
        self.key_down = False
        self.saving = False
        for sequence in ("<Control-s>", "<Control-S>"):
            root.bind_all(sequence, self._press, add="+")
        for sequence in ("<KeyRelease-s>", "<KeyRelease-S>"):
            root.bind_all(sequence, self._release, add="+")
        root.bind_all("<FocusOut>", self._focus_out, add="+")

    def _release(self, _event):
        self.key_down = False

    def _focus_out(self, _event):
        if not self.root.tk.call("focus"):
            self.key_down = False

    def _press(self, event):
        if event.state & 0x1:  # Leave Ctrl+Shift+S available for a separate Save As action.
            return
        if self.key_down or self.saving:
            return "break"
        widget = event.widget
        if not isinstance(widget, tk.Misc) or not widget.winfo_ismapped():
            return
        window = widget.winfo_toplevel()
        grab = self.root.tk.call("grab", "current", window)
        if grab and str(self.root.tk.call("winfo", "toplevel", grab)) != str(window):
            return "break"

        scope = widget
        while True:
            buttons = _visible_buttons(scope)
            if buttons:
                break
            if scope is window:
                return
            scope = scope.master

        self.key_down = True
        self.saving = True
        try:
            if len(buttons) != 1:
                messagebox.showinfo(
                    "Save",
                    "There is more than one editor here. Click inside the editor "
                    "you want to save, then press Ctrl+S, or use its Save button.",
                    parent=window,
                )
            else:
                # invoke() preserves the command, validation and disabled state of a mouse click.
                buttons[0].invoke()
        finally:
            self.saving = False
        return "break"
