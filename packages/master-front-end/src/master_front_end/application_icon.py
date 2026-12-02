"""Database-specific window icons; installed executable and shortcut icons stay unchanged."""

from __future__ import annotations

import tkinter as tk
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageTk

from qms_common.company_profile import load_company_profile, validate_application_icon
from qms_common.database import DatabaseError

from .diagnostics import logger

DEFAULT_ICON = Path(__file__).resolve().parent / "assets" / "open_erp.ico"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)


def _dialogs(widget: tk.Misc):
    for child in tuple(widget.children.values()):
        if isinstance(child, tk.Toplevel):
            yield child
        yield from _dialogs(child)


def set_window_icon(root: tk.Tk, data: bytes = b"") -> bool:
    """Apply to the root, existing dialogs and future dialogs without writing local icon files."""
    try:
        validate_application_icon(data)
        with Image.open(BytesIO(data) if data else DEFAULT_ICON) as source:
            image = source.convert("RGBA")
            images = [ImageTk.PhotoImage(image.resize((size, size), Image.Resampling.LANCZOS), master=root)
                      for size in ICON_SIZES]
        root.iconphoto(True, *images)
        # Apply explicitly too; Windows may retain a stale class icon during startup.
        for window in (root, *_dialogs(root)):
            window.iconphoto(False, *images)
        setattr(root, "_open_erp_icon_images", images)
    except (OSError, ValueError, tk.TclError) as error:
        logger.warning("Could not apply the application window icon: %s", error)
        return False
    return True


def apply_company_icon(root: tk.Tk) -> None:
    try:
        data = load_company_profile().application_icon
    except (DatabaseError, OSError, RuntimeError, ValueError) as error:
        logger.warning("Could not load the company profile for the window icon; using the default: %s", error)
        data = b""
    if not set_window_icon(root, data) and data:
        set_window_icon(root)
