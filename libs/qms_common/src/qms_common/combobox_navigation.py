"""Letter navigation for list choices without removing editable one-off entries."""

import tkinter as tk
from tkinter import ttk


def install_readonly_navigation(root: tk.Misc) -> None:
    top = root.winfo_toplevel()
    if getattr(top, "_letter_navigation_installed", False):
        return
    top._letter_navigation_installed = True

    def jump(event):
        combo = event.widget
        listbox_path = str(combo)
        if listbox_path.endswith(".popdown.f.l"):
            combo = root.nametowidget(listbox_path.removesuffix(".popdown.f.l"))
            if isinstance(combo, ttk.Combobox) and event.char and event.char.isprintable() and not event.state & 0xC:
                values = list(combo.cget("values"))
                matches = [index for index, value in enumerate(values)
                           if value.casefold().startswith(event.char.casefold())]
                if matches:
                    active = int(root.tk.call(listbox_path, "index", "active"))
                    target = next((index for index in matches if index > active), matches[0])
                    root.tk.call(listbox_path, "selection", "clear", 0, tk.END)
                    root.tk.call(listbox_path, "selection", "set", target)
                    root.tk.call(listbox_path, "activate", target)
                    root.tk.call(listbox_path, "see", target)
            return
        if not isinstance(combo, ttk.Combobox) or combo.instate(["disabled"]):
            return
        if not event.char or not event.char.isprintable() or event.state & 0xC:
            return
        values = list(combo.cget("values"))
        if not combo.instate(["readonly"]):
            prefix = combo.get()
            if prefix and combo.index(tk.INSERT) == len(prefix):
                match = next((value for value in values if value.casefold().startswith(prefix.casefold())), None)
                if match is not None:
                    combo.set(match)
                    combo.icursor(len(prefix))
                    combo.selection_range(len(prefix), tk.END)
                    combo.event_generate("<<ComboboxSelected>>")
            return
        matches = [index for index, value in enumerate(values)
                   if value.casefold().startswith(event.char.casefold())]
        if matches:
            target = next((index for index in matches if index > combo.current()), matches[0])
            combo.current(target)
            combo.event_generate("<<ComboboxSelected>>")

    root.bind_all("<KeyPress>", jump, add="+")


def enable_letter_navigation(combo: ttk.Combobox) -> None:
    def jump(event):
        if not event.char or not event.char.isprintable() or event.state & 0xC:
            return None
        values = list(combo.cget("values"))
        matches = [index for index, value in enumerate(values)
                   if value.casefold().startswith(event.char.casefold())]
        if not matches:
            return None
        if combo.instate(["readonly"]):
            return None
        if not combo.get() or combo.selection_present():
            prefix = (combo.get()[:combo.index(tk.SEL_FIRST)] if combo.selection_present() else "")
            prefix += event.char
            match = next((value for value in values if value.casefold().startswith(prefix.casefold())), None)
            if match is not None:
                combo.set(match)
                combo.icursor(len(prefix))
                combo.selection_range(len(prefix), tk.END)
                combo.event_generate("<<ComboboxSelected>>")
                return "break"
        return None

    combo.bind("<KeyPress>", jump, add="+")
    combo.bind("<FocusIn>", lambda _event: combo.selection_range(0, tk.END), add="+")
