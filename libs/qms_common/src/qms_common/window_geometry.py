"""Window placement independent of theme and dialog callers."""

from __future__ import annotations

import tkinter as tk
import sys
from collections.abc import Callable


def center_window(
    window: tk.Misc, parent: tk.Misc | None = None, *,
    prepare: Callable[[tk.Misc], None] | None = None,
) -> None:
    """Center ``window`` over ``parent`` (or the screen, if no parent is given).

    Call this after the window's content has been built (so its requested size is
    accurate) and before it grabs focus. Safe to call on both fixed-size dialogs
    (geometry already set) and dialogs that size themselves to their content.
    """
    # Keep the window invisible while Tk maps it at its default spot, so it does not
    # flash in the corner before moving to the center.
    hidden = _set_alpha(window, 0.0)
    window.update_idletasks()
    # winfo_width/height reflect an explicit geometry() size if one was set, and
    # otherwise fall back to the window's natural content-driven size.
    width = window.winfo_width()
    height = window.winfo_height()
    if width <= 1:
        width = window.winfo_reqwidth()
    if height <= 1:
        height = window.winfo_reqheight()

    position = None
    if parent is not None:
        try:
            # Popups are usually opened from a frame embedded in the main window, whose
            # winfo_x/winfo_y are relative to that window - so center on the window
            # itself. winfo_x/winfo_y of a top-level window are in the same coordinate
            # space geometry() expects (rootx/rooty would measure inside the window
            # decorations and be off by the border/title-bar size).
            parent_window = parent.winfo_toplevel()
            parent_x = parent_window.winfo_x()
            parent_y = parent_window.winfo_y()
            parent_width = parent_window.winfo_width()
            parent_height = parent_window.winfo_height()
            position = (
                parent_x + (parent_width - width) // 2,
                parent_y + (parent_height - height) // 2,
            )
        except tk.TclError:
            position = None

    left, top, right, bottom = _work_area(parent if parent is not None else window)
    if position is None:
        position = (
            left + (right - left - width) // 2,
            top + (bottom - top - height) // 2,
        )

    x, y = position
    x = max(min(x, right - width), left)
    y = max(min(y, bottom - height), top)
    window.geometry(f"+{x}+{y}")
    # Apply the move before preparation: a themed title-bar redraw makes Tk
    # re-read the window's position, which would discard a still-pending move.
    window.update_idletasks()
    if prepare is not None:
        prepare(window)
    if hidden:
        window.update_idletasks()
        _set_alpha(window, 1.0)


def _work_area(parent: tk.Misc) -> tuple[int, int, int, int]:
    """Get usable bounds of the owning monitor, in Tk's screen coordinates."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class MonitorInfo(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD),
                ("monitor", wintypes.RECT),
                ("work", wintypes.RECT),
                ("flags", wintypes.DWORD),
            ]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MonitorInfo)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        handle = user32.GetAncestor(parent.winfo_toplevel().winfo_id(), 2)
        monitor = user32.MonitorFromWindow(handle, 2)  # MONITOR_DEFAULTTONEAREST
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.work.left, info.work.top, info.work.right, info.work.bottom

    left, top = parent.winfo_vrootx(), parent.winfo_vrooty()
    return left, top, left + parent.winfo_vrootwidth(), top + parent.winfo_vrootheight()


def _set_alpha(window: tk.Misc, alpha: float) -> bool:
    try:
        window.wm_attributes("-alpha", alpha)
    except (tk.TclError, AttributeError):
        return False
    return True
