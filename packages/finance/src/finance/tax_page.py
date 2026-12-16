"""Finance's accountant-preparation screen."""

import tkinter as tk
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from expense_tracker.expense_model import ZERO
from qms_common.database import DatabaseError
from qms_common.folder_actions import finance_export_folder
from qms_common.report_widgets import cash, report_tree
from qms_common.save_shortcut import SaveButton
from qms_common.tooltip import Tooltip

from .tax import (
    DATE_WARNING, SCOPE_WARNING, TAX_CATEGORIES, UNMAPPED, TaxReport, TaxRow,
    export_report, load_report, save_mapping,
)
from .tax_estimate_dialog import TaxEstimateDialog
from .tax_estimate import planning_federal_percent, planning_tax


class TaxPage:
    def __init__(self, body: ttk.Frame, on_open_source: Callable[[str, str], None] | None = None, *, store=None):
        self.body = body
        self.on_open_source = on_open_source
        self.store = store
        self.report: TaxReport | None = None
        self.visible_rows: list[TaxRow] = []
        self.pnl_net: Decimal | None = None
        self.summary = tk.StringVar(body)
        for text in (DATE_WARNING, SCOPE_WARNING):
            label = ttk.Label(body, text=text, wraplength=650, justify="left")
            label.pack(fill="x", pady=4)
            label.bind("<Configure>", lambda event, widget=label:
                       widget.configure(wraplength=max(1, event.width - 4)))
        summary_label = ttk.Label(body, textvariable=self.summary, wraplength=650)
        summary_label.pack(fill="x", pady=6)
        summary_label.bind("<Configure>", lambda event:
                           summary_label.configure(wraplength=max(1, event.width - 4)))
        controls = ttk.Frame(body)
        controls.pack(fill="x")
        self.review_only = tk.BooleanVar(body, value=False)
        ttk.Checkbutton(controls, text="Show unmapped only", variable=self.review_only,
                        command=self.render).pack(side="left")
        ttk.Button(controls, text="Export Tax Review...", command=self.export).pack(side="left", padx=8)
        estimate = ttk.LabelFrame(body, text="Tax estimate - business planning only", padding=6)
        estimate.pack(fill="x", pady=6)
        self.federal_percent = tk.StringVar(body, value="0")
        self.state_percent = tk.StringVar(body, value="3.07")
        self.net_display = tk.StringVar(body, value="Refresh P&L")
        self.tax_display = tk.StringVar(body, value="Not calculated")
        self.planning_status = tk.StringVar(body)
        for column, (title, variable) in enumerate((
            ("Basic federal %", self.federal_percent), ("State %", self.state_percent),
            ("Displayed P&L net", self.net_display), ("Estimated tax burden", self.tax_display),
        )):
            ttk.Label(estimate, text=title).grid(row=0, column=column, sticky="w", padx=5)
            if column < 2:
                widget = ttk.Entry(estimate, textvariable=variable, width=9)
            else:
                widget = ttk.Label(estimate, textvariable=variable, font=("", 10, "bold"))
            widget.grid(row=1, column=column, sticky="w", padx=5)
            if column == 0:
                Tooltip(widget, "2025-based effective federal planning bands, including self-employment tax. "
                        "Net up to $25k: 16.5%; $50k: 19.6%; $75k: 20.7%; $100k: 22.6%; "
                        "$150k: 25.2%; above $150k: 26.4%. Above $200k needs review. "
                        "Single filer, no other income; these are not statutory marginal brackets. "
                        "Uses displayed period net, not annualized. Editable; resets when net changes.")
            elif column == 1:
                Tooltip(widget, "PA default: 3.07% personal income tax. Editable for planning; "
                        "PA taxable profit may differ from this management P&L net. Local taxes excluded.")
        ttk.Button(estimate, text="Use Suggested Federal %",
                   command=self.suggest_federal).grid(row=2, column=0, columnspan=2, sticky="w", pady=5)
        hint = ttk.Label(estimate, textvariable=self.planning_status, wraplength=650)
        hint.grid(row=3, column=0, columnspan=4, sticky="ew")
        hint.bind("<Configure>", lambda event: hint.configure(wraplength=max(1, event.width - 4)))
        self.federal_percent.trace_add("write", self.render_planning)
        self.state_percent.trace_add("write", self.render_planning)
        ttk.Button(body, text="Detailed Accountant Estimate (2025 Rules Basis)...",
                   command=self.estimate).pack(anchor="w", pady=6)
        summary_panel = ttk.Frame(body)
        summary_panel.pack(fill="both", expand=True, pady=6)
        self.summary_tree = report_tree(summary_panel, (("category", "Tax preparation category", 470),
                                               ("amount", "Gross recorded costs", 160)), height=6)
        mapping = ttk.LabelFrame(body, text="Expense category mapping (all years; explicit save)", padding=6)
        mapping.pack(fill="x", pady=8)
        self.category_combo = ttk.Combobox(mapping, state="readonly", width=25)
        ttk.Label(mapping, text="Shop expense category").pack(anchor="w")
        self.category_combo.pack(anchor="w", fill="x", pady=3)
        self.category_combo.bind("<<ComboboxSelected>>", self.select_mapping)
        self.tax_combo = ttk.Combobox(mapping, values=TAX_CATEGORIES, state="readonly", width=52)
        ttk.Label(mapping, text="Accountant preparation category").pack(anchor="w")
        self.tax_combo.pack(anchor="w", fill="x", pady=3)
        SaveButton(mapping, text="Save Mapping", command=self.save).pack(anchor="w", pady=3)
        source_hint = ttk.Label(
            body, text="Select a transaction and Open Expense to review the purchase and receipt link. "
            "Receipt attached means a link was recorded, not that the file was verified.", wraplength=650,
        )
        source_hint.pack(fill="x", pady=4)
        source_hint.bind("<Configure>", lambda event:
                         source_hint.configure(wraplength=max(1, event.width - 4)))
        ttk.Button(body, text="Open Expense", command=self.open_source).pack(anchor="w")
        detail_panel = ttk.Frame(body)
        detail_panel.pack(fill="both", expand=True, pady=6)
        self.detail_tree = report_tree(detail_panel, (
            ("date", "Assumed paid date", 125), ("supplier", "Supplier", 150),
            ("reference", "Reference", 110), ("category", "Expense category", 120),
            ("tax", "Tax preparation category", 280), ("description", "Description", 200),
            ("amount", "Gross cost", 100), ("receipt", "Receipt attached", 110),
        ), height=9)
        self.detail_tree.bind("<Double-1>", lambda _event: self.open_source())

    def set_planning_net(self, net: Decimal, context: str):
        changed = self.pnl_net != net
        self.pnl_net = net
        self.planning_context = context
        self.net_display.set(cash(net))
        if changed:
            self.suggest_federal()
        else:
            self.render_planning()

    def suggest_federal(self):
        if self.pnl_net is not None:
            self.federal_percent.set(str(planning_federal_percent(self.pnl_net)))

    def render_planning(self, *_args):
        if self.pnl_net is None:
            return
        try:
            total = planning_tax(self.pnl_net, self.federal_percent.get(), self.state_percent.get())
        except ValueError as error:
            self.tax_display.set("Invalid percentage")
            self.planning_status.set(str(error))
            return
        self.tax_display.set(cash(total))
        self.planning_status.set(
            f"{self.planning_context}. Estimate only: positive displayed net x (federal % + state %); "
            "2025-based bands, not annualized. Excludes local taxes and credits. "
            "Compare with tax funds set aside; this does not verify payments or coverage."
            + (" Above $200,000: suggested 26.4% is only a placeholder; review/override the rate."
               if self.pnl_net > 200000 else "")
        )

    def refresh(self, year: int, today: date):
        self.as_of = today
        index = self.category_combo.current()
        selected_id = (self.report.categories[index]["id"]
                       if self.report is not None and 0 <= index < len(self.report.categories) else None)
        self.report = self.store.tax_report(year, today) if self.store is not None else load_report(year, today)
        self.category_combo.configure(values=[
            row["name"] + ("" if row["active"] else " (inactive)") for row in self.report.categories
        ])
        self.category_combo.set("")
        self.tax_combo.set("")
        for index, category in enumerate(self.report.categories):
            if category["id"] == selected_id:
                self.category_combo.current(index)
                self.select_mapping()
                break
        self.render()

    def render(self):
        if self.report is None:
            return
        report = self.report
        total = sum(report.totals.values(), ZERO)
        unmapped = report.totals.get(UNMAPPED, ZERO)
        self.summary.set(f"Schedule C expense review {report.year}, through {report.through} | "
                         f"Gross costs: {cash(total)} | Unmapped: {cash(unmapped)} | "
                         f"{len(report.rows)} cost lines. Mapping is not deduction approval.")
        self.summary_tree.delete(*self.summary_tree.get_children())
        for category, amount in sorted(report.totals.items()):
            self.summary_tree.insert("", "end", values=(category, cash(amount)))
        self.detail_tree.delete(*self.detail_tree.get_children())
        self.visible_rows = [row for row in report.rows if not self.review_only.get() or row.tax_category == UNMAPPED]
        for index, row in enumerate(self.visible_rows):
            expense = row.expense
            self.detail_tree.insert("", "end", iid=str(index), values=(
                expense.expense_date, expense.supplier, expense.reference, expense.category,
                row.tax_category, expense.description or expense.supplier_part, cash(expense.amount),
                "Yes" if row.receipt else "No",
            ))

    def select_mapping(self, _event=None):
        index = self.category_combo.current()
        if self.report is not None and 0 <= index < len(self.report.categories):
            self.tax_combo.set(self.report.mappings.get(self.report.categories[index]["id"], UNMAPPED))

    def save(self):
        try:
            index = self.category_combo.current()
            if self.report is None or not 0 <= index < len(self.report.categories):
                raise ValueError("Choose an expense category to map.")
            save = self.store.save_tax_mapping if self.store is not None else save_mapping
            save(self.report.categories[index]["id"], self.tax_combo.get())
            self.refresh(self.report.year, self.as_of)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Tax Mapping Not Saved", str(error), parent=self.body)

    def open_source(self):
        selected = self.detail_tree.selection()
        if not selected:
            messagebox.showinfo("Tax Preparation", "Select an expense transaction first.", parent=self.body)
        elif self.on_open_source:
            self.on_open_source("Expense", self.visible_rows[int(selected[0])].expense.purchase_id)
        else:
            messagebox.showinfo("Tax Preparation", "Open this purchase in Expense Tracker. "
                                "Direct source navigation requires the main Open ERP suite.", parent=self.body)

    def estimate(self):
        try:
            if self.report is None:
                raise ValueError("Select a Report Year and Refresh / Apply before opening the estimate.")
            self.refresh(self.report.year, self.as_of)
            options = {"export_folder": Path.home} if self.store is not None else {}
            TaxEstimateDialog(self.body, self.report, **options)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Tax Estimate Unavailable", str(error), parent=self.body)

    def export(self):
        if self.report is None:
            messagebox.showerror("Tax Export Failed", "Refresh the tax report first.", parent=self.body)
            return
        try:
            # Never export stale source transactions/mappings.
            self.refresh(self.report.year, self.as_of)
            path = filedialog.asksaveasfilename(
                parent=self.body, title="Export Tax Preparation Review", defaultextension=".csv",
                initialdir=str(Path.home() if self.store is not None else finance_export_folder()),
                initialfile=f"tax-review-{self.report.year}.csv",
                filetypes=[("CSV files", "*.csv")],
            )
            if path:
                export_report(Path(path), self.report)
                messagebox.showinfo("Tax Review Exported", f"Saved accountant review:\n{path}", parent=self.body)
        except (ValueError, DatabaseError, OSError) as error:
            messagebox.showerror("Tax Export Failed", str(error), parent=self.body)
