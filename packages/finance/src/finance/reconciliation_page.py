"""Explicit bank-review actions and previews; never apply suggested matches automatically."""

from __future__ import annotations

import tkinter as tk
from calendar import month_name
from datetime import date
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from expense_tracker.expense_model import ExpenseLine, Purchase
from expense_tracker.persistence import ExpenseStore
from expense_tracker.supplier_picker import supplier_combobox
from qms_common.database import DatabaseError
from qms_common.document_store import (
    DocumentStoreError, copy_into_folder, current_document_root, ensure_folder, make_link, receipts_folder,
)
from qms_common.documents import open_file
from qms_common.gui_helpers import center_window
from qms_common.record_picker import RecordPicker
from qms_common.report_widgets import report_tree
from qms_common.theme import theme_menu

from .bank_files_dialog import BankFilesDialog
from .reconciliation_board import ReconciliationBoard
from .reconciliation import (
    CLASSIFICATIONS, amount, digest, export_review, balance_summary, is_interim,
)
from .reconciliation_store import LocalReconciliationStore


class Fields(simpledialog.Dialog):
    def __init__(self, parent, title, fields, *, supplier_field=None, load_suppliers=None):
        self.fields = fields
        self.supplier_field = supplier_field
        self.load_suppliers = load_suppliers
        self.variables = {}
        self.result = None
        super().__init__(parent, title)

    def body(self, master):
        first = None
        for index, (name, value, choices) in enumerate(self.fields):
            ttk.Label(master, text=name).grid(row=index, column=0, sticky="w", padx=5, pady=4)
            variable = tk.StringVar(value=value)
            self.variables[name] = variable
            if name == self.supplier_field:
                widget = supplier_combobox(master, variable, width=65, load_choices=self.load_suppliers)
            else:
                widget = (ttk.Combobox(master, textvariable=variable, values=choices, state="readonly", width=65)
                          if choices else ttk.Entry(master, textvariable=variable, width=68))
            widget.grid(row=index, column=1, padx=5, pady=4)
            first = first or widget
        return first

    def apply(self):
        self.result = {name: variable.get() for name, variable in self.variables.items()}


class ReconciliationPage(ttk.Frame):
    def __init__(
        self, parent, on_change, on_open_source=None, on_select_month=None, *,
        store=None, expense_store=None, document_root=None,
    ):
        super().__init__(parent)
        self.on_change = on_change
        self.on_open_source = on_open_source
        self.on_select_month = on_select_month
        self.store = store if store is not None else LocalReconciliationStore
        self.remote = store is not None
        self.expense_store = expense_store if expense_store is not None else ExpenseStore
        self.document_root = document_root
        self.calendar_selection = None
        self.report = None
        self.selected_bank_id = None
        self.account_id = ""
        self.period_id = ""
        self.accounts = []
        self.periods = []
        self.account_var = tk.StringVar()
        self.summary = tk.StringVar(value="Add an account and statement to begin. No live history is migrated automatically.")
        top = ttk.Frame(self)
        top.pack(fill="x")
        self.account_combo = ttk.Combobox(top, textvariable=self.account_var, state="readonly", width=42)
        self.account_combo.pack(side="left")
        self.account_combo.bind("<<ComboboxSelected>>", lambda _: self.run(self.select_account))
        ttk.Button(top, text="Add Account...", command=lambda: self.run(self.add_account)).pack(side="left", padx=4)
        ttk.Button(top, text="Edit Account...", command=lambda: self.run(self.edit_account)).pack(side="left", padx=4)
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=5)
        statements_button = ttk.Menubutton(controls, text="Statements", direction="below")
        self.statements_menu = tk.Menu(statements_button, tearoff=False)
        self.statements_menu.configure(postcommand=lambda: theme_menu(self.statements_menu))
        statements_button.configure(menu=self.statements_menu)
        statements_button.pack(side="left", padx=3)
        for label, action in (
            ("Export Statement Review...", self.export_statement), ("Interactive Report...", self.interactive_report),
        ):
            self.statements_menu.add_command(label=label, command=lambda f=action: self.run(f))
        for label, action in (
            ("Bank Files...", self.bank_files), ("Mark Reviewed...", self.mark_reviewed),
            ("All Open Items...", self.open_items), ("Bank Rules...", self.bank_rules),
        ):
            ttk.Button(controls, text=label, command=lambda f=action: self.run(f)).pack(side="left", padx=3)
        ttk.Label(self, text="Choose a year and month above. The board shows that calendar month's activity; "
                  "bank statements are checked over their own dates.",
                  wraplength=950, style="Hint.TLabel").pack(fill="x", pady=5)
        ttk.Label(self, textvariable=self.summary, wraplength=950).pack(fill="x", pady=5)
        self.board = ReconciliationBoard(
            self, self.select_bank, lambda identity, source: self.run(lambda: self.link_board(identity, source)),
            lambda kind, identity: self.run(lambda: self.open_board_source(kind, identity)),
            lambda: self.run(self.show_warnings), lambda: self.run(self.owner_paid),
        )
        self.board.pack(fill="both", expand=True)
        actions = ttk.Frame(self)
        actions.pack(fill="x", pady=5)
        for label, action in (
            ("Match Sources...", self.match), ("Classify / Clear...", self.classify),
            ("Notes / Evidence...", self.annotate), ("Attach Document...", self.attach),
            ("Create Expense...", self.create_expense), ("Record Invoice Paid...", self.pay),
        ):
            ttk.Button(actions, text=label, command=lambda f=action: self.run(f)).pack(side="left", padx=3)
        self.detail = tk.StringVar()
        ttk.Label(self, textvariable=self.detail, wraplength=950).pack(fill="x", pady=5)
        ttk.Label(self, text="Workflow: collect statements -> verify balances -> confirm matches/classifications -> "
                  "resolve or document exceptions -> review/export. Reviewed periods stay editable; changes show warnings. "
                  "Pending activity is excluded. Refund entry and full credit-card accounting are not implemented.",
                  wraplength=950, style="Hint.TLabel").pack(fill="x", pady=5)

    def run(self, action):
        try:
            action()
        except (ValueError, DatabaseError, DocumentStoreError, OSError, UnicodeError) as error:
            messagebox.showerror("Reconciliation", str(error), parent=self)

    def bank_rules(self):
        window = tk.Toplevel(self)
        window.title("Bank Rules")
        window.geometry("820x460")
        window.transient(self.winfo_toplevel())
        notebook = ttk.Notebook(window)
        notebook.pack(fill="both", expand=True, padx=6, pady=6)
        payee_tab = ttk.Frame(notebook)
        posting_tab = ttk.Frame(notebook)
        notebook.add(payee_tab, text="Payee hints")
        notebook.add(posting_tab, text="Posting accounts")
        self._payee_hint_tab(payee_tab, window)
        self._posting_rule_tab(posting_tab, window)
        ttk.Button(window, text="Close", command=window.destroy).pack(side="right", padx=10, pady=(0, 8))
        center_window(window, self.winfo_toplevel())
        window.grab_set()

    def _payee_hint_tab(self, frame, window):
        ttk.Label(
            frame,
            text="When a bank description contains the text, Reconciliation treats the line as paid to or by "
                 "that supplier or customer. An equal amount plus a matching payee draws a solid blue "
                 "suggestion; records for a different payee are not suggested. You still confirm every link.",
            wraplength=780, padding=10,
        ).pack(fill="x")
        tree = ttk.Treeview(
            frame, columns=("pattern", "kind", "payee", "status"), show="headings", selectmode="browse",
        )
        for column, heading, width in (
            ("pattern", "Description contains", 250), ("kind", "Type", 90),
            ("payee", "Supplier / customer", 320), ("status", "Status", 90),
        ):
            tree.heading(column, text=heading)
            tree.column(column, width=width, anchor="w")
        tree.pack(fill="both", expand=True, padx=10, pady=5)
        rules_by_id = {}

        def refresh_rules():
            tree.delete(*tree.get_children())
            rules_by_id.clear()
            for rule in self.store.payee_rules():
                rules_by_id[rule["id"]] = rule
                tree.insert("", "end", iid=rule["id"], values=(
                    rule["match_text"], rule["party_kind"], rule["party_name"],
                    "Active" if rule["active"] else "Inactive",
                ))

        def selected_rule():
            selection = tree.selection()
            if not selection:
                raise ValueError("Select a payee hint first.")
            return rules_by_id[selection[0]]

        def edit_rule(kind, rule=None):
            suppliers, customers = self.store.payee_choices()
            if kind == "Supplier":
                choices = {name: identity for identity, name in suppliers}
                if rule and rule["party"] not in choices.values():
                    choices[rule["party_name"]] = rule["party"]
            else:
                choices = {name: name for name in customers}
                if rule:
                    choices.setdefault(rule["party"], rule["party"])
            if not choices:
                raise ValueError(f"No {kind.lower()}s are available yet.")
            current = next((name for name, value in choices.items() if rule and value == rule["party"]), "")
            result = Fields(window, f"{kind} Payee Hint", [
                ("Description contains", rule["match_text"] if rule else "", None),
                (kind, current, tuple(sorted(choices, key=str.casefold))),
                ("Status", "Active" if not rule or rule["active"] else "Inactive", ("Active", "Inactive")),
            ]).result
            if not result:
                return
            self.store.save_payee_rule(
                rule["id"] if rule else None, result["Description contains"], kind,
                choices.get(result[kind], ""), result["Status"] == "Active", rule["token"] if rule else None,
            )
            refresh_rules()

        def toggle_rule():
            rule = selected_rule()
            self.store.save_payee_rule(rule["id"], rule["match_text"], rule["party_kind"], rule["party"],
                                  not bool(rule["active"]), rule["token"])
            refresh_rules()

        def delete_rule():
            rule = selected_rule()
            if messagebox.askyesno("Delete Payee Hint", f"Delete the payee hint for {rule['match_text']!r}?",
                                   parent=window):
                self.store.delete_payee_rule(rule["id"], rule["token"])
                refresh_rules()

        def guarded(action):
            try:
                action()
            except (ValueError, DatabaseError) as error:
                messagebox.showerror("Bank Rules", str(error), parent=window)

        buttons = ttk.Frame(frame, padding=8)
        buttons.pack(fill="x")
        for label, action in (
            ("Add Supplier Hint...", lambda: edit_rule("Supplier")),
            ("Add Customer Hint...", lambda: edit_rule("Customer")),
            ("Edit...", lambda: (lambda rule: edit_rule(rule["party_kind"], rule))(selected_rule())),
            ("Enable / Disable", toggle_rule),
            ("Delete...", delete_rule),
        ):
            ttk.Button(buttons, text=label, command=lambda a=action: guarded(a)).pack(side="left", padx=3)
        refresh_rules()

    def _posting_rule_tab(self, window, dialog):
        accounts = [
            row for row in self.store.journal_accounts()
            if row["active"] and not row["is_group"] and row["account_type"] in ("Income", "Expense")
        ]
        if not accounts:
            ttk.Label(window, text="No active Income or Expense posting accounts are available.",
                      padding=10).pack(fill="x")
            return
        account_choices = {
            f"{row['account_number']} - {row['name']} ({row['account_type']})": row["id"]
            for row in accounts
        }
        account_names = {identity: name for name, identity in account_choices.items()}
        ttk.Label(
            window,
            text="A description match suggests an account in the cash-posting preview. "
                 "Rules do not classify or post transactions automatically.",
            wraplength=720, padding=10,
        ).pack(fill="x")
        tree = ttk.Treeview(
            window, columns=("pattern", "account", "status"), show="headings", selectmode="browse",
        )
        for column, heading, width in (
            ("pattern", "Description contains", 250),
            ("account", "Posting account", 350),
            ("status", "Status", 90),
        ):
            tree.heading(column, text=heading)
            tree.column(column, width=width, anchor="w")
        tree.pack(fill="both", expand=True, padx=10, pady=5)
        rules_by_id = {}

        def refresh_rules():
            tree.delete(*tree.get_children())
            rules_by_id.clear()
            for rule in self.store.bank_rules():
                identity = rule["id"]
                rules_by_id[identity] = rule
                tree.insert(
                    "", "end", iid=identity,
                    values=(rule["match_text"], account_names.get(rule["account_id"], rule["account_name"]),
                            "Active" if rule["active"] else "Inactive"),
                )

        def selected_rule():
            selection = tree.selection()
            if not selection:
                raise ValueError("Select a bank rule first.")
            return rules_by_id[selection[0]]

        def edit_rule(rule=None):
            fields = [
                ("Description contains", rule["match_text"] if rule else "", None),
                ("Posting account", account_names.get(rule["account_id"], "") if rule else "",
                 tuple(account_choices)),
                ("Status", "Active" if rule and rule["active"] else "Inactive", ("Active", "Inactive")),
            ]
            result = Fields(dialog, "Bank Rule", fields).result
            if not result:
                return
            account_id = account_choices.get(result["Posting account"])
            if not account_id:
                raise ValueError("Choose an active Expense or Income account.")
            self.store.save_bank_rule(
                rule["id"] if rule else None,
                result["Description contains"],
                account_id,
                result["Status"] == "Active",
                rule["token"] if rule else None,
            )
            refresh_rules()

        def guarded(action):
            try:
                action()
            except (ValueError, DatabaseError) as error:
                messagebox.showerror("Bank Rules", str(error), parent=dialog)

        buttons = ttk.Frame(window, padding=8)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Add...", command=lambda: guarded(lambda: edit_rule())).pack(side="left", padx=3)
        ttk.Button(
            buttons, text="Edit...", command=lambda: guarded(lambda: edit_rule(selected_rule())),
        ).pack(side="left", padx=3)

        def toggle_rule():
            rule = selected_rule()
            self.store.save_bank_rule(
                rule["id"], rule["match_text"], rule["account_id"], not bool(rule["active"]), rule["token"],
            )
            refresh_rules()

        ttk.Button(
            buttons, text="Enable / Disable", command=lambda: guarded(toggle_rule),
        ).pack(side="left", padx=3)

        def delete_rule():
            rule = selected_rule()
            if messagebox.askyesno(
                "Delete Bank Rule", f"Delete the rule for {rule['match_text']!r}?",
                parent=dialog,
            ):
                self.store.delete_bank_rule(rule["id"], rule["token"])
                refresh_rules()

        ttk.Button(
            buttons, text="Delete...", command=lambda: guarded(delete_rule),
        ).pack(side="left", padx=3)
        refresh_rules()

    def refresh(self):
        self.accounts = self.store.accounts()
        self.account_combo["values"] = [f"{a['name']} ({a['kind']})" for a in self.accounts]
        if not self.account_id and self.accounts:
            self.account_id = self.accounts[0]["id"]
        if self.account_id:
            index = next(i for i, a in enumerate(self.accounts) if a["id"] == self.account_id)
            self.account_combo.current(index)
            self.periods = self.store.periods(self.account_id)
            if self.period_id not in {p["id"] for p in self.periods}:
                self.period_id = self.periods[0]["id"] if self.periods else ""
        if self.calendar_selection and self.account_id:
            year, month = self.calendar_selection
            data = self.store.load_board(account_id=self.account_id, year=year, month=month)
        else:
            data = self.store.load_board(self.period_id) if self.period_id else None
        self.report = data["report"] if data else None
        statements = self.report.get("statements", [self.report]) if self.report else []
        if self.calendar_selection:
            self.period_id = statements[0]["period"]["id"] if len(statements) == 1 else ""
        if not self.report or self.selected_bank_id not in {e["id"] for e in self.report["entries"]}:
            self.selected_bank_id = None
        self.board.set_data(data)
        self.detail.set("")
        if not self.report:
            self.summary.set("Add an account and statement to begin. Bank CSV import does not migrate old workpapers.")
            return
        r, p = self.report, self.report["period"]
        if r.get("calendar"):
            year, month = self.calendar_selection
            lines = [f"{month_name[month]} {year} | {balance_summary(r)}"]
            for statement in statements:
                period = statement["period"]
                state = ("Changed since review" if statement["changed"] else
                         "Reviewed" if period["reviewed_hash"] else "Not reviewed")
                lines.append(f"Statement {period['starts']} through {period['ends']} | "
                             f"{balance_summary(statement)} | {state}")
            if not statements:
                lines.append("No statement yet. Use Bank Files to add an in-progress CSV, or the complete CSV "
                             "and statement PDF.")
            if r["warnings"]:
                lines.append(f"{len(r['warnings'])} review notes; select Review Warnings for details.")
            self.summary.set("\n".join(lines))
            self.show_detail()
            return
        state = "Changed since review" if r["changed"] else "Reviewed" if p["reviewed_hash"] else "In progress"
        warnings = r["warnings"]
        shown = warnings[:2]
        if len(warnings) > len(shown):
            shown.append(f"{len(warnings) - len(shown)} more warnings; select Review Warnings for the full list.")
        self.summary.set(
            f"{state} | {balance_summary(r)} | Latest posted {r['latest'] or '(none)'}\n"
            + "\n".join(shown)
        )
        self.show_detail()

    def show_warnings(self):
        if not self.report:
            raise ValueError("Select an account and statement first.")
        dialog = tk.Toplevel(self)
        dialog.title("Reconciliation Warnings")
        body = ttk.Frame(dialog, padding=8)
        body.pack(fill="both", expand=True)
        text = tk.Text(body, wrap="word", width=90, height=20)
        scroll = ttk.Scrollbar(body, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        text.insert("1.0", "\n\n".join(self.report["warnings"]) or "No warnings for this statement.")
        text.configure(state="disabled")
        dialog.transient(self.winfo_toplevel())

    def changed(self):
        self.refresh()
        self.on_change()

    def selected(self):
        if not self.selected_bank_id or not self.report:
            raise ValueError("Select a bank transaction first.")
        return next(e for e in self.report["entries"] if e["id"] == self.selected_bank_id)

    def show_detail(self):
        if not self.selected_bank_id or not self.report:
            return
        e = self.selected()
        balance_label = "Statement end-of-day balance" if e["balance_kind"] == "daily" else "Bank balance after posting"
        outside = {item["id"]: item for item in e["outside_expense_links"]}
        lines = [f"{e['date']} | {e['description']} | {e['amount']}",
                 f"{balance_label}: {e['balance'] or 'not supplied - verification pending'}; "
                 f"{e['notes']}; evidence {e['evidence']}"]
        for allocation in e["allocations"]:
            item = outside.get(allocation["source_id"]) if allocation["source"] == "Expense" else None
            if item:
                lines.append(f"Expense outside selected period: {item['date']} | {item['supplier']} | "
                             f"{item['reference']} | allocated {item['amount']} [{item['id']}]")
            else:
                lines.append(f"{allocation['source']} {allocation['source_id']}: {allocation['amount']}")
        self.detail.set("\n".join(lines))

    def select_bank(self, identity):
        self.selected_bank_id = identity
        self.show_detail()

    def open_board_source(self, kind, identity):
        if self.on_open_source:
            self.on_open_source(kind, identity)
        else:
            messagebox.showinfo("Source Record", f"{kind} {identity}\n"
                                "Open Finance through the suite to navigate to source editors.", parent=self)

    def owner_paid(self):
        source = self.board.selected_source
        data = self.board.data or {}
        card = next((item for item in data.get("expenses", []) + data.get("invoices", [])
                     if source == (item["kind"], item["id"])), None)
        if card is None:
            raise ValueError("Select an expense or invoice card first.")
        if card["kind"] == "Invoice":
            if card["used"]:
                raise ValueError("This invoice is matched to a bank deposit. Remove that match first; "
                                 "an invoice paid into the owner's personal account has no bank deposit.")
            if not card["paid_date"]:
                raise ValueError("This invoice has no paid date. Record its payment in Invoice Builder "
                                 "or Master Schedule first.")
            if messagebox.askyesno(
                "Owner Paid",
                f"{card['reference']} | {card['description']} | {card['total']} | paid {card['paid_date']}\n\n"
                "Mark this invoice as paid into the owner's personal account?\n\n"
                "It leaves the board and needs no bank deposit. Finance counts it on its paid date as income "
                "received by the owner (an owner draw). Owner contributions are not changed. The payment "
                "method can be changed back in Invoice Builder.",
                parent=self,
            ):
                self.store.mark_paid_to_owner(card["id"], card["hash"])
                self.changed()
            return
        if card["used"]:
            raise ValueError("This expense is matched to a bank payment. Remove that match first; "
                             "an owner-paid expense has no bank payment.")
        if messagebox.askyesno(
            "Owner Paid",
            f"{card['date']} | {card['reference'] or '(no reference)'} | {card['total']}\n{card['description']}\n\n"
            "Mark this expense as paid from the owner's personal funds?\n\n"
            "It leaves the board and needs no bank match. Finance counts it on its expense date as an owner "
            "contribution. If the business repaid the owner, choose No and match the expense to that repayment "
            "instead. Paid from can be changed back in Expense Tracker.",
            parent=self,
        ):
            self.store.mark_owner_paid(card["id"], card["hash"])
            self.changed()

    def link_board(self, identity, source):
        self.select_bank(identity)
        entry = self.selected()
        if entry["status"] == "Changed source":
            raise ValueError("A linked source changed. Use Match Sources to review and reconfirm all allocations first.")
        kind, source_id = source
        candidates = self.store.candidates(identity, include_fees=True)
        candidate = next((item for item in candidates if (item["source"], item["id"]) == source), None)
        if not candidate:
            raise ValueError("This source has no available amount or cannot be matched to the selected bank entry.")
        cards = self.board.data["expenses" if kind == "Expense" else "invoices"]
        displayed = next((item for item in cards if (item["kind"], item["id"]) == source), None)
        if not displayed or displayed["hash"] != candidate["hash"]:
            raise ValueError("This source changed since the board was displayed. Refresh and review it again.")
        existing = next((item for item in entry["allocations"]
                         if (item["source"], item["source_id"]) == source), None)
        if existing and existing["source_hash"] != candidate["hash"]:
            raise ValueError("This source changed since the prior match. Use Match Sources to reconfirm it.")
        current = amount(existing["amount"]) if existing else amount("0")
        available = candidate["remaining"] - current
        if available <= 0:
            raise ValueError("This source has no remaining amount to add.")
        allocated = self.store.allocated_amount(identity, entry["token"])
        remaining = abs(amount(entry["amount"])) - allocated
        offset = kind == "Expense" and ((amount(entry["amount"]) > 0) == (candidate["total"] >= 0))
        if not offset and remaining <= 0:
            raise ValueError("The bank entry is already fully allocated. Review or change its existing matches first.")
        suggested = available if offset else min(available, remaining)
        text = simpledialog.askstring(
            "Allocation Amount",
            f'{kind} {candidate["reference"]}\nBank {entry["amount"]}; source available {available}.\n'
            + ("Amount to subtract as an offset:" if offset else "Additional amount to link:"),
            initialvalue=str(suggested), parent=self,
        )
        if text is None:
            return
        value = amount(text)
        if value <= 0 or value > available:
            raise ValueError("The additional allocation must be positive and no greater than the available amount.")
        allocations = [(item["source"], item["source_id"], item["amount"], item["source_hash"])
                       for item in entry["allocations"] if (item["source"], item["source_id"]) != source]
        allocations.append((kind, source_id, str(current + value), candidate["hash"]))
        note = (" This replaces the existing classification." if entry["classification"] != "Unresolved" else "")
        if not messagebox.askyesno(
            "Confirm Link", f'Bank: {entry["date"]} | {entry["description"]} | {entry["amount"]}\n'
            f'{kind}: {candidate["reference"]} | {candidate["description"]}\n'
            f'{"Offset" if offset else "Additional allocation"}: {value}.{note}\n'
            "Existing links are preserved. No invoice paid dates change. Confirm?", parent=self,
        ):
            return
        self.store.match(identity, allocations, entry["token"])
        self.changed()
        self.board.select_bank(identity, reveal=True)
        if self.store.invoice_payment_eligible(identity):
            self.pay()

    def select_account(self):
        self.account_id = self.accounts[self.account_combo.current()]["id"]
        self.period_id = ""
        self.refresh()

    def set_month(self, year, month):
        self.calendar_selection = (year, month)
        self.refresh()

    def statement_report(self, *, interim_only=False):
        if not self.report:
            raise ValueError("Select a bank account first.")
        choices = self.report.get("statements", [self.report])
        if interim_only:
            choices = [r for r in choices if is_interim(r["period"])]
        if not choices:
            raise ValueError("No bank statement for this month yet. Use Bank Files to add the bank's CSV.")
        if len(choices) == 1:
            selected = choices[0]
        else:
            picker = RecordPicker(self, "Choose Statement", [r["period"] for r in choices],
                                  (("starts", "From", 120), ("ends", "Through", 120),
                                   ("opening", "Opening", 120), ("closing", "Closing", 120)),
                                  action_label="Choose", prompt="This action applies to the whole bank statement.")
            if picker.result is None:
                return None
            selected = next(r for r in choices if r["period"]["id"] == picker.result)
        self.period_id = selected["period"]["id"]
        return selected

    def edit_account(self):
        account = next((a for a in self.accounts if a["id"] == self.account_id), None)
        if account is None:
            raise ValueError("Select an account first.")
        result = Fields(self, "Edit Bank Account Name", [("Name", account["name"], None)]).result
        if result:
            self.store.rename_account(account["id"], result["Name"], digest(account))
            self.changed()

    def add_account(self):
        result = Fields(self, "New Bank Account", [
            ("Name", "", None), ("Type", "Checking", ("Checking", "Credit Card")),
        ]).result
        if result:
            self.account_id = self.store.add_account(result["Name"], result["Type"])
            self.refresh()

    def bank_files(self):
        if not self.account_id:
            raise ValueError("Add/select an account first.")
        if not self.calendar_selection:
            raise ValueError("Choose a year and month first.")
        return BankFilesDialog(self)

    def match(self):
        e = self.selected()
        include_fees = amount(e["amount"]) > 0 and messagebox.askyesno(
            "Net Deposit?", "Include existing fee expenses as deductions from invoice allocations?\n"
            "Use only for documented fees withheld from this deposit, not unrelated expenses.", parent=self,
        )
        candidates = self.store.candidates(e["id"], include_fees=include_fees)
        if not candidates:
            raise ValueError("No available source records. Create missing records separately.")
        dialog = tk.Toplevel(self)
        dialog.title("Select Sources - exact amounts suggested first, not automatic")
        table = ttk.Frame(dialog)
        table.pack(fill="both", expand=True)
        tree = report_tree(table, (
            ("source", "Source / Fee", 100), ("date", "Source Date", 95), ("ref", "Reference", 170),
            ("amount", "Remaining", 100), ("description", "Description", 450),
        ), height=14)
        tree.configure(selectmode="extended")
        for i, candidate in enumerate(candidates):
            tree.insert("", "end", iid=str(i), values=(
                candidate["source"], candidate["date"], candidate["reference"],
                str(candidate["remaining"]), candidate["description"],
            ))

        def open_source():
            if not tree.selection():
                messagebox.showinfo("Select Source", "Select a candidate first.", parent=dialog)
                return
            source = candidates[int(tree.selection()[0])]
            if self.on_open_source:
                try:
                    self.on_open_source(source["source"], source["id"])
                    dialog.destroy()
                except (ValueError, RuntimeError, OSError) as error:
                    messagebox.showerror("Open Source Failed", str(error), parent=dialog)
            else:
                messagebox.showinfo("Source Record", f"{source['source']} {source['id']}\n"
                                    "Open Finance through the suite to navigate to source editors.", parent=dialog)

        def confirm():
            try:
                selected = [candidates[int(i)] for i in tree.selection()]
                if not selected:
                    raise ValueError("Select one or more sources (Ctrl-click for grouped payments).")
                allocations = []
                remaining = abs(amount(e["amount"]))
                for source in selected:
                    offset = source["source"] == "Expense" and (
                        (amount(e["amount"]) > 0) == (source["total"] >= 0))
                    text = simpledialog.askstring("Allocation", f"{source['source']} {source['reference']} - "
                                                  + ("offset to subtract from bank match" if offset else "amount to allocate"),
                                                  initialvalue=str(source["remaining"] if offset else
                                                                   min(max(remaining, 0), source["remaining"])),
                                                  parent=dialog)
                    if text is None:
                        return
                    value = amount(text)
                    allocations.append((source["source"], source["id"], str(value), source["hash"]))
                    remaining += value if offset else -value
                if messagebox.askyesno("Confirm Matches", f"Bank {e['amount']}; unallocated {remaining}.\n"
                                       + "\n".join(f"{a[0]} {a[1]}: {a[2]}" for a in allocations) +
                                       "\nReplace existing matches? No expenses or invoice paid dates change.", parent=dialog):
                    self.store.match(e["id"], allocations, e["token"])
                    dialog.destroy()
                    self.changed()
                    self.select_bank(e["id"])
                    self.board.select_bank(e["id"], reveal=True)
                    if self.store.invoice_payment_eligible(e["id"]):
                        self.pay()
            except (ValueError, DatabaseError) as error:
                messagebox.showerror("Match Failed", str(error), parent=dialog)

        ttk.Button(dialog, text="Preview / Confirm Allocation...", command=confirm).pack(pady=5)
        ttk.Button(dialog, text="Open Selected Source", command=open_source).pack(pady=5)
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        self.wait_window(dialog)

    def classify(self):
        e = self.selected()
        result = Fields(self, "Classification - replaces existing matches", [
            ("Classification", e["classification"], CLASSIFICATIONS),
            ("Explanation", e["notes"], None), ("Evidence link", e["evidence"], None),
        ]).result
        if result and messagebox.askyesno("Confirm Classification",
                                         f"{e['amount']}: {result['Classification']}\n"
                                         "Existing matches will be cleared. Other Income enters Finance totals; "
                                         "owner funds/transfers/loans do not. Continue?", parent=self):
            self.store.classify(e["id"], *result.values(), e["token"])
            self.changed()

    def annotate(self):
        e = self.selected()
        result = Fields(self, "Notes / Evidence (preserves matches)", [
            ("Notes", e["notes"], None), ("Evidence link", e["evidence"], None),
        ]).result
        if result:
            self.store.annotate(e["id"], *result.values(), e["token"])
            self.refresh()

    def attach(self):
        e = self.selected()
        path = filedialog.askopenfilename(parent=self)
        if path:
            root = (self.document_root or current_document_root)()
            copied = copy_into_folder(Path(path), ensure_folder(root, receipts_folder(e["date"])),
                                      f"{e['date']} - Bank evidence - {Path(path).name}")
            self.store.annotate(e["id"], e["notes"], make_link(copied.path, root), e["token"])
            self.refresh()

    def create_expense(self):
        e = self.selected()
        if amount(e["amount"]) >= 0:
            raise ValueError("Select a debit to create an expense.")
        categories = [c for c in self.expense_store.references("categories", active_only=True)
                      if c["name"] not in ("TAX", "SHIPPING")]
        supplier_options = {"load_suppliers": self.expense_store.supplier_choices} if self.remote else {}
        result = Fields(self, "New Expense - review existing candidates first", [
            ("Supplier", "", None),
            ("Category", "", [c["name"] for c in categories]),
            ("Expense date", e["date"], None), ("Reference", "", None),
            ("Description", e["description"], None),
            ("Notes", "Bank posting date is not necessarily purchase date.", None),
        ], supplier_field="Supplier", **supplier_options).result
        if not result:
            return
        supplier = next((s for s in self.expense_store.supplier_choices()
                         if s["name"].casefold() == result["Supplier"].strip().casefold()), None)
        category = next((c for c in categories if c["name"] == result["Category"]), None)
        if not supplier:
            raise ValueError("Choose an active supplier / payee from the list, or add it in Contact Registry first.")
        if not category:
            raise ValueError("Choose an active category.")
        purchase = Purchase(
            supplier_id=supplier["id"], expense_date=result["Expense date"], reference=result["Reference"],
            notes=result["Notes"] + f"\nCreated explicitly from bank transaction {e['id']}.",
            receipt=e["evidence"], lines=[ExpenseLine(
                category_id=category["id"], description=result["Description"],
                pricing_mode="Flat Amount", quantity=None, price=-amount(e["amount"]),
            )],
        )
        purchase.validate()
        # Include already fully allocated purchases in the duplicate-creation preview too.
        existing = [p for p in self.expense_store.all_purchases() if p.total == purchase.total]
        duplicate_hashes = self.store.duplicate_expense_hashes([p.entity_id for p in existing]) if existing else {}
        if existing and not messagebox.askyesno(
            "Possible Duplicate Expenses", "These expenses have the same total:\n" +
            "\n".join(f"{p.expense_date} {p.reference} {p.total} [{p.entity_id}]" for p in existing) +
            "\nConfirm this is a DIFFERENT purchase, not a second entry for any listed expense?", parent=self,
        ):
            return
        if messagebox.askyesno("Confirm Expense Creation",
                               f"{supplier['name']} / {result['Category']}\n{purchase.expense_date}: "
                               f"{purchase.total}\n{result['Description']}\n"
                               "Gross amount, no invented tax/shipping split. Create and match?", parent=self):
            self.store.create_expense(e["id"], purchase, e["token"], duplicate_hashes, supplier_name=supplier["name"])
            self.changed()

    def pay(self):
        e = self.selected()
        if not e["allocations"]:
            raise ValueError("Confirm invoice matches before recording payment.")
        candidates = {(c["source"], c["id"]): c for c in self.store.candidates(e["id"], include_fees=True)}
        preview = []
        for allocation in e["allocations"]:
            candidate = candidates.get((allocation["source"], allocation["source_id"]))
            preview.append(
                f"{allocation['source']} "
                f"{candidate['reference'] if candidate else allocation['source_id']}: {allocation['amount']}"
            )
        if messagebox.askyesno("Explicit Invoice Payment",
                               "This action DOES change invoice paid dates.\n"
                               f"Bank date {e['date']}; amount {e['amount']}.\n"
                               + "\n".join(preview) + "\n" +
                               "Only fully matched, previously unpaid invoices are eligible. "
                               "Partial payments stay reconciliation allocations only.\nRecord paid?", parent=self):
            self.store.record_invoice_payment(e["id"], e["token"])
            self.changed()

    def mark_reviewed(self):
        report = self.statement_report()
        if report is None:
            return
        if is_interim(report["period"]):
            raise ValueError("Balance verification pending. Add the complete CSV and statement PDF in Bank Files first.")
        if messagebox.askyesno("Mark Statement Reviewed",
                               "Reviewed is not locked and not tax approval. Exceptions remain visible.\n" +
                               f"Whole statement: {report['period']['starts']} through {report['period']['ends']}.\n" +
                               "\n".join(report["warnings"]) + "\nMark reviewed?", parent=self):
            self.store.review(self.period_id, report["hash"])
            self.refresh()

    def export(self):
        if not self.report:
            raise ValueError("Select an account first.")
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv",
                                          initialfile="Bank-review.csv", filetypes=[("CSV", "*.csv")])
        if path:
            self.refresh()
            export_review(Path(path), self.report)

    def export_statement(self):
        report = self.statement_report()
        if report is None:
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv",
                                          initialfile="Statement-review.csv", filetypes=[("CSV", "*.csv")])
        if path:
            export_review(Path(path), report)

    def interactive_report(self):
        report = self.statement_report()
        if report is None:
            return
        if not messagebox.askyesno(
            "Interactive Reconciliation Report",
            "The report folder will contain financial details and copies of linked documents. "
            "Anyone with access to the folder can read them. Continue?",
            parent=self,
        ):
            return
        folder = filedialog.askdirectory(parent=self, title="Choose where to save the report folder")
        if not folder:
            return
        from .reconciliation_html import create_reconciliation_report
        options = {"snapshot": self.store.reconciliation_snapshot, "document_root": self.document_root} if self.remote else {}
        path = create_reconciliation_report(self.period_id, Path(folder), **options)
        if messagebox.askyesno("Report Created", f"Report and supporting documents saved in:\n{path.parent}\n\n"
                               "Open the report now?", parent=self):
            open_file(path)

    def open_transaction(self, identity):
        items = self.store.open_items()
        found = next((e for e in items if e["id"] == identity), None)
        if found is None:
            found = self.store.transaction(identity)
        when = date.fromisoformat(found["date"])
        self.account_id = found["account_id"]
        if self.on_select_month:
            self.on_select_month(when.year, when.month)
        else:
            self.set_month(when.year, when.month)
        self.select_bank(identity)
        self.board.select_bank(identity, reveal=True)

    def open_items(self):
        items = self.store.open_items()
        dialog = tk.Toplevel(self)
        dialog.title("Open Items - all accounts and periods")
        table = ttk.Frame(dialog)
        table.pack(fill="both", expand=True)
        tree = report_tree(table, (
            ("account", "Account", 140), ("date", "Date", 100), ("amount", "Amount", 100),
            ("status", "Status", 170), ("description", "Description", 450),
        ), height=14)
        for item in items:
            tree.insert("", "end", iid=item["id"], values=(
                item["account_name"], item["date"], item["amount"], item["status"], item["description"],
            ))

        def jump():
            if tree.selection():
                identity = tree.selection()[0]
                dialog.destroy()
                self.run(lambda: self.open_transaction(identity))

        ttk.Button(dialog, text="Open Selected Statement", command=jump).pack(pady=5)
