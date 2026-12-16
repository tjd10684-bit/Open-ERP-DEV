"""Finance accounting-period close controls and audit history."""

from __future__ import annotations

import calendar
from datetime import date
from getpass import getuser
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from qms_common.database import DatabaseError
from qms_common.gui_helpers import center_window

from .ledger_store import LocalLedgerStore
from .period_close import period_lock_token

MONTHS = tuple(calendar.month_name[1:])


class PeriodCloseDialog:
    def __init__(self, parent, *, actor: str, can_reopen: bool, store=None) -> None:
        self.store = store if store is not None else LocalLedgerStore()
        self.parent = parent
        self.actor = actor or getuser()
        self.can_reopen = can_reopen
        self.window = tk.Toplevel(parent)
        self.window.title("Accounting Period Close")
        self.window.geometry("760x520")
        self.window.transient(parent.winfo_toplevel())
        self.year_var = tk.StringVar()
        self.month_var = tk.StringVar()
        today = date.today()
        default = date(today.year - 1, 12, 1) if today.month == 1 else date(today.year, today.month - 1, 1)
        self.year_var.set(str(default.year))
        self.month_var.set(MONTHS[default.month - 1])

        selectors = ttk.Frame(self.window, padding=10)
        selectors.pack(fill="x")
        ttk.Label(selectors, text="Month").pack(side="left")
        ttk.Combobox(
            selectors, textvariable=self.month_var, values=MONTHS, state="readonly", width=14,
        ).pack(side="left", padx=5)
        ttk.Label(selectors, text="Year").pack(side="left", padx=(8, 0))
        ttk.Entry(selectors, textvariable=self.year_var, width=8).pack(side="left", padx=5)
        ttk.Button(selectors, text="Check Readiness", command=self.refresh).pack(side="left", padx=8)
        self.close_button = ttk.Button(selectors, text="Close Period", command=self.close, state="disabled")
        self.close_button.pack(side="left", padx=3)
        self.reopen_button = ttk.Button(
            selectors, text="Reopen Period...", command=self.reopen, state="disabled",
        )
        self.reopen_button.pack(side="left", padx=3)
        self.status_var = tk.StringVar(value="Check a completed month before closing it.")
        ttk.Label(self.window, textvariable=self.status_var, padding=(10, 0), wraplength=720).pack(fill="x")
        self.details = tk.Text(self.window, height=20, wrap="word", state="disabled")
        self.details.pack(fill="both", expand=True, padx=10, pady=10)
        center_window(self.window, parent.winfo_toplevel())

    def _selection(self) -> tuple[int, int]:
        try:
            year = int(self.year_var.get().strip())
            month = MONTHS.index(self.month_var.get()) + 1
        except (ValueError, TypeError) as error:
            raise ValueError("Choose a valid month and four-digit year.") from error
        if not 1 <= year <= 9999:
            raise ValueError("Choose a valid four-digit year.")
        return year, month

    def _show(self, lines: list[str]) -> None:
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", "\n".join(lines))
        self.details.configure(state="disabled")

    def refresh(self) -> None:
        try:
            year, month = self._selection()
            readiness = self.store.period_close_readiness(year, month)
        except (ValueError, DatabaseError) as error:
            self.status_var.set("Unable to check period readiness.")
            self.close_button.configure(state="disabled")
            self.reopen_button.configure(state="disabled")
            self._show([str(error)])
            return
        closed = readiness["closed"]
        if closed:
            self.status_var.set(
                f"{readiness['starts'][:7]} is CLOSED since {closed['closed_at']} by {closed['closed_by']}."
            )
            self.close_button.configure(state="disabled")
            self.reopen_button.configure(state="normal" if self.can_reopen else "disabled")
            lines = ["This month is locked. Reopening requires administrator permission and a reason."]
        elif readiness["ready"]:
            self.status_var.set(f"{readiness['starts'][:7]} is ready to close.")
            self.close_button.configure(state="normal")
            self.reopen_button.configure(state="disabled")
            lines = ["Readiness checks passed:", "- Complete verified bank-statement coverage",
                     "- Current statement reviews with zero balance differences",
                     "- No open reconciliation exceptions",
                     "- No pending cash-basis postings or posting review items"]
        else:
            self.status_var.set(f"{readiness['starts'][:7]} is not ready to close.")
            self.close_button.configure(state="disabled")
            self.reopen_button.configure(state="disabled")
            lines = ["Resolve these items before closing:", *[f"- {item}" for item in readiness["blockers"]]]
        if readiness["events"]:
            lines.extend(["", "Audit history:"])
            lines.extend(
                f"{event['recorded_at']} - {event['action']} by {event['actor']}"
                + (f": {event['reason']}" if event["reason"] else "")
                for event in readiness["events"]
            )
        self._show(lines)
        self.readiness = readiness

    def close(self) -> None:
        if not getattr(self, "readiness", None) or not self.readiness["ready"]:
            self.refresh()
            return
        starts = self.readiness["starts"]
        if not messagebox.askyesno(
            "Close Accounting Period",
            f"Close {starts[:7]}? New postings and reconciliation changes dated in this month "
            "will be blocked.",
            parent=self.window,
        ):
            return
        try:
            year, month = self._selection()
            self.store.close_period(year, month, self.actor, expected_snapshot=self.readiness["snapshot_hash"])
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Period Close Failed", str(error), parent=self.window)
        self.refresh()

    def reopen(self) -> None:
        readiness = getattr(self, "readiness", None)
        if not self.can_reopen or not readiness or not readiness["closed"]:
            self.refresh()
            return
        reason = simpledialog.askstring(
            "Reopen Accounting Period", "Reason for reopening this period:", parent=self.window,
        )
        if reason is None:
            return
        if not messagebox.askyesno(
            "Confirm Reopen",
            f"Reopen {readiness['starts'][:7]}? This will allow changes to its accounting records.",
            parent=self.window,
        ):
            return
        try:
            self.store.reopen_period(
                readiness["starts"], self.actor, reason, period_lock_token(readiness["closed"]),
            )
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Period Reopen Failed", str(error), parent=self.window)
        self.refresh()


def show_period_close(parent, *, actor: str, can_reopen: bool, store=None) -> PeriodCloseDialog:
    dialog = PeriodCloseDialog(parent, actor=actor, can_reopen=can_reopen, store=store)
    dialog.refresh()
    return dialog
