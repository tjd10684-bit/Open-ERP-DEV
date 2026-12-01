"""Shared text help and the suite's bundled guided tour."""

from pathlib import Path
import tkinter as tk
from tkinter import messagebox
import webbrowser

from qms_common.user_guide import show_user_guide as show_user_guide

from .diagnostics import logger


TOUR_PATH = Path(__file__).resolve().parent / "assets" / "guided-tour.html"


def open_guided_tour(parent: tk.Misc) -> bool:
    """Open the bundled HTML tour (screenshots with described buttons) in the default browser."""
    try:
        if not TOUR_PATH.is_file():
            raise OSError(f"{TOUR_PATH} is missing.")
        if not webbrowser.open(TOUR_PATH.as_uri()):
            raise OSError("No web browser could be started.")
    except OSError as error:
        logger.error("Could not open guided tour: %s", error)
        messagebox.showerror("Guided Tour", f"Could not open the guided tour:\n{error}", parent=parent)
        return False
    return True
