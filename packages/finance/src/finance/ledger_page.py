"""Finance's general-ledger reports and reviewed source-posting workflow."""

from __future__ import annotations

import tkinter as tk
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from ledger.persistence import JournalLine, JournalStore, ensure_schema as ensure_ledger_schema
from ledger.persistence import ensure_source_mappings
from ledger.reporting import balance_sheet, cash_flow, general_ledger, income_statement, trial_balance
from qms_common.database import DatabaseError, get_database_path, open_connection
from qms_common.folder_actions import finance_export_folder
from qms_common.gui_helpers import center_window

from .ledger_pdf import export_ledger_pdf
from .ledger_sync import PostingPreview, post_cash_postings, preview_cash_postings
from .payables import accounts_payable
from .period_close_dialog import show_period_close

REPORTS = ("Trial Balance", "Profit & Loss", "Balance Sheet", "Cash Flow", "Accounts Payable", "General Ledger")


class LedgerPage(ttk.Frame):
    def __init__(self, parent, *, period_actor: str = "", can_reopen_periods: bool = True):
        super().__init__(parent, padding=12)
        self.period_actor = period_actor
        self.can_reopen_periods = can_reopen_periods
        self._account_ids: dict[str, str] = {}
        self._rows: list[list[str]] = []
        self._headers: tuple[str, ...] = ()
        self._report_title = ""
        self._build_ui()

    def _build_ui(self) -> None:
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=(0, 8))
        self.database_var = tk.StringVar()
        ttk.Label(controls, textvariable=self.database_var, style="Hint.TLabel").pack(
            side="left", padx=(0, 12)
        )
        ttk.Label(controls, text="Report").pack(side="left")
        self.report_var = tk.StringVar(value=REPORTS[0])
        report_combo = ttk.Combobox(
            controls, textvariable=self.report_var, values=REPORTS, state="readonly", width=16,
        )
        report_combo.pack(side="left", padx=5)
        report_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        ttk.Label(controls, text="Account").pack(side="left")
        self.account_var = tk.StringVar()
        self.account_combo = ttk.Combobox(
            controls, textvariable=self.account_var, state="readonly", width=28,
        )
        self.account_combo.pack(side="left", padx=5)
        self.account_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        ttk.Label(controls, text="From").pack(side="left")
        self.start_var = tk.StringVar(value="2026-01-01")
        ttk.Entry(controls, textvariable=self.start_var, width=11).pack(side="left", padx=4)
        ttk.Label(controls, text="Through").pack(side="left")
        self.end_var = tk.StringVar(value=date.today().isoformat())
        ttk.Entry(controls, textvariable=self.end_var, width=11).pack(side="left", padx=4)
        ttk.Button(controls, text="Refresh", command=self.refresh).pack(side="left", padx=4)
        actions = ttk.Frame(self)
        actions.pack(fill="x", pady=(0, 8))
        ttk.Button(actions, text="Preview Cash Postings...", command=self.preview_postings).pack(
            side="left", padx=4
        )
        ttk.Button(actions, text="Manual Journal...", command=self.manual_journal).pack(side="left", padx=4)
        ttk.Button(actions, text="Period Close...", command=self.period_close).pack(side="left", padx=4)
        ttk.Button(actions, text="Opening Balances...", command=self.opening_balances).pack(
            side="left", padx=4
        )
        self.reverse_button = ttk.Button(
            actions, text="Reverse Selected Entry...", command=self.reverse_selected_entry,
            state="disabled",
        )
        self.reverse_button.pack(side="left", padx=4)
        ttk.Button(actions, text="Export PDF...", command=self.export_pdf).pack(side="left", padx=4)

        self.note_var = tk.StringVar(
            value="Cash-basis source postings. Unverified receipts use a clearing account; "
                  "unmatched items remain in review. This is not tax approval."
        )
        ttk.Label(self, textvariable=self.note_var, style="Hint.TLabel", wraplength=1000).pack(
            fill="x", pady=(0, 8)
        )
        self.summary_var = tk.StringVar()
        ttk.Label(self, textvariable=self.summary_var, font=("", 10, "bold")).pack(
            anchor="w", pady=(0, 5)
        )
        table_frame = ttk.Frame(self)
        table_frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table_frame, show="headings", height=16)
        yscroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        xscroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

    def period_close(self) -> None:
        show_period_close(
            self, actor=self.period_actor, can_reopen=self.can_reopen_periods,
        )

    def opening_balances(self) -> None:
        from .opening_balances_dialog import OpeningBalancesDialog

        try:
            OpeningBalancesDialog(self, actor=self.period_actor, on_posted=self.refresh)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Opening Balances Failed", str(error), parent=self)

    def refresh(self) -> bool:
        try:
            start, end = self.start_var.get().strip(), self.end_var.get().strip()
            if date.fromisoformat(start).isoformat() != start or date.fromisoformat(end).isoformat() != end:
                raise ValueError("Choose dates in YYYY-MM-DD format.")
            if start > end:
                raise ValueError("Choose a valid date range in YYYY-MM-DD format.")
            self.database_var.set(f"Database: {Path(get_database_path()).name}")
            with open_connection() as connection:
                ensure_ledger_schema(connection)
                ensure_source_mappings(connection)
                connection.commit()
                unknown_openings = [
                    row["name"] for row in connection.execute(
                        """SELECT a.name FROM gl_accounts a
                           LEFT JOIN gl_opening_balance_records r
                             ON r.account_id=a.id AND r.starts='2026-01-01'
                           WHERE a.active=1 AND a.is_group=0
                             AND a.account_type IN ('Asset','Liability') AND r.account_id IS NULL
                           ORDER BY a.account_number,a.id"""
                    )
                ]
                if unknown_openings:
                    self.note_var.set(
                        "Cash-basis source postings. Unverified receipts use a clearing account; "
                        "unmatched or stale items remain in review. Opening balances are unverified for "
                        + ", ".join(unknown_openings)
                        + ". Ledger reports omit those unknown starting amounts, so balances are incomplete. "
                        "This is not tax approval."
                    )
                else:
                    self.note_var.set(
                        "Cash-basis source postings. Unverified receipts use a clearing account; "
                        "unmatched or stale items remain in review. Opening balances were confirmed "
                        "for all active Asset and Liability accounts. "
                        "This is not tax approval."
                    )
                self._refresh_accounts(connection)
                report = self.report_var.get()
                if report == "Trial Balance":
                    rows = trial_balance(connection, end)
                    self._report_title = f"Trial Balance through {end}"
                    self._set_account_columns()
                    self._rows = [[
                        str(row["account_number"]), row["name"], row["account_type"],
                        _format_cents(row["debits_cents"]), _format_cents(row["credits_cents"]),
                        _format_cents(row["balance_cents"]),
                    ] for row in rows]
                    self.summary_var.set(
                        f"Debits {_format_cents(sum(r['debits_cents'] for r in rows))}  |  "
                        f"Credits {_format_cents(sum(r['credits_cents'] for r in rows))}"
                    )
                elif report == "Profit & Loss":
                    rows = income_statement(connection, start, end)
                    self._report_title = f"Cash-Basis Profit & Loss: {start} through {end}"
                    self._set_account_columns()
                    self._rows = [[
                        str(row["account_number"]), row["name"], row["account_type"],
                        _format_cents(row["debits_cents"]), _format_cents(row["credits_cents"]),
                        _format_cents(row["balance_cents"]),
                    ] for row in rows]
                    revenue = sum(r["balance_cents"] for r in rows if r["account_type"] == "Income")
                    expenses = sum(r["balance_cents"] for r in rows if r["account_type"] == "Expense")
                    self.summary_var.set(
                        f"Income {_format_cents(revenue)}  |  Expenses {_format_cents(expenses)}  |  "
                        f"Net {_format_cents(revenue - expenses)}"
                    )
                elif report == "Balance Sheet":
                    rows = balance_sheet(connection, end)
                    self._report_title = f"Balance Sheet through {end}"
                    self._set_account_columns()
                    self._rows = [[
                        str(row["account_number"]), row["name"], row["account_type"],
                        _format_cents(row["debits_cents"]), _format_cents(row["credits_cents"]),
                        _format_cents(row["balance_cents"]),
                    ] for row in rows]
                    assets = sum(r["balance_cents"] for r in rows if r["account_type"] == "Asset")
                    liabilities = sum(r["balance_cents"] for r in rows if r["account_type"] == "Liability")
                    equity = sum(r["balance_cents"] for r in rows if r["account_type"] == "Equity")
                    self.summary_var.set(
                        f"Assets {_format_cents(assets)}  |  Liabilities {_format_cents(liabilities)}  |  "
                        f"Equity {_format_cents(equity)}"
                    )
                elif report == "Cash Flow":
                    rows = cash_flow(connection, start, end)
                    self._report_title = f"Cash Flow: {start} through {end}"
                    self._configure_columns(("Activity", "Account", "Net Cash Flow"), (210, 360, 150))
                    self.tree.column("2", anchor="e")
                    self._rows = [[
                        row["activity"], row["account"], _format_cents(row["amount_cents"]),
                    ] for row in rows]
                    totals = {}
                    for row in rows:
                        totals[row["activity"]] = totals.get(row["activity"], 0) + row["amount_cents"]
                    self.summary_var.set(
                        "  |  ".join(
                            f"{activity.removesuffix(' Activities').removesuffix(' Cash Activity')} "
                            f"{_format_cents(totals.get(activity, 0))}"
                            for activity in (
                                "Operating Activities", "Investing Activities", "Financing Activities",
                                "Unclassified Cash Activity",
                            )
                        )
                        + f"  |  Net change {_format_cents(sum(totals.values()))}"
                    )
                elif report == "Accounts Payable":
                    rows = accounts_payable(connection, end)
                    self._report_title = f"Accounts Payable Aging as of {end}"
                    self._configure_columns(
                        ("Supplier", "Bill Ref", "Bill Date", "Due Date", "Total", "Paid", "Balance", "Aging"),
                        (190, 130, 100, 100, 120, 120, 120, 160),
                    )
                    self.tree.column("7", anchor="w")
                    self._rows = [[
                        row["supplier"], row["reference"], row["bill_date"],
                        row["due_date"] or "No due date",
                        _format_cents(int(row["total"] * 100)),
                        _format_cents(int(row["paid"] * 100)),
                        _format_cents(int(row["balance"] * 100)), row["aging"],
                    ] for row in rows]
                    aging_totals = {}
                    for row in rows:
                        aging_totals[row["aging"]] = aging_totals.get(row["aging"], 0) + int(
                            row["balance"] * 100
                        )
                    total_due = sum(aging_totals.values())
                    self.summary_var.set(
                        f"Open balance {_format_cents(total_due)}  |  "
                        + "  |  ".join(
                            f"{aging} {_format_cents(aging_totals.get(aging, 0))}"
                            for aging in (
                                "Current", "1-30 days", "31-60 days", "61-90 days", "Over 90 days",
                                "No due date", "Payment match needs review",
                            )
                        )
                    )
                elif report == "General Ledger":
                    account_id = self._account_ids.get(self.account_var.get())
                    if not account_id:
                        raise ValueError("Choose an account for the General Ledger report.")
                    rows = general_ledger(connection, account_id, start, end)
                    account_name = self.account_var.get()
                    self._report_title = f"General Ledger: {account_name}, {start} through {end}"
                    self._set_detail_columns()
                    self._rows = [[
                        row["entry_date"], row["entry_id"], row["description"] or row["memo"],
                        _format_cents(row["debit_cents"]), _format_cents(row["credit_cents"]),
                        _format_cents(row["running_balance_cents"]),
                    ] for row in rows]
                    ending = rows[-1]["running_balance_cents"] if rows else 0
                    self.summary_var.set(f"Ending balance for selected period: {_format_cents(ending)}")
                else:
                    raise ValueError("Choose a valid ledger report.")
                self.reverse_button.configure(
                    state="normal" if report == "General Ledger" else "disabled"
                )
                self._render_rows()
            return True
        except (ValueError, DatabaseError) as error:
            self.summary_var.set("")
            messagebox.showerror("Ledger Report Failed", str(error), parent=self)
            return False

    def _refresh_accounts(self, connection) -> None:
        accounts = connection.execute(
            "SELECT id,account_number,name FROM gl_accounts WHERE active=1 AND is_group=0 "
            "ORDER BY account_number"
        ).fetchall()
        selected_id = self._account_ids.get(self.account_var.get())
        self._account_ids = {
            f"{row['account_number']} - {row['name']}": row["id"] for row in accounts
        }
        values = tuple(self._account_ids)
        self.account_combo.configure(
            values=values, state="readonly" if self.report_var.get() == "General Ledger" else "disabled"
        )
        if selected_id and selected_id in self._account_ids.values():
            self.account_var.set(next(name for name, identity in self._account_ids.items() if identity == selected_id))
        elif values:
            self.account_var.set(values[0])

    def _set_account_columns(self) -> None:
        self._configure_columns(("Account #", "Account", "Type", "Debits", "Credits", "Balance"),
                                (90, 260, 100, 130, 130, 130))

    def _set_detail_columns(self) -> None:
        self._configure_columns(("Date", "Entry ID", "Memo / Detail", "Debit", "Credit", "Running Balance"),
                                (100, 220, 320, 130, 130, 150))

    def _configure_columns(self, headers: tuple[str, ...], widths: tuple[int, ...]) -> None:
        self._headers = headers
        self.tree.configure(columns=tuple(str(index) for index in range(len(headers))))
        for index, (header, width) in enumerate(zip(headers, widths)):
            self.tree.heading(str(index), text=header)
            self.tree.column(str(index), width=width, minwidth=60, anchor="w" if index < 3 else "e")

    def _render_rows(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for row in self._rows:
            self.tree.insert("", "end", values=row)

    def manual_journal(self) -> None:
        try:
            accounts = [
                row for row in JournalStore.accounts()
                if row["active"] and not row["is_group"]
            ]
        except DatabaseError as error:
            messagebox.showerror("Manual Journal Failed", str(error), parent=self)
            return
        choices = {
            f"{row['account_number']} - {row['name']}": row["id"] for row in accounts
        }
        window = tk.Toplevel(self)
        window.title("Create Manual Journal Entry")
        window.transient(self.winfo_toplevel())
        window.resizable(True, False)
        window.grab_set()
        fields = ttk.Frame(window, padding=12)
        fields.pack(fill="x")
        date_var = tk.StringVar(value=date.today().isoformat())
        memo_var = tk.StringVar()
        ttk.Label(fields, text="Date").grid(row=0, column=0, sticky="w")
        ttk.Entry(fields, textvariable=date_var, width=14).grid(row=0, column=1, padx=(5, 14))
        ttk.Label(fields, text="Memo").grid(row=0, column=2, sticky="w")
        ttk.Entry(fields, textvariable=memo_var, width=50).grid(row=0, column=3, sticky="ew")
        fields.columnconfigure(3, weight=1)

        lines_frame = ttk.Frame(window, padding=(12, 0, 12, 8))
        lines_frame.pack(fill="x")
        for column, heading in enumerate(("Account", "Debit", "Credit", "Description")):
            ttk.Label(lines_frame, text=heading).grid(row=0, column=column, sticky="w", padx=3)
        line_rows: list[tuple[tk.StringVar, tk.StringVar, tk.StringVar, tk.StringVar]] = []

        def add_line() -> None:
            row = len(line_rows) + 1
            account, debit, credit, description = (
                tk.StringVar(), tk.StringVar(), tk.StringVar(), tk.StringVar()
            )
            line_rows.append((account, debit, credit, description))
            ttk.Combobox(
                lines_frame, textvariable=account, values=tuple(choices), state="readonly", width=34,
            ).grid(row=row, column=0, padx=3, pady=2, sticky="ew")
            ttk.Entry(lines_frame, textvariable=debit, width=14).grid(row=row, column=1, padx=3, pady=2)
            ttk.Entry(lines_frame, textvariable=credit, width=14).grid(row=row, column=2, padx=3, pady=2)
            ttk.Entry(lines_frame, textvariable=description, width=36).grid(
                row=row, column=3, padx=3, pady=2, sticky="ew"
            )

        add_line()
        add_line()
        footer = ttk.Frame(window, padding=12)
        footer.pack(fill="x")
        ttk.Button(footer, text="Add Line", command=add_line).pack(side="left")
        ttk.Button(footer, text="Cancel", command=window.destroy).pack(side="right", padx=4)
        ttk.Button(
            footer, text="Post Entry",
            command=lambda: self._post_manual_journal(window, date_var, memo_var, line_rows, choices),
        ).pack(side="right")
        center_window(window, self.winfo_toplevel())

    def _post_manual_journal(self, window, date_var, memo_var, line_rows, choices) -> None:
        try:
            lines = []
            for account, debit, credit, description in line_rows:
                debit_cents = _parse_cents(debit.get())
                credit_cents = _parse_cents(credit.get())
                if not account.get() and not debit_cents and not credit_cents and not description.get().strip():
                    continue
                account_id = choices.get(account.get())
                if account_id is None:
                    raise ValueError("Choose an account for each journal line.")
                lines.append(JournalLine(
                    account_id, debit_cents=debit_cents, credit_cents=credit_cents,
                    description=description.get().strip(),
                ))
            entry_id = JournalStore.post(date_var.get().strip(), memo_var.get(), lines)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Manual Journal Failed", str(error), parent=window)
            return
        window.destroy()
        self.refresh()
        messagebox.showinfo("Journal Posted", f"Posted journal entry {entry_id}.", parent=self)

    def reverse_selected_entry(self) -> None:
        selection = self.tree.selection()
        if self.report_var.get() != "General Ledger" or not selection:
            messagebox.showerror("Reverse Journal Entry", "Select a posted ledger line first.", parent=self)
            return
        values = self.tree.item(selection[0], "values")
        entry_id = values[1]
        memo = simpledialog.askstring(
            "Reverse Journal Entry", "Reason for reversal:", parent=self,
            initialvalue=f"Reverse {values[2]}",
        )
        if memo is None:
            return
        if not messagebox.askyesno(
            "Confirm Reversal",
            f"Create a reversing entry dated {date.today().isoformat()} for {entry_id}?",
            parent=self,
        ):
            return
        try:
            reversal_id = JournalStore.reverse(entry_id, date.today().isoformat(), memo)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Journal Reversal Failed", str(error), parent=self)
            return
        self.refresh()
        messagebox.showinfo("Journal Reversed", f"Posted reversing entry {reversal_id}.", parent=self)

    def preview_postings(self) -> None:
        try:
            preview = preview_cash_postings(self.start_var.get().strip(), self.end_var.get().strip())
            self._show_preview(preview)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Cash Posting Preview Failed", str(error), parent=self)

    def _show_preview(self, preview: PostingPreview) -> None:
        window = tk.Toplevel(self)
        window.title("Review Cash-Basis Postings")
        window.geometry("1000x640")
        window.transient(self.winfo_toplevel())
        ttk.Label(
            window,
            text=f"{len(preview.candidates)} verified posting candidate(s); "
                 f"{len(preview.issues)} item(s) need review; "
                 f"{preview.already_posted} unchanged entry/entries already posted.",
            padding=10,
        ).pack(fill="x")
        tabs = ttk.Notebook(window)
        tabs.pack(fill="both", expand=True, padx=10, pady=5)
        candidate_tab = ttk.Frame(tabs, padding=8)
        issue_tab = ttk.Frame(tabs, padding=8)
        tabs.add(candidate_tab, text=f"Postable ({len(preview.candidates)})")
        tabs.add(issue_tab, text=f"Needs Review ({len(preview.issues)})")
        candidates = ttk.Treeview(
            candidate_tab, columns=("date", "source", "memo", "amount"), show="headings",
        )
        for column, heading, width in (
            ("date", "Date", 100), ("source", "Source", 180), ("memo", "Description", 500),
            ("amount", "Amount", 120),
        ):
            candidates.heading(column, text=heading)
            candidates.column(column, width=width, anchor="e" if column == "amount" else "w")
        candidates.pack(fill="both", expand=True)
        by_source = {}
        for candidate in sorted(
            preview.candidates, key=lambda posting: (posting.entry_date, posting.origin_kind, posting.origin_id),
        ):
            amount_cents = sum(line.debit_cents for line in candidate.lines)
            item = candidates.insert(
                "", "end",
                values=(candidate.entry_date, candidate.origin_kind, candidate.memo, _format_cents(amount_cents)),
            )
            by_source[item] = candidate
        candidates.bind(
            "<Double-1>",
            lambda _event: self._show_candidate(candidates, by_source),
        )
        issues = ttk.Treeview(
            issue_tab, columns=("date", "source", "details"), show="headings",
        )
        for column, heading, width in (
            ("date", "Date", 100), ("source", "Source", 200), ("details", "Review item", 650),
        ):
            issues.heading(column, text=heading)
            issues.column(column, width=width, anchor="w")
        issues.pack(fill="both", expand=True)
        for issue in sorted(
            preview.issues, key=lambda item: (item.entry_date, item.source_kind, item.source_id),
        ):
            issues.insert(
                "", "end",
                values=(issue.entry_date, f"{issue.source_kind} {issue.source_id}", issue.message),
            )
        footer = ttk.Frame(window, padding=10)
        footer.pack(fill="x")
        post_button = ttk.Button(
            footer, text="Post Verified Entries",
            command=lambda: self._post_preview(window, preview),
            state="normal" if preview.candidates else "disabled",
        )
        post_button.pack(side="right", padx=5)
        ttk.Button(footer, text="Close", command=window.destroy).pack(side="right")
        center_window(window, self.winfo_toplevel())
        window.grab_set()

    def _show_candidate(self, tree, by_source) -> None:
        selected = tree.selection()
        if not selected:
            return
        candidate = by_source[selected[0]]
        details = "\n".join(
            f"{line.description or line.account_id}: "
            f"Debit {_format_cents(line.debit_cents)} / Credit {_format_cents(line.credit_cents)}"
            for line in candidate.lines
        )
        messagebox.showinfo("Posting Details", details, parent=self)

    def _post_preview(self, window, preview: PostingPreview) -> None:
        if not messagebox.askyesno(
            "Post Verified Cash Events",
            f"Post {len(preview.candidates)} balanced cash-basis entries from "
            f"{self.start_var.get()} through {self.end_var.get()}?\n\n"
            "Receipts with unverified sources post to a separate clearing account. "
            "Review items remain unposted.",
            parent=window,
        ):
            return
        try:
            result = post_cash_postings(
                self.start_var.get().strip(), self.end_var.get().strip(),
                expected_signature=preview.signature(),
            )
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Cash Posting Failed", str(error), parent=window)
            return
        window.destroy()
        self.refresh()
        messagebox.showinfo(
            "Cash Posting Complete",
            f"Posted {result.posted_count} entries. "
            f"{len(result.issues)} item(s) still need review.",
            parent=self,
        )

    def export_pdf(self) -> None:
        if not self.refresh():
            return
        path = filedialog.asksaveasfilename(
            parent=self, title="Export Ledger Report as PDF", defaultextension=".pdf",
            initialdir=str(finance_export_folder()),
            initialfile=f"ledger-{date.today().isoformat()}.pdf",
            filetypes=(("PDF files", "*.pdf"),),
        )
        if not path:
            return
        try:
            export_ledger_pdf(Path(path), self._report_title, self._headers, self._rows, self.summary_var.get())
        except (OSError, ValueError) as error:
            messagebox.showerror("Ledger PDF Export Failed", str(error), parent=self)


def _format_cents(value: int) -> str:
    from decimal import Decimal

    formatted = f"{Decimal(abs(value)) / 100:,.2f}"
    return f"${formatted}" if value >= 0 else f"-${formatted}"


def _parse_cents(value: str) -> int:
    if not value.strip():
        return 0
    try:
        amount = Decimal(value.strip().replace(",", "").replace("$", ""))
    except InvalidOperation as error:
        raise ValueError(f"Invalid journal amount: {value!r}.") from error
    if not amount.is_finite():
        raise ValueError("Journal amounts must be finite numbers.")
    if amount < 0:
        raise ValueError("Journal amounts must be non-negative.")
    if amount > Decimal("92233720368547758.07"):
        raise ValueError("Journal amounts must fit in the ledger's integer-cent storage.")
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise ValueError("Journal amounts must be non-negative values with at most two decimals.")
    return int(cents)
