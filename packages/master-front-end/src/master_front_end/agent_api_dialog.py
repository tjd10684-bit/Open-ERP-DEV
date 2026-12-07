"""Small non-modal window for copying the local Agent API pairing details."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from master_schedule.agent_api import AgentApiServer


def show_agent_api_dialog(
    parent: tk.Misc,
    server: AgentApiServer,
    on_stop,
) -> None:
    window = tk.Toplevel(parent)
    window.title("Open ERP Agent API")
    window.resizable(False, False)
    window.transient(parent)
    frame = ttk.Frame(window, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(
        frame,
        text=f"Assistant access to {server.database_name}",
        font=("", 11, "bold"),
    ).grid(row=0, column=0, columnspan=2, sticky="w")
    ttk.Label(
        frame,
        text="Only share these details with the assistant you intend to pair. "
             "The API stops when Open ERP closes; the paired session expires after 30 minutes idle.",
        wraplength=440,
        justify="left",
    ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 12))

    def add_copy_row(row: int, label: str, value: str, button: str) -> None:
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=3)
        entry = ttk.Entry(frame, width=38)
        entry.insert(0, value)
        entry.configure(state="readonly")
        entry.grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=3)

        def copy() -> None:
            window.clipboard_clear()
            window.clipboard_append(value)
            window.update_idletasks()

        ttk.Button(frame, text=button, command=copy).grid(row=row + 1, column=1, sticky="e")

    add_copy_row(2, "Endpoint", f"http://127.0.0.1:{server.port}", "Copy endpoint")
    if server.pairing_available:
        add_copy_row(4, "One-time code", server.pairing_code, "Copy code")
    else:
        ttk.Label(
            frame,
            text="The pairing code was used, expired or locked after failed attempts. "
                 "Stop and restart the API to pair another client.",
            wraplength=440,
            justify="left",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))

    buttons = ttk.Frame(frame)
    buttons.grid(row=6, column=0, columnspan=2, sticky="e", pady=(14, 0))

    def stop() -> None:
        server.stop()
        on_stop()
        window.destroy()

    ttk.Button(buttons, text="Stop Agent API", command=stop).pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="Close", command=window.destroy).pack(side="left")
