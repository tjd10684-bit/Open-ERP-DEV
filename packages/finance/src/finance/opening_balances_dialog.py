"""Preview and confirm verified general-ledger opening balances."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.gui_helpers import center_window

from .ledger_page import _format_cents, _parse_cents
from .ledger_store import LocalLedgerStore
from .opening_balances import OPENING_DATE


class OpeningBalancesDialog:
    def __init__(self, parent, *, actor: str = "", on_posted=None, store=None):
        self.parent = parent
        self.on_posted = on_posted
        self.preview = None
        self.store = store if store is not None else LocalLedgerStore()
        self.accounts = self.store.opening_balance_accounts()
        self.confirmed = self.store.confirmed_opening_balances()
        self.amount_vars = {row["id"]: tk.StringVar() for row in self.accounts}
        self.amount_entries = []

        self.window = tk.Toplevel(parent)
        self.window.title("Verified Opening Balances")
        self.window.transient(parent.winfo_toplevel())
        self.window.geometry("920x620")
        self.window.minsize(760, 480)
        self.window.grab_set()

        ttk.Label(
            self.window,
            text=f"Enter verified balances as of {OPENING_DATE}.",
            font=("", 11, "bold"),
        ).pack(anchor="w", padx=12, pady=(12, 4))
        ttk.Label(
            self.window,
            text="Enter positive normal balances only. Leave unknown amounts blank; enter 0.00 only "
                 "when records confirm the account was zero. The balancing amount goes to Opening "
                 "balance equity and is shown in the preview.",
            wraplength=880,
        ).pack(anchor="w", padx=12, pady=(0, 8))

        self._build_account_rows()
        self.preview_tree = ttk.Treeview(
            self.window,
            columns=("account", "balance", "debit", "credit", "status"),
            show="headings",
            height=9,
        )
        for key, heading, width, anchor in (
            ("account", "Account", 360, "w"),
            ("balance", "Entered Balance", 150, "e"),
            ("debit", "Debit", 130, "e"),
            ("credit", "Credit", 130, "e"),
            ("status", "State", 180, "w"),
        ):
            self.preview_tree.heading(key, text=heading)
            self.preview_tree.column(key, width=width, minwidth=80, anchor=anchor)
        self.preview_tree.pack(fill="both", expand=True, padx=12, pady=(4, 4))

        self.summary_var = tk.StringVar(value="Preview balances before confirming.")
        ttk.Label(
            self.window, textvariable=self.summary_var, wraplength=880, style="Hint.TLabel",
        ).pack(anchor="w", padx=12, pady=(0, 6))

        confirmation = ttk.Frame(self.window, padding=(12, 0, 12, 8))
        confirmation.pack(fill="x")
        ttk.Label(confirmation, text="Confirmed by (owner/accountant):").pack(side="left")
        self.actor_var = tk.StringVar(value=actor)
        self.actor_entry = ttk.Entry(confirmation, textvariable=self.actor_var, width=28)
        self.actor_entry.pack(side="left", padx=6)
        self.authorized_var = tk.BooleanVar(value=False)
        self.authorized_check = ttk.Checkbutton(
            confirmation,
            text="I am authorized and verified these amounts against source records.",
            variable=self.authorized_var,
            command=self._update_confirm_state,
        )
        self.authorized_check.pack(side="left", padx=6)

        buttons = ttk.Frame(self.window, padding=(12, 0, 12, 12))
        buttons.pack(fill="x")
        self.confirm_button = ttk.Button(
            buttons, text="Confirm & Post Opening Entry", command=self._confirm, state="disabled",
        )
        self.confirm_button.pack(side="right", padx=(6, 0))
        self.preview_button = ttk.Button(buttons, text="Preview", command=self._preview)
        self.preview_button.pack(side="right")
        ttk.Button(buttons, text="Close", command=self.window.destroy).pack(side="left")

        self.actor_var.trace_add("write", lambda *_args: self._update_confirm_state())
        if self.confirmed:
            self._show_confirmed()
        else:
            for variable in self.amount_vars.values():
                variable.trace_add("write", lambda *_args: self._invalidate_preview())
        center_window(self.window, parent.winfo_toplevel())

    def _build_account_rows(self) -> None:
        outer = ttk.Frame(self.window)
        self.account_outer = outer
        outer.pack(fill="x", expand=False, padx=12, pady=(0, 6))
        canvas = tk.Canvas(outer, height=160, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        rows = ttk.Frame(canvas)
        rows.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=rows, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(
            canvas.find_withtag("all")[0], width=event.width,
        ))

        for column, heading in enumerate(("Account", "Type", "Normal Balance", "Opening Balance")):
            ttk.Label(rows, text=heading, font=("", 9, "bold")).grid(
                row=0, column=column, sticky="w", padx=4, pady=3,
            )
        self.add_account_button = ttk.Button(
            rows, text="Add Account...", command=self._add_account,
        )
        self.add_account_button.grid(row=0, column=4, padx=8, pady=3)
        for index, account in enumerate(self.accounts, start=1):
            ttk.Label(
                rows, text=f"{account['account_number']} - {account['name']}",
            ).grid(row=index, column=0, sticky="w", padx=4, pady=2)
            ttk.Label(rows, text=account["account_type"]).grid(
                row=index, column=1, sticky="w", padx=4, pady=2,
            )
            ttk.Label(rows, text=account["normal_balance"]).grid(
                row=index, column=2, sticky="w", padx=4, pady=2,
            )
            entry = ttk.Entry(rows, textvariable=self.amount_vars[account["id"]], width=18)
            entry.grid(
                row=index, column=3, sticky="w", padx=4, pady=2,
            )
            self.amount_entries.append(entry)
        rows.columnconfigure(0, weight=1)

    def _show_confirmed(self) -> None:
        values = {row["account_id"]: row for row in self.confirmed}
        for account in self.accounts:
            record = values.get(account["id"])
            if record:
                self.amount_vars[account["id"]].set(_format_cents(record["balance_cents"]))
        for entry in self.amount_entries:
            entry.configure(state="disabled")
        self.actor_entry.configure(state="disabled")
        self.authorized_check.configure(state="disabled")
        self.add_account_button.configure(state="disabled")
        self.preview_button.configure(state="disabled")
        self.authorized_var.set(False)
        unknown = []
        for account in self.accounts:
            record = values.get(account["id"])
            if record:
                status = "Confirmed"
                balance = _format_cents(record["balance_cents"])
            else:
                status = "Unknown - not entered"
                balance = "Unknown"
                unknown.append(account["name"])
            self.preview_tree.insert("", "end", values=(
                f"{account['account_number']} - {account['name']}", balance, "", "", status,
            ))
        self.summary_var.set(
            f"Opening balances were confirmed by {self.confirmed[0]['confirmed_by']} on "
            f"{self.confirmed[0]['confirmed_at'][:10]}."
            + (
                " Still unknown: " + ", ".join(unknown) + "."
                if unknown else ""
            )
            + " Corrections require a reversing or adjusting journal."
        )
        self.confirm_button.configure(state="disabled", text="Already Confirmed")

    def _add_account(self) -> None:
        window = tk.Toplevel(self.window)
        window.title("Add Opening Balance Account")
        window.transient(self.window)
        window.resizable(False, False)
        window.grab_set()
        fields = ttk.Frame(window, padding=12)
        fields.pack(fill="x")
        name_var = tk.StringVar()
        type_var = tk.StringVar(value="Asset")
        ttk.Label(fields, text="Account name").grid(row=0, column=0, sticky="w")
        ttk.Entry(fields, textvariable=name_var, width=34).grid(row=0, column=1, padx=6, pady=4)
        ttk.Label(fields, text="Type").grid(row=1, column=0, sticky="w")
        ttk.Combobox(
            fields, textvariable=type_var, values=("Asset", "Liability"), state="readonly", width=31,
        ).grid(row=1, column=1, padx=6, pady=4)
        buttons = ttk.Frame(window, padding=(12, 0, 12, 12))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side="right", padx=4)

        def save() -> None:
            try:
                identity = self.store.add_opening_balance_account(name_var.get(), type_var.get())
            except (ValueError, DatabaseError) as error:
                messagebox.showerror("Add Account Failed", str(error), parent=window)
                return
            window.destroy()
            self._invalidate_preview()
            self.accounts = self.store.opening_balance_accounts()
            self.amount_vars[identity] = tk.StringVar()
            self.amount_vars[identity].trace_add("write", lambda *_args: self._invalidate_preview())
            self.account_outer.destroy()
            self._build_account_rows()
            self.summary_var.set("Account added. Preview balances again before confirming.")

        ttk.Button(buttons, text="Add", command=save).pack(side="right")
        center_window(window, self.window)

    def _read_balances(self) -> dict[str, int]:
        balances = {}
        for account_id, variable in self.amount_vars.items():
            value = variable.get().strip()
            if value:
                balances[account_id] = _parse_cents(value)
        return balances

    def _preview(self) -> None:
        try:
            balances = self._read_balances()
            self.preview = self.store.preview_opening_balances(balances)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Opening Balance Preview Failed", str(error), parent=self.window)
            return

        self.preview_tree.delete(*self.preview_tree.get_children())
        entered = {row["id"]: row for row in self.preview.rows}
        posted_lines = {}
        for line in self.preview.lines:
            posted_lines[line.account_id] = line
        for account in self.accounts:
            line = posted_lines.get(account["id"])
            row = entered.get(account["id"])
            if row is None:
                balance, debit, credit, state = "Unknown", "", "", "Not entered"
            elif row["balance_cents"] == 0:
                balance, debit, credit, state = "$0.00", "", "", "Verified zero"
            else:
                balance = _format_cents(row["balance_cents"])
                debit = _format_cents(line.debit_cents) if line and line.debit_cents else ""
                credit = _format_cents(line.credit_cents) if line and line.credit_cents else ""
                state = "Opening journal line"
            self.preview_tree.insert("", "end", values=(
                f"{account['account_number']} - {account['name']}", balance, debit, credit, state,
            ))
        for line in self.preview.lines:
            if line.account_id in {account["id"] for account in self.accounts}:
                continue
            self.preview_tree.insert("", "end", values=(
                "Opening balance equity", "Balancing amount",
                _format_cents(line.debit_cents) if line.debit_cents else "",
                _format_cents(line.credit_cents) if line.credit_cents else "",
                "Equity offset",
            ))
        self.summary_var.set(
            f"Debits {_format_cents(self.preview.debits_cents)}  |  "
            f"Credits {_format_cents(self.preview.credits_cents)}  |  "
            f"{len(balances)} account(s) entered for review; nothing is saved until you confirm. Unentered balances remain unknown."
        )
        self.confirm_button.configure(
            text="Confirm Balances (No Entry)" if not self.preview.lines
            else "Confirm & Post Opening Entry",
        )
        self._update_confirm_state()

    def _invalidate_preview(self) -> None:
        if self.preview is None:
            return
        self.preview = None
        self.confirm_button.configure(state="disabled")
        self.summary_var.set("Balances changed; preview them again before confirming.")

    def _update_confirm_state(self) -> None:
        state = "normal" if (
            self.preview is not None and self.actor_var.get().strip() and self.authorized_var.get()
        ) else "disabled"
        self.confirm_button.configure(state=state)

    def _confirm(self) -> None:
        if self.preview is None or not self.authorized_var.get():
            return
        entry_text = (
            "A balanced opening journal entry will be posted."
            if self.preview.lines else "All entered amounts are zero; confirmations will be recorded without a journal entry."
        )
        if not messagebox.askyesno(
            "Confirm Opening Balances",
            f"Confirm the balances as of {OPENING_DATE}?\n\n{entry_text}\n\n"
            "Unknown accounts will remain unrecorded and will not be treated as zero.",
            parent=self.window,
        ):
            return
        try:
            entry_id = self.store.confirm_opening_balances(
                self._read_balances(), self.actor_var.get(), self.preview.signature,
            )
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Opening Balance Confirmation Failed", str(error), parent=self.window)
            self._invalidate_preview()
            return
        messagebox.showinfo(
            "Opening Balances Confirmed",
            "Balances were recorded. "
            + (f"Journal entry {entry_id} was posted." if entry_id else "All confirmed amounts were zero; no entry was needed."),
            parent=self.window,
        )
        self.window.destroy()
        if self.on_posted:
            self.on_posted()
