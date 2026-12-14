"""Start-up warnings for an out-of-date or already-open synced database (see qms_common.sync_guard)."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from qms_common.sync_guard import InUseMarker, StaleCopy, check_stale, open_elsewhere
from qms_common.gui_helpers import center_window

CONFIRM_WORD = "OPEN"
RETRY, EXIT, OPEN_ANYWAY = "retry", "exit", "open"


def stale_message(database_path: Path, stale: StaleCopy) -> str:
    newer = stale.newer
    who = newer.machine or "another computer"
    lines = [
        f"This computer's copy of {database_path.name} is out of date.",
        "",
        f"Newer work was saved on {who} at {newer.saved_text}.",
    ]
    if stale.current is not None:
        lines.append(f"This copy was last saved on {stale.current.machine or 'a computer'} at {stale.current.saved_text}.")
    else:
        lines.append("This copy has no record of that save yet.")
    lines += [
        "",
        "Google Drive has probably not finished downloading the newer copy. Opening this one now "
        "and saving can overwrite that work. Wait for Drive to finish syncing, then click Retry.",
    ]
    return "\n".join(lines)


def in_use_message(database_path: Path, marker: InUseMarker) -> str:
    who = f"{marker.machine} ({marker.user})" if marker.user else marker.machine
    return (
        f"{database_path.name} is open on {who} since {marker.since_text}, "
        "or Open ERP closed unexpectedly there.\n\n"
        "Working on the same database on two computers at once can overwrite one computer's "
        "work when Google Drive syncs. Close it on the other computer first if you can.\n\n"
        "Open it here anyway?"
    )


class StaleCopyDialog:
    """Retry / Exit / Open Anyway; Open Anyway needs the confirmation word typed."""

    def __init__(self, parent: tk.Misc, database_path: Path, stale: StaleCopy) -> None:
        self.result = EXIT
        window = self.window = tk.Toplevel(parent)
        window.title("Database Copy Is Out of Date")
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", lambda: self._finish(EXIT))
        body = ttk.Frame(window, padding=16)
        body.pack(fill="both", expand=True)
        self.message = ttk.Label(body, text=stale_message(database_path, stale), wraplength=480, justify="left")
        self.message.pack(anchor="w")
        confirm = ttk.Frame(body)
        confirm.pack(anchor="w", fill="x", pady=(14, 0))
        ttk.Label(confirm, text=f"To open this copy anyway, type {CONFIRM_WORD}:").pack(side="left")
        self.confirm_text = tk.StringVar()
        self.confirm_text.trace_add("write", lambda *_args: self._update_open_button())
        ttk.Entry(confirm, textvariable=self.confirm_text, width=10).pack(side="left", padx=(6, 0))
        buttons = ttk.Frame(body)
        buttons.pack(anchor="e", pady=(14, 0))
        self.open_button = ttk.Button(buttons, text="Open Anyway", command=lambda: self._finish(OPEN_ANYWAY), state="disabled")
        self.open_button.pack(side="left")
        ttk.Button(buttons, text="Exit", command=lambda: self._finish(EXIT)).pack(side="left", padx=(8, 0))
        retry = ttk.Button(buttons, text="Retry", command=lambda: self._finish(RETRY))
        retry.pack(side="left", padx=(8, 0))
        retry.focus_set()
        center_window(window, parent)

    def _update_open_button(self) -> None:
        typed = self.confirm_text.get().strip().upper() == CONFIRM_WORD
        self.open_button.configure(state="normal" if typed else "disabled")

    def _finish(self, result: str) -> None:
        if result == OPEN_ANYWAY and self.confirm_text.get().strip().upper() != CONFIRM_WORD:
            return
        self.result = result
        self.window.destroy()

    def show(self) -> str:
        self.window.grab_set()
        self.window.wait_window()
        return self.result


def confirm_safe_to_open(parent: tk.Misc, database_path: Path, *, ask=None) -> tuple[bool, bool]:
    """Run the start-up checks; return (open it, this copy was opened despite being out of date).

    ``ask`` builds the stale-copy dialog and returns its choice (tests replace it).
    """
    ask = ask or (lambda stale: StaleCopyDialog(parent, database_path, stale).show())
    overridden = False
    while (stale := check_stale(database_path)) is not None:
        choice = ask(stale)
        if choice == EXIT:
            return False, False
        if choice == OPEN_ANYWAY:
            overridden = True
            break
    marker = open_elsewhere(database_path)
    if marker is not None and not messagebox.askyesno(
        "Database May Be Open on Another Computer", in_use_message(database_path, marker), icon="warning", parent=parent,
    ):
        return False, overridden
    return True, overridden
