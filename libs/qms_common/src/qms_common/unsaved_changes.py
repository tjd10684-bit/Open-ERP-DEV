"""The one Yes / No / Cancel question every builder asks before replacing unsaved work."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox


def confirm_unsaved_changes(
    parent: tk.Misc,
    title: str,
    subject: str,
    save: Callable[[], object],
    is_saved: Callable[[], bool],
) -> bool:
    """Ask what to do with unsaved changes; True means the caller may replace the screen.

    Yes saves first (``save`` reports its own problems), No continues without saving, and
    Cancel returns to the screen. If a Yes save did not go through, for example because a
    required field is missing, the user stays on the screen with their work intact.
    ``is_saved`` says whether nothing is left unsaved. Call this only when there is unsaved work.
    """
    answer = messagebox.askyesnocancel(
        title,
        f"Save the changes to this {subject} first?\n\n"
        "Yes: save it, then continue.\n"
        "No: continue without saving. The changes are discarded.\n"
        f"Cancel: go back to the {subject}.",
        parent=parent,
    )
    if answer is None:
        return False
    if not answer:
        return True
    save()
    return bool(is_saved())
