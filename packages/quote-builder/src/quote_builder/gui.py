"""Quote Builder's screen: customer/quote header, a loaded Part Builder part build (Part Cost
snapshot), and quantity-tier pricing - the second half of the original workbook's "Quote
Sheet" tab (the first half, describing how the part is built, lives in Part Builder).
"""

from __future__ import annotations

import calendar
import json
import tkinter as tk
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from tkinter import messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText

from customer_registry.folders import ensure_quotes_folder
from customer_registry.picker import customer_combobox
from customer_registry.persistence import CustomerStore
from employee_registry.persistence import EmployeeStore
from employee_registry.gui import show_registry
from part_builder.operation_rates import OperationRates
from part_builder.part_model import ASSEMBLY_PRICING_POLICIES
from dataclasses import replace
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError, copy_into_folder
from qms_common.documents import downloads_folder
from qms_common.generated_files import generated_destination, show_generated_files
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.number_input import positive_whole_number
from qms_common.record_picker import RecordPicker as _RecordPicker
from qms_common.search_field import RecordSearch, SearchField, searchable_combobox
from qms_common.report_widgets import ScrollableTab
from qms_common.session import jsonable, read_variables, write_variables
from qms_common.theme import add_theme_listener
from qms_common.unsaved_changes import confirm_unsaved_changes

from part_builder.persistence import PartBuildStore
from part_builder.lifecycle import confirm_part_id, confirm_part_identity, confirm_part_use
from .margin import MARGIN_FILLS, load_margin_limits, margin, margin_band, margin_text
from .margin_settings import add_margin_limits_listener
from .quote_model import (
    DEFAULT_ROUNDING_INCREMENT,
    MARKUP_REFERENCE_PERCENTAGES,
    QUANTITY_PRESETS,
    Quote,
    QuantityTier,
)
from .persistence import QuoteSettingsStore, QuoteStore
from .followup import FollowUpStore
from .followup_window import open_follow_up
from .report_generator import default_report_filename, generate_report
from .history_dialog import QuoteHistoryDialog


_ASSEMBLY_PRICE_LABELS = {
    "component_quantities": "Component qty",
    "assembly_quantity": "Assembly qty",
    "commodity": "Commodity",
}


def _to_float(text: str, label: str) -> float:
    text = text.strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError as error:
        raise ValueError(f"{label} must be a number.") from error


def _to_int(text: str, label: str) -> int:
    return positive_whole_number(text, label)


class _QuantityTierDialog:
    """Add/Edit dialog for one Quantity & Pricing table row."""

    def __init__(self, parent: tk.Misc, tier: QuantityTier | None = None) -> None:
        self.result: QuantityTier | None = None

        dialog = tk.Toplevel(parent)
        self._dialog = dialog
        dialog.title("Edit Quantity Tier" if tier else "Add Quantity Tier")
        dialog.transient(parent)
        dialog.resizable(False, False)

        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="Quantity *").grid(row=0, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.quantity = ttk.Entry(form, width=20)
        self.quantity.grid(row=0, column=1, sticky=tk.EW, pady=4)

        ttk.Label(form, text="Markup %").grid(row=1, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.markup_percent = ttk.Entry(form, width=20)
        self.markup_percent.insert(0, "0")
        self.markup_percent.grid(row=1, column=1, sticky=tk.EW, pady=4)

        if tier is not None:
            self.quantity.insert(0, str(tier.quantity))
            self.markup_percent.delete(0, tk.END)
            self.markup_percent.insert(0, str(tier.markup_percent))

        actions = ttk.Frame(form)
        actions.grid(row=2, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save", command=self._save).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.bind("<Return>", lambda _event: self._save())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        self.quantity.focus_set()
        dialog.wait_window()

    def _save(self) -> None:
        try:
            quantity = _to_int(self.quantity.get(), "Quantity")
            markup_percent = _to_float(self.markup_percent.get(), "Markup %")
        except ValueError as error:
            messagebox.showerror("Add Quantity Tier", str(error), parent=self._dialog)
            return

        self.result = QuantityTier(quantity=quantity, markup_percent=markup_percent)
        self._dialog.destroy()


class _QuoteSettingsDialog:
    """Edit shared pricing and PDF closing-message preferences."""

    def __init__(self, parent: tk.Misc, rounding_increment: float, closing_messages: tuple[str, ...]) -> None:
        self.result: float | None = None

        dialog = tk.Toplevel(parent)
        self._dialog = dialog
        dialog.title("Quote Builder Settings")
        dialog.transient(parent)
        dialog.resizable(True, True)

        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)
        form.columnconfigure(1, weight=1)
        form.rowconfigure(4, weight=1)

        ttk.Label(form, text="Price Each Rounding Increment *").grid(
            row=0, column=0, sticky=tk.W, padx=(0, 12), pady=4
        )
        self.rounding_increment = ttk.Entry(form, width=20)
        self.rounding_increment.insert(0, str(rounding_increment))
        self.rounding_increment.grid(row=0, column=1, sticky=tk.EW, pady=4)
        ttk.Label(
            form,
            text="Every Price Each rounds up to the next multiple of this amount (e.g. 0.50, 1.00, 0.25).",
            wraplength=320,
            style="Hint.TLabel",
        ).grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))

        ttk.Label(form, text="Quote Closing Messages").grid(
            row=2, column=0, columnspan=2, sticky=tk.W, pady=(8, 4)
        )
        ttk.Label(
            form,
            text="One message per line. Each PDF randomly uses one. Clear all lines for no closing message.",
            wraplength=520, style="Hint.TLabel",
        ).grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))
        self.closing_messages = ScrolledText(form, width=72, height=15, wrap=tk.WORD, undo=True)
        self.closing_messages.insert("1.0", "\n".join(closing_messages))
        self.closing_messages.grid(row=4, column=0, columnspan=2, sticky=tk.NSEW)

        actions = ttk.Frame(form)
        actions.grid(row=5, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save", command=self._save).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        self.rounding_increment.focus_set()
        dialog.wait_window()

    def _save(self) -> None:
        try:
            rounding_increment = _to_float(self.rounding_increment.get(), "Rounding Increment")
            QuoteSettingsStore.save_settings(
                rounding_increment, self.closing_messages.get("1.0", "end-1c")
            )
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror(
                "Quote Builder Settings", f"Could not save settings:\n{error}", parent=self._dialog
            )
            return

        self.result = rounding_increment
        self._dialog.destroy()



class _DatePicker:
    """Small dependency-free calendar dialog that writes an ISO date to its caller."""

    def __init__(self, parent: tk.Misc, initial_date: str, on_select) -> None:
        self._on_select = on_select
        try:
            selected = date.fromisoformat(initial_date)
        except ValueError:
            selected = date.today()
        self._year = selected.year
        self._month = selected.month

        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Choose Date Required")
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)

        frame = ttk.Frame(self._dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        navigation = ttk.Frame(frame)
        navigation.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(navigation, text="<", width=3, command=lambda: self._change_month(-1)).pack(side=tk.LEFT)
        self._month_label = ttk.Label(navigation, anchor=tk.CENTER, font=("", 10, "bold"))
        self._month_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(navigation, text=">", width=3, command=lambda: self._change_month(1)).pack(side=tk.RIGHT)
        self._calendar_frame = ttk.Frame(frame)
        self._calendar_frame.pack()
        self._refresh()

        ttk.Button(frame, text="Cancel", command=self._dialog.destroy).pack(anchor=tk.E, pady=(10, 0))
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _change_month(self, offset: int) -> None:
        month_index = self._year * 12 + self._month - 1 + offset
        self._year, month = divmod(month_index, 12)
        self._month = month + 1
        self._refresh()

    def _refresh(self) -> None:
        for child in self._calendar_frame.winfo_children():
            child.destroy()
        self._month_label.configure(text=f"{calendar.month_name[self._month]} {self._year}")
        for column, day_name in enumerate(("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")):
            ttk.Label(self._calendar_frame, text=day_name, width=4, anchor=tk.CENTER).grid(
                row=0, column=column, padx=1, pady=1
            )
        for week_row, week in enumerate(calendar.monthcalendar(self._year, self._month), start=1):
            for column, day_number in enumerate(week):
                if day_number == 0:
                    continue
                ttk.Button(
                    self._calendar_frame,
                    text=str(day_number),
                    width=4,
                    command=lambda number=day_number: self._select(number),
                ).grid(row=week_row, column=column, padx=1, pady=1)

    def _select(self, day_number: int) -> None:
        self._on_select(date(self._year, self._month, day_number).isoformat())
        self._dialog.destroy()


class _MarkupReferenceDialog:
    """Workbook-style reference of markup percentages and resulting unit sell prices."""

    def __init__(
        self,
        parent: tk.Misc,
        value_add_cost: float,
        other_cost: float,
        current_markup: float,
        on_apply,
        quantity: int = 1,
        service_operations: list | None = None,
        rounding_increment: float = DEFAULT_ROUNDING_INCREMENT,
        price_for_markup=None,
    ) -> None:
        self._on_apply = on_apply
        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Value-Add Markup Reference")
        self._dialog.transient(parent)
        self._dialog.geometry("360x520")
        self._dialog.minsize(300, 360)

        frame = ttk.Frame(self._dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text=(
                f"Markup applies to Value Add ${value_add_cost:.2f}; "
                f"Other Charges ${other_cost:.2f} are added after. "
                "For assemblies, each component follows the saved policy and its applicable quantity tier."
            ),
            wraplength=320,
        ).pack(anchor=tk.W, pady=(0, 8))
        columns = ("markup", "price")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=16)
        self.tree.heading("markup", text="Markup %")
        self.tree.heading("price", text="Sell Price / Each")
        self.tree.column("markup", width=110, anchor=tk.CENTER)
        self.tree.column("price", width=150, anchor=tk.E)
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        for index, markup in enumerate(MARKUP_REFERENCE_PERCENTAGES):
            tier = QuantityTier(quantity=quantity, markup_percent=markup)
            self.tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(
                    f"{markup:g}%",
                    f"${(price_for_markup(markup) if price_for_markup else tier.price_each(value_add_cost, other_cost, service_operations, rounding_increment)):.2f}",
                ),
            )
            if markup == current_markup:
                self.tree.selection_set(str(index))
                self.tree.see(str(index))
        self.tree.bind("<Double-1>", lambda _event: self._apply())

        actions = ttk.Frame(self._dialog, padding=(12, 8, 12, 12))
        actions.pack(fill=tk.X)
        ttk.Button(actions, text="Close", command=self._dialog.destroy).pack(side=tk.RIGHT)
        ttk.Button(actions, text="Apply to Selected Tier", command=self._apply).pack(
            side=tk.RIGHT, padx=(0, 8)
        )
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _apply(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Markup Reference", "Select a markup percentage first.", parent=self._dialog)
            return
        markup = MARKUP_REFERENCE_PERCENTAGES[int(selection[0])]
        self._on_apply(markup)
        self._dialog.destroy()


class QuoteBuilderFrame(ttk.Frame):
    """The Quote Builder tab: customer/quote header, a loaded part build's Part Cost, and a
    Quantity & Pricing table producing a Price Each per quantity tier."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, padding=16)
        self.quote = Quote(salesperson_id=QuoteSettingsStore.get_default_salesperson_id())
        self.current_quote_id: str | None = None
        # Set when a PDF is generated before the quote is saved; applied when it is first saved.
        self._pending_sent_date: date | None = None
        self.rounding_increment = self._load_rounding_increment()
        self.margin_limits = load_margin_limits()  # read again on New/Open Quote, not on every repaint
        self._build_ui()
        self._write_header_from_quote()
        self._refresh_pricing()
        self._refresh_line_items()
        self._set_session_saved()
        add_margin_limits_listener(self, self._reload_margin_limits)

    @staticmethod
    def _load_rounding_increment() -> float:
        try:
            return QuoteSettingsStore.get_rounding_increment()
        except (DatabaseError, OSError, ValueError):
            return DEFAULT_ROUNDING_INCREMENT

    # ==================================================
    # UI
    # ==================================================

    def _build_ui(self) -> None:
        self.scroll_area = ScrollableTab(self)
        self.scroll_area.pack(fill=tk.BOTH, expand=True)
        body = self.scroll_area.content
        body.configure(padding=0)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill=tk.X, pady=(0, 12))
        ttk.Button(toolbar, text="New Quote", command=self._new_quote).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="Open...", command=self._open_quote).pack(side=tk.LEFT, padx=(8, 0))
        SaveButton(toolbar, text="Save", command=self._save_quote).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="Settings...", command=self._open_settings).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="Follow-up...", command=self._open_follow_up).pack(side=tk.LEFT, padx=(8, 0))
        self.file_label = ttk.Label(toolbar, text="(unsaved quote)", style="Hint.TLabel")
        self.file_label.pack(side=tk.RIGHT, padx=(0, 12))

        header = ttk.LabelFrame(body, text="Customer / Quote Info", padding=12)
        header.pack(fill=tk.X, pady=(0, 12))
        for column in (1, 3):
            header.columnconfigure(column, weight=1)

        self.customer_var = tk.StringVar(master=self)
        self.customer_code_var = tk.StringVar(master=self)
        self.quote_number_var = tk.StringVar(master=self)
        self.date_requested_var = tk.StringVar(master=self)
        self.requested_by_var = tk.StringVar(master=self)
        self.salesperson_id_var = tk.StringVar(master=self)
        self.salesperson_var = tk.StringVar(master=self)
        self.lead_time_var = tk.StringVar(master=self)

        ttk.Label(header, text="Customer").grid(row=0, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        customer_combobox(
            header,
            self.customer_var,
            on_selected=lambda customer: self.customer_code_var.set(customer.customer_code),
        ).grid(row=0, column=1, sticky=tk.EW, padx=(0, 24), pady=4)
        fields = (
            ("Cust Code", self.customer_code_var, 0, 2),
            ("Quote #", self.quote_number_var, 1, 0),
        )
        for label, var, row, column in fields:
            ttk.Label(header, text=label).grid(row=row, column=column, sticky=tk.W, padx=(0, 8), pady=4)
            field = SearchField(
                header, textvariable=var, width=28,
                search=RecordSearch(
                    lambda: QuoteStore.list_summaries(), value_key="quote_number",
                    label_keys=("quote_number", "customer", "part_number", "revision"),
                ),
                on_pick=lambda result: self._open_quote_id(result.id),
            ) if label == "Quote #" else ttk.Entry(header, textvariable=var, width=28)
            if isinstance(field, SearchField):
                self.quote_search = field
            field.grid(
                row=row, column=column + 1, sticky=tk.EW, padx=(0, 24), pady=4
            )
        ttk.Label(header, text="Requested By").grid(row=2, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        self.requested_by_combo = ttk.Combobox(
            header, textvariable=self.requested_by_var, width=28,
            postcommand=self._refresh_requested_by_contacts,
        )
        searchable_combobox(self.requested_by_combo, self.requested_by_var)
        self.requested_by_combo.grid(row=2, column=1, sticky=tk.EW, padx=(0, 24), pady=4)
        self.customer_var.trace_add(
            "write", lambda *_: self.requested_by_combo.configure(values=()),
        )
        ttk.Label(header, text="Date Req'd").grid(row=1, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        date_entry_frame = ttk.Frame(header)
        date_entry_frame.grid(row=1, column=3, sticky=tk.EW, pady=4)
        date_entry_frame.columnconfigure(0, weight=1)
        self.date_requested_entry = ttk.Entry(date_entry_frame, textvariable=self.date_requested_var, width=20)
        self.date_requested_entry.grid(row=0, column=0, sticky=tk.EW)
        ttk.Button(date_entry_frame, text="Choose...", command=self._choose_requested_date).grid(
            row=0, column=1, padx=(6, 0)
        )
        ttk.Label(header, text="Default: two business days from today; enter YYYY-MM-DD or choose a date.",
                  style="Hint.TLabel").grid(row=2, column=2, columnspan=3, sticky=tk.W, pady=(0, 4))
        ttk.Label(header, text="Salesperson").grid(row=3, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        self.salesperson_combo = ttk.Combobox(
            header, textvariable=self.salesperson_var, state="readonly",
            postcommand=self._refresh_salespeople,
        )
        self.salesperson_combo.grid(row=3, column=1, sticky=tk.EW, padx=(0, 24), pady=4)
        self.salesperson_combo.bind("<<ComboboxSelected>>", self._select_salesperson)
        ttk.Button(header, text="Employee Registry...", command=self._edit_employees).grid(
            row=4, column=1, sticky=tk.W, pady=4
        )
        ttk.Label(header, text="Lead Time (weeks)").grid(row=3, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        self.lead_time_entry = ttk.Entry(header, textvariable=self.lead_time_var, width=10)
        self.lead_time_entry.grid(row=3, column=3, sticky=tk.W, pady=4)

        lower = ttk.Frame(body)
        lower.pack(fill=tk.X)
        lower.columnconfigure(0, weight=1)
        lower.columnconfigure(1, weight=2)
        lower.rowconfigure(0, weight=1)

        part_frame = ttk.LabelFrame(lower, text="Part Build", padding=12)
        part_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        part_frame.columnconfigure(1, weight=1)

        ttk.Button(part_frame, text="Load Part Build...", command=self._load_part_build).grid(
            row=0, column=0, sticky=tk.W, padx=(0, 12)
        )
        self.part_build_label = ttk.Label(part_frame, text="No part build loaded.", style="Hint.TLabel")
        self.part_build_label.grid(row=0, column=1, sticky=tk.W)

        self.part_number_var = tk.StringVar()
        self.revision_var = tk.StringVar()
        ttk.Label(part_frame, text="Part #").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=(8, 0))
        self.part_search = SearchField(
            part_frame, textvariable=self.part_number_var, width=28,
            search=RecordSearch(
                lambda: PartBuildStore.list_summaries(include_obsolete=False), value_key="part_number",
                label_keys=("part_number", "revision", "customer", "description"),
            ),
            on_pick=lambda result: self._stage_part_build_id(result.id),
            on_edit=self._part_search_edited,
        )
        self.part_search.grid(
            row=1, column=1, sticky=tk.W, pady=(8, 0)
        )
        ttk.Label(part_frame, text="Revision").grid(row=2, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(part_frame, textvariable=self.revision_var, width=28, state="readonly").grid(
            row=2, column=1, sticky=tk.W, pady=4
        )

        self.value_add_cost_label = ttk.Label(
            part_frame, text="Value Add Cost: $0.00", font=("", 10, "bold")
        )
        self.value_add_cost_label.grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(8, 0))
        self.other_cost_label = ttk.Label(part_frame, text="Other Charges: $0.00")
        self.other_cost_label.grid(row=4, column=0, columnspan=2, sticky=tk.W)
        self.part_cost_label = ttk.Label(part_frame, text="Total Build Cost: $0.00")
        self.part_cost_label.grid(row=5, column=0, columnspan=2, sticky=tk.W)
        ttk.Button(part_frame, text="Quote History...", command=self._open_history).grid(
            row=6, column=0, columnspan=2, sticky=tk.W, pady=(12, 0)
        )

        self.assembly_comparison_frame = ttk.Frame(part_frame)
        self.assembly_comparison_frame.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.assembly_price_labels: dict[str, ttk.Label] = {}
        for column, policy in enumerate(_ASSEMBLY_PRICE_LABELS):
            self.assembly_comparison_frame.columnconfigure(column, weight=1, uniform="policy")
            label = ttk.Label(
                self.assembly_comparison_frame, style="AssemblyPrice.TLabel",
                padding=(6, 4), justify=tk.LEFT,
            )
            label.grid(row=0, column=column, sticky="nsew", padx=(0, 6))
            self.assembly_price_labels[policy] = label
        add_theme_listener(self.assembly_comparison_frame, self._style_assembly_comparison)
        self.assembly_comparison_label = ttk.Label(part_frame, wraplength=320, style="Hint.TLabel")
        self.assembly_comparison_label.grid(row=8, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        self.assembly_breakdown_button = ttk.Button(
            part_frame, text="Assembly Cost Breakdown...", command=self._show_assembly_breakdown,
        )
        self.assembly_breakdown_button.grid(row=9, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))

        pricing = ttk.LabelFrame(lower, text="Quantity & Pricing", padding=12)
        pricing.grid(row=0, column=1, sticky="nsew")

        price_columns = ("quantity", "markup_percent", "price_each", "margin")
        self.price_tree = ttk.Treeview(
            pricing, columns=price_columns, show="headings", height=8, selectmode="browse"
        )
        price_headings = {"quantity": "Quantity", "markup_percent": "Markup %", "price_each": "Price Each",
                          "margin": "Margin"}
        for column in price_columns:
            self.price_tree.heading(column, text=price_headings[column])
            self.price_tree.column(column, width=120, minwidth=80, anchor=tk.CENTER)
        for band in ("Red", "Yellow", "Green"):
            self.price_tree.tag_configure(f"margin_{band}", background=MARGIN_FILLS[band], foreground="#111827")

        price_scrollbar = ttk.Scrollbar(pricing, orient=tk.VERTICAL, command=self.price_tree.yview)
        self.price_tree.configure(yscrollcommand=price_scrollbar.set)
        self.price_tree.grid(row=0, column=0, sticky="nsew")
        price_scrollbar.grid(row=0, column=1, sticky="ns")
        pricing.columnconfigure(0, weight=1)
        pricing.rowconfigure(0, weight=1)
        self.price_tree.bind("<Double-1>", lambda _event: self._edit_quantity_tier())

        price_buttons = ttk.Frame(pricing)
        price_buttons.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        # Requests the one-row width in both layouts, so wrapping never changes the panel's share of the row.
        price_buttons_strut = ttk.Frame(price_buttons, height=1)
        price_buttons_strut.grid(row=0, column=0, columnspan=4, sticky=tk.W)
        tier_buttons = ttk.Frame(price_buttons)
        ttk.Button(tier_buttons, text="Add Tier...", command=self._add_quantity_tier).pack(side=tk.LEFT)
        ttk.Button(tier_buttons, text="Edit...", command=self._edit_quantity_tier).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(tier_buttons, text="Remove", command=self._remove_quantity_tier).pack(side=tk.LEFT, padx=(8, 0))
        preset_controls = ttk.Frame(price_buttons)
        self.quantity_preset_var = tk.StringVar(value="Standard")
        ttk.Label(preset_controls, text="Quantity / markup preset:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            preset_controls,
            textvariable=self.quantity_preset_var,
            values=tuple(QUANTITY_PRESETS),
            state="readonly",
            width=10,
        ).pack(side=tk.LEFT)
        ttk.Button(preset_controls, text="Apply Preset", command=self._apply_quantity_preset).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        markup_reference = ttk.Button(
            price_buttons,
            text="Markup Reference...",
            command=self._open_markup_reference,
        )
        tier_buttons.grid(row=0, column=0, sticky=tk.W)
        markup_reference.grid(row=0, column=3, sticky=tk.E)
        price_buttons.columnconfigure(2, weight=1)
        self._price_button_groups = (tier_buttons, preset_controls, markup_reference, price_buttons_strut)
        self._price_buttons_wrapped: bool | None = None
        self._fit_price_buttons()
        price_buttons.bind("<Configure>", lambda event: self._fit_price_buttons(event.width), add="+")

        preview = ttk.Frame(pricing)
        preview.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        ttk.Separator(pricing, orient=tk.HORIZONTAL).grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(8, 8)
        )
        ttk.Label(preview, text="Quantity").grid(row=0, column=0, sticky=tk.W, padx=(0, 8))
        self.line_item_quantity_var = tk.StringVar()
        self.line_item_quantity_entry = quantity_entry = ttk.Entry(
            preview, textvariable=self.line_item_quantity_var, width=10
        )
        quantity_entry.grid(row=0, column=1, sticky=tk.W)
        quantity_entry.bind("<KeyRelease>", lambda _event: self._refresh_line_item_preview())
        for key in ("<Return>", "<KP_Enter>"):
            quantity_entry.bind(key, self._add_line_item_from_enter)
        self.line_item_preview_label = ttk.Label(preview, text="Enter a quantity to preview a price.")
        self.line_item_preview_label.grid(row=0, column=2, sticky=tk.W, padx=(18, 0))
        ttk.Button(preview, text="Add to Quote", command=self._add_line_item).grid(
            row=0, column=3, sticky=tk.E, padx=(18, 0)
        )
        preview.columnconfigure(2, weight=1)

        lines_frame = ttk.LabelFrame(body, text="Quote Lines", padding=12)
        lines_frame.pack(fill=tk.BOTH, expand=True, pady=(12, 0))

        line_columns = ("part_number", "revision", "quantity", "price_each", "extended_price", "pricing", "reason")
        self.line_items_tree = ttk.Treeview(
            lines_frame, columns=line_columns, show="headings", height=6, selectmode="extended"
        )
        line_headings = {
            "part_number": "Part #",
            "revision": "Revision",
            "quantity": "Qty",
            "price_each": "Price Each",
            "extended_price": "Ext Price",
            "pricing": "Pricing",
            "reason": "No Quote Reason",
        }
        for column in line_columns:
            self.line_items_tree.heading(column, text=line_headings[column])
            self.line_items_tree.column(
                column, width=260 if column == "reason" else 130, minwidth=80,
                anchor=tk.W if column == "reason" else tk.CENTER,
            )

        line_items_scrollbar = ttk.Scrollbar(
            lines_frame, orient=tk.VERTICAL, command=self.line_items_tree.yview
        )
        self.line_items_tree.configure(yscrollcommand=line_items_scrollbar.set)
        self.line_items_tree.grid(row=0, column=0, sticky="nsew")
        line_items_scrollbar.grid(row=0, column=1, sticky="ns")
        lines_frame.columnconfigure(0, weight=1)
        lines_frame.rowconfigure(0, weight=1)

        line_items_buttons = ttk.Frame(lines_frame)
        line_items_buttons.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(line_items_buttons, text="Remove", command=self._remove_line_item).pack(side=tk.LEFT)
        ttk.Button(line_items_buttons, text="Override Price...", command=self._override_price).pack(side=tk.LEFT, padx=8)
        ttk.Button(line_items_buttons, text="Restore Calculated", command=self._restore_price).pack(side=tk.LEFT)
        ttk.Button(line_items_buttons, text="Sort", command=self._sort_line_items).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(line_items_buttons, text="Generate Quote", command=self._generate_report).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        self.scroll_area.bind_wheel()

    # ==================================================
    # Header <-> model sync
    # ==================================================

    def _refresh_requested_by_contacts(self) -> None:
        self.requested_by_combo.configure(values=())
        name = self.customer_var.get().strip()
        if not name:
            return
        try:
            customer = CustomerStore.find_by_name(name)
        except DatabaseError as error:
            messagebox.showerror("Requested By Contacts", str(error), parent=self)
            return
        if customer is not None and customer.is_customer and not customer.inactive:
            names = dict.fromkeys(
                contact.name.strip() for contact in customer.contacts
                if not contact.inactive and contact.name.strip()
            )
            self.requested_by_combo.configure(values=list(names))

    def _read_header_into_quote(self) -> None:
        self.quote.customer = self.customer_var.get().strip()
        self.quote.customer_code = self.customer_code_var.get().strip()
        self.quote.quote_number = self.quote_number_var.get().strip()
        self.quote.date_requested = self.date_requested_var.get().strip()
        self.quote.requested_by = self.requested_by_var.get().strip()
        self.quote.salesperson_id = self.salesperson_id_var.get()

    def _refresh_salespeople(self) -> None:
        selected = self.salesperson_id_var.get()
        try:
            employees = EmployeeStore.list_employees(include_inactive=True)
        except (DatabaseError, OSError) as error:
            messagebox.showerror("Salesperson", str(error), parent=self)
            return
        self._salesperson_choices = {"(No salesperson)": ""}
        for employee in employees:
            if employee.active or employee.entity_id == selected:
                label = f"{employee.name} [{employee.entity_id[:8]}]"
                if not employee.active:
                    label += " (inactive)"
                self._salesperson_choices[label] = employee.entity_id
        label = next((label for label, key in self._salesperson_choices.items() if key == selected), None)
        if label is None:
            label = f"Missing employee [{selected}]"
            self._salesperson_choices[label] = selected
        self.salesperson_combo.configure(values=list(self._salesperson_choices))
        self.salesperson_var.set(label)

    def _select_salesperson(self, _event=None) -> None:
        self.salesperson_id_var.set(self._salesperson_choices[self.salesperson_var.get()])
        self.quote.salesperson_id = self.salesperson_id_var.get()

    def _edit_employees(self) -> None:
        show_registry(self)
        self._refresh_salespeople()

    def _open_history(self) -> None:
        part_number = self.part_number_var.get().strip()
        selection = self.line_items_tree.selection()
        if selection:
            part_number = self.quote.line_items[int(selection[0])].part_number
        if not part_number:
            part_number = simpledialog.askstring(
                "Quote History", "Part number:", parent=self,
            )
        if part_number:
            QuoteHistoryDialog(self, part_number)

    def _quote_variables(self) -> dict[str, tk.Variable]:
        return {
            "customer": self.customer_var,
            "customer_code": self.customer_code_var,
            "quote_number": self.quote_number_var,
            "date_requested": self.date_requested_var,
            "requested_by": self.requested_by_var,
            "salesperson_id": self.salesperson_id_var,
            "lead_time_weeks": self.lead_time_var,
            "part_number_search": self.part_number_var,
            "quantity_preset": self.quantity_preset_var,
            "line_item_quantity": self.line_item_quantity_var,
        }

    def _write_header_from_quote(self) -> None:
        self.customer_var.set(self.quote.customer)
        self.customer_code_var.set(self.quote.customer_code)
        self.quote_number_var.set(self.quote.quote_number)
        self.date_requested_var.set(self.quote.date_requested)
        self.requested_by_var.set(self.quote.requested_by)
        self.salesperson_id_var.set(self.quote.salesperson_id)
        self.lead_time_var.set(str(self.quote.lead_time_weeks))
        self._refresh_salespeople()
        self._refresh_part_summary()

    def _refresh_part_summary(self) -> None:
        """Show the staged part and its costs without touching the typed header fields."""
        self.part_number_var.set(self.quote.part_number)
        self.revision_var.set(self.quote.revision)
        if self.quote.part_build_path:
            self.part_build_label.configure(text=self.quote.part_build_path)
        elif self.quote.part_build_id:
            self.part_build_label.configure(text=f"Part build ID {self.quote.part_build_id[:8]}")
        else:
            self.part_build_label.configure(text="No part build loaded.")
        value_add_cost = self.quote.pricing_value_add_cost
        other_cost = self.quote.pricing_non_value_add_cost
        if self.quote.value_add_cost_snapshot is None and (
            self.quote.part_build_id or self.quote.part_build_path
        ):
            self.value_add_cost_label.configure(
                text=f"Legacy Cost Snapshot (treated as Value Add): ${value_add_cost:.2f}"
            )
            self.other_cost_label.configure(text="Other Charges: unavailable in this legacy quote")
        else:
            self.value_add_cost_label.configure(text=f"Value Add Cost: ${value_add_cost:.2f}")
            self.other_cost_label.configure(text=f"Other Charges: ${other_cost:.2f}")
        self.part_cost_label.configure(
            text=f"Total Build Cost: ${value_add_cost + other_cost:.2f}"
        )

    def _choose_requested_date(self) -> None:
        _DatePicker(self, self.date_requested_var.get(), self.date_requested_var.set)

    def _open_settings(self) -> None:
        try:
            messages = QuoteSettingsStore.get_closing_messages()
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Quote Builder Settings", f"Could not load settings:\n{error}", parent=self)
            return
        result = _QuoteSettingsDialog(self, self.rounding_increment, messages).result
        if result is None:
            return
        self.rounding_increment = result
        self._refresh_pricing()

    def _current_snapshot(self) -> dict:
        self._read_header_into_quote()
        return self.quote.to_dict()

    def _session_snapshot(self) -> tuple[str, tuple[tuple[str, object], ...]]:
        return (
            json.dumps(jsonable(self._current_snapshot()), sort_keys=True),
            tuple(sorted(read_variables(self._quote_variables()).items())),
        )

    def _set_session_saved(self) -> None:
        self._session_saved = self._session_snapshot()
        self._saved_snapshot = self._session_saved

    def _confirm_discard_changes(self, title: str) -> bool:
        if self._session_snapshot() == self._session_saved:
            return True
        return confirm_unsaved_changes(
            self, title, "quote", self._save_quote, lambda: self._session_snapshot() == self._session_saved
        )

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "quote_builder.quote"

    def has_unsaved_changes(self) -> bool:
        return self._session_snapshot() != self._session_saved

    def session_title(self) -> str:
        quote_number = self.quote_number_var.get().strip() or self.quote.quote_number.strip()
        return f"Quote - {quote_number or 'new quote'}"

    def session_save(self) -> None:
        self._save_quote()

    def session_draft(self) -> dict:
        self._read_header_into_quote()
        return {
            "entity_id": self.current_quote_id,
            "quote": jsonable(self.quote),
            "fields": read_variables(self._quote_variables()),
        }

    def session_restore(self, draft: dict) -> None:
        self.quote = Quote.from_dict(dict(draft.get("quote", {})))
        self.current_quote_id = draft.get("entity_id")
        self.file_label.configure(text="Recovered draft - check it, then Save")
        self._write_header_from_quote()
        write_variables(self._quote_variables(), draft.get("fields", {}))
        self._refresh_pricing()
        self._refresh_line_items()
        self._session_saved = None
        self._saved_snapshot = None

    # ==================================================
    # Part build loading
    # ==================================================

    def _load_part_build(self) -> None:
        try:
            records = PartBuildStore.list_summaries()
            entity_id = _RecordPicker(
                self,
                "Load Part Build",
                records,
                (
                    ("customer", "Customer", 160),
                    ("part_number", "Part #", 150),
                    ("revision", "Revision", 90),
                    ("description", "Description", 270),
                    ("status", "Status", 90),
                    ("updated_at", "Last Saved", 170),
                ),
                filter_toggle=("Show obsolete", lambda record: record.get("status", "Active") == "Active"),
            ).result
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Load Part Build", f"Could not list part builds:\n{error}", parent=self)
            return
        if entity_id is None:
            return
        self._stage_part_build_id(entity_id)

    def _stage_part_build_id(self, entity_id: str) -> bool:
        try:
            part_build = PartBuildStore.load(entity_id)
            if part_build is None:
                raise RuntimeError("The selected part build no longer exists in this database.")
            if not confirm_part_use(self, part_build):
                return False
            with OperationRates().snapshot() as rates:
                self.quote.stage_part_build(part_build, rates)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Load Part Build", f"Could not load part build:\n{error}", parent=self)
            return False

        self._refresh_part_summary()
        self._refresh_pricing()
        return True

    def _part_search_edited(self) -> None:
        if self.part_number_var.get() == self.quote.part_number:
            return
        self.quote.part_number = ""
        self.quote.revision = ""
        self.quote.part_build_id = ""
        self.quote.part_build_path = ""
        self.quote.part_cost_snapshot = 0
        self.quote.value_add_cost_snapshot = None
        self.quote.non_value_add_cost_snapshot = 0
        self.quote.service_operations = []
        self.quote.assembly_costs = []
        self.revision_var.set("")
        self.part_build_label.configure(text="Select a saved part from the suggestions or Load Part Build.")
        self._refresh_pricing()

    # ==================================================
    # Quantity & Pricing table
    # ==================================================

    def _refresh_pricing(self) -> None:
        for row in self.price_tree.get_children():
            self.price_tree.delete(row)
        for index, tier in enumerate(self.quote.quantity_tiers):
            price = self.quote.price_tier(tier, self.rounding_increment)
            tier_margin = margin(Decimal(str(price)), self.quote.tier_cost(tier))
            band = margin_band(tier_margin, self.margin_limits)
            self.price_tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(
                    tier.quantity,
                    f"{tier.markup_percent:g}",
                    f"{price:.2f}",
                    "" if tier_margin is None else margin_text(tier_margin),
                ),
                tags=() if tier_margin is None else (f"margin_{band}",),
            )
        self._refresh_line_item_preview()

    def _reload_margin_limits(self) -> None:
        self.margin_limits = load_margin_limits()
        self._refresh_pricing()

    def _selected_tier_index(self) -> int | None:
        selection = self.price_tree.selection()
        return int(selection[0]) if selection else None

    def _add_quantity_tier(self) -> None:
        result = _QuantityTierDialog(self).result
        if result is None:
            return
        self.quote.quantity_tiers.append(result)
        self.quote.quantity_tiers.sort(key=lambda tier: tier.quantity)
        self._refresh_pricing()

    def _edit_quantity_tier(self) -> None:
        index = self._selected_tier_index()
        if index is None:
            messagebox.showinfo("Edit Quantity Tier", "Select a tier to edit first.", parent=self)
            return
        result = _QuantityTierDialog(self, self.quote.quantity_tiers[index]).result
        if result is None:
            return
        self.quote.quantity_tiers[index] = result
        self.quote.quantity_tiers.sort(key=lambda tier: tier.quantity)
        self._refresh_pricing()

    def _remove_quantity_tier(self) -> None:
        index = self._selected_tier_index()
        if index is None:
            messagebox.showinfo("Remove Quantity Tier", "Select a tier to remove first.", parent=self)
            return
        del self.quote.quantity_tiers[index]
        self._refresh_pricing()

    def _apply_quantity_preset(self) -> None:
        preset_name = self.quantity_preset_var.get()
        try:
            self.quote.apply_quantity_preset(preset_name)
        except ValueError as error:
            messagebox.showerror("Quantity Preset", str(error), parent=self)
            return
        self._refresh_pricing()

    def _open_markup_reference(self) -> None:
        tier_index = self._selected_tier_index()
        if tier_index is None:
            messagebox.showinfo(
                "Markup Reference",
                "Select a quantity tier first. The chosen markup will be applied to that tier.",
                parent=self,
            )
            return
        current_markup = self.quote.quantity_tiers[tier_index].markup_percent

        def price_for_markup(markup):
            quote = replace(self.quote, quantity_tiers=[
                replace(tier, markup_percent=markup) if index == tier_index else tier
                for index, tier in enumerate(self.quote.quantity_tiers)
            ])
            return quote.price_tier(quote.quantity_tiers[tier_index], self.rounding_increment)

        _MarkupReferenceDialog(
            self,
            self.quote.pricing_value_add_cost,
            self.quote.pricing_non_value_add_cost,
            current_markup,
            lambda markup: self._set_tier_markup(tier_index, markup),
            quantity=self.quote.quantity_tiers[tier_index].quantity,
            service_operations=self.quote.service_operations,
            rounding_increment=self.rounding_increment,
            price_for_markup=price_for_markup,
        )

    def _set_tier_markup(self, index: int, markup: float) -> None:
        if index >= len(self.quote.quantity_tiers):
            return
        self.quote.quantity_tiers[index].markup_percent = markup
        self._refresh_pricing()
        self.price_tree.selection_set(str(index))

    def _fit_price_buttons(self, width: int | None = None) -> None:
        """Move the preset controls to their own row when one row would clip Markup Reference."""
        tiers, presets, markup, strut = self._price_button_groups
        # 18 px before the presets and at least 12 px before Markup Reference.
        needed = tiers.winfo_reqwidth() + presets.winfo_reqwidth() + markup.winfo_reqwidth() + 30
        if int(strut.cget("width")) != needed:
            strut.configure(width=needed)
        wrap = width is not None and width < needed
        if wrap == self._price_buttons_wrapped:
            return
        self._price_buttons_wrapped = wrap
        if wrap:
            presets.grid(row=1, column=0, columnspan=4, sticky=tk.W, padx=0, pady=(6, 0))
        else:
            presets.grid(row=0, column=1, columnspan=1, sticky=tk.W, padx=(18, 0), pady=0)

    # ==================================================
    # Quote Lines
    # ==================================================

    def _read_line_item_quantity(self) -> int | None:
        text = self.line_item_quantity_var.get().strip()
        if not text:
            return None
        try:
            quantity = int(float(text))
        except ValueError:
            return None
        return quantity if quantity > 0 else None

    def _style_assembly_comparison(self, colors: dict[str, str]) -> None:
        style = ttk.Style(self)
        style.configure("AssemblyPrice.TLabel", background=colors["bg"], foreground=colors["hint"])
        style.map(
            "AssemblyPrice.TLabel",
            background=[("selected", colors["select_bg"])],
            foreground=[("selected", colors["select_fg"])],
        )

    def _refresh_line_item_preview(self) -> None:
        quantity = self._read_line_item_quantity()
        if self.quote.assembly_costs:
            self.assembly_comparison_frame.grid()
            self.assembly_comparison_label.grid()
            self.assembly_breakdown_button.grid()
            self.assembly_comparison_label.configure(
                text="Pricing from the loaded Part Build. To change it, save in Part Builder, then Load Part Build here."
            )
            tier = QuantityTier(quantity, self.quote.markup_percent_for_quantity(quantity)) if quantity else None
            for policy, label in _ASSEMBLY_PRICE_LABELS.items():
                selected = policy == self.quote.assembly_pricing_policy
                price = (
                    f"${self.quote.price_tier(tier, self.rounding_increment, policy=policy):.2f}"
                    if tier else "Enter qty"
                )
                widget = self.assembly_price_labels[policy]
                widget.configure(text=f"{label}\n{price}")
                widget.state(["selected" if selected else "!selected"])
        else:
            self.assembly_comparison_frame.grid_remove()
            self.assembly_comparison_label.configure(text="")
            self.assembly_comparison_label.grid_remove()
            self.assembly_breakdown_button.grid_remove()
        if quantity is None:
            self.line_item_preview_label.configure(text="Enter a quantity to preview a price.")
            return
        if not self.quote.part_number:
            self.line_item_preview_label.configure(text="Load a part build first.")
            return
        _markup_percent, price_each, extended_price = self.quote.price_line_item(
            quantity, self.rounding_increment
        )
        self.line_item_preview_label.configure(
            text=f"Price Each: ${price_each:.2f}    Ext Price: ${extended_price:.2f}"
        )

    def _show_assembly_breakdown(self) -> None:
        quantity = self._read_line_item_quantity()
        if quantity is None:
            messagebox.showinfo("Assembly Costs", "Enter an assembly quantity first.", parent=self)
            return
        tier = QuantityTier(quantity, self.quote.markup_percent_for_quantity(quantity))
        dialog = tk.Toplevel(self)
        dialog.title("Assembly Cost Breakdown")
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        commodity = self.quote.assembly_pricing_policy == "commodity"
        policy_note = (
            "\nCommodity: only the finished assembly's labor gets quantity markup. All outside services "
            "use Min Cost/Piece x Service Markup; batch minimums are not charged."
        ) if commodity else ""
        ttk.Label(frame, text=(
            f"{quantity} assemblies - {ASSEMBLY_PRICING_POLICIES[self.quote.assembly_pricing_policy]}\n"
            "Staged cost snapshot. Expand a part for its costs. Contributions are per finished assembly; "
            f"rounding is applied only to the final price.{policy_note}"
        ), wraplength=840).pack(anchor=tk.W, pady=(0, 8))
        columns = ("units", "required", "markup", "contribution")
        tree = ttk.Treeview(frame, columns=columns, height=14)
        tree.heading("#0", text="Part / Revision / Cost detail")
        tree.column("#0", width=380)
        for key, label in zip(columns, ("Per assembly", "Required quantity", "VA markup %", "Contribution")):
            tree.heading(key, text=label)
            tree.column(key, width=115, anchor=tk.E)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        tree.configure(yscrollcommand=scroll.set)
        for cost, required, markup, contribution in self.quote.assembly_breakdown(tier):
            row = tree.insert("", tk.END, text=f"{cost.part_number} Rev {cost.revision}", values=(
                cost.quantity_per_assembly, required, f"{markup:g}", f"${contribution:.4f}",
            ))
            tree.insert(row, tk.END, text=f"Value-add cost each: ${cost.value_add_cost:.4f}")
            tree.insert(row, tk.END, text=f"Other charges each: ${cost.other_cost:.4f}")
            for service in cost.service_operations:
                tree.insert(row, tk.END, text=(
                    f"{service.op_type}: min/job ${service.min_charge:g}{' (not applied)' if commodity else ''}, "
                    f"min/each ${service.min_cost:g}, markup x{service.markup:g}"
                ))
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, self)

    def _add_line_item_from_enter(self, _event: tk.Event) -> str:
        self._add_line_item()
        return "break"

    def _add_line_item(self) -> None:
        if not self.quote.part_number:
            messagebox.showinfo("Add to Quote", "Load a part build first.", parent=self)
            return
        try:
            if self.quote.part_build_id and not confirm_part_id(self, self.quote.part_build_id):
                return
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Add to Quote", str(error), parent=self)
            return
        quantity = self._read_line_item_quantity()
        if quantity is None:
            messagebox.showerror("Add to Quote", "Enter a quantity greater than zero.", parent=self)
            return
        self.quote.add_line_item(quantity, self.rounding_increment)
        self.line_item_quantity_var.set("")
        self._refresh_line_item_preview()
        self._refresh_line_items()

    def _refresh_line_items(self) -> None:
        for row in self.line_items_tree.get_children():
            self.line_items_tree.delete(row)
        for index, line_item in enumerate(self.quote.line_items):
            self.line_items_tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(
                    line_item.part_number,
                    line_item.revision,
                    line_item.quantity,
                    f"{line_item.price_each:.2f}",
                    f"{line_item.extended_price:.2f}",
                    "No Quote" if line_item.is_no_quote
                    else "Override" if line_item.price_overridden else "Calculated",
                    line_item.no_quote_reason,
                ),
            )

    def _override_price(self) -> None:
        selection = self.line_items_tree.selection()
        if len(selection) != 1:
            messagebox.showinfo(
                "Override Price",
                "Select one quote line to override its price." if selection else "Select a quote line first.",
                parent=self,
            )
            return
        index = int(selection[0])
        line = self.quote.line_items[index]
        value = simpledialog.askstring(
            "Override Price",
            "Final selling Price Each (underlying cost/markup stays unchanged).\n"
            "Enter 0.00 to mark this line No Quote:",
            initialvalue=f"{line.price_each:.2f}", parent=self,
        )
        if value is None:
            return
        reason = ""
        try:
            is_zero = Decimal(value.strip()) == 0
        except InvalidOperation:
            is_zero = False
        try:
            if is_zero:
                reason = simpledialog.askstring(
                    "No Quote Reason",
                    f"Why is {line.part_number or 'this part'} (line {index + 1}) not being quoted?\n"
                    "The reason prints below the quote.",
                    initialvalue=line.no_quote_reason, parent=self,
                )
                if reason is None:
                    return
            line.override_price(value.strip(), reason)
        except (ValueError, InvalidOperation) as error:
            messagebox.showerror("Override Price", str(error), parent=self)
            return
        self._refresh_line_items()
        self.line_items_tree.selection_set(str(index))

    def _restore_price(self) -> None:
        selection = self.line_items_tree.selection()
        if not selection:
            messagebox.showinfo("Restore Price", "Select a quote line first.", parent=self)
            return
        for row in selection:
            self.quote.line_items[int(row)].restore_price()
        self._refresh_line_items()
        self.line_items_tree.selection_set(selection)

    def _remove_line_item(self) -> None:
        selection = self.line_items_tree.selection()
        if not selection:
            messagebox.showinfo("Remove Line", "Select a quote line to remove first.", parent=self)
            return
        if len(selection) > 1 and not messagebox.askyesno(
            "Remove Lines", f"Remove the {len(selection)} selected quote lines?", parent=self
        ):
            return
        for index in sorted((int(row) for row in selection), reverse=True):
            del self.quote.line_items[index]
        self._refresh_line_items()

    def _sort_line_items(self) -> None:
        self.quote.line_items.sort(key=lambda item: (item.part_number, item.quantity))
        self._refresh_line_items()

    def _generate_report(self) -> None:
        self._read_header_into_quote()
        if not self._read_lead_time():
            return
        if not self.quote.line_items:
            messagebox.showinfo(
                "Generate Quote", "Add at least one Quote Line before generating a quote.", parent=self
            )
            return
        result = generated_destination(
            self, "Generate Quote",
            lambda root: ensure_quotes_folder(root, self.quote.customer, date.today()),
            default_report_filename(self.quote), extension=".pdf", filetypes=[("PDF Document", "*.pdf")],
        )
        if result is None:
            return
        destination, managed = result
        if destination.exists() and not messagebox.askyesno(
            "Replace Quote", "A quote PDF already exists at the selected location. Replace it?",
            default=messagebox.NO, parent=self,
        ):
            return
        try:
            report_path = generate_report(self.quote, destination)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Generate Quote Error", str(error), parent=self)
            return
        self._mark_quote_sent()
        try:
            folder = downloads_folder() / "Open ERP - Quotes"
            folder.mkdir(parents=True, exist_ok=True)
            download_path = copy_into_folder(report_path, folder).path
        except (DocumentStoreError, OSError) as error:
            messagebox.showerror(
                "Quote - Downloads Copy Failed",
                f"The quote was saved to:\n{report_path}\n\n"
                f"The additional Downloads copy failed:\n{error}\n\n"
                "Do not assume the Downloads copy is current.",
                parent=self,
            )
            return
        show_generated_files(
            self, "Quote Generated", download_path, folder=download_path.parent,
            erp_message=("ERP copy saved in the customer's quotes folder." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{report_path}"),
        )

    # ==================================================
    # File actions
    # ==================================================

    def _new_quote(self) -> None:
        if not self._confirm_discard_changes("New Quote"):
            return
        self.quote = Quote(salesperson_id=QuoteSettingsStore.get_default_salesperson_id())
        self.current_quote_id = None
        self._pending_sent_date = None
        self._obsolete_part_approvals = set()
        self.file_label.configure(text="(unsaved quote)")
        self.margin_limits = load_margin_limits()
        self._write_header_from_quote()
        self._refresh_pricing()
        self._refresh_line_items()
        self._set_session_saved()

    def _open_quote(self) -> None:
        try:
            records = QuoteStore.list_summaries()
            entity_id = _RecordPicker(
                self,
                "Open Quote",
                records,
                (
                    ("quote_number", "Quote #", 130),
                    ("customer", "Customer", 200),
                    ("part_number", "Part #", 130),
                    ("revision", "Revision", 80),
                    ("updated_at", "Last Saved", 170),
                ),
            ).result
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Open Quote", f"Could not list quotes:\n{error}", parent=self)
            return
        if entity_id is None:
            return
        self._open_quote_id(entity_id)

    def open_quote_id(self, entity_id: str) -> bool:
        """Open a saved quote (e.g. from Master Schedule's Quotes tab), asking about unsaved work first."""
        return self._open_quote_id(entity_id)

    def _open_quote_id(self, entity_id: str) -> bool:
        if not self._confirm_discard_changes("Open Quote"):
            return False
        try:
            quote = QuoteStore.load(entity_id)
            if quote is None:
                raise RuntimeError("The selected quote no longer exists in this database.")
            self.quote = quote
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open Quote", f"Could not open quote:\n{error}", parent=self)
            return False
        self.current_quote_id = self.quote.entity_id
        self._pending_sent_date = None
        self.file_label.configure(text=self._quote_label())
        self.margin_limits = load_margin_limits()
        self._write_header_from_quote()
        self._refresh_pricing()
        self._refresh_line_items()
        self._set_session_saved()
        return True

    def _save_quote(self) -> None:
        self._write_to(as_new=self.current_quote_id is None)

    def _quote_label(self) -> str:
        return f"{self.quote.quote_number or '(unnumbered quote)'} [{self.quote.entity_id[:8]}]"

    def _write_to(self, as_new: bool = False) -> None:
        self._read_header_into_quote()
        if not self._read_lead_time():
            return
        if not self.quote.quote_number.strip():
            messagebox.showerror("Save Quote", "Quote # is required before saving.", parent=self)
            return
        if self.quote.date_requested.strip():
            try:
                datetime.strptime(self.quote.date_requested, "%Y-%m-%d")
            except ValueError:
                messagebox.showerror(
                    "Save Quote",
                    "Date Req'd must use YYYY-MM-DD format, or be left blank.",
                    parent=self,
                )
                self.date_requested_entry.focus_set()
                return
        try:
            if any(
                summary["id"] != self.current_quote_id
                and summary["customer"].strip().casefold() == self.quote.customer.strip().casefold()
                and summary["quote_number"].strip().casefold() == self.quote.quote_number.strip().casefold()
                for summary in QuoteStore.list_summaries()
            ):
                raise ValueError(
                    "This customer already has a quote with that number. "
                    "Open the existing quote and use Save; no duplicate was saved."
                )
            previous = QuoteStore.load(self.current_quote_id) if self.current_quote_id and not as_new else None
            old_lines = {line.entity_id: line for line in previous.line_items} if previous else {}
            for line in self.quote.line_items:
                if previous and previous.customer == self.quote.customer and old_lines.get(line.entity_id) == line:
                    continue
                if not confirm_part_identity(self, self.quote.customer, line.part_number, line.revision):
                    return
            if not previous and self.quote.part_build_id and not confirm_part_id(self, self.quote.part_build_id):
                return
            self.current_quote_id = QuoteStore.save(self.quote, as_new=as_new)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Save Quote", f"Could not save quote:\n{error}", parent=self)
            return
        self.file_label.configure(text=self._quote_label())
        self._set_session_saved()
        self._apply_pending_sent_date()

    def _open_follow_up(self) -> None:
        if self.current_quote_id is None:
            messagebox.showinfo("Quote Follow-up", "Save the quote first.", parent=self)
            return
        open_follow_up(self, self.current_quote_id)

    def _mark_quote_sent(self) -> None:
        """Start the follow-up clock; for a quote not saved yet, wait until it is saved."""
        if self.current_quote_id is None:
            self._pending_sent_date = date.today()
            return
        self._record_sent(self.current_quote_id, date.today())

    def _apply_pending_sent_date(self) -> None:
        if self._pending_sent_date is not None and self.current_quote_id is not None:
            sent, self._pending_sent_date = self._pending_sent_date, None
            self._record_sent(self.current_quote_id, sent)

    def _record_sent(self, quote_id: str, sent: date) -> None:
        try:
            FollowUpStore.mark_sent(quote_id, sent)
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showwarning(
                "Quote Follow-up", f"The quote was generated, but its follow-up reminder could not be started:\n{error}",
                parent=self,
            )

    def _read_lead_time(self) -> bool:
        try:
            weeks = int(self.lead_time_var.get().strip())
            if weeks <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Lead Time", "Lead time must be a whole number of weeks greater than zero.", parent=self
            )
            self.lead_time_entry.focus_set()
            return False
        self.quote.lead_time_weeks = weeks
        return True
