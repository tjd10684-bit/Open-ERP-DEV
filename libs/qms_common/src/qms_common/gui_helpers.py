"""Window placement, module-scoped key bindings and focus checks shared by Open ERP screens."""

import tkinter as tk

from .theme import prepare_window
from .window_geometry import center_window as _center_window


def center_window(window: tk.Misc, parent: tk.Misc | None = None) -> None:
    _center_window(window, parent, prepare=prepare_window)


def bind_within(widget: tk.Misc, sequence: str, callback, window: tk.Misc | None = None) -> str:
    """Bind ``sequence`` on ``widget``'s window but run ``callback`` only for events inside ``widget``.

    A window binding sees keys pressed anywhere in that window, and Open ERP modules share the
    main window, so this keeps one module's shortcuts from running while someone works in another.
    Returns the binding id for ``window.unbind``.

    Tk path names are compared rather than widgets because Tk-only widgets, such as an open
    ttk.Combobox list (``.popdown.f.l``), reach Python as plain path strings. Looking those up
    as widgets, as ``focus_get()`` does, raises KeyError('popdown').
    """
    window = widget.winfo_toplevel() if window is None else window
    scope = str(widget)

    def scoped(event):
        path = str(event.widget)
        if scope == "." or path == scope or path.startswith(scope + "."):
            return callback(event)
        return None

    return window.bind(sequence, scoped, add="+")


def application_has_focus(widget: tk.Misc) -> bool:
    """Whether this program has keyboard focus at all; safe while a combobox list is open."""
    return str(widget.tk.call("focus")) not in ("", "none")


def input_grabbed(widget: tk.Misc) -> bool:
    """Whether a dialog, prompt or open ttk.Combobox list holds this display's input grab.

    Background work should wait while this is true. An open combobox list is a Tk-only window,
    so ``grab_current()`` raises KeyError('popdown') while it holds the grab.
    """
    try:
        return widget.grab_current() is not None
    except KeyError:
        return True
