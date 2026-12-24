"""Finance dashboard, source breakdowns and explicit planning scenarios."""

from __future__ import annotations

import calendar
import tkinter as tk
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from uuid import uuid4

from expense_tracker.expense_model import ZERO, iso_date, money, number
from qms_common.folder_actions import finance_export_folder
from qms_common.database import DatabaseError, database_signature
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.report_widgets import ReportChart, ScrollableTab, cash, report_tree
from qms_common.session import jsonable, read_variables, write_variables
from qms_common.theme import add_theme_listener
from qms_common.unsaved_changes import confirm_unsaved_changes

from .finance_model import ORDER_BASES, REVENUE_BASES, Adjustment, BudgetItem, Scenario, forecast
from .persistence import ScenarioStore, load_data
from .reporting import details, export_details, export_table, grouped
from .tax_page import TaxPage
from .reconciliation_page import ReconciliationPage
from .ledger_page import LedgerPage

MONTHS = tuple(calendar.month_name[1:])
STARTS = (*MONTHS, "All Actual")


class FinanceFrame(ttk.Frame):
    def __init__(
        self,
        parent: tk.Misc,
        on_open_source: Callable[[str, str], None] | None = None,
        *,
        period_actor: str = "",
        can_reopen_periods: bool = True,
        store=None,
        reconciliation_store=None,
        expense_store=None,
    ) -> None:
        super().__init__(parent, padding=12)
        self.on_open_source = on_open_source
        self.period_actor = period_actor
        self.can_reopen_periods = can_reopen_periods
        self.store = store
        self.reconciliation_store = reconciliation_store
        self.expense_store = expense_store
        provided = (store is not None, reconciliation_store is not None, expense_store is not None)
        if any(provided) and not all(provided):
            raise ValueError("Finance requires all API stores together.")
        self.today = date.today()
        self._loaded = False
        self._groups = {}
        self._detail_map = {}
        self._detail_rows = []
        self._selected_group = ""
        self._reconciliation_active = False
        self._aggregate_period = None
        self._reconciliation_month = calendar.month_name[self.today.month]
        self._loaded_signature: tuple[object, ...] | None = None
        self._build_ui()
        summaries = self._list_scenarios()
        self.scenario = self._load_scenario(summaries[0]["id"])
        self._write_scenario()
        self._saved_snapshot = self._snapshot()
        self._reload_scenarios()
        self.refresh()
        for tab in self.tabs:
            tab.bind_wheel()
        self.bind("<Map>", self._on_map, add="+")

    def _build_ui(self) -> None:
        controls = ttk.Frame(self)
        controls.pack(fill=tk.X, pady=(0, 8))
        self.year_var = tk.StringVar(value=str(self.today.year))
        self.period_var = tk.StringVar(value="Year to Date")
        ttk.Label(controls, text="Report Year").pack(side=tk.LEFT)
        self.year_spin = ttk.Spinbox(controls, from_=1900, to=9998, textvariable=self.year_var, width=6,
                                    command=self.refresh)
        self.year_spin.pack(side=tk.LEFT, padx=6)
        self.year_spin.bind("<Return>", lambda _event: self.refresh())
        self.year_spin.bind("<FocusOut>", lambda _event: self.refresh())
        self.period_combo = ttk.Combobox(controls, textvariable=self.period_var,
                                         values=("Year to Date", "Full Year", *MONTHS),
                                         state="readonly", width=16)
        self.period_combo.pack(side=tk.LEFT)
        self.period_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        ttk.Button(controls, text="Refresh / Apply", command=self.refresh).pack(side=tk.LEFT, padx=6)
        ttk.Button(controls, text="Export Current Tab...", command=self.export_current).pack(side=tk.LEFT, padx=6)
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.tabs = [ScrollableTab(self.notebook) for _ in range(6)]
        (self.overview_tab, self.breakdown_tab, self.projection_tab, self.tax_tab,
         self.reconciliation_tab, self.ledger_tab) = self.tabs
        for tab, name in zip(
            self.tabs,
            ("P&L Overview", "Breakdowns", "Projections", "Tax Preparation", "Reconciliation", "General Ledger"),
        ):
            self.notebook.add(tab, text=name)
        self._build_overview(self.overview_tab.content)
        self._build_breakdown(self.breakdown_tab.content)
        self._build_projection(self.projection_tab.content)
        self.tax_page = TaxPage(self.tax_tab.content, lambda source, identity: self.on_open_source(source, identity)
                                if self.on_open_source else messagebox.showinfo(
                                    "Tax Preparation", "Open this purchase in Expense Tracker; source navigation "
                                    "requires the main Open ERP suite.", parent=self), store=self.store)
        self.reconciliation_page = ReconciliationPage(
            self.reconciliation_tab.content, self.refresh, self.on_open_source, self.select_calendar_month,
            store=self.reconciliation_store, expense_store=self.expense_store,
            document_root=self.store.document_root if self.store is not None else None,
        )
        self.reconciliation_page.pack(fill=tk.BOTH, expand=True)
        self.ledger_page = LedgerPage(
            self.ledger_tab.content, period_actor=self.period_actor,
            can_reopen_periods=self.can_reopen_periods, store=self.store,
        )
        self.ledger_page.pack(fill=tk.BOTH, expand=True)
        self.notebook.bind("<<NotebookTabChanged>>", self._tab_changed)

    def _tab_changed(self, _event=None):
        if not hasattr(self, "scenario"):
            return
        active = self.notebook.select() == str(self.reconciliation_tab)
        if active == self._reconciliation_active:
            return
        self._reconciliation_active = active
        if active:
            self._aggregate_period = self.period_var.get() if self.period_var.get() not in MONTHS else None
            self.period_combo.configure(values=MONTHS)
            if self.period_var.get() not in MONTHS:
                self.period_var.set(self._reconciliation_month)
        else:
            self._reconciliation_month = self.period_var.get()
            self.period_combo.configure(values=("Year to Date", "Full Year", *MONTHS))
            if self._aggregate_period:
                self.period_var.set(self._aggregate_period)
        self.refresh()

    def select_calendar_month(self, year, month):
        self.year_var.set(str(year))
        self.period_var.set(MONTHS[month - 1])
        self.refresh()

    def _build_overview(self, body) -> None:
        controls = ttk.Frame(body)
        controls.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(controls, text="Revenue Timing").pack(side=tk.LEFT)
        self.revenue_basis_var = tk.StringVar(value="Invoice Date")
        self.revenue_basis_combo = ttk.Combobox(
            controls, textvariable=self.revenue_basis_var, values=REVENUE_BASES,
            state="readonly", width=28,
        )
        self.revenue_basis_combo.pack(side=tk.LEFT, padx=6)
        self.revenue_basis_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        ttk.Label(controls, text="Applies to Overview and Revenue breakdowns", style="Hint.TLabel").pack(side=tk.LEFT)
        self.overview_summary = tk.StringVar()
        self._wrapped_label(body, textvariable=self.overview_summary, font=("", 12, "bold")).pack(fill=tk.X, pady=5)
        self.overview_note = tk.StringVar()
        self._wrapped_label(body, textvariable=self.overview_note,
                  style="Hint.TLabel").pack(fill=tk.X, pady=5)
        self.timing_warning_var = tk.StringVar()
        self._wrapped_label(body, textvariable=self.timing_warning_var,
                            style="Hint.TLabel").pack(fill=tk.X, pady=(0, 5))
        self.timing_exclusions_button = ttk.Button(
            body, text="View Timing Exclusions...", command=self._show_timing_exclusions,
        )
        self.timing_exclusions_button.pack(anchor="w", pady=(0, 5))
        charts = ttk.Frame(body)
        charts.pack(fill=tk.X)
        charts.columnconfigure(0, weight=1)
        charts.columnconfigure(1, weight=1)
        self.comparison_chart = self._chart(charts, "Monthly Revenue vs Expenses", 0, self._open_month)
        self.net_chart = self._chart(charts, "Cumulative Net in Selected Period", 1)
        table = ttk.Frame(body)
        table.pack(fill=tk.BOTH, expand=True, pady=8)
        self.month_tree = report_tree(table, (
            ("month", "Month", 100), ("revenue", "Revenue", 130), ("expenses", "Expenses", 130),
            ("net", "Net Before Tax", 140), ("margin", "Net Margin", 110),
            ("historical", "Historical Order Value", 160), ("status", "Records / Coverage", 260),
        ), height=9)
        self.month_tree.bind("<Double-1>", self._month_selected)
        self.receivable_summary = tk.StringVar()
        self._wrapped_label(body, textvariable=self.receivable_summary, font=("", 10, "bold")).pack(fill=tk.X, pady=8)
        self.coverage_var = tk.StringVar()
        self._wrapped_label(body, textvariable=self.coverage_var, style="Hint.TLabel").pack(fill=tk.X)
        ttk.Button(body, text="View All Outstanding Invoices", command=self._show_receivables).pack(
            anchor="w", pady=8
        )
        add_theme_listener(self.month_tree, lambda colors: self.month_tree.tag_configure("negative", foreground=colors["warning"]))

    @staticmethod
    def _wrapped_label(parent, **options):
        label = ttk.Label(parent, wraplength=1, **options)
        label.bind("<Configure>", lambda event: label.configure(wraplength=max(event.width - 4, 1)))
        return label

    def _chart(self, parent, title, column, on_select=None):
        panel = ttk.LabelFrame(parent, text=title, padding=5)
        panel.grid(row=0, column=column, sticky="nsew", padx=(0, 6))
        chart = ReportChart(panel, on_select=on_select)
        chart.pack(fill=tk.BOTH, expand=True)
        return chart

    def _build_breakdown(self, body) -> None:
        controls = ttk.Frame(body)
        controls.pack(fill=tk.X)
        self.view_var = tk.StringVar(value="Expenses")
        self.group_var = tk.StringVar(value="Category")
        ttk.Label(controls, text="View").pack(side=tk.LEFT)
        view = ttk.Combobox(controls, textvariable=self.view_var,
                            values=("Expenses", "Revenue", "Receivables", "Historical Orders"), state="readonly", width=18)
        view.pack(side=tk.LEFT, padx=6)
        view.bind("<<ComboboxSelected>>", lambda _event: self._change_view())
        ttk.Label(controls, text="Group By").pack(side=tk.LEFT)
        self.group_combo = ttk.Combobox(controls, textvariable=self.group_var, values=("Category", "Supplier"),
                                       state="readonly", width=14)
        self.group_combo.pack(side=tk.LEFT, padx=6)
        self.group_combo.bind("<<ComboboxSelected>>", lambda _event: self._render_breakdown())
        ttk.Button(controls, text="Show All Detail", command=self._all_detail).pack(side=tk.LEFT, padx=6)
        self.breakdown_hint = tk.StringVar()
        self._wrapped_label(body, textvariable=self.breakdown_hint, style="Hint.TLabel").pack(
            fill=tk.X, pady=6
        )
        self.rank_chart = ReportChart(body, height=185)
        self.rank_chart.pack(fill=tk.X)
        table = ttk.Frame(body)
        table.pack(fill=tk.BOTH, expand=True, pady=8)
        columns = [("name", "Category / Supplier / Customer", 220)]
        columns += [(f"m{month}", calendar.month_abbr[month], 90) for month in range(1, 13)]
        columns += [("total", "Total", 110), ("percent", "% of Selected Total", 125)]
        self.group_tree = report_tree(table, tuple(columns), height=5)
        self.group_tree.bind("<<TreeviewSelect>>", self._group_selected)
        self.detail_caption = tk.StringVar(value="All selected-period source records")
        ttk.Label(body, textvariable=self.detail_caption).pack(anchor="w")
        detail_frame = ttk.Frame(body)
        detail_frame.pack(fill=tk.BOTH, expand=True)
        self.detail_tree = report_tree(detail_frame, (
            ("date", "Date", 95), ("party", "Customer / Supplier", 210), ("reference", "Reference", 160),
            ("description", "Description", 230), ("amount", "Amount", 100),
            ("due", "Due Date", 95), ("aging", "Aging", 125),
        ), height=5)
        self.detail_tree.bind("<Double-1>", lambda _event: self.open_source())
        ttk.Button(body, text="Open Source Record", command=self.open_source).pack(anchor="w", pady=8)

    def _build_projection(self, body) -> None:
        controls = ttk.Frame(body)
        controls.pack(fill=tk.X)
        self.scenario_var = tk.StringVar()
        self.scenario_combo = ttk.Combobox(controls, textvariable=self.scenario_var, state="readonly", width=22)
        self.scenario_combo.pack(side=tk.LEFT)
        self.scenario_combo.bind("<<ComboboxSelected>>", self._select_scenario)
        ttk.Button(controls, text="New Scenario...", command=self.new_scenario).pack(side=tk.LEFT, padx=6)
        SaveButton(controls, text="Save Scenario", command=self.save_scenario).pack(side=tk.LEFT, padx=6)
        self.scenario_status = tk.StringVar()
        ttk.Label(controls, textvariable=self.scenario_status, style="Hint.TLabel").pack(side=tk.LEFT, padx=6)
        header = ttk.LabelFrame(body, text="Planning Assumptions (not actual transactions)", padding=8)
        header.pack(fill=tk.X, pady=8)
        for column in (1, 3):
            header.columnconfigure(column, weight=1)
        self.name_var = tk.StringVar()
        self.scenario_year_var = tk.StringVar()
        self.start_var = tk.StringVar()
        self.tax_var = tk.StringVar()
        self.baseline_var = tk.StringVar()
        self.purchases_var = tk.StringVar()
        self.schedule_var = tk.BooleanVar()
        fields = (
            ("Scenario Name", self.name_var), ("Scenario Year", self.scenario_year_var),
            ("Additional Revenue / Month", self.baseline_var), ("Variable Purchases / Month", self.purchases_var),
            ("Tax Reserve %", self.tax_var),
        )
        for index, (label, variable) in enumerate(fields):
            row, column = divmod(index, 2)
            ttk.Label(header, text=label).grid(row=row, column=column * 2, sticky="w", padx=5, pady=3)
            ttk.Entry(header, textvariable=variable).grid(row=row, column=column * 2 + 1, sticky="ew", pady=3)
        ttk.Label(header, text="Forecast Starts").grid(row=2, column=2, sticky="w", padx=5)
        ttk.Combobox(header, textvariable=self.start_var, values=STARTS, state="readonly").grid(
            row=2, column=3, sticky="ew"
        )
        ttk.Checkbutton(header, text="Include remaining priced scheduled releases by due month",
                        variable=self.schedule_var).grid(row=3, column=0, columnspan=3, sticky="w", pady=5)
        ttk.Button(header, text="Preview Changes", command=self.preview_scenario).grid(row=3, column=3, sticky="e")
        self.forecast_summary = tk.StringVar()
        self._wrapped_label(body, textvariable=self.forecast_summary, font=("", 11, "bold")).pack(fill=tk.X, pady=5)
        self.forecast_chart = ReportChart(body, height=150)
        self.forecast_chart.pack(fill=tk.X)
        self.forecast_note = tk.StringVar()
        self._wrapped_label(body, textvariable=self.forecast_note, style="Hint.TLabel").pack(fill=tk.X, pady=5)
        table = ttk.Frame(body)
        table.pack(fill=tk.X)
        self.forecast_tree = report_tree(table, (
            ("month", "Month", 80), ("source", "Source", 85), ("revenue", "Revenue", 110),
            ("scheduled", "Scheduled", 100), ("added", "Added Revenue", 115),
            ("purchases", "Purchases", 105), ("overhead", "Remaining Overhead", 140),
            ("expenses", "Total Expenses", 115), ("net", "Net", 110),
        ), height=5)
        add_theme_listener(self.forecast_tree, lambda colors: self.forecast_tree.tag_configure(
            "negative", foreground=colors["warning"]
        ))
        budget_frame = ttk.LabelFrame(body, text="Recurring Budget (monthly equivalents; no actual expenses created)", padding=6)
        budget_frame.pack(fill=tk.X, pady=8)
        table = ttk.Frame(budget_frame)
        table.pack(fill=tk.X)
        self.budget_tree = report_tree(table, (
            ("name", "Name", 130), ("category", "Category", 100), ("basis", "Basis", 90),
            ("amount", "Amount / Hourly Rate", 130), ("monthly", "Monthly Equivalent", 135),
            ("weeks", "Hours / Weeks", 130), ("starts", "Starts", 95), ("ends", "Ends", 95),
        ), height=4)
        self.budget_tree.bind("<Double-1>", lambda _event: self.edit_budget())
        buttons = ttk.Frame(budget_frame)
        buttons.pack(fill=tk.X, pady=5)
        for label, command in (("Add Budget...", lambda: self.edit_budget(new=True)),
                               ("Edit Budget...", self.edit_budget), ("Remove", self.remove_budget)):
            ttk.Button(buttons, text=label, command=command).pack(side=tk.LEFT, padx=4)
        self.budget_total_var = tk.StringVar()
        ttk.Label(buttons, textvariable=self.budget_total_var).pack(side=tk.LEFT, padx=12)
        adjustment_frame = ttk.LabelFrame(body, text="Anticipated Revenue / One-Time Expense Adjustments", padding=6)
        adjustment_frame.pack(fill=tk.X)
        table = ttk.Frame(adjustment_frame)
        table.pack(fill=tk.X)
        self.adjustment_tree = report_tree(table, (
            ("name", "Description", 330), ("month", "Month", 110), ("kind", "Type", 120), ("amount", "Amount", 120),
        ), height=3)
        self.adjustment_tree.bind("<Double-1>", lambda _event: self.edit_adjustment())
        buttons = ttk.Frame(adjustment_frame)
        buttons.pack(fill=tk.X, pady=5)
        for label, command in (("Add Adjustment...", lambda: self.edit_adjustment(new=True)),
                               ("Edit Adjustment...", self.edit_adjustment), ("Remove", self.remove_adjustment)):
            ttk.Button(buttons, text=label, command=command).pack(side=tk.LEFT, padx=4)
        pipeline_frame = ttk.LabelFrame(body, text="Remaining Scheduled Work: Included and Excluded", padding=6)
        pipeline_frame.pack(fill=tk.X, pady=8)
        self.pipeline_tree = report_tree(pipeline_frame, (
            ("po", "PO", 100), ("customer", "Customer", 160), ("part", "Part / Rev", 180),
            ("quantity", "Remaining Qty", 105), ("due", "Due", 95), ("value", "Value", 100),
            ("reason", "Forecast Treatment", 300),
        ), height=4)

    def _period(self) -> tuple[int, list[int]]:
        try:
            year = int(self.year_var.get())
        except ValueError as error:
            raise ValueError("Report year must be a whole number.") from error
        if not 1900 <= year <= 9998:
            raise ValueError("Report year must be 1900-9998.")
        period = self.period_var.get()
        if period == "Year to Date":
            end = self.today.month if year == self.today.year else 12 if year < self.today.year else 0
            return year, list(range(1, end + 1))
        if period == "Full Year":
            return year, list(range(1, 13))
        if period in MONTHS:
            return year, [MONTHS.index(period) + 1]
        raise ValueError("Choose a valid reporting period.")

    def _signature(self) -> tuple[object, ...] | None:
        if self.store is not None:
            return None
        signature = database_signature()
        return None if signature is None else (
            signature, self.year_var.get(), self.period_var.get(), self.revenue_basis_var.get(),
        )

    def refresh(self) -> bool:
        # Taken before loading, so a write that lands mid-load still triggers the next refresh.
        self._loaded_signature = self._signature()
        try:
            year, months = self._period()
            data = self.store.load_data() if self.store is not None else load_data()
            self.data, self.report_year, self.report_months = data, year, months
            self._loaded = True
            self._render_overview()
            self._render_breakdown()
            self._render_scenario()
            self.tax_page.refresh(year, self.today)
            if self.period_var.get() in MONTHS:
                self.reconciliation_page.set_month(year, MONTHS.index(self.period_var.get()) + 1)
            else:
                self.reconciliation_page.refresh()
            self.ledger_page.refresh()
            return True
        except (ValueError, DatabaseError) as error:
            self._loaded_signature = None
            messagebox.showerror("Finance Refresh Failed", str(error), parent=self)
            return False

    def _render_overview(self) -> None:
        basis = self.revenue_basis_var.get()
        cash_basis = basis == "Reconciled Cash"
        actual = basis in ("Invoice Date", "Reconciled Cash")
        order_view = basis in ORDER_BASES
        results = self.data.overview(self.report_year, basis, as_of=self.today)
        historical = {
            month: sum(
                (r.amount for r in self.data.historical_values(self.report_year, [month], self.today, basis)), ZERO
            ) for month in range(1, 13)
        }
        _rows, warnings = self.data.timed_revenue(basis, self.today)
        if cash_basis:
            warnings = self.data.reconciliation_warnings(self.report_year, self.report_months, self.today)
        self._timing_warnings = warnings
        self.timing_warning_var.set(
            f"Timing exclusions ({len(warnings)}): " + " ".join(warnings[:2])
            + (" More exclusions available below." if len(warnings) > 2 else "") if warnings else ""
        )
        self.timing_exclusions_button.configure(state="normal" if warnings else "disabled")
        if cash_basis:
            note = ("PROVISIONAL Reconciled Cash: confirmed posted invoice receipts plus bank Other Income "
                    "minus confirmed expense payments, all on bank posting dates; plus invoices paid into the "
                    "owner's personal account on their paid dates, minus expenses marked Paid "
                    "from owner personal funds on their expense dates. No projected values or other expense-date "
                    "fallback. Partial payments use allocated amounts; net deposits show gross "
                    "receipts and recorded fees separately. Unpaid, other off-bank and stale matches "
                    "are excluded. This is not approved taxable profit; detailed deduction approvals remain separate.")
        elif actual:
            note = ("Management P&L: invoice-date revenue minus expense-date recorded purchases. "
                    "Not cash accounting; inventory, depreciation and unrecorded costs are not included.")
        elif order_view:
            note = (
                f"Order timing view by {basis}: billed value plus priced remaining orders and unreleased blanket balances, "
                "including closed history. Blanket remainders are assumed due on their line due dates; "
                "linked releases reduce the balance and retain their own dates. "
                "Not actual P&L or cash flow. Expenses stay on recorded dates through today. "
                "Future order/payment values are estimates; choose Full Year to see later months."
            )
            if basis == "Expected Payment Date":
                assumed = sum(row.assumed_terms for row in _rows)
                note += (" Payment timing = PO line due date + latest invoice terms, otherwise customer terms "
                         "(NET45 adds 45 days). Missing terms use the approved NET45 planning assumption; "
                         f"assumed for {assumed} eligible line(s) across all dates, flagged in detail. "
                         "Unrecognized terms are excluded.")
        else:
            note = ("Invoice payment timing: existing invoiced value by invoice date + saved invoice terms. "
                    "Includes paid invoices for historical timing, not an unpaid cash forecast or actual collections. "
                    "Expenses stay on recorded dates through today. Choose Full Year to see future payment deadlines.")
        if any(historical.values()):
            note += (
                " Purple historical order values use source unit price x quantity. "
                "Historical years and months follow PO Line Due Date when selected, otherwise PO Received Date "
                "(invoice/payment timing cannot be inferred). Workbook years are reference only; "
                "original dates remain in source detail. Values are "
                "shown separately, not included in revenue, net, receivables, tax reserves or forecasts. "
                "See Historical Orders in Breakdowns for source lines."
            )
        note += " Confirmed bank Other Income is included separately in Revenue breakdowns on its posting date."
        self.overview_note.set(note)
        value_label = "Revenue" if actual else "Order Value" if order_view else "Invoice Value"
        net_label = "Net" if actual else "Timing Difference"
        ratio_label = "Margin" if actual else "Difference %"
        self.comparison_chart.master.configure(text=f"Monthly {value_label} vs Recorded Expenses")
        self.net_chart.master.configure(text=f"Cumulative {net_label} in Selected Period")
        self.month_tree.heading("revenue", text=value_label)
        self.month_tree.heading("net", text="Net Before Tax" if actual else "Value less Expenses")
        self.month_tree.heading("margin", text="Net Margin" if actual else "Difference %")
        self._actual_months = [r for r in results if r.month in self.report_months]
        revenue = sum((r.revenue for r in self._actual_months), ZERO)
        expenses = sum((r.expenses for r in self._actual_months), ZERO)
        net = revenue - expenses
        self.tax_page.set_planning_net(
            net, f"{self.report_year} {self.period_var.get()} / {basis}"
            + (f" (PROVISIONAL cash; {len(warnings)} coverage/exclusion notices; not taxable profit)"
               if cash_basis else " (timing estimate, not actual P&L)" if not actual else ""),
        )
        margin = f"{net / revenue * 100:.1f}%" if revenue else "N/A"
        self.overview_summary.set(
            f"{self.report_year} {self.period_var.get()}  |  "
            f"{value_label}: {cash(revenue)}   Expenses: {cash(expenses)}   {net_label}: {cash(net)}   "
            f"{ratio_label}: {margin}"
            + (f"   Historical order value (separate): {cash(sum((historical[r.month] for r in self._actual_months), ZERO))}"
               if any(historical.values()) else "")
        )
        labels = [calendar.month_abbr[r.month] for r in self._actual_months]
        series = [
            (value_label, [r.revenue for r in self._actual_months], "charge"),
            ("Expenses", [r.expenses for r in self._actual_months], "warning"),
        ]
        if any(historical[r.month] for r in self._actual_months):
            series.append(("Historical Orders", [historical[r.month] for r in self._actual_months], "historical"))
        self.comparison_chart.set_data(labels, series)
        cumulative, running = [], ZERO
        for result in self._actual_months:
            running += result.net
            cumulative.append(running)
        self.net_chart.set_data(labels, [(f"Cumulative {net_label}", cumulative, "success")], line=True)
        self.month_tree.delete(*self.month_tree.get_children())
        for result in self._actual_months:
            future = date(self.report_year, result.month, 1) > self.today
            state = "Future - not actual" if future and actual else (
                f"{result.invoice_count} {'order lines' if order_view else 'invoices'} / {result.expense_count} purchases"
                if result.invoice_count or result.expense_count else "No records"
            )
            if not actual:
                state += " (timing, not actual P&L)"
            if cash_basis:
                state += " (provisional confirmed cash)"
            if self.report_year == self.today.year and result.month == self.today.month:
                state += " (through today)"
            self.month_tree.insert("", tk.END, iid=str(result.month), values=(
                calendar.month_name[result.month], cash(result.revenue), cash(result.expenses),
                cash(result.net), f"{result.margin:.1f}%" if result.margin is not None else "N/A",
                cash(historical[result.month]), state,
            ), tags=("negative",) if result.net < 0 else ())
        outstanding = self.data.receivables(self.today)
        overdue = sum((r.amount for r in outstanding if r.aging(self.today) not in ("Not Due", "Due Date Unknown")), ZERO)
        collected = sum((r.amount for r in self.data.revenues if r.paid_date
                         and date.fromisoformat(r.paid_date).year == self.report_year
                         and date.fromisoformat(r.paid_date).month in self.report_months
                         and r.paid_date <= self.today.isoformat()), ZERO)
        self.receivable_summary.set(
            f"All unpaid invoices as of {self.today}: {cash(sum((r.amount for r in outstanding), ZERO))}   "
            f"Overdue: {cash(overdue)}   Collected invoice value in selected period: {cash(collected)}"
        )
        if cash_basis:
            self.receivable_summary.set(
                f"Outstanding invoices (source status, not cash receipts): "
                f"{cash(sum((r.amount for r in outstanding), ZERO))}. "
                "Cash receipts above come only from confirmed posted allocations, not invoice paid-date estimates."
            )
        self.coverage_var.set(self.data.coverage())

    def _show_timing_exclusions(self) -> None:
        messagebox.showinfo("Revenue Timing Exclusions", "\n".join(self._timing_warnings)
                            or "No timing exclusions.", parent=self)

    def _open_month(self, index: int) -> None:
        if index < len(self._actual_months):
            if self.revenue_basis_var.get() != "Invoice Date":
                self.view_var.set("Revenue")
                self._change_view()
            self.period_var.set(calendar.month_name[self._actual_months[index].month])
            self.refresh()
            self.notebook.select(self.breakdown_tab)

    def _month_selected(self, _event=None) -> None:
        selection = self.month_tree.selection()
        if selection:
            if self.revenue_basis_var.get() != "Invoice Date":
                self.view_var.set("Revenue")
                self._change_view()
            self.period_var.set(calendar.month_name[int(selection[0])])
            self.refresh()
            self.notebook.select(self.breakdown_tab)

    def _show_receivables(self) -> None:
        self.view_var.set("Receivables")
        self._change_view()
        self.notebook.select(self.breakdown_tab)

    def _change_view(self) -> None:
        options = {"Expenses": ("Category", "Supplier"), "Revenue": ("Customer",),
                   "Receivables": ("Customer", "Aging"), "Historical Orders": ("Customer",)}[self.view_var.get()]
        self.group_combo.configure(values=options)
        self.group_var.set(options[0])
        self._selected_group = ""
        self._render_breakdown()

    def _render_breakdown(self) -> None:
        if not self._loaded:
            return
        rows = details(self.data, self.view_var.get(), self.report_year, self.report_months, self.today,
                       self.revenue_basis_var.get())
        groups = grouped(rows, self.group_var.get())
        self._groups = {name: items for name, items in groups}
        total = sum((row.amount for row in rows), ZERO)
        self.group_tree.delete(*self.group_tree.get_children())
        for index, (name, items) in enumerate(groups):
            amount = sum((row.amount for row in items), ZERO)
            monthly = [sum((row.amount for row in items if int(row.record_date[5:7]) == month), ZERO)
                       for month in range(1, 13)]
            # Receivables can span years, so yearless monthly columns must not imply a selected year.
            month_values = ["--"] * 12 if self.view_var.get() == "Receivables" else [cash(v) for v in monthly]
            self.group_tree.insert("", tk.END, iid=str(index), values=(
                name, *month_values, cash(amount), f"{amount / total * 100:.1f}%" if total else "0.0%",
            ))
        top = groups[:8]
        self.rank_chart.set_data(
            [name for name, _ in top],
            [("Amount", [sum((r.amount for r in items), ZERO) for _, items in top],
              "historical" if self.view_var.get() == "Historical Orders" else "charge")],
            horizontal=True,
        )
        if self.view_var.get() == "Receivables":
            self.breakdown_hint.set(
                f"All outstanding invoices as of {self.today}, across all invoice years; not restricted by report period. "
                "Monthly columns are intentionally blank. Due date unknown invoices remain included."
            )
        elif self.view_var.get() == "Expenses":
            supplier_total = sum(sum((r.amount for r in items), ZERO) for _, items in grouped(rows, "Supplier"))
            category_total = sum(sum((r.amount for r in items), ZERO) for _, items in grouped(rows, "Category"))
            if supplier_total != category_total or category_total != total:
                raise ValueError("Expense breakdown totals do not reconcile.")
            self.breakdown_hint.set(
                f"Reconciled: supplier totals = category totals = recorded expenses ({cash(total)}). "
                "Top 8 shown in chart; all groups in table."
                + (" PROVISIONAL Reconciled Cash: allocated gross payments only; category deduction "
                   "allocation not inferred. See Overview timing exclusions for coverage warnings."
                   if self.revenue_basis_var.get() == "Reconciled Cash" else "")
            )
        elif self.view_var.get() == "Historical Orders":
            self.breakdown_hint.set(
                f"Historical order value: {cash(total)}. Source unit price x quantity; "
                "years and months follow selected PO due-date timing, otherwise received-date timing. "
                "Workbook years are reference only; "
                "not invoiced revenue, payment evidence, cash flow or a forecast. Top 8 shown in chart."
            )
        else:
            basis = self.revenue_basis_var.get()
            label = ("Confirmed cash receipts (PROVISIONAL)" if basis == "Reconciled Cash" else
                     "Invoiced revenue" if basis == "Invoice Date" else "Order/payment timing value (not actual P&L)")
            self.breakdown_hint.set(
                f"{label} in selected period: {cash(total)}. Basis: {basis}. Top 8 in chart."
            )
        self._breakdown_rows = rows
        self._selected_group = ""
        self._render_detail(rows)

    def _group_selected(self, _event=None) -> None:
        selected = self.group_tree.selection()
        if selected:
            name = self.group_tree.item(selected[0], "values")[0]
            if name in self._groups:
                self._selected_group = name
                self._render_detail(self._groups[name])

    def _all_detail(self) -> None:
        self._selected_group = ""
        self.group_tree.selection_remove(*self.group_tree.selection())
        self._render_detail(self._breakdown_rows)

    def _render_detail(self, rows) -> None:
        self._detail_rows = rows
        self._detail_map.clear()
        self.detail_tree.delete(*self.detail_tree.get_children())
        self.detail_caption.set(
            f"{self._selected_group or 'All source records'}: {len(rows)} lines / "
            f"{cash(sum((r.amount for r in rows), ZERO))}"
        )
        for index, row in enumerate(rows):
            identity = str(index)
            self._detail_map[identity] = row
            self.detail_tree.insert("", tk.END, iid=identity, values=(
                row.record_date, row.party, row.reference, row.description.replace("\n", " "),
                cash(row.amount), row.due_date, row.aging,
            ))

    def open_source(self) -> None:
        selection = self.detail_tree.selection()
        if not selection:
            messagebox.showinfo("Select Source", "Select a detail row first.", parent=self)
            return
        row = self._detail_map[selection[0]]
        if row.source == "Bank Other Income":
            self.notebook.select(self.reconciliation_tab)
            self._tab_changed()
            self.reconciliation_page.run(lambda: self.reconciliation_page.open_transaction(row.entity_id))
            return
        if self.on_open_source is not None:
            try:
                self.on_open_source(row.source, row.entity_id)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Finance Source Open Failed", str(error), parent=self)
        else:
            messagebox.showinfo("Open Source", "Open Finance through the Open ERP shell to navigate "
                                "to PO Builder, Invoice Builder or Expense Tracker.", parent=self)

    def _list_scenarios(self):
        return self.store.list_scenarios() if self.store is not None else ScenarioStore.list_summaries()

    def _load_scenario(self, identity):
        return self.store.load_scenario(identity) if self.store is not None else ScenarioStore.load(identity)

    def _reload_scenarios(self) -> None:
        summaries = self._list_scenarios()
        self._scenario_names = {row["name"]: row["id"] for row in summaries}
        self.scenario_combo.configure(values=list(self._scenario_names))
        self.scenario_var.set(self.scenario.name)

    def _write_scenario(self) -> None:
        self.name_var.set(self.scenario.name)
        self.scenario_year_var.set(str(self.scenario.year))
        self.start_var.set(STARTS[self.scenario.start_month - 1])
        self.tax_var.set(str(self.scenario.tax_percent))
        self.baseline_var.set(str(self.scenario.monthly_revenue))
        self.purchases_var.set(str(self.scenario.monthly_purchases))
        self.schedule_var.set(self.scenario.include_schedule)
        self.scenario_status.set("Saved planning assumptions")

    def _snapshot(self):
        return (
            self.name_var.get(), self.scenario_year_var.get(), self.start_var.get(),
            self.tax_var.get(), self.baseline_var.get(), self.purchases_var.get(), self.schedule_var.get(),
            str(asdict(self.scenario)),
        )

    def confirm_discard(self) -> bool:
        if self._snapshot() == self._saved_snapshot:
            return True
        return confirm_unsaved_changes(
            self, "Unsaved Finance Scenario", "scenario", self.save_scenario,
            lambda: self._snapshot() == self._saved_snapshot,
        )

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "finance.scenario"

    def has_unsaved_changes(self) -> bool:
        return self._snapshot() != self._saved_snapshot

    def session_title(self) -> str:
        return f"Finance scenario - {self.name_var.get().strip() or self.scenario.name}"

    def session_save(self) -> None:
        self.save_scenario()

    def _scenario_variables(self) -> dict[str, tk.Variable]:
        return {
            "name": self.name_var, "year": self.scenario_year_var, "start": self.start_var,
            "tax": self.tax_var, "revenue": self.baseline_var, "purchases": self.purchases_var,
            "schedule": self.schedule_var,
        }

    def session_draft(self) -> dict:
        return {"scenario": jsonable(self.scenario), "fields": read_variables(self._scenario_variables())}

    def session_restore(self, draft: dict) -> None:
        data = dict(draft["scenario"])
        budgets = [
            BudgetItem(**{**item, **{name: Decimal(item[name]) for name in ("amount", "hours_per_week", "weeks_per_month")}})
            for item in data.pop("budgets", [])
        ]
        adjustments = [Adjustment(**{**item, "amount": Decimal(item["amount"])}) for item in data.pop("adjustments", [])]
        for name in ("tax_percent", "monthly_revenue", "monthly_purchases"):
            data[name] = Decimal(data[name])
        self.scenario = Scenario(**data, budgets=budgets, adjustments=adjustments)
        self._write_scenario()
        write_variables(self._scenario_variables(), draft.get("fields", {}))
        self._saved_snapshot = None
        self.scenario_status.set("Recovered draft - check it, then Save")
        self.notebook.select(self.projection_tab)
        self._render_scenario()

    def _read_scenario(self) -> None:
        try:
            year = int(self.scenario_year_var.get())
            start = STARTS.index(self.start_var.get()) + 1
        except ValueError as error:
            raise ValueError("Choose a valid scenario year and forecast start.") from error
        updated = replace(
            self.scenario, name=self.name_var.get().strip(), year=year, start_month=start,
            tax_percent=number(self.tax_var.get(), "Tax reserve %"),
            monthly_revenue=money(self.baseline_var.get(), "Monthly additional revenue"),
            monthly_purchases=money(self.purchases_var.get(), "Monthly variable purchases"),
            include_schedule=self.schedule_var.get(),
        )
        updated.validate()
        self.scenario = updated

    def preview_scenario(self) -> None:
        try:
            self._read_scenario()
            self._render_scenario()
            self.scenario_status.set("Preview - not saved" if self._snapshot() != self._saved_snapshot else "Saved planning assumptions")
        except ValueError as error:
            messagebox.showerror("Invalid Forecast Assumptions", str(error), parent=self)

    def _render_scenario(self) -> None:
        if not self._loaded:
            return
        self._forecast = forecast(self.data, self.scenario, self.today)
        results = self._forecast.months
        revenue = sum((r.revenue for r in results), ZERO)
        expenses = sum((r.expenses for r in results), ZERO)
        self.forecast_summary.set(
            f"{self.scenario.year} plan  |  Revenue: {cash(revenue)}   Expenses: {cash(expenses)}   "
            f"Year-End Net: {cash(self._forecast.net)}   Reserve: {cash(self._forecast.tax_reserve)}"
            f"   After Reserve: {cash(self._forecast.net - self._forecast.tax_reserve)}"
        )
        self.forecast_chart.set_data(
            [calendar.month_abbr[r.month] for r in results],
            [("Monthly Net", [r.net for r in results], "success")],
            forecast_from=self.scenario.start_month - 1,
        )
        notes = [
            "Tax reserve is a planning estimate, not a tax calculation. Negative net does not imply a refund.",
            "Actual periods use recorded costs only. Forecast category budgets are reduced by costs already recorded "
            "in that month; additional purchases/revenue are explicitly additive. Scheduled due dates are estimates.",
            *self._forecast.warnings,
        ]
        self.forecast_note.set("\n".join(notes))
        self.forecast_tree.delete(*self.forecast_tree.get_children())
        for row in results:
            self.forecast_tree.insert("", tk.END, values=(
                calendar.month_abbr[row.month], "Forecast" if row.forecast else "Actual",
                cash(row.revenue), cash(row.scheduled), cash(row.added_revenue),
                cash(row.purchases if row.forecast else row.expenses), cash(row.overhead),
                cash(row.expenses), cash(row.net),
            ), tags=("negative",) if row.net < 0 else ())
        self.budget_tree.delete(*self.budget_tree.get_children())
        names = {c["id"]: c["name"] for c in self.data.categories}
        for item in self.scenario.budgets:
            self.budget_tree.insert("", tk.END, iid=item.entity_id, values=(
                item.name, names[item.category_id], item.basis, str(item.amount), cash(item.monthly_equivalent),
                f"{item.hours_per_week} hrs/wk x {item.weeks_per_month} wk/mo" if item.basis == "Hourly" else "",
                item.starts or "Always", item.ends or "Always",
            ))
        total = sum((b.monthly_equivalent for b in self.scenario.budgets), ZERO)
        self.budget_total_var.set(f"All budget monthly equivalents: {cash(total)}")
        self.adjustment_tree.delete(*self.adjustment_tree.get_children())
        for item in self.scenario.adjustments:
            self.adjustment_tree.insert("", tk.END, iid=item.entity_id,
                                        values=(item.name, MONTHS[item.month - 1], item.kind, cash(item.amount)))
        self.pipeline_tree.delete(*self.pipeline_tree.get_children())
        for row in self._forecast.pipeline:
            self.pipeline_tree.insert("", tk.END, values=(
                row["po"], row["customer"], f"{row['part']} {row['revision']}".strip(),
                row["quantity"], row["due"], cash(row["value"]) if row["value"] is not None else "Unpriced",
                row["reason"],
            ))

    def save_scenario(self) -> None:
        try:
            self._read_scenario()
            if self.store is not None:
                self.store.save_scenario(self.scenario)
            else:
                ScenarioStore.save(self.scenario)
            self._saved_snapshot = self._snapshot()
            self.scenario_status.set("Saved planning assumptions")
            self._reload_scenarios()
            self._render_scenario()
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Scenario Save Failed", str(error), parent=self)

    def _select_scenario(self, _event=None) -> None:
        name = self.scenario_var.get()
        if not self.confirm_discard():
            self.scenario_var.set(self.scenario.name)
            return
        try:
            scenario = self._load_scenario(self._scenario_names[name])
            self.scenario = scenario
            self._write_scenario()
            self._saved_snapshot = self._snapshot()
            self._render_scenario()
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Scenario Open Failed", str(error), parent=self)

    def new_scenario(self) -> None:
        if not self.confirm_discard():
            return
        scenario = replace(
            self.scenario, entity_id=str(uuid4()), name="New Scenario", updated_at="",
            budgets=[replace(b, entity_id=str(uuid4())) for b in self.scenario.budgets],
            adjustments=[replace(a, entity_id=str(uuid4())) for a in self.scenario.adjustments],
        )
        self.scenario = scenario
        self._write_scenario()
        self.scenario_var.set(scenario.name)
        self.scenario_status.set("New copy - rename and Save")
        self._render_scenario()

    def edit_budget(self, new: bool = False) -> None:
        try:
            self._read_scenario()
        except ValueError as error:
            messagebox.showerror("Invalid Forecast Assumptions", str(error), parent=self)
            return
        selected = self.budget_tree.selection()
        if not new and not selected:
            messagebox.showinfo("Select Budget", "Select a budget item first.", parent=self)
            return
        item = BudgetItem() if new else next(b for b in self.scenario.budgets if b.entity_id == selected[0])
        result = _AssumptionDialog(self, replace(item), self.data.categories).result
        if result is not None:
            if new:
                self.scenario.budgets.append(result)
            else:
                self.scenario.budgets[self.scenario.budgets.index(item)] = result
            self._render_scenario()
            self.scenario_status.set("Unsaved planning changes")

    def edit_adjustment(self, new: bool = False) -> None:
        try:
            self._read_scenario()
        except ValueError as error:
            messagebox.showerror("Invalid Forecast Assumptions", str(error), parent=self)
            return
        selected = self.adjustment_tree.selection()
        if not new and not selected:
            messagebox.showinfo("Select Adjustment", "Select an adjustment first.", parent=self)
            return
        item = Adjustment(month=min(self.scenario.start_month, 12)) if new else next(
            a for a in self.scenario.adjustments if a.entity_id == selected[0]
        )
        result = _AssumptionDialog(self, replace(item), self.data.categories).result
        if result is not None:
            if result.month < self.scenario.start_month:
                messagebox.showerror("Invalid Adjustment", "Adjustment month must be in the forecast period.", parent=self)
                return
            if new:
                self.scenario.adjustments.append(result)
            else:
                self.scenario.adjustments[self.scenario.adjustments.index(item)] = result
            self._render_scenario()
            self.scenario_status.set("Unsaved planning changes")

    def _remove(self, tree, items) -> None:
        selected = tree.selection()
        if not selected:
            messagebox.showinfo("Select Assumption", "Select an assumption first.", parent=self)
            return
        if messagebox.askyesno("Remove Assumption", "Remove this planning assumption?", parent=self):
            items[:] = [item for item in items if item.entity_id != selected[0]]
            self._render_scenario()
            self.scenario_status.set("Unsaved planning changes")

    def remove_budget(self) -> None:
        self._remove(self.budget_tree, self.scenario.budgets)

    def remove_adjustment(self) -> None:
        self._remove(self.adjustment_tree, self.scenario.adjustments)

    def export_current(self) -> None:
        if self.notebook.select() == str(self.ledger_tab):
            self.ledger_page.export_pdf()
            return
        if self.notebook.select() == str(self.reconciliation_tab):
            self.reconciliation_page.run(self.reconciliation_page.export)
            return
        if self.notebook.select() == str(self.tax_tab):
            if self.refresh():
                self.tax_page.export()
            return
        if self.notebook.select() == str(self.projection_tab):
            try:
                self._read_scenario()
                self._render_scenario()
            except ValueError as error:
                messagebox.showerror("Finance Export Failed", str(error), parent=self)
                return
        else:
            selected_group = self._selected_group
            if not self.refresh():
                return
            if selected_group in self._groups:
                self._selected_group = selected_group
                self._render_detail(self._groups[selected_group])
        path = filedialog.asksaveasfilename(
            parent=self, title="Export Finance View", defaultextension=".csv",
            initialdir=str(Path.home() if self.store is not None else finance_export_folder()),
            initialfile=f"finance-{self.today}.csv", filetypes=[("CSV files", "*.csv")],
        )
        if not path:
            return
        try:
            if self.notebook.select() == str(self.breakdown_tab):
                export_details(Path(path), self._detail_rows,
                               self._timing_warnings if self.revenue_basis_var.get() == "Reconciled Cash" else None)
            else:
                projection = self.notebook.select() == str(self.projection_tab)
                rows = self._forecast.months if projection else self._actual_months
                year = self.scenario.year if projection else self.report_year
                basis = "Scenario Forecast" if projection else self.revenue_basis_var.get()
                cash_basis = basis == "Reconciled Cash"
                source = ("PROVISIONAL confirmed cash" if cash_basis else
                          "Actual" if basis == "Invoice Date" or projection else "Timing - not actual P&L")
                value_label = "Revenue" if basis in ("Invoice Date", "Reconciled Cash") or projection else "Timing Value"
                net_label = "Net" if basis in ("Invoice Date", "Reconciled Cash") or projection else "Timing Difference"
                export_table(Path(path), ["Year", "Month", "Source", "Revenue Timing", value_label, "Expenses", net_label,
                                          "Scheduled Revenue", "Additional Revenue", "Remaining Overhead",
                                          "Historical Order Value (Separate; PO Due/Received Timing)",
                                          "Coverage / Exclusions"], [
                    [str(year), str(row.month), "Forecast" if row.forecast else source, basis,
                     f"{row.revenue:.2f}", f"{row.expenses:.2f}", f"{row.net:.2f}",
                     f"{row.scheduled:.2f}", f"{row.added_revenue:.2f}", f"{row.overhead:.2f}",
                     f"{sum((r.amount for r in self.data.historical_values(year, [row.month], self.today, self.revenue_basis_var.get())), ZERO):.2f}",
                     " | ".join(self._timing_warnings) if cash_basis else ""]
                    for row in rows
                ])
            messagebox.showinfo("Finance Exported", f"Export saved to:\n{path}", parent=self)
        except OSError as error:
            messagebox.showerror("Finance Export Failed", str(error), parent=self)

    def _on_map(self, event) -> None:
        # Reload only when something changed, e.g. after recording a payment in another module.
        if event.widget is self:
            signature = self._signature()
            if signature is None or signature != self._loaded_signature:
                self.refresh()


class _AssumptionDialog:
    def __init__(self, parent: FinanceFrame, item: BudgetItem | Adjustment, categories: list[dict]) -> None:
        self.item, self.categories = item, categories
        self.result = None
        self.dialog = tk.Toplevel(parent)
        self.dialog.title("Budget Item" if isinstance(item, BudgetItem) else "Forecast Adjustment")
        self.dialog.transient(parent.winfo_toplevel())
        self.dialog.resizable(False, False)
        body = ttk.Frame(self.dialog, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        self.variables = {}
        if isinstance(item, BudgetItem):
            names = {c["id"]: c["name"] for c in categories}
            definitions = (
                ("name", "Name", item.name, None),
                ("category", "Category", names.get(item.category_id, ""),
                 [c["name"] for c in categories]),
                ("basis", "Budget Basis", item.basis, ("Monthly", "Annual", "Hourly")),
                ("amount", "Amount / Hourly Rate", str(item.amount), None),
                ("hours", "Hours / Week (Hourly)", str(item.hours_per_week), None),
                ("weeks", "Weeks / Month (Hourly)", str(item.weeks_per_month), None),
                ("starts", "Starts YYYY-MM-DD (optional)", item.starts, None),
                ("ends", "Ends YYYY-MM-DD (optional)", item.ends, None),
            )
            hint = "Annual amount / 12. Hourly rate x hours/week x weeks/month.\n" \
                   "Workbook uses 4 weeks/month; use 4.333333 for approximately 52/12.\n" \
                   "Start/end dates include the full intersecting month; no daily proration."
        else:
            definitions = (
                ("name", "Description", item.name, None),
                ("month", "Month", MONTHS[item.month - 1], MONTHS),
                ("kind", "Type", item.kind, ("Revenue", "Expense")),
                ("amount", "Amount", str(item.amount), None),
            )
            hint = "An additional planning amount for the scenario year; never an actual transaction."
        for row, (key, label, value, options) in enumerate(definitions):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            variable = tk.StringVar(value=value)
            self.variables[key] = variable
            widget = ttk.Entry(body, textvariable=variable, width=32) if options is None else ttk.Combobox(
                body, textvariable=variable, values=options, state="readonly", width=30
            )
            widget.grid(row=row, column=1, sticky="ew", pady=4)
        ttk.Label(body, text=hint, style="Hint.TLabel", wraplength=480).grid(
            row=len(definitions), column=0, columnspan=2, sticky="w", pady=8
        )
        buttons = ttk.Frame(body)
        buttons.grid(row=len(definitions) + 1, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=self.dialog.destroy).pack(side=tk.LEFT, padx=6)
        ttk.Button(buttons, text="Apply to Scenario", command=self._apply).pack(side=tk.LEFT)
        self.dialog.bind("<Escape>", lambda _event: self.dialog.destroy())
        center_window(self.dialog, parent)
        self.dialog.grab_set()
        self.dialog.wait_window()

    def _apply(self) -> None:
        values = {key: variable.get().strip() for key, variable in self.variables.items()}
        try:
            if isinstance(self.item, BudgetItem):
                category = next((c for c in self.categories if c["name"] == values["category"]), None)
                if category is None:
                    raise ValueError("Choose an expense category.")
                result = replace(
                    self.item, name=values["name"], category_id=category["id"], basis=values["basis"],
                    amount=number(values["amount"], "Budget amount"),
                    hours_per_week=number(values["hours"], "Hours / week", positive=True),
                    weeks_per_month=number(values["weeks"], "Weeks / month", positive=True),
                    starts=iso_date(values["starts"]) if values["starts"] else "",
                    ends=iso_date(values["ends"]) if values["ends"] else "",
                )
            else:
                result = replace(
                    self.item, name=values["name"], month=MONTHS.index(values["month"]) + 1,
                    kind=values["kind"], amount=money(values["amount"]),
                )
            result.validate()
            self.result = result
            self.dialog.destroy()
        except ValueError as error:
            messagebox.showerror("Invalid Planning Assumption", str(error), parent=self.dialog)
