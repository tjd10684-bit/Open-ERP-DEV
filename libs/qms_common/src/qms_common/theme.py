"""Suite-wide light/dark theme for every Open ERP screen.

All ttk widgets are recolored centrally through ``ttk.Style`` on Tk's built-in "clam" theme
(the native Windows theme draws its own widgets and can't be recolored). Classic Tk widgets
(Listbox, Text, Canvas, windows) are recolored by walking the widget tree. Colors that mean
something - hint text, warnings, Part Builder's row colors - are looked up by role through
:func:`palette` / the ``Hint.TLabel``-style named styles instead of hardcoded hex values, so they
stay readable in both modes.

Status banners (Inspection's PASS/FAIL/READY ``tk.Label``s) are deliberately left alone - they are
meant to look the same in both modes.

The chosen mode is a per-computer preference (stored next to the database list in the user's
config folder, not in the shared database), so each workstation can pick its own.
"""

from __future__ import annotations

import json
import sys
import tkinter as tk
from collections.abc import Callable
from tkinter import font as tkfont
from tkinter import ttk

from .database import get_config_dir

LIGHT = "light"
DARK = "dark"

PALETTES: dict[str, dict[str, str]] = {
    LIGHT: {
        "bg": "#f0f0f0",
        "field": "#ffffff",
        "readonly_field": "#ececec",
        "fg": "#1e1e1e",
        "disabled_fg": "#9a9a9a",
        "hint": "#666666",
        "border": "#a8a8a8",
        "button": "#e1e1e1",
        "button_active": "#d3dce8",
        "heading": "#e4e4e4",
        "tab_inactive": "#dcdcdc",
        "select_bg": "#3a6ea5",
        "select_fg": "#ffffff",
        "warning": "#aa3333",
        "success": "#28623a",
        "invoice_soon": "#008a00",
        "calendar_paid_closed": "#246b35",
        "calendar_paid": "#008a00",
        "calendar_overdue": "#e02020",
        "calendar_due_soon": "#c05a00",
        "charge": "#245b75",
        "historical": "#7755a0",
        "purchase_stock": "#7a4b00",
        "note": "#666666",
    },
    DARK: {
        "bg": "#202124",
        "field": "#2b2d31",
        "readonly_field": "#26282c",
        "fg": "#e6e6e6",
        "disabled_fg": "#6f737a",
        "hint": "#9aa0a6",
        "border": "#4a4d52",
        "button": "#34373c",
        "button_active": "#41464d",
        "heading": "#2b2d31",
        "tab_inactive": "#2b2d31",
        "select_bg": "#3a6ea5",
        "select_fg": "#ffffff",
        "warning": "#ff7b72",
        "success": "#7ee2a8",
        "invoice_soon": "#39ff14",
        "calendar_paid_closed": "#328346",
        "calendar_paid": "#39ff14",
        "calendar_overdue": "#ff3030",
        "calendar_due_soon": "#ff9900",
        "charge": "#79c0ff",
        "historical": "#c8a5ef",
        "purchase_stock": "#e3b341",
        "note": "#a0a0a0",
    },
}

DEFAULT_MODE = DARK  # used until the user picks a theme on this computer
_PREFERENCES_FILE = "preferences.json"
_current_mode = LIGHT
_theme_applied = False
_listeners: list[tuple[tk.Misc, Callable[[dict[str, str]], None]]] = []


def current_mode() -> str:
    return _current_mode


def palette() -> dict[str, str]:
    """The active mode's role -> color mapping (e.g. ``palette()["warning"]``)."""
    return PALETTES[_current_mode]


# ==================================================
# Per-computer preference
# ==================================================


def load_theme_preference() -> str:
    try:
        data = json.loads((get_config_dir() / _PREFERENCES_FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return DEFAULT_MODE
    mode = data.get("theme") if isinstance(data, dict) else None
    return mode if mode in PALETTES else DEFAULT_MODE


def save_theme_preference(mode: str) -> None:
    path = get_config_dir() / _PREFERENCES_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data["theme"] = mode
    try:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass  # Losing the preference isn't worth interrupting the user over.


# ==================================================
# Applying a theme
# ==================================================


def add_theme_listener(widget: tk.Misc, callback: Callable[[dict[str, str]], None]) -> None:
    """Call ``callback(palette)`` now and on every theme change while ``widget`` exists.

    For colors ttk styles can't reach, e.g. ``Treeview.tag_configure`` row colors.
    """
    _listeners.append((widget, callback))
    callback(palette())


def apply_theme(root: tk.Misc, mode: str) -> None:
    """Switch the whole application (every open window) to ``mode`` immediately."""
    global _current_mode, _theme_applied
    _current_mode = mode if mode in PALETTES else LIGHT
    _theme_applied = True
    from .combobox_navigation import install_readonly_navigation
    install_readonly_navigation(root)
    colors = palette()
    _configure_styles(root, colors)
    _set_option_defaults(root, colors)
    _install_window_hooks(root)
    _recolor_tree(root.winfo_toplevel(), colors)
    _notify_listeners(colors)


def apply_saved_theme(root: tk.Misc) -> str:
    mode = load_theme_preference()
    apply_theme(root, mode)
    return mode


def theme_menu(menu: tk.Menu) -> None:
    """Apply the active palette to a dropdown menu and all nested cascades."""
    _theme_menu_tree(menu, palette())


def prepare_window(window: tk.Misc) -> None:
    """Theme a newly built dialog (background + title bar). Called by ``center_window``."""
    if not _theme_applied:
        return
    colors = palette()
    try:
        window.configure(background=colors["bg"])
    except tk.TclError:
        pass
    _set_title_bar(window)


def _configure_styles(root: tk.Misc, c: dict[str, str]) -> None:
    style = ttk.Style(root)
    if style.theme_use() != "clam":
        style.theme_use("clam")

    style.configure(
        ".",
        background=c["bg"],
        foreground=c["fg"],
        fieldbackground=c["field"],
        bordercolor=c["border"],
        lightcolor=c["bg"],
        darkcolor=c["bg"],
        troughcolor=c["bg"],
        selectbackground=c["select_bg"],
        selectforeground=c["select_fg"],
        insertcolor=c["fg"],
        focuscolor=c["select_bg"],
        arrowcolor=c["fg"],
    )
    style.map(".", foreground=[("disabled", c["disabled_fg"])])

    style.configure(
        "TButton", background=c["button"], lightcolor=c["button"], darkcolor=c["button"], padding=(8, 3)
    )
    style.map(
        "TButton",
        background=[("pressed", c["button_active"]), ("active", c["button_active"])],
        lightcolor=[("pressed", c["button_active"]), ("active", c["button_active"])],
        darkcolor=[("pressed", c["button_active"]), ("active", c["button_active"])],
    )
    style.configure(
        "Today.TButton", background=c["select_bg"], foreground=c["select_fg"],
        lightcolor=c["select_bg"], darkcolor=c["select_bg"],
    )
    style.map(
        "Today.TButton",
        background=[("pressed", c["button_active"]), ("active", c["button_active"])],
        foreground=[("pressed", c["fg"]), ("active", c["fg"])],
    )
    style.configure("Chosen.TButton", background=c["button_active"], bordercolor=c["select_bg"],
                    lightcolor=c["button_active"], darkcolor=c["button_active"])

    for field_style in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(
            field_style,
            fieldbackground=c["field"],
            foreground=c["fg"],
            insertcolor=c["fg"],
            background=c["button"],
            lightcolor=c["field"],
            darkcolor=c["field"],
        )
        style.map(
            field_style,
            fieldbackground=[("disabled", c["bg"]), ("readonly", c["readonly_field"])],
            foreground=[("disabled", c["disabled_fg"])],
            selectbackground=[("focus", c["select_bg"]), ("!focus", c["select_bg"])],
            selectforeground=[("focus", c["select_fg"]), ("!focus", c["select_fg"])],
            background=[("active", c["button_active"])],
        )

    row_height = tkfont.nametofont("TkDefaultFont", root=root).metrics("linespace") + 6
    style.configure(
        "Treeview",
        background=c["field"],
        fieldbackground=c["field"],
        foreground=c["fg"],
        rowheight=row_height,
    )
    style.map(
        "Treeview",
        background=[("selected", c["select_bg"])],
        foreground=[("selected", c["select_fg"])],
    )
    style.configure(
        "Treeview.Heading",
        background=c["heading"],
        foreground=c["fg"],
        lightcolor=c["heading"],
        darkcolor=c["heading"],
    )
    style.map("Treeview.Heading", background=[("active", c["button_active"])])

    style.configure("TNotebook", background=c["bg"], lightcolor=c["bg"], darkcolor=c["bg"])
    style.configure(
        "TNotebook.Tab",
        background=c["tab_inactive"],
        foreground=c["fg"],
        lightcolor=c["tab_inactive"],
        padding=(10, 3),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", c["bg"]), ("active", c["button_active"])],
        lightcolor=[("selected", c["bg"])],
    )

    style.configure("TLabelframe", background=c["bg"])
    style.configure("TLabelframe.Label", background=c["bg"], foreground=c["fg"])

    for toggle_style in ("TCheckbutton", "TRadiobutton"):
        style.configure(
            toggle_style,
            background=c["bg"],
            foreground=c["fg"],
            indicatorbackground=c["field"],
            indicatorforeground=c["fg"],
        )
        style.map(
            toggle_style,
            background=[("active", c["bg"])],
            indicatorbackground=[("pressed", c["bg"]), ("disabled", c["bg"])],
        )

    for orient in ("Vertical", "Horizontal"):
        style.configure(
            f"{orient}.TScrollbar",
            background=c["button"],
            troughcolor=c["bg"],
            lightcolor=c["button"],
            darkcolor=c["button"],
            arrowcolor=c["fg"],
        )
        style.map(f"{orient}.TScrollbar", background=[("active", c["button_active"])])

    style.configure("TSeparator", background=c["border"])
    style.configure("Sash", background=c["bg"])

    style.configure("MenuBar.TFrame", background=c["heading"])
    style.configure(
        "MenuBar.Toolbutton",
        background=c["heading"],
        foreground=c["fg"],
        lightcolor=c["heading"],
        darkcolor=c["heading"],
        bordercolor=c["heading"],
        padding=(10, 3),
    )
    style.map(
        "MenuBar.Toolbutton",
        background=[("pressed", c["select_bg"]), ("active", c["button_active"])],
        foreground=[("pressed", c["select_fg"])],
        lightcolor=[("active", c["button_active"])],
        darkcolor=[("active", c["button_active"])],
        bordercolor=[("active", c["button_active"])],
    )

    # Role-named label styles used in place of hardcoded hex foregrounds.
    style.configure("Hint.TLabel", foreground=c["hint"])
    style.configure("Warning.TLabel", foreground=c["warning"])
    style.configure("Success.TLabel", foreground=c["success"])


def _set_option_defaults(root: tk.Misc, c: dict[str, str]) -> None:
    """Defaults for classic Tk widgets created after this point."""
    root.option_add("*Toplevel.background", c["bg"])
    root.option_add("*Canvas.background", c["bg"])
    for widget_class in ("Listbox", "Text"):
        root.option_add(f"*{widget_class}.background", c["field"])
        root.option_add(f"*{widget_class}.foreground", c["fg"])
        root.option_add(f"*{widget_class}.selectBackground", c["select_bg"])
        root.option_add(f"*{widget_class}.selectForeground", c["select_fg"])
        root.option_add(f"*{widget_class}.highlightBackground", c["border"])
    root.option_add("*Text.insertBackground", c["fg"])
    root.option_add("*TCombobox*Listbox.background", c["field"])
    root.option_add("*TCombobox*Listbox.foreground", c["fg"])
    for key, value in _menu_colors(c).items():
        root.option_add(f"*Menu.{key}", value)


def _menu_colors(c: dict[str, str]) -> dict[str, str]:
    return {
        "background": c["field"],
        "foreground": c["fg"],
        "activeBackground": c["select_bg"],
        "activeForeground": c["select_fg"],
        "disabledForeground": c["disabled_fg"],
        "selectColor": c["fg"],
    }


def _theme_menu_tree(menu: tk.Menu, c: dict[str, str]) -> None:
    try:
        menu.configure(**{key.lower(): value for key, value in _menu_colors(c).items()})
        setattr(menu, "_themed_dropdown", True)
    except tk.TclError:
        return
    end = menu.index("end")
    if end is None:
        return
    for index in range(end + 1):
        if menu.type(index) != "cascade":
            continue
        submenu_name = menu.entrycget(index, "menu")
        if not submenu_name:
            continue
        try:
            submenu = menu.nametowidget(submenu_name)
        except KeyError:
            continue
        _theme_menu_tree(submenu, c)


def _recolor_tree(widget: tk.Misc, c: dict[str, str]) -> None:
    widget_class = widget.winfo_class()
    try:
        if widget_class in ("Tk", "Toplevel"):
            widget.configure(background=c["bg"])
            _set_title_bar(widget)
        elif widget_class == "Canvas":
            widget.configure(background=c["bg"])
        elif widget_class == "Menu" and getattr(widget, "_themed_dropdown", False):
            widget.configure(**{key.lower(): value for key, value in _menu_colors(c).items()})
        elif widget_class in ("Listbox", "Text"):
            widget.configure(
                background=c["field"],
                foreground=c["fg"],
                selectbackground=c["select_bg"],
                selectforeground=c["select_fg"],
                highlightbackground=c["border"],
            )
            if widget_class == "Text":
                widget.configure(insertbackground=c["fg"])
        elif widget_class == "TCombobox":
            popdown = widget.tk.call("ttk::combobox::PopdownWindow", widget)
            widget.tk.call(f"{popdown}.f.l", "configure", "-background", c["field"], "-foreground", c["fg"])
    except tk.TclError:
        pass
    for child in widget.winfo_children():
        _recolor_tree(child, c)


def _notify_listeners(c: dict[str, str]) -> None:
    alive = []
    for widget, callback in _listeners:
        try:
            if not widget.winfo_exists():
                continue
            callback(c)
        except tk.TclError:
            continue
        alive.append((widget, callback))
    _listeners[:] = alive


def _install_window_hooks(root: tk.Misc) -> None:
    """Re-apply the title-bar color whenever a window is (re)mapped - Windows only draws the
    dark caption once the native window exists."""
    owner = root._root()
    if getattr(owner, "_theme_window_hooks_installed", False):
        return
    owner._theme_window_hooks_installed = True
    for window_class in ("Tk", "Toplevel"):
        root.bind_class(window_class, "<Map>", lambda event: _set_title_bar(event.widget), add="+")
    root.bind_class("Toplevel", "<Map>", _center_input_dialog, add="+")


def _center_input_dialog(event: tk.Event) -> None:
    from tkinter.simpledialog import Dialog
    from .window_geometry import center_window

    window = event.widget
    if isinstance(window, Dialog):
        _theme_input_dialog(window, palette())
        # Tk's standard prompts otherwise clamp their placement to the primary screen.
        center_window(window, window.parent, prepare=prepare_window)


def _theme_input_dialog(widget: tk.Misc, c: dict[str, str]) -> None:
    """Color the classic Tk widgets inside ``simpledialog`` prompts (askstring/askfloat/...)."""
    widget_class = widget.winfo_class()
    try:
        if widget_class in ("Toplevel", "Frame"):
            widget.configure(background=c["bg"])
        elif widget_class == "Label":
            widget.configure(background=c["bg"], foreground=c["fg"])
        elif widget_class == "Entry":
            widget.configure(
                background=c["field"], foreground=c["fg"], insertbackground=c["fg"],
                selectbackground=c["select_bg"], selectforeground=c["select_fg"],
                highlightbackground=c["border"], highlightcolor=c["select_bg"],
                relief=tk.FLAT, highlightthickness=1,
            )
        elif widget_class == "Button":
            widget.configure(
                background=c["button"], foreground=c["fg"],
                activebackground=c["button_active"], activeforeground=c["fg"],
                highlightbackground=c["bg"], relief=tk.FLAT, borderwidth=1,
                padx=12, pady=3,
            )
    except tk.TclError:
        pass
    for child in widget.winfo_children():
        _theme_input_dialog(child, c)


def _set_title_bar(window: tk.Misc) -> None:
    """Ask Windows 10/11 to draw this window's title bar dark or light."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            return
        value = ctypes.c_int(1 if _current_mode == DARK else 0)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 20H1+/Win11); 19 on earlier Win10 builds.
        for attribute in (20, 19):
            result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
            )
            if result == 0:
                break
        # Force the frame to redraw now (SWP_NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED).
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)
    except (AttributeError, OSError, tk.TclError):
        pass
