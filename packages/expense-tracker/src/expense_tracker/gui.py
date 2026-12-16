"""Purchase entry and filtered spending overview for the shared desktop suite."""

from __future__ import annotations

import tkinter as tk
from collections import defaultdict
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Protocol

from qms_common.database import DatabaseError
from qms_common.date_picker import DatePicker
from qms_common.document_store import (
    DocumentStoreError, copy_into_folder, current_document_root, ensure_folder,
    is_root_relative, make_link, receipts_folder, to_relative,
)
from qms_common.documents import open_file
from qms_common.file_field import FileField, register_file_drop
from qms_common.folder_actions import finance_export_folder
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.search_field import searchable_combobox
from qms_common.theme import add_theme_listener, palette
from qms_common.report_widgets import (
    ScrollableTab as _ScrollableTab, cash as _cash, report_tree as _tree,
)
from qms_common.session import read_variables, write_variables
from qms_common.unsaved_changes import confirm_unsaved_changes

from .expense_model import (
    BUSINESS_FUNDS, CHARGE_CATEGORIES, PAID_FROM, CreditAllocation, ExpenseLine, Purchase, ZERO, iso_date, money,
    number, purchase_from_dict, purchase_to_dict,
)
from .persistence import ExpenseStore
from .reporting import Filters, breakdown, expense_rows, export_csv, filtered_rows, period_dates
from .supplier_picker import supplier_combobox


class ExpenseDataStore(Protocol):
    def references(self, kind: str, *, active_only: bool = False) -> list[dict]: ...
    def supplier_choices(self) -> list[dict]: ...
    def resolve_supplier(self, name: str) -> str: ...
    def save_reference(
        self, kind: str, name: str, description: str = "", *, entity_id: str | None = None, active: bool = True,
    ) -> str: ...
    def load(self, entity_id: str) -> Purchase | None: ...
    def all_purchases(self) -> list[Purchase]: ...
    def duplicate_references(self, purchase: Purchase) -> list[Purchase]: ...
    def credit_status(self, identity: str) -> dict[str, Decimal]: ...
    def save(self, purchase: Purchase) -> str: ...


def _document_root() -> Path | None:
    try:
        return current_document_root()
    except (DocumentStoreError, DatabaseError, OSError):
        return None


class ExpenseTrackerFrame(ttk.Frame):
    def __init__(self, parent: tk.Misc, *, store: ExpenseDataStore | None = None) -> None:
        super().__init__(parent, padding=12)
        self.store: ExpenseDataStore = store if store is not None else ExpenseStore
        self.purchase = Purchase()
        self._editing: str | None = None
        self._all_rows = []
        self._filtered = []
        self._purchases: dict[str, Purchase] = {}
        self._register_purchase: dict[str, str] = {}
        self._build_ui()
        self.entry_tab.bind_wheel()
        self.overview_tab.bind_wheel()
        self._reload_references()
        self._write_purchase()
        self._saved_snapshot = self._snapshot()
        self._set_period()
        add_theme_listener(self, lambda _colors: self._draw_chart())
        self.bind("<Map>", self._on_map, add="+")

    def _build_ui(self) -> None:
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.entry_tab = _ScrollableTab(self.notebook)
        self.overview_tab = _ScrollableTab(self.notebook)
        self.notebook.add(self.entry_tab, text="Expense Entry")
        self.notebook.add(self.overview_tab, text="Overview")
        self.notebook.bind("<<NotebookTabChanged>>", self._tab_changed)
        self._build_entry()
        self._build_overview()

    def _build_entry(self) -> None:
        body = self.entry_tab.content
        toolbar = ttk.Frame(body)
        toolbar.pack(fill=tk.X, pady=(0, 8))
        for label, command in (
            ("New Expense", self._new), ("Save", self._save),
            ("Open Expense...", self._browse), ("Duplicate...", self._duplicate_current),
            ("New Supplier Credit", self._new_credit),
        ):
            button = SaveButton if label == "Save" else ttk.Button
            button(toolbar, text=label, command=command).pack(side=tk.LEFT, padx=(0, 6))
        self.status_var = tk.StringVar(value="New expense - not saved")
        ttk.Label(toolbar, textvariable=self.status_var, style="Hint.TLabel").pack(side=tk.LEFT, padx=10)

        header = ttk.LabelFrame(body, text="Purchase", padding=8)
        header.pack(fill=tk.X)
        header.columnconfigure(1, weight=1)
        header.columnconfigure(3, weight=1)
        self.kind_var = tk.StringVar(value="Expense")
        self.supplier_var = tk.StringVar()
        self.date_var = tk.StringVar()
        self.reference_var = tk.StringVar()
        self.notes_var = tk.StringVar()
        self.is_bill_var = tk.BooleanVar(value=False)
        self.due_date_var = tk.StringVar()
        ttk.Label(header, text="Supplier / Payee").grid(row=0, column=0, sticky="w", padx=6)
        self.supplier_combo = supplier_combobox(
            header, self.supplier_var, load_choices=lambda: self.store.supplier_choices(),
        )
        self.supplier_combo.grid(row=0, column=1, sticky="ew", pady=3)
        self.supplier_search = self.supplier_combo.suggestions
        ttk.Label(header, text="Date").grid(row=0, column=2, sticky="w", padx=6)
        date_row = ttk.Frame(header)
        date_row.grid(row=0, column=3, sticky="ew")
        ttk.Entry(date_row, textvariable=self.date_var, width=13).pack(side=tk.LEFT)
        ttk.Button(date_row, text="Choose...", command=lambda: DatePicker(
            self, self.date_var.get(), self.date_var.set, "Expense Date"
        )).pack(side=tk.LEFT, padx=6)
        ttk.Label(header, text="Purchase Reference").grid(row=1, column=0, sticky="w", padx=6)
        ttk.Entry(header, textvariable=self.reference_var).grid(row=1, column=1, sticky="ew", pady=3)
        ttk.Label(header, text="Notes").grid(row=1, column=2, sticky="w", padx=6)
        ttk.Entry(header, textvariable=self.notes_var).grid(row=1, column=3, sticky="ew", pady=3)
        self.bill_check = ttk.Checkbutton(
            header, text="Track as bill in Accounts Payable", variable=self.is_bill_var,
            command=self._toggle_bill_due_date,
        )
        self.bill_check.grid(row=2, column=0, columnspan=2, sticky="w", padx=6)
        ttk.Label(header, text="Due date").grid(row=2, column=2, sticky="w", padx=6)
        self.due_date_entry = ttk.Entry(header, textvariable=self.due_date_var, width=13)
        self.due_date_entry.grid(row=2, column=3, sticky="w", pady=3)
        ttk.Label(header, text="Supplier-side order / invoice reference; not a customer PO.",
                  style="Hint.TLabel").grid(row=3, column=0, columnspan=4, sticky="w", padx=6)
        self.receipt_var = tk.StringVar()
        self._receipt_root: Path | None = None
        ttk.Label(header, text="Receipt").grid(row=4, column=0, sticky="w", padx=6)
        receipt_row = ttk.Frame(header)
        receipt_row.grid(row=4, column=1, columnspan=3, sticky="ew", pady=3)
        receipt_row.columnconfigure(0, weight=1)
        self.receipt_field = FileField(
            receipt_row, variable=self.receipt_var, title="Select Receipt", kind="receipt",
            filetypes=[("Receipts", "*.pdf *.png *.jpg *.jpeg *.heic *.tif *.tiff"), ("All Files", "*.*")],
            root_provider=lambda: self._receipt_root,
        )
        self.receipt_field.grid(row=0, column=0, sticky="ew")
        ttk.Button(receipt_row, text="Open", command=self._open_receipt).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(receipt_row, text="Clear", command=lambda: self.receipt_var.set("")).grid(
            row=0, column=2, padx=(6, 0)
        )
        ttk.Label(header, text="Drop a receipt anywhere on this box. It is copied into the document "
                  "folder (300 FINANCE/RECEIPTS) when the expense is saved.",
                  style="Hint.TLabel").grid(row=5, column=0, columnspan=4, sticky="w", padx=6)
        register_file_drop(header, self.receipt_field.handle_drop, include_children=True)
        credit_controls = ttk.Frame(header)
        credit_controls.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        ttk.Label(credit_controls, textvariable=self.kind_var).pack(side=tk.LEFT, padx=6)
        self.paid_from_var = tk.StringVar(value=BUSINESS_FUNDS)
        ttk.Label(credit_controls, text="Paid from").pack(side=tk.LEFT, padx=6)
        self.paid_from_combo = ttk.Combobox(credit_controls, textvariable=self.paid_from_var, values=PAID_FROM,
                                            state="readonly", width=22)
        self.paid_from_combo.pack(side=tk.LEFT)
        self.credit_button = ttk.Button(credit_controls, text="Credit Links / Applications...",
                                        command=self._credit_allocations)
        self.credit_button.pack(side=tk.LEFT, padx=6)
        self.credit_summary = tk.StringVar()
        ttk.Label(header, textvariable=self.credit_summary, wraplength=800,
                  style="Hint.TLabel").grid(row=7, column=0, columnspan=4, sticky="w", padx=6)

        editor = ttk.LabelFrame(body, text="Item", padding=8)
        editor.pack(fill=tk.X, pady=8)
        editor.columnconfigure(1, weight=1)
        editor.columnconfigure(3, weight=1)
        self.part_var = tk.StringVar()
        self.category_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="Per Unit")
        self.qty_var = tk.StringVar(value="1")
        self.price_var = tk.StringVar()
        ttk.Label(editor, text="Supplier Part #").grid(row=0, column=0, sticky="w", padx=6)
        ttk.Entry(editor, textvariable=self.part_var).grid(row=0, column=1, sticky="ew")
        ttk.Label(editor, text="Category").grid(row=0, column=2, sticky="w", padx=6)
        self.category_combo = ttk.Combobox(editor, textvariable=self.category_var, state="readonly")
        searchable_combobox(self.category_combo, self.category_var)
        self.category_combo.grid(row=0, column=3, sticky="ew")
        self.category_hint = tk.StringVar()
        ttk.Label(editor, textvariable=self.category_hint, style="Hint.TLabel").grid(
            row=1, column=0, columnspan=4, sticky="w", padx=6
        )
        self.category_var.trace_add("write", self._category_hint)
        ttk.Label(editor, text="Description").grid(row=2, column=0, sticky="nw", padx=6, pady=4)
        self.description = tk.Text(editor, height=2, wrap=tk.WORD, undo=True)
        self.description.grid(row=2, column=1, columnspan=3, sticky="ew", pady=4)
        pricing = ttk.Frame(editor)
        pricing.grid(row=3, column=0, columnspan=4, sticky="ew", pady=3)
        ttk.Label(pricing, text="Pricing").pack(side=tk.LEFT, padx=6)
        ttk.Combobox(pricing, textvariable=self.mode_var, values=("Per Unit", "Flat Amount"),
                     state="readonly", width=13).pack(side=tk.LEFT)
        ttk.Label(pricing, text="Qty").pack(side=tk.LEFT, padx=6)
        self.qty_entry = ttk.Entry(pricing, textvariable=self.qty_var, width=9)
        self.qty_entry.pack(side=tk.LEFT)
        self.price_label = ttk.Label(pricing, text="Unit Price")
        self.price_label.pack(side=tk.LEFT, padx=6)
        ttk.Entry(pricing, textvariable=self.price_var, width=12).pack(side=tk.LEFT)
        self.line_total_var = tk.StringVar(value="Line Total: --")
        ttk.Label(pricing, textvariable=self.line_total_var).pack(side=tk.LEFT, padx=12)
        actions = ttk.Frame(editor)
        actions.grid(row=4, column=0, columnspan=4, sticky="w", pady=(5, 0))
        self.add_button = ttk.Button(actions, text="Add Line", command=self._commit_line)
        self.add_button.pack(side=tk.LEFT, padx=6)
        ttk.Button(actions, text="Cancel Edit", command=self._reset_editor).pack(side=tk.LEFT)
        self.mode_var.trace_add("write", self._pricing_changed)
        self.qty_var.trace_add("write", self._preview_line)
        self.price_var.trace_add("write", self._preview_line)

        table = ttk.Frame(body)
        table.pack(fill=tk.BOTH, expand=True)
        self.lines_tree = _tree(table, (
            ("line", "Line", 55), ("part", "Supplier Part #", 125), ("description", "Description", 280),
            ("mode", "Pricing", 100), ("qty", "Qty", 65), ("price", "Price", 85),
            ("total", "Total", 95), ("category", "Category", 115),
        ))
        self.lines_tree.bind("<Double-1>", lambda _event: self._edit_line())
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=5)
        for label, command in (
            ("Edit Line", self._edit_line), ("Remove Line", self._remove_line),
            ("Move Up", lambda: self._move_line(-1)), ("Move Down", lambda: self._move_line(1)),
        ):
            ttk.Button(buttons, text=label, command=command).pack(side=tk.LEFT, padx=(0, 6))
        totals = ttk.Frame(body)
        totals.pack(fill=tk.X, pady=5)
        self.items_total_var = tk.StringVar()
        self.purchase_total_var = tk.StringVar()
        self.tax_var = tk.StringVar()
        self.shipping_var = tk.StringVar()
        ttk.Label(totals, textvariable=self.items_total_var).pack(side=tk.LEFT, padx=6)
        for label, variable in (("Tax", self.tax_var), ("Shipping", self.shipping_var)):
            ttk.Label(totals, text=label).pack(side=tk.LEFT, padx=6)
            ttk.Entry(totals, textvariable=variable, width=12).pack(side=tk.LEFT)
            variable.trace_add("write", self._refresh_totals)
        ttk.Label(totals, textvariable=self.purchase_total_var, font=("", 11, "bold")).pack(
            side=tk.RIGHT, padx=6
        )

    def _build_overview(self) -> None:
        body = self.overview_tab.content
        filters = ttk.LabelFrame(body, text="Filters", padding=8)
        filters.pack(fill=tk.X)
        for column in (1, 3, 5):
            filters.columnconfigure(column, weight=1)
        self.period_var = tk.StringVar(value="This Year")
        self.start_var, self.end_var = tk.StringVar(), tk.StringVar()
        self.filter_supplier_var = tk.StringVar(value="All")
        self.filter_category_var = tk.StringVar(value="All")
        self.search_var = tk.StringVar()
        ttk.Label(filters, text="Period").grid(row=0, column=0, padx=5)
        period = ttk.Combobox(filters, textvariable=self.period_var, width=14, state="readonly",
                             values=("This Month", "Last Month", "This Year", "All Dates", "Custom"))
        period.grid(row=0, column=1, sticky="ew")
        period.bind("<<ComboboxSelected>>", lambda _event: self._set_period())
        for column, label, variable in ((2, "From", self.start_var), (4, "To", self.end_var)):
            ttk.Label(filters, text=label).grid(row=0, column=column, padx=5)
            row = ttk.Frame(filters)
            row.grid(row=0, column=column + 1, sticky="ew")
            entry = ttk.Entry(row, textvariable=variable, width=12)
            entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
            entry.bind("<KeyRelease>", lambda _event: self.period_var.set("Custom"))
            ttk.Button(row, text="...", width=3, command=lambda var=variable: self._filter_date(var)).pack(
                side=tk.LEFT, padx=3
            )
        ttk.Label(filters, text="Supplier").grid(row=1, column=0, padx=5, pady=5)
        self.filter_supplier_combo = ttk.Combobox(
            filters, textvariable=self.filter_supplier_var, state="readonly"
        )
        self.filter_supplier_combo.grid(row=1, column=1, sticky="ew")
        ttk.Label(filters, text="Category").grid(row=1, column=2, padx=5)
        self.filter_category_combo = ttk.Combobox(
            filters, textvariable=self.filter_category_var, state="readonly"
        )
        self.filter_category_combo.grid(row=1, column=3, sticky="ew")
        ttk.Label(filters, text="Search").grid(row=1, column=4, padx=5)
        search = ttk.Entry(filters, textvariable=self.search_var)
        search.grid(row=1, column=5, sticky="ew")
        search.bind("<Return>", lambda _event: self.refresh_overview())
        actions = ttk.Frame(filters)
        actions.grid(row=2, column=0, columnspan=6, sticky="w")
        ttk.Button(actions, text="Apply Filters", command=self.refresh_overview).pack(side=tk.LEFT, padx=5)
        ttk.Button(actions, text="Clear", command=self._clear_filters).pack(side=tk.LEFT, padx=5)
        self.show_lines_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(actions, text="Show Item Lines", variable=self.show_lines_var,
                        command=self._render_register).pack(side=tk.LEFT, padx=10)
        self.summary_var = tk.StringVar()
        ttk.Label(body, textvariable=self.summary_var, font=("", 11, "bold")).pack(
            fill=tk.X, pady=8
        )
        self.period_label = tk.StringVar()
        ttk.Label(body, textvariable=self.period_label, style="Hint.TLabel").pack(
            anchor="w", pady=(0, 5)
        )
        panels = ttk.Frame(body)
        panels.pack(fill=tk.X)
        panels.columnconfigure(0, weight=1)
        panels.columnconfigure(1, weight=1)
        chart_frame = ttk.LabelFrame(panels, text="Monthly Recorded Expenses", padding=5)
        chart_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.chart = tk.Canvas(chart_frame, height=120, width=350, highlightthickness=0)
        self.chart.pack(fill=tk.X, expand=True)
        chart_scroll = ttk.Scrollbar(chart_frame, orient=tk.HORIZONTAL, command=self.chart.xview)
        chart_scroll.pack(fill=tk.X)
        self.chart.configure(xscrollcommand=chart_scroll.set)
        self.chart.bind("<Configure>", lambda _event: self._draw_chart())
        summary_frame = ttk.LabelFrame(panels, text="Spending Breakdown", padding=5)
        summary_frame.grid(row=0, column=1, sticky="nsew")
        self.breakdown_var = tk.StringVar(value="Category")
        choice = ttk.Combobox(summary_frame, textvariable=self.breakdown_var,
                             values=("Category", "Supplier"), state="readonly", width=12)
        choice.pack(anchor="w")
        choice.bind("<<ComboboxSelected>>", lambda _event: self._render_breakdown())
        breakdown_table = ttk.Frame(summary_frame)
        breakdown_table.pack(fill=tk.BOTH, expand=True)
        self.breakdown_tree = _tree(
            breakdown_table, (("name", "Category / Supplier", 180), ("amount", "Amount", 95),
                              ("percent", "% of Total", 85)), height=3
        )
        self.breakdown_tree.bind("<Double-1>", self._filter_breakdown)

        register_frame = ttk.LabelFrame(body, text="Purchase Register", padding=5)
        register_frame.pack(fill=tk.BOTH, expand=True, pady=8)
        self.register_tree = _tree(register_frame, (
            ("date", "Date", 95), ("supplier", "Supplier / Payee", 180), ("kind", "Record Type", 120),
            ("reference", "Purchase Reference", 170), ("detail", "Lines / Item", 150),
            ("matching", "Matching Amount", 120), ("whole", "Whole Purchase Total", 135),
        ), height=5)
        self.register_tree.bind("<<TreeviewSelect>>", self._show_details)
        self.register_tree.bind("<Double-1>", lambda _event: self._open_selected())
        self.details_label = tk.StringVar(value="Select a purchase to see all its lines.")
        ttk.Label(body, textvariable=self.details_label, style="Hint.TLabel").pack(anchor="w")
        details_frame = ttk.Frame(body)
        details_frame.pack(fill=tk.X)
        self.details_tree = _tree(details_frame, (
            ("line", "Line", 60), ("part", "Supplier Part #", 125), ("description", "Description", 280),
            ("qty", "Qty", 65), ("price", "Price / Amount", 100),
            ("amount", "Total", 100), ("category", "Category", 120),
        ), height=2)
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(8, 0))
        for label, command in (
            ("Open / Edit", self._open_selected),
            ("Duplicate...", lambda: self._open_selected(duplicate=True)),
            ("Export CSV...", self._export),
        ):
            ttk.Button(buttons, text=label, command=command).pack(side=tk.LEFT, padx=(0, 6))

    def _reload_references(self) -> None:
        self.suppliers = self.store.references("suppliers")
        self.categories = self.store.references("categories")
        self._supplier_choices = self.store.supplier_choices()
        self._supplier_by_name = {row["name"].casefold(): row for row in self.suppliers}
        self._category_by_name = {row["name"]: row for row in self.categories}
        self.supplier_combo.configure(values=[row["name"] for row in self._supplier_choices])
        self.category_combo.configure(values=[
            row["name"] for row in self.categories if row["active"] and row["name"] not in CHARGE_CATEGORIES
        ])
        self.filter_supplier_combo.configure(values=["All"] + [row["name"] for row in self.suppliers])
        self.filter_category_combo.configure(values=["All"] + [row["name"] for row in self.categories])
        self._category_hint()

    def _category_hint(self, *_args) -> None:
        category = getattr(self, "_category_by_name", {}).get(self.category_var.get())
        self.category_hint.set(category["description"] if category else "Choose the item's expense category.")

    def _editor_snapshot(self) -> tuple:
        return (
            self.part_var.get(), self.description.get("1.0", "end-1c"), self.category_var.get(),
            self.mode_var.get(), self.qty_var.get(), self.price_var.get(), self._editing,
        )

    def _snapshot(self) -> tuple:
        return (
            self.purchase.entity_id,
            self.supplier_var.get(), self.date_var.get(), self.reference_var.get(), self.notes_var.get(),
            self.receipt_var.get(), self.tax_var.get(), self.shipping_var.get(), self.paid_from_var.get(),
            self.is_bill_var.get(), self.due_date_var.get(),
            tuple(str(asdict(line)) for line in self.purchase.lines), self._editor_snapshot(),
            self.purchase.kind, tuple(str(asdict(a)) for a in self.purchase.credit_allocations),
        )

    def confirm_discard(self) -> bool:
        if self._snapshot() == self._saved_snapshot:
            return True
        return confirm_unsaved_changes(
            self, "Unsaved Expense", "purchase", self.session_save, lambda: not self.has_unsaved_changes()
        )

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "expense_tracker.purchase"

    def has_unsaved_changes(self) -> bool:
        return self._snapshot() != self._saved_snapshot

    def session_title(self) -> str:
        supplier = self.supplier_var.get().strip() or "new purchase"
        reference = self.reference_var.get().strip()
        return f"Expense - {supplier}" + (f" ({reference})" if reference else "")

    def session_save(self) -> None:
        # A finished-looking pending item is added rather than asked about.
        if self._editor_snapshot() != self._empty_editor and not self._commit_line():
            return
        self._save()

    def _header_variables(self) -> dict[str, tk.Variable]:
        return {
            "supplier": self.supplier_var, "date": self.date_var, "reference": self.reference_var,
            "notes": self.notes_var, "receipt": self.receipt_var, "tax": self.tax_var,
            "shipping": self.shipping_var, "paid_from": self.paid_from_var,
            "is_bill": self.is_bill_var, "due_date": self.due_date_var,
        }

    def _item_variables(self) -> dict[str, tk.Variable]:
        return {
            "part": self.part_var, "category": self.category_var, "mode": self.mode_var,
            "quantity": self.qty_var, "price": self.price_var,
        }

    def session_draft(self) -> dict:
        return {
            "purchase": purchase_to_dict(self.purchase),
            "fields": read_variables(self._header_variables()),
            "item": {
                **read_variables(self._item_variables()),
                "description": self.description.get("1.0", "end-1c"), "editing": self._editing,
            },
        }

    def session_restore(self, draft: dict) -> None:
        self.purchase = purchase_from_dict(draft["purchase"])
        self._write_purchase()
        write_variables(self._header_variables(), draft.get("fields", {}))
        self._toggle_bill_due_date()
        item = draft.get("item", {})
        write_variables({"mode": self.mode_var}, item)
        write_variables(self._item_variables(), item)
        self.description.delete("1.0", tk.END)
        self.description.insert("1.0", item.get("description", ""))
        self._editing = item.get("editing")
        if self._editing:
            self.add_button.configure(text="Update Line")
        self._saved_snapshot = None
        self.status_var.set("Recovered draft - check it, then Save")
        self.notebook.select(self.entry_tab)

    def _reset_editor(self) -> None:
        self._editing = None
        self.part_var.set("")
        self.description.delete("1.0", tk.END)
        self.category_var.set("")
        self.mode_var.set("Per Unit")
        self.qty_var.set("1")
        self.price_var.set("")
        self.add_button.configure(text="Add Line")
        self._empty_editor = self._editor_snapshot()

    def _pricing_changed(self, *_args) -> None:
        flat = self.mode_var.get() == "Flat Amount"
        self.qty_entry.configure(state="disabled" if flat else "normal")
        self.price_label.configure(text="Amount" if flat else "Unit Price")
        self.qty_var.set("" if flat else (self.qty_var.get() or "1"))
        self._preview_line()

    def _preview_line(self, *_args) -> None:
        try:
            price = number(self.price_var.get(), "Price")
            quantity = number(self.qty_var.get(), "Quantity", positive=True) if self.mode_var.get() == "Per Unit" else Decimal(1)
            self.line_total_var.set(f"Line Total: {_cash(money(price * quantity))}")
        except ValueError as error:
            self.line_total_var.set(str(error) if self.price_var.get() else "Line Total: --")

    def _read_line(self) -> ExpenseLine:
        category = self._category_by_name.get(self.category_var.get())
        if category is None or category["name"] in CHARGE_CATEGORIES:
            raise ValueError("Choose an item category.")
        mode = self.mode_var.get()
        line = ExpenseLine(
            category_id=category["id"], supplier_part=self.part_var.get().strip(),
            description=self.description.get("1.0", "end-1c").strip(),
            pricing_mode=mode, price=number(self.price_var.get(), "Price"),
            quantity=number(self.qty_var.get(), "Quantity", positive=True) if mode == "Per Unit" else None,
        )
        if self._editing:
            line.entity_id = self._editing
        line.validate()
        return line

    def _commit_line(self) -> bool:
        try:
            line = self._read_line()
        except ValueError as error:
            messagebox.showerror("Invalid Item", str(error), parent=self)
            return False
        if self._editing:
            position = next(i for i, item in enumerate(self.purchase.lines) if item.entity_id == self._editing)
            self.purchase.lines[position] = line
        else:
            self.purchase.lines.append(line)
        self._reset_editor()
        self._render_lines()
        self.status_var.set("Unsaved changes")
        return True

    def _toggle_bill_due_date(self) -> None:
        self.due_date_entry.state(["!disabled"] if self.is_bill_var.get() else ["disabled"])

    def _selected_line(self) -> ExpenseLine | None:
        selection = self.lines_tree.selection()
        if not selection:
            messagebox.showinfo("Select Item", "Select an item first.", parent=self)
            return None
        return next(line for line in self.purchase.lines if line.entity_id == selection[0])

    def _edit_line(self) -> None:
        line = self._selected_line()
        if line is None:
            return
        if self._editor_snapshot() != self._empty_editor and not messagebox.askyesno(
            "Pending Item", "Discard the pending item edits?", parent=self
        ):
            return
        self._editing = line.entity_id
        self.part_var.set(line.supplier_part)
        self.description.delete("1.0", tk.END)
        self.description.insert("1.0", line.description)
        self.category_var.set(next(row["name"] for row in self.categories if row["id"] == line.category_id))
        self.mode_var.set(line.pricing_mode)
        self.qty_var.set(str(line.quantity) if line.quantity is not None else "")
        self.price_var.set(str(line.price))
        self.add_button.configure(text="Update Line")

    def _remove_line(self) -> None:
        line = self._selected_line()
        if line is not None and messagebox.askyesno("Remove Item", "Remove this item?", parent=self):
            self.purchase.lines.remove(line)
            if self._editing == line.entity_id:
                self._reset_editor()
            self._render_lines()

    def _move_line(self, direction: int) -> None:
        line = self._selected_line()
        if line is None:
            return
        index = self.purchase.lines.index(line)
        target = index + direction
        if 0 <= target < len(self.purchase.lines):
            self.purchase.lines[index], self.purchase.lines[target] = self.purchase.lines[target], line
            self._render_lines()
            self.lines_tree.selection_set(line.entity_id)

    def _render_lines(self) -> None:
        self.lines_tree.delete(*self.lines_tree.get_children())
        categories = {row["id"]: row["name"] for row in self.categories}
        for index, line in enumerate(self.purchase.lines, 1):
            self.lines_tree.insert("", tk.END, iid=line.entity_id, values=(
                index, line.supplier_part, line.description.replace("\n", " "), line.pricing_mode,
                str(line.quantity) if line.quantity is not None else "", str(line.price),
                _cash(line.total), categories[line.category_id],
            ))
        self._refresh_totals()

    def _refresh_totals(self, *_args) -> None:
        self.items_total_var.set(f"Items: {_cash(self.purchase.items_total)}")
        try:
            tax = money(self.tax_var.get(), "Tax") if self.tax_var.get().strip() else ZERO
            shipping = money(self.shipping_var.get(), "Shipping") if self.shipping_var.get().strip() else ZERO
            sign = -1 if self.purchase.kind == "Supplier Credit" else 1
            label = "Credit (expense reduction)" if sign < 0 else "Purchase Total"
            self.purchase_total_var.set(f"{label}: {_cash(sign * (self.purchase.items_total + tax + shipping))}")
        except ValueError as error:
            self.purchase_total_var.set(str(error))

    def _read_purchase(self) -> None:
        self.purchase.expense_date = iso_date(self.date_var.get())
        self.purchase.reference = self.reference_var.get().strip()
        self.purchase.notes = self.notes_var.get().strip()
        self.purchase.paid_from = self.paid_from_var.get()
        self.purchase.is_bill = self.is_bill_var.get()
        self.purchase.due_date = self.due_date_var.get().strip()
        self.purchase.tax = money(self.tax_var.get(), "Tax") if self.tax_var.get().strip() else None
        self.purchase.shipping = money(self.shipping_var.get(), "Shipping") if self.shipping_var.get().strip() else None
        name = self.supplier_var.get().strip()
        self._reload_references()
        supplier = self._supplier_by_name.get(name.casefold())
        if not name:
            raise ValueError("Choose a supplier / payee.")
        if supplier is None:
            choice = next((row for row in self._supplier_choices if row["name"].casefold() == name.casefold()), None)
            if choice is None and not messagebox.askyesno(
                "New Supplier", f"Add {name!r} to the supplier list?", parent=self,
            ):
                raise ValueError("Choose an existing supplier or add the new one.")
            identity = (self.store.resolve_supplier(choice["name"]) if choice
                        else self.store.save_reference("suppliers", name))
            self._reload_references()
            supplier = next(row for row in self.suppliers if row["id"] == identity)
        self.purchase.supplier_id = supplier["id"]

    def _write_purchase(self) -> None:
        self.kind_var.set(self.purchase.kind)
        self.paid_from_var.set(self.purchase.paid_from)
        self.is_bill_var.set(self.purchase.is_bill)
        self.due_date_var.set(self.purchase.due_date)
        self._toggle_bill_due_date()
        self.bill_check.state(["disabled"] if self.purchase.kind == "Supplier Credit" else ["!disabled"])
        self.paid_from_combo.state(["disabled"] if self.purchase.kind == "Supplier Credit" else ["!disabled"])
        self.credit_button.state(["!disabled"] if self.purchase.kind == "Supplier Credit" else ["disabled"])
        self.credit_summary.set("Paid from: choose Owner personal funds only when the owner paid and was not "
                                "repaid; Finance then needs no bank match. If the business repaid the owner, "
                                "keep Business account and match the repayment.")
        if self.purchase.kind == "Supplier Credit":
            self.credit_summary.set("Enter positive amounts. Credit reduces recorded costs on its issue date. "
                                    "Linking an original purchase is not settlement. Match actual bank refunds "
                                    "in Finance > Reconciliation; applying to a new purchase is noncash.")
            if self.store.load(self.purchase.entity_id) is not None:
                status = self.store.credit_status(self.purchase.entity_id)
                self.credit_summary.set(self.credit_summary.get() +
                    f" Saved: applied {_cash(status['applied'])}; bank matched {_cash(status['bank_matched'])}; "
                    f"remaining {_cash(status['remaining'])}. Bank matches may need source recheck.")
        supplier = next((row for row in self.suppliers if row["id"] == self.purchase.supplier_id), None)
        self.supplier_var.set(supplier["name"] if supplier else "")
        self.date_var.set(self.purchase.expense_date)
        self.reference_var.set(self.purchase.reference)
        self.notes_var.set(self.purchase.notes)
        self._receipt_root = _document_root()
        self.receipt_var.set(self.purchase.receipt)
        self.tax_var.set(str(self.purchase.tax) if self.purchase.tax is not None else "")
        self.shipping_var.set(str(self.purchase.shipping) if self.purchase.shipping is not None else "")
        self._reset_editor()
        self._render_lines()

    def _apply_pending(self) -> bool:
        if self._editor_snapshot() == self._empty_editor:
            return True
        apply = messagebox.askyesnocancel(
            "Pending Item", "Apply the pending item before continuing?\n\n"
            "Yes: add/update it. No: discard it. Cancel: keep editing.", parent=self
        )
        if apply is None:
            return False
        if apply:
            return self._commit_line()
        self._reset_editor()
        return True

    def _save(self) -> None:
        if not self._apply_pending():
            return
        try:
            self._read_purchase()
            self.purchase.validate()
            duplicates = self.store.duplicate_references(self.purchase)
            if duplicates and not messagebox.askyesno(
                "Possible Duplicate",
                f"{len(duplicates)} other purchase(s) use this supplier and reference.\nSave anyway?",
                parent=self,
            ):
                return
            self.purchase.receipt = self._file_receipt()
            self.store.save(self.purchase)
            self._write_purchase()
            self._saved_snapshot = self._snapshot()
            self.status_var.set("Saved")
            self.refresh_overview()
        except (ValueError, DatabaseError, DocumentStoreError) as error:
            messagebox.showerror("Expense Save Failed", str(error), parent=self)

    def _file_receipt(self) -> str:
        """The receipt link to save, copying a new receipt into 300 FINANCE/RECEIPTS/<year>."""
        link = self.receipt_var.get().strip()
        if not link or is_root_relative(link):
            return link
        self._receipt_root = _document_root()
        source = Path(link)
        if self._receipt_root is None:
            return link
        if to_relative(self._receipt_root, source) is not None:
            return make_link(source, self._receipt_root)
        if not source.is_file():
            raise ValueError(f"The receipt file was not found:\n{source}")
        name = f"{self.purchase.expense_date} - {self.supplier_var.get().strip()} - {source.name}"
        folder = ensure_folder(self._receipt_root, receipts_folder(self.purchase.expense_date))
        return make_link(copy_into_folder(source, folder, name).path, self._receipt_root)

    def _open_receipt(self) -> None:
        path = self.receipt_field.path()
        if path is None or not path.is_file():
            message = "No receipt is attached." if not self.receipt_var.get().strip() else (
                "The receipt file cannot be found on this computer. Check that the document folder "
                "is available (Database > Document Folder...) or attach the receipt again."
            )
            messagebox.showinfo("Open Receipt", message, parent=self)
            return
        try:
            open_file(path)
        except OSError as error:
            messagebox.showerror("Open Receipt", str(error), parent=self)

    def _new(self) -> None:
        self._new_record("Expense")

    def _new_credit(self) -> None:
        self._new_record("Supplier Credit")

    def _new_record(self, kind: str) -> None:
        if not self.confirm_discard():
            return
        self.purchase = Purchase(kind=kind)
        self._write_purchase()
        self._saved_snapshot = self._snapshot()
        self.status_var.set(f"New {kind.lower()} - not saved")

    def _credit_allocations(self) -> None:
        try:
            self._read_purchase()
            targets = [p for p in self.store.all_purchases()
                       if p.kind == "Expense" and p.supplier_id == self.purchase.supplier_id]
            dialog = _CreditAllocationDialog(self, targets, self.purchase.credit_allocations)
            if dialog.result is not None:
                self.purchase.credit_allocations = dialog.result
                self.status_var.set("Unsaved credit links / applications - Save to apply")
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Credit Allocations", str(error), parent=self)

    def _browse(self) -> None:
        self._clear_filters()
        self.notebook.select(self.overview_tab)
        self.details_label.set("Select a purchase, then Open / Edit (or double-click).")

    def _duplicate_current(self) -> None:
        if not self._apply_pending():
            return
        try:
            self._read_purchase()
            self.purchase.validate()
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Cannot Duplicate Expense", str(error), parent=self)
            return
        if not self.confirm_discard():
            return
        self.purchase = self.purchase.duplicate()
        self._write_purchase()
        self.status_var.set("Duplicate - check date and reference, then Save")

    def _filter_date(self, variable: tk.StringVar) -> None:
        def chosen(value: str) -> None:
            self.period_var.set("Custom")
            variable.set(value)
        DatePicker(self, variable.get(), chosen, "Filter Date")

    def _set_period(self) -> None:
        if self.period_var.get() != "Custom":
            start, end = period_dates(self.period_var.get())
            self.start_var.set(start)
            self.end_var.set(end)
        self.refresh_overview()

    def _clear_filters(self) -> None:
        self.period_var.set("All Dates")
        self.filter_supplier_var.set("All")
        self.filter_category_var.set("All")
        self.search_var.set("")
        self._set_period()

    def refresh_overview(self) -> bool:
        try:
            self._reload_references()
            supplier_name = self.filter_supplier_var.get()
            category_name = self.filter_category_var.get()
            supplier = self._supplier_by_name.get(supplier_name.casefold())
            category = self._category_by_name.get(category_name)
            if supplier_name != "All" and supplier is None:
                raise ValueError("Choose a valid supplier filter.")
            if category_name != "All" and category is None:
                raise ValueError("Choose a valid category filter.")
            filters = Filters(
                start=iso_date(self.start_var.get(), "From date") if self.start_var.get().strip() else "",
                end=iso_date(self.end_var.get(), "To date") if self.end_var.get().strip() else "",
                supplier_id=supplier["id"] if supplier_name != "All" and supplier else "",
                category_id=category["id"] if category_name != "All" and category else "",
                search=self.search_var.get(),
            )
            filters.validate()
            purchases = self.store.all_purchases()
            self._purchases = {purchase.entity_id: purchase for purchase in purchases}
            self._all_rows = expense_rows(purchases, self.suppliers, self.categories)
            self._filtered = filtered_rows(self._all_rows, filters)
            total = sum((row.amount for row in self._filtered), ZERO)
            tax = sum((row.amount for row in self._filtered if row.category == "TAX"), ZERO)
            shipping = sum((row.amount for row in self._filtered if row.category == "SHIPPING"), ZERO)
            count = len({row.purchase_id for row in self._filtered})
            self.summary_var.set(
                f"Total Recorded: {_cash(total)}     Purchases: {count}     "
                f"Tax: {_cash(tax)}     Shipping: {_cash(shipping)}"
            )
            self.period_label.set(
                f"Applied period: {filters.start or 'Beginning'} through {filters.end or 'Latest'}"
                f"  |  Supplier: {supplier_name}  |  Category: {category_name}"
                f"  |  Search: {filters.search or '(none)'}"
                "  |  Recorded expenses, not payment tracking."
            )
            self._render_register()
            self._render_breakdown()
            self._draw_chart()
            return True
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Expense Overview Failed", str(error), parent=self)
            return False

    def _render_register(self) -> None:
        selected = self._selected_purchase_id()
        self.register_tree.delete(*self.register_tree.get_children())
        self._register_purchase.clear()
        groups = defaultdict(list)
        for row in self._filtered:
            groups[row.purchase_id].append(row)
        for identity, rows in groups.items():
            purchase = self._purchases[identity]
            first = rows[0]
            if self.show_lines_var.get():
                for row in rows:
                    self.register_tree.insert("", tk.END, iid=row.line_id, values=(
                        row.expense_date, row.supplier, purchase.kind, row.reference,
                        f"{row.line}: {row.description or row.supplier_part}", _cash(row.amount),
                        _cash(purchase.signed_total),
                    ))
                    self._register_purchase[row.line_id] = identity
            else:
                self.register_tree.insert("", tk.END, iid=identity, values=(
                    first.expense_date, first.supplier, purchase.kind, first.reference, len(rows),
                    _cash(sum((row.amount for row in rows), ZERO)), _cash(purchase.signed_total),
                ))
                self._register_purchase[identity] = identity
        match = next((key for key, value in self._register_purchase.items() if value == selected), None)
        if match:
            self.register_tree.selection_set(match)
        self._show_details()

    def _selected_purchase_id(self) -> str | None:
        selection = self.register_tree.selection()
        return self._register_purchase.get(selection[0]) if selection else None

    def _show_details(self, _event=None) -> None:
        self.details_tree.delete(*self.details_tree.get_children())
        identity = self._selected_purchase_id()
        if identity is None:
            self.details_label.set("Select a purchase to see all its lines.")
            return
        purchase = self._purchases[identity]
        links = "; ".join(f"{a.purpose}: {a.purchase_id} {_cash(a.amount)} {a.applied_date}"
                          for a in purchase.credit_allocations)
        self.details_label.set(
            f"{purchase.kind} details (including lines outside the filter): {_cash(purchase.signed_total)}"
            f"  |  Paid from: {purchase.paid_from}"
            f"  |  Notes: {purchase.notes or '(none)'}"
            + (f"  |  Credit links: {links}" if links else "")
        )
        for row in self._all_rows:
            if row.purchase_id == identity:
                self.details_tree.insert("", tk.END, values=(
                    row.line, row.supplier_part, row.description.replace("\n", " "),
                    str(row.quantity) if row.quantity is not None else "", str(row.price),
                    _cash(row.amount), row.category,
                ))

    def _open_selected(self, duplicate: bool = False) -> None:
        identity = self._selected_purchase_id()
        if identity is None:
            messagebox.showinfo("Select Purchase", "Select a purchase first.", parent=self)
            return
        self.open_purchase_id(identity, duplicate=duplicate)

    def open_purchase_id(self, identity: str, *, duplicate: bool = False) -> bool:
        """Open a saved purchase for Finance drill-down, preserving the discard guard."""
        if not self.confirm_discard():
            return False
        try:
            purchase = self.store.load(identity)
            if purchase is None:
                raise ValueError("This purchase no longer exists. Refresh the overview.")
            self.purchase = purchase.duplicate() if duplicate else purchase
            self._write_purchase()
            if not duplicate:
                self._saved_snapshot = self._snapshot()
            self.status_var.set("Duplicate - check date and reference, then Save" if duplicate else "Saved")
            self.notebook.select(self.entry_tab)
            return True
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Expense Open Failed", str(error), parent=self)
            return False

    def _render_breakdown(self) -> None:
        self.breakdown_tree.delete(*self.breakdown_tree.get_children())
        field = self.breakdown_var.get().lower()
        total = sum((row.amount for row in self._filtered), ZERO)
        for name, amount in breakdown(self._filtered, field):
            self.breakdown_tree.insert("", tk.END, values=(
                name, _cash(amount), f"{amount / total * 100:.1f}%" if total else "0.0%",
            ))

    def _filter_breakdown(self, _event=None) -> None:
        selected = self.breakdown_tree.selection()
        if selected:
            name = self.breakdown_tree.item(selected[0], "values")[0]
            variable = self.filter_category_var if self.breakdown_var.get() == "Category" else self.filter_supplier_var
            variable.set(name)
            self.refresh_overview()

    def _draw_chart(self) -> None:
        colors = palette()
        self.chart.configure(background=colors["field"])
        self.chart.delete("all")
        months = breakdown(self._filtered, "month")
        width = max(self.chart.winfo_width(), 350, len(months) * 85 + 25)
        self.chart.configure(scrollregion=(0, 0, width, 120))
        if not months:
            self.chart.create_text(175, 65, text="No recorded expenses in this selection.", fill=colors["hint"])
            return
        maximum = max(abs(value) for _, value in months) or Decimal(1)
        slot = (width - 20) / len(months)
        for index, (month, amount) in enumerate(months):
            x = 10 + slot * index
            baseline = 60
            top = baseline - float(amount / maximum) * 30
            self.chart.create_rectangle(x + 12, min(top, baseline), x + slot - 12, max(top, baseline),
                                        fill=colors["success"] if amount < 0 else colors["select_bg"], outline="")
            self.chart.create_text(x + slot / 2, top - 10, text=_cash(amount), fill=colors["fg"], font=("", 8))
            self.chart.create_text(x + slot / 2, 105, text=month, fill=colors["fg"], font=("", 8))

    def _export(self) -> None:
        if not self.refresh_overview():
            return
        if not self._filtered:
            messagebox.showinfo("No Expenses", "There are no matching expense lines to export.", parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self, title="Export Filtered Expense Lines", defaultextension=".csv",
            initialdir=str(finance_export_folder()),
            initialfile=f"expenses-{date.today().isoformat()}.csv", filetypes=[("CSV files", "*.csv")],
        )
        if path:
            try:
                export_csv(Path(path), self._filtered)
            except OSError as error:
                messagebox.showerror("Expense Export Failed", str(error), parent=self)
                return
            messagebox.showinfo("Expenses Exported", f"Exported {len(self._filtered)} lines to:\n{path}", parent=self)

    def manage_references(self, kind: str) -> None:
        try:
            supplier_id = self._supplier_by_name.get(self.supplier_var.get().strip().casefold(), {}).get("id")
            category_id = self._category_by_name.get(self.category_var.get(), {}).get("id")
            filter_supplier_id = self._supplier_by_name.get(self.filter_supplier_var.get().casefold(), {}).get("id")
            filter_category_id = self._category_by_name.get(self.filter_category_var.get(), {}).get("id")
            _ReferenceDialog(self, kind)
            # Renames update displayed labels without discarding the in-memory purchase.
            supplier = next((row for row in self.store.references("suppliers")
                             if row["id"] == supplier_id), None)
            category = next((row for row in self.store.references("categories")
                             if row["id"] == category_id), None)
            self._reload_references()
            if supplier:
                self.supplier_var.set(supplier["name"])
            if category:
                self.category_var.set(category["name"])
            for rows, identity, variable in (
                (self.suppliers, filter_supplier_id, self.filter_supplier_var),
                (self.categories, filter_category_id, self.filter_category_var),
            ):
                renamed = next((row for row in rows if row["id"] == identity), None)
                if renamed:
                    variable.set(renamed["name"])
            self._render_lines()
            self.refresh_overview()
        except DatabaseError as error:
            messagebox.showerror("Expense Settings Failed", str(error), parent=self)

    def _tab_changed(self, _event=None) -> None:
        if self.notebook.select() == str(self.overview_tab):
            self.refresh_overview()

    def _on_map(self, event) -> None:
        if event.widget is self:
            self.refresh_overview()


class _CreditAllocationDialog(simpledialog.Dialog):
    def __init__(self, parent, purchases, allocations):
        self.purchases = {f"{p.expense_date} | {p.reference or '(no reference)'} | "
                          f"{_cash(p.total)} | {p.entity_id}": p for p in purchases}
        self.allocations = list(allocations)
        super().__init__(parent, "Supplier Credit Links / Applications")

    def body(self, master):
        ttk.Label(master, text="Related Purchase links the original cost only (not payment).\n"
                  "Applied to Purchase records noncash settlement of a different/unpaid purchase.\n"
                  "Bank refunds are matched separately in Finance. Changes take effect only after Save.",
                  wraplength=700).pack(anchor="w")
        self.target = tk.StringVar()
        chooser = ttk.Combobox(master, textvariable=self.target, values=list(self.purchases),
                               state="readonly", width=90)
        chooser.pack(fill="x", pady=5)
        self.purpose = tk.StringVar(value="Related Purchase")
        ttk.Combobox(master, textvariable=self.purpose, state="readonly",
                     values=("Related Purchase", "Applied to Purchase")).pack(fill="x")
        self.value = tk.StringVar()
        self.when = tk.StringVar(value=date.today().isoformat())
        fields = ttk.Frame(master)
        fields.pack(fill="x", pady=5)
        ttk.Label(fields, text="Positive amount").pack(side="left")
        ttk.Entry(fields, textvariable=self.value, width=15).pack(side="left", padx=5)
        ttk.Label(fields, text="Applied date (YYYY-MM-DD; applications only)").pack(side="left")
        ttk.Entry(fields, textvariable=self.when, width=15).pack(side="left", padx=5)
        self.listing = tk.Listbox(master, width=100, height=8, exportselection=False)
        self.listing.pack(fill="both", expand=True)
        buttons = ttk.Frame(master)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Add / Replace", command=self.add).pack(side="left")
        ttk.Button(buttons, text="Remove Selected", command=self.remove).pack(side="left", padx=5)
        self.render()
        return chooser

    def render(self):
        self.listing.delete(0, tk.END)
        labels = {p.entity_id: f"{p.expense_date} {p.reference or p.entity_id}"
                  for p in self.purchases.values()}
        for a in self.allocations:
            self.listing.insert(tk.END, f"{a.purpose} | {labels.get(a.purchase_id, a.purchase_id)} | "
                                f"{_cash(a.amount)} | {a.applied_date}")

    def add(self):
        try:
            if self.target.get() not in self.purchases:
                raise ValueError("Choose a purchase from the same supplier.")
            a = CreditAllocation(self.purchases[self.target.get()].entity_id,
                                 money(self.value.get()), self.purpose.get(),
                                 self.when.get().strip() if self.purpose.get() == "Applied to Purchase" else "")
            a.validate()
            self.allocations = [old for old in self.allocations
                                if (old.purchase_id, old.purpose) != (a.purchase_id, a.purpose)]
            self.allocations.append(a)
            self.render()
        except ValueError as error:
            messagebox.showerror("Credit Allocation", str(error), parent=self)

    def remove(self):
        selected = self.listing.curselection()
        if selected:
            self.allocations.pop(selected[0])
            self.render()

    def apply(self):
        self.result = self.allocations


class _ReferenceDialog:
    def __init__(self, parent: ExpenseTrackerFrame, kind: str) -> None:
        self.kind = kind
        self.store = parent.store
        self.identity: str | None = None
        self.dialog = tk.Toplevel(parent)
        self.dialog.title("Manage Suppliers / Payees" if kind == "suppliers" else "Manage Categories")
        self.dialog.transient(parent.winfo_toplevel())
        self.dialog.geometry("720x440")
        frame = ttk.Frame(self.dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        table = ttk.Frame(frame)
        table.pack(fill=tk.BOTH, expand=True)
        self.tree = _tree(table, (
            ("name", "Name", 180), ("description", "Description", 320), ("active", "Active", 60),
        ))
        self.tree.bind("<<TreeviewSelect>>", self._select)
        self.name_var, self.description_var = tk.StringVar(), tk.StringVar()
        self.active_var = tk.BooleanVar(value=True)
        for label, variable in (("Name", self.name_var), ("Description", self.description_var)):
            row = ttk.Frame(frame)
            row.pack(fill=tk.X, pady=4)
            ttk.Label(row, text=label, width=12).pack(side=tk.LEFT)
            ttk.Entry(row, textvariable=variable).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Checkbutton(frame, text="Active (available for new purchases)", variable=self.active_var).pack(anchor="w")
        ttk.Label(frame, text="Inactive entries remain visible in history. Tax and Shipping are reserved.",
                  style="Hint.TLabel").pack(anchor="w", pady=5)
        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="New", command=self._new).pack(side=tk.LEFT)
        SaveButton(buttons, text="Save", command=self._save).pack(side=tk.LEFT, padx=6)
        ttk.Button(buttons, text="Close", command=self._close).pack(side=tk.RIGHT)
        self.dialog.protocol("WM_DELETE_WINDOW", self._close)
        self.dialog.bind("<Escape>", lambda _event: self._close())
        self._refresh()
        self._saved = self._snapshot()
        center_window(self.dialog, parent)
        self.dialog.grab_set()
        self.dialog.wait_window()

    def _snapshot(self) -> tuple:
        return self.name_var.get(), self.description_var.get(), self.active_var.get()

    def _discard(self) -> bool:
        return self._snapshot() == self._saved or messagebox.askyesno(
            "Unsaved Settings", "Discard unsaved reference edits?", parent=self.dialog
        )

    def _refresh(self) -> None:
        self.rows = self.store.references(self.kind)
        self.tree.delete(*self.tree.get_children())
        for row in self.rows:
            self.tree.insert("", tk.END, iid=row["id"], values=(
                row["name"], row["description"], "Yes" if row["active"] else "No",
            ))

    def _select(self, _event=None) -> None:
        selected = self.tree.selection()
        if not selected or selected[0] == self.identity:
            return
        if not self._discard():
            if self.identity:
                self.tree.selection_set(self.identity)
            else:
                self.tree.selection_remove(*selected)
            return
        row = next(row for row in self.rows if row["id"] == selected[0])
        self.identity = row["id"]
        self.name_var.set(row["name"])
        self.description_var.set(row["description"])
        self.active_var.set(bool(row["active"]))
        self._saved = self._snapshot()

    def _new(self) -> None:
        if self._discard():
            self.identity = None
            self.tree.selection_remove(*self.tree.selection())
            self.name_var.set("")
            self.description_var.set("")
            self.active_var.set(True)
            self._saved = self._snapshot()

    def _save(self) -> None:
        try:
            self.identity = self.store.save_reference(
                self.kind, self.name_var.get(), self.description_var.get(),
                entity_id=self.identity, active=self.active_var.get(),
            )
            self._saved = self._snapshot()
            self._refresh()
            self.tree.selection_set(self.identity)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Reference Save Failed", str(error), parent=self.dialog)

    def _close(self) -> None:
        if self._discard():
            self.dialog.destroy()
