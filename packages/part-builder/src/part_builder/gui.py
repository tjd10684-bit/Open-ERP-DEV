"""Part Builder's screen: recreates a scoped-down version of the "Quote Sheet" tab in
TRAVELER QUOTE 7_1 .xlsx, covering only how a part is built (not who it's quoted to, how many,
or at what markup - that's Quote Builder's job).

Layout, top to bottom:

* Part Info - Part #, Revision, Description, and the clean Manufacturing Drawings on file (the
  revision folder's DRAWINGS subfolder).
* Build Steps - one ordered list for costed operations, charge-only lines, and production
  notes. Op Type is looked up against the Operation Rates reference table (see
  :mod:`.operation_rates`) for its $/min, which is derived from a single persistent Shop Rate
  x that operation's Shop Rate Ratio. Total Min x $/min + Line Charge = Op Total.
* Additional Expenses - named, part-specific cost lines (Material, Outside Heat Treat,
  Packaging, ...). A flat cost can be entered directly, or derived from one of the original
  workbook's quick calculators: Purchased Component (cost per unit used out of a package),
  or Bar Stock / Plate Stock (cost per part cut from a purchased bar or plate). Tooling Churn
  applies snapshotted wear estimates to summed operation-type times; finishing remains deferred.
"""

from __future__ import annotations

import json
import math
import tkinter as tk
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from functools import wraps
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from customer_registry.picker import customer_combobox
from qms_common.database import DatabaseError
from qms_common.document_store import DRAWINGS_FOLDER, DocumentStoreError, current_document_root
from qms_common.document_window import open_record_documents
from qms_common.documents import add_documents, describe_added, open_file, show_in_file_manager
from qms_common.file_field import register_file_drop
from qms_common.folder_actions import offer_folder_move, resolve_record_folder
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.record_picker import RecordPicker
from qms_common.search_field import RecordSearch, SearchField
from qms_common.record_folders import PART_BUILD
from qms_common.report_widgets import refit_scroll_area
from qms_common.session import jsonable, read_variables, write_variables
from qms_common.unsaved_changes import confirm_unsaved_changes
from qms_common.theme import add_theme_listener
from qms_common.tooltip import Tooltip

from .operation_rates import (
    PURCHASE_COMPONENT_OP_TYPE,
    PURCHASE_STOCK_OP_TYPE,
    SUB_COMPONENT_OP_TYPE,
    OperationRate,
    OperationRates,
    default_work_center,
    validate_routing_minutes,
    validate_work_center,
    work_center_choices,
)
from .folders import customer_drawings, ensure_part_build_folder_by_id, part_build_target
from .part_model import ASSEMBLY_PRICING_POLICIES, ExpenseLine, OperationLine, PartBuild, component_quantity
from .persistence import PartBuildStore
from .lifecycle import confirm_part_use, deletion_check, delete_unused, document_folder


def _with_rate_snapshot(method):
    @wraps(method)
    def refresh(self, *args, **kwargs):
        with self.rates.snapshot():
            return method(self, *args, **kwargs)
    return refresh


def _to_float(text: str, label: str) -> float:
    text = text.strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError as error:
        raise ValueError(f"{label} must be a number.") from error


def _rate_work_center_choices(rates: OperationRates) -> tuple[str, ...]:
    loader = getattr(rates, "work_center_choices", None)
    return tuple(loader()) if callable(loader) else work_center_choices()


class _OperationLineDialog:
    """Add/Edit dialog for one ordered build-step row."""

    def __init__(
        self, parent: tk.Misc, rates: OperationRates, line: OperationLine | None = None, title: str = "",
        instructions: str = "",
    ) -> None:
        self.result: OperationLine | None = None
        self._rates = rates
        self._line = line

        dialog = tk.Toplevel(parent)
        self._dialog = dialog
        dialog.title(title or ("Edit Build Step" if line else "Add Build Step"))
        dialog.transient(parent)
        dialog.resizable(False, False)

        if instructions:
            ttk.Label(dialog, text=instructions, wraplength=420, padding=(16, 16, 16, 0)).pack(fill=tk.X)
        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="Op Type (optional)").grid(row=0, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.op_type = ttk.Combobox(form, values=rates.get_step_names(), width=32)
        from qms_common.combobox_navigation import enable_letter_navigation
        enable_letter_navigation(self.op_type)
        self.op_type.grid(row=0, column=1, sticky=tk.EW, pady=4)

        ttk.Label(form, text="Description / Notes").grid(row=1, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.description = ttk.Entry(form, width=35)
        self.description.grid(row=1, column=1, sticky=tk.EW, pady=4)

        ttk.Label(form, text="Total Min.").grid(row=2, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.total_minutes = ttk.Entry(form, width=35)
        self.total_minutes.insert(0, "0")
        self.total_minutes.grid(row=2, column=1, sticky=tk.EW, pady=4)

        ttk.Label(form, text="Line Charge ($)").grid(row=3, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.line_charge = ttk.Entry(form, width=35)
        self.line_charge.insert(0, "0")
        self.line_charge.grid(row=3, column=1, sticky=tk.EW, pady=4)
        self.cost_source_label = ttk.Label(
            form,
            text="Purchase Stock has no time or line charge; enter its cost under Additional Expenses.",
            style="Hint.TLabel",
            wraplength=380,
        )
        self.cost_source_label.grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        self.standard_button = ttk.Button(form, text="Use Standard Time / Charge", command=self._use_standard)
        self.standard_button.grid(row=5, column=0, columnspan=2, sticky=tk.W, pady=6)

        ttk.Label(form, text="Work Center Override").grid(row=6, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        choices = work_center_choices()
        if line and line.work_center and line.work_center not in choices:
            choices += (line.work_center,)
        self.work_center = ttk.Combobox(form, values=("", *choices), state="readonly", width=32)
        self.work_center.grid(row=6, column=1, sticky=tk.EW, pady=4)
        self.work_center.set(line.work_center if line else "")
        self.work_center_hint = ttk.Label(form, style="Hint.TLabel", wraplength=380)
        self.work_center_hint.grid(row=7, column=0, columnspan=2, sticky=tk.W, pady=4)

        if line is not None:
            self.op_type.set(line.op_type)
            self.description.insert(0, line.description)
            self.total_minutes.delete(0, tk.END)
            self.total_minutes.insert(0, str(line.total_minutes))
            self.line_charge.delete(0, tk.END)
            self.line_charge.insert(0, str(line.line_charge))

        self.op_type.bind("<<ComboboxSelected>>", self._on_op_type_changed)
        self.op_type.bind("<KeyRelease>", self._on_op_type_changed)
        self._on_op_type_changed()

        actions = ttk.Frame(form)
        actions.grid(row=8, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save", command=self._save).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.bind("<Return>", lambda _event: self._save())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        if instructions:
            # Requested from another app, so Open ERP is usually behind the chat window.
            dialog.lift()
            dialog.focus_force()
        self.op_type.focus_set()
        dialog.wait_window()

    def _set_minutes_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.total_minutes.configure(state=state)

    def _no_time_or_charge(self, op_type: str) -> bool:
        """True when this Op Type has no time/line charge here: Purchase Stock (flat cost is
        defined under Additional Expenses) or a Service Op Type (cost is quantity-dependent
        and only known once a quote quantity is chosen in Quote Builder).
        """
        if op_type.casefold() in (PURCHASE_STOCK_OP_TYPE.casefold(), SUB_COMPONENT_OP_TYPE.casefold()):
            return True
        operation = self._rates.get_rate(op_type)
        return operation is not None and operation.is_service

    def _on_op_type_changed(self, _event: tk.Event | None = None) -> None:
        op_type = self.op_type.get().strip()
        is_purchase_stock = op_type.casefold() == PURCHASE_STOCK_OP_TYPE.casefold()
        no_time_or_charge = self._no_time_or_charge(op_type)
        operation = self._rates.get_rate(op_type)
        center = operation.work_center if operation else default_work_center(op_type)
        self.work_center.configure(state="readonly" if op_type else "disabled")
        self.work_center_hint.configure(text=(
            f"Blank uses type default: {center or '(unassigned)'}. Work centers are types, not specific machines."
            if op_type else "Notes and charges have no work center."
        ))
        self.standard_button.configure(
            state="normal" if operation and operation.value_add and not no_time_or_charge else "disabled"
        )
        if no_time_or_charge:
            self.total_minutes.configure(state="normal")
            self.total_minutes.delete(0, tk.END)
            self.total_minutes.insert(0, "0")
            self.line_charge.configure(state="normal")
            self.line_charge.delete(0, tk.END)
            self.line_charge.insert(0, "0")
        self._set_minutes_enabled(bool(op_type) and not no_time_or_charge)
        self.line_charge.configure(state="disabled" if no_time_or_charge else "normal")
        if op_type.casefold() == SUB_COMPONENT_OP_TYPE.casefold():
            self.cost_source_label.configure(
                text="Select the saved component and quantity per assembly on the linked Additional Expense row."
            )
            self.cost_source_label.grid()
        elif is_purchase_stock:
            self.cost_source_label.configure(
                text="Purchase Stock has no time or line charge; enter its cost under Additional Expenses."
            )
            self.cost_source_label.grid()
        elif no_time_or_charge:
            self.cost_source_label.configure(
                text=(
                    "This Op Type is priced as a quantity-dependent Service in Quote Builder; "
                    "it has no time or line charge here."
                )
            )
            self.cost_source_label.grid()
        else:
            self.cost_source_label.grid_remove()

    def _use_standard(self) -> None:
        operation = self._rates.get_rate(self.op_type.get().strip())
        if operation is None or not operation.value_add:
            messagebox.showerror("Standard Operation", "Select a value-add operation first.", parent=self._dialog)
            return
        for widget, value in ((self.total_minutes, operation.standard_minutes),
                              (self.line_charge, operation.standard_line_charge)):
            widget.delete(0, tk.END)
            widget.insert(0, str(value))

    def _save(self) -> None:
        op_type = self.op_type.get().strip()
        no_time_or_charge = self._no_time_or_charge(op_type)
        try:
            total_minutes = (
                _to_float(self.total_minutes.get(), "Total Min.")
                if op_type and not no_time_or_charge
                else 0.0
            )
            line_charge = (
                _to_float(self.line_charge.get(), "Line Charge")
                if not no_time_or_charge
                else 0.0
            )
        except ValueError as error:
            messagebox.showerror("Add Build Step", str(error), parent=self._dialog)
            return

        description = self.description.get().strip()
        if not op_type and not description:
            messagebox.showerror(
                "Add Build Step",
                "Enter a description or production note for a note or charge-only row.",
                parent=self._dialog,
            )
            return

        identity_fields = {"entity_id": self._line.entity_id} if self._line is not None else {}
        self.result = OperationLine(
            op_type=op_type,
            description=description,
            total_minutes=total_minutes,
            line_charge=line_charge,
            work_center=self.work_center.get() if op_type else "",
            **identity_fields,
        )
        self._dialog.destroy()


class _ExpenseLineDialog:
    """Add/Edit dialog for one Additional Expenses table row.

    Supports four entry modes, selected by radio button:

    * Flat - Cost ($) entered directly.
    * Purchased Component - a part only consumes part of a purchased package (e.g. screws,
      o-rings, bearings bought in a box). Pkg/Asm quantities plus the package's purchase cost
      derive Cost per Asm, matching the original workbook's PURCHASE COMPONENT block.
    * Bar Stock / Plate Stock - a part is cut from a purchased bar or plate that yields several
      parts. A quick calculator derives Parts Per Bar/Plate from bar length & cut length (or
      part & plate dimensions), matching the workbook's PARTS PER BAR / PARTS PER PLATE and
      PURCHASE BAR STOCK / PURCHASE PLATE STOCK blocks; dividing the bar/plate's purchase cost
      by that count gives the per-part cost. "Calculate" only fills the Parts Per Bar/Plate
      field - it's then editable, so a manual override isn't silently overwritten by later
      quick-calculator edits.

    Unlike value-add operations (Mill, Turn, Inspect, ...), purchased components and bar/plate
    stock get a Service Markup applied on top (see Manage Operation Rates - "Purchase
    Component" and "Purchase Stock" Op Types), previewed live here.
    """

    _MODES = ("flat", "component", "bar", "plate")

    def __init__(self, parent: tk.Misc, rates: OperationRates, expense: ExpenseLine | None = None) -> None:
        self.result: ExpenseLine | None = None
        self._rates = rates
        self._expense = expense
        is_linked = expense is not None and expense.linked_operation_id is not None

        dialog = tk.Toplevel(parent)
        self._dialog = dialog
        dialog.title("Edit Linked Expense" if is_linked else ("Edit Expense" if expense else "Add Expense"))
        dialog.transient(parent)
        dialog.resizable(False, False)

        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)
        form.columnconfigure(1, weight=1)

        if is_linked:
            ttk.Label(
                form,
                text=(
                    "This expense is linked to a non-value-add build step; its name stays in "
                    "sync automatically. Use the calculators below to set its actual cost."
                ),
                style="Hint.TLabel",
                wraplength=360,
                justify=tk.LEFT,
            ).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))

        ttk.Label(form, text="Name *").grid(row=1, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.name = ttk.Entry(form, width=35)
        self.name.grid(row=1, column=1, sticky=tk.EW, pady=4)

        initial_mode = "flat"
        if expense is not None:
            if expense.is_purchased_component:
                initial_mode = "component"
            elif expense.is_container_stock:
                initial_mode = "plate" if expense.stock_kind == "plate" else "bar"
        self.mode_var = tk.StringVar(value=initial_mode)

        mode_frame = ttk.Frame(form)
        mode_frame.grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(4, 8))
        for mode, label in (
            ("flat", "Flat cost"),
            ("component", "Purchased component"),
            ("bar", "Bar stock"),
            ("plate", "Plate stock"),
        ):
            ttk.Radiobutton(
                mode_frame, text=label, value=mode, variable=self.mode_var, command=self._on_mode_changed
            ).pack(side=tk.LEFT, padx=(0, 10))

        # Flat-cost entry.
        self.flat_frame = ttk.Frame(form)
        self.flat_frame.grid(row=3, column=0, columnspan=2, sticky=tk.EW)
        self.flat_frame.columnconfigure(1, weight=1)
        ttk.Label(self.flat_frame, text="Cost ($)").grid(row=0, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        self.cost = ttk.Entry(self.flat_frame, width=35)
        self.cost.insert(0, "0")
        self.cost.grid(row=0, column=1, sticky=tk.EW, pady=4)

        # Purchased-component entry - Pkg Qty (units per package), Asm Qty (units this part
        # uses), and the package's purchase cost; Cost per Asm is derived, read-only.
        self.component_frame = ttk.Frame(form)
        self.component_frame.grid(row=3, column=0, columnspan=2, sticky=tk.EW)
        self.component_frame.columnconfigure(1, weight=1)
        ttk.Label(self.component_frame, text="Pkg Qty (units per package)").grid(
            row=0, column=0, sticky=tk.W, padx=(0, 12), pady=4
        )
        self.package_quantity = ttk.Entry(self.component_frame, width=35)
        self.package_quantity.insert(0, "1")
        self.package_quantity.grid(row=0, column=1, sticky=tk.EW, pady=4)

        ttk.Label(self.component_frame, text="Asm Qty (units used)").grid(
            row=1, column=0, sticky=tk.W, padx=(0, 12), pady=4
        )
        self.assembly_quantity = ttk.Entry(self.component_frame, width=35)
        self.assembly_quantity.insert(0, "1")
        self.assembly_quantity.grid(row=1, column=1, sticky=tk.EW, pady=4)

        ttk.Label(self.component_frame, text="Cost per Pkg ($)").grid(
            row=2, column=0, sticky=tk.W, padx=(0, 12), pady=4
        )
        self.cost_per_package = ttk.Entry(self.component_frame, width=35)
        self.cost_per_package.insert(0, "0")
        self.cost_per_package.grid(row=2, column=1, sticky=tk.EW, pady=4)

        self.component_computed_label = ttk.Label(
            self.component_frame, text="Cost per Asm (raw): $0.00", font=("", 9, "bold")
        )
        self.component_computed_label.grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))

        self.component_marked_up_label = ttk.Label(self.component_frame, text="Charge (with markup): $0.00")
        self.component_marked_up_label.grid(row=4, column=0, columnspan=2, sticky=tk.W)

        for entry in (self.package_quantity, self.assembly_quantity, self.cost_per_package):
            entry.bind("<KeyRelease>", lambda _event: self._refresh_component_cost())

        # Bar Stock entry - quick calculator (Bar Length, Cut Length) derives Parts Per Bar on
        # demand; Parts Per Bar and Cost Per Bar are what's actually saved.
        self.bar_frame = ttk.Frame(form)
        self.bar_frame.grid(row=3, column=0, columnspan=2, sticky=tk.EW)
        self.bar_frame.columnconfigure(1, weight=1)
        self.bar_length_ft, self.bar_length_in, self.cut_length_in, self.parts_per_bar, self.cost_per_bar = (
            self._build_container_frame(
                self.bar_frame,
                calc_label="Calculate Parts Per Bar",
                calc_command=self._calculate_parts_per_bar,
                dim_rows=(
                    ("Bar Length (ft)", "0"),
                    ("Bar Length (in)", "0"),
                    ("Cut Length (in)", "0"),
                ),
                parts_label="Parts Per Bar",
                cost_label="Cost Per Bar ($)",
            )
        )
        self.parts_per_bar_label, self.cost_per_bar_label = self._build_container_preview(
            self.bar_frame, row=6, basis_label="part"
        )
        for entry in (self.bar_length_ft, self.bar_length_in, self.cut_length_in):
            entry.bind("<KeyRelease>", lambda _event: None)
        for entry in (self.parts_per_bar, self.cost_per_bar):
            entry.bind("<KeyRelease>", lambda _event: self._refresh_bar_cost())

        # Plate Stock entry - quick calculator (Part Dimension, Plate Dimension) derives Parts
        # Per Plate on demand; Parts Per Plate and Cost Per Plate are what's actually saved.
        self.plate_frame = ttk.Frame(form)
        self.plate_frame.grid(row=3, column=0, columnspan=2, sticky=tk.EW)
        self.plate_frame.columnconfigure(1, weight=1)
        (
            self.part_dimension_x,
            self.part_dimension_y,
            self.plate_dimension_x,
            self.plate_dimension_y,
            self.parts_per_plate,
            self.cost_per_plate,
        ) = self._build_plate_frame()
        self.parts_per_plate_label, self.cost_per_plate_label = self._build_container_preview(
            self.plate_frame, row=7, basis_label="part"
        )
        for entry in (
            self.part_dimension_x,
            self.part_dimension_y,
            self.plate_dimension_x,
            self.plate_dimension_y,
        ):
            entry.bind("<KeyRelease>", lambda _event: None)
        for entry in (self.parts_per_plate, self.cost_per_plate):
            entry.bind("<KeyRelease>", lambda _event: self._refresh_plate_cost())

        if expense is not None:
            self.name.insert(0, expense.name)
            if expense.is_purchased_component:
                self.package_quantity.delete(0, tk.END)
                self.package_quantity.insert(0, str(expense.package_quantity))
                self.assembly_quantity.delete(0, tk.END)
                self.assembly_quantity.insert(0, str(expense.assembly_quantity))
                self.cost_per_package.delete(0, tk.END)
                self.cost_per_package.insert(0, str(expense.cost_per_package))
            elif expense.is_container_stock and expense.stock_kind == "plate":
                self.part_dimension_x.delete(0, tk.END)
                self.part_dimension_x.insert(0, str(expense.part_dimension_x))
                self.part_dimension_y.delete(0, tk.END)
                self.part_dimension_y.insert(0, str(expense.part_dimension_y))
                self.plate_dimension_x.delete(0, tk.END)
                self.plate_dimension_x.insert(0, str(expense.plate_dimension_x))
                self.plate_dimension_y.delete(0, tk.END)
                self.plate_dimension_y.insert(0, str(expense.plate_dimension_y))
                self.parts_per_plate.delete(0, tk.END)
                self.parts_per_plate.insert(0, str(expense.parts_per_container))
                self.cost_per_plate.delete(0, tk.END)
                self.cost_per_plate.insert(0, str(expense.cost_per_container))
            elif expense.is_container_stock:
                self.bar_length_ft.delete(0, tk.END)
                self.bar_length_ft.insert(0, str(expense.bar_length_ft))
                self.bar_length_in.delete(0, tk.END)
                self.bar_length_in.insert(0, str(expense.bar_length_in))
                self.cut_length_in.delete(0, tk.END)
                self.cut_length_in.insert(0, str(expense.cut_length_in))
                self.parts_per_bar.delete(0, tk.END)
                self.parts_per_bar.insert(0, str(expense.parts_per_container))
                self.cost_per_bar.delete(0, tk.END)
                self.cost_per_bar.insert(0, str(expense.cost_per_container))
            else:
                self.cost.delete(0, tk.END)
                self.cost.insert(0, str(expense.cost))

        self._on_mode_changed()
        if is_linked:
            self.name.configure(state="disabled")

        actions = ttk.Frame(form)
        actions.grid(row=4, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save", command=self._save).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.bind("<Return>", lambda _event: self._save())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        self.name.focus_set()
        dialog.wait_window()

    def _build_container_frame(
        self,
        frame: ttk.Frame,
        *,
        calc_label: str,
        calc_command,
        dim_rows: tuple[tuple[str, str], ...],
        parts_label: str,
        cost_label: str,
    ):
        dim_entries: list[ttk.Entry] = []
        for row, (label, default) in enumerate(dim_rows):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 12), pady=4)
            entry = ttk.Entry(frame, width=35)
            entry.insert(0, default)
            entry.grid(row=row, column=1, sticky=tk.EW, pady=4)
            dim_entries.append(entry)

        calc_row = len(dim_rows)
        ttk.Button(frame, text=calc_label, command=calc_command).grid(
            row=calc_row, column=0, columnspan=2, sticky=tk.W, pady=(0, 8)
        )

        ttk.Label(frame, text=parts_label).grid(
            row=calc_row + 1, column=0, sticky=tk.W, padx=(0, 12), pady=4
        )
        parts_entry = ttk.Entry(frame, width=35)
        parts_entry.insert(0, "0")
        parts_entry.grid(row=calc_row + 1, column=1, sticky=tk.EW, pady=4)

        ttk.Label(frame, text=cost_label).grid(
            row=calc_row + 2, column=0, sticky=tk.W, padx=(0, 12), pady=4
        )
        cost_entry = ttk.Entry(frame, width=35)
        cost_entry.insert(0, "0")
        cost_entry.grid(row=calc_row + 2, column=1, sticky=tk.EW, pady=4)

        return (*dim_entries, parts_entry, cost_entry)

    def _build_plate_frame(self):
        return self._build_container_frame(
            self.plate_frame,
            calc_label="Calculate Parts Per Plate",
            calc_command=self._calculate_parts_per_plate,
            dim_rows=(
                ("Part Dimension X (in)", "0"),
                ("Part Dimension Y (in)", "0"),
                ("Plate Dimension X (in)", "0"),
                ("Plate Dimension Y (in)", "0"),
            ),
            parts_label="Parts Per Plate",
            cost_label="Cost Per Plate ($)",
        )

    def _build_container_preview(self, frame: ttk.Frame, *, row: int, basis_label: str):
        computed_label = ttk.Label(frame, text=f"Cost per {basis_label} (raw): $0.00", font=("", 9, "bold"))
        computed_label.grid(row=row, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        marked_up_label = ttk.Label(frame, text="Charge (with markup): $0.00")
        marked_up_label.grid(row=row + 1, column=0, columnspan=2, sticky=tk.W)
        return computed_label, marked_up_label

    def _on_mode_changed(self) -> None:
        mode = self.mode_var.get()
        self.flat_frame.grid_remove()
        self.component_frame.grid_remove()
        self.bar_frame.grid_remove()
        self.plate_frame.grid_remove()
        if mode == "component":
            self.component_frame.grid()
            self._refresh_component_cost()
        elif mode == "bar":
            self.bar_frame.grid()
            self._refresh_bar_cost()
        elif mode == "plate":
            self.plate_frame.grid()
            self._refresh_plate_cost()
        else:
            self.flat_frame.grid()

    def _calculate_parts_per_bar(self) -> None:
        try:
            bar_length_ft = _to_float(self.bar_length_ft.get(), "Bar Length (ft)")
            bar_length_in = _to_float(self.bar_length_in.get(), "Bar Length (in)")
            cut_length_in = _to_float(self.cut_length_in.get(), "Cut Length (in)")
        except ValueError as error:
            messagebox.showerror("Calculate Parts Per Bar", str(error), parent=self._dialog)
            return
        if cut_length_in <= 0:
            messagebox.showerror(
                "Calculate Parts Per Bar", "Cut Length must be greater than zero.", parent=self._dialog
            )
            return
        total_bar_in = bar_length_ft * 12 + bar_length_in
        parts = int(total_bar_in // cut_length_in)
        self.parts_per_bar.delete(0, tk.END)
        self.parts_per_bar.insert(0, str(parts))
        self._refresh_bar_cost()

    def _calculate_parts_per_plate(self) -> None:
        try:
            part_x = _to_float(self.part_dimension_x.get(), "Part Dimension X")
            part_y = _to_float(self.part_dimension_y.get(), "Part Dimension Y")
            plate_x = _to_float(self.plate_dimension_x.get(), "Plate Dimension X")
            plate_y = _to_float(self.plate_dimension_y.get(), "Plate Dimension Y")
        except ValueError as error:
            messagebox.showerror("Calculate Parts Per Plate", str(error), parent=self._dialog)
            return
        if part_x <= 0 or part_y <= 0:
            messagebox.showerror(
                "Calculate Parts Per Plate", "Part Dimensions must be greater than zero.", parent=self._dialog
            )
            return
        parts_x = int(plate_x // part_x)
        parts_y = int(plate_y // part_y)
        self.parts_per_plate.delete(0, tk.END)
        self.parts_per_plate.insert(0, str(parts_x * parts_y))
        self._refresh_plate_cost()

    def _container_markup(self) -> float:
        operation = self._rates.get_rate(PURCHASE_STOCK_OP_TYPE)
        return operation.markup if operation is not None else 1.0

    def _refresh_component_cost(self) -> None:
        try:
            package_quantity = _to_float(self.package_quantity.get(), "Pkg Qty")
            assembly_quantity = _to_float(self.assembly_quantity.get(), "Asm Qty")
            cost_per_package = _to_float(self.cost_per_package.get(), "Cost per Pkg")
            raw_cost = (cost_per_package / package_quantity * assembly_quantity) if package_quantity else 0.0
        except ValueError:
            raw_cost = 0.0
        operation = self._rates.get_rate(PURCHASE_COMPONENT_OP_TYPE)
        markup = operation.markup if operation is not None else 1.0
        self.component_computed_label.configure(text=f"Cost per Asm (raw): ${raw_cost:.2f}")
        self.component_marked_up_label.configure(
            text=f"Charge (with markup \u00d7{markup:.2f}): ${raw_cost * markup:.2f}"
        )

    def _refresh_bar_cost(self) -> None:
        try:
            parts_per_bar = _to_float(self.parts_per_bar.get(), "Parts Per Bar")
            cost_per_bar = _to_float(self.cost_per_bar.get(), "Cost Per Bar")
            raw_cost = (cost_per_bar / parts_per_bar) if parts_per_bar else 0.0
        except ValueError:
            raw_cost = 0.0
        markup = self._container_markup()
        self.parts_per_bar_label.configure(text=f"Cost per part (raw): ${raw_cost:.2f}")
        self.cost_per_bar_label.configure(
            text=f"Charge (with markup \u00d7{markup:.2f}): ${raw_cost * markup:.2f}"
        )

    def _refresh_plate_cost(self) -> None:
        try:
            parts_per_plate = _to_float(self.parts_per_plate.get(), "Parts Per Plate")
            cost_per_plate = _to_float(self.cost_per_plate.get(), "Cost Per Plate")
            raw_cost = (cost_per_plate / parts_per_plate) if parts_per_plate else 0.0
        except ValueError:
            raw_cost = 0.0
        markup = self._container_markup()
        self.parts_per_plate_label.configure(text=f"Cost per part (raw): ${raw_cost:.2f}")
        self.cost_per_plate_label.configure(
            text=f"Charge (with markup \u00d7{markup:.2f}): ${raw_cost * markup:.2f}"
        )

    def _save(self) -> None:
        name = self.name.get().strip()
        if not name:
            messagebox.showerror("Add Expense", "Name is required.", parent=self._dialog)
            return
        identity_fields = (
            dict(entity_id=self._expense.entity_id, linked_operation_id=self._expense.linked_operation_id)
            if self._expense is not None
            else {}
        )

        mode = self.mode_var.get()
        if mode == "component":
            try:
                package_quantity = _to_float(self.package_quantity.get(), "Pkg Qty")
                assembly_quantity = _to_float(self.assembly_quantity.get(), "Asm Qty")
                cost_per_package = _to_float(self.cost_per_package.get(), "Cost per Pkg")
            except ValueError as error:
                messagebox.showerror("Add Expense", str(error), parent=self._dialog)
                return
            if package_quantity <= 0:
                messagebox.showerror(
                    "Add Expense", "Pkg Qty must be greater than zero.", parent=self._dialog
                )
                return
            if assembly_quantity < 0:
                messagebox.showerror(
                    "Add Expense", "Asm Qty cannot be negative.", parent=self._dialog
                )
                return
            if cost_per_package < 0:
                messagebox.showerror(
                    "Add Expense", "Cost per Pkg cannot be negative.", parent=self._dialog
                )
                return
            self.result = ExpenseLine(
                name=name,
                package_quantity=package_quantity,
                assembly_quantity=assembly_quantity,
                cost_per_package=cost_per_package,
                **identity_fields,
            )
        elif mode in ("bar", "plate"):
            if mode == "bar":
                try:
                    bar_length_ft = _to_float(self.bar_length_ft.get(), "Bar Length (ft)")
                    bar_length_in = _to_float(self.bar_length_in.get(), "Bar Length (in)")
                    cut_length_in = _to_float(self.cut_length_in.get(), "Cut Length (in)")
                    parts_per_container = _to_float(self.parts_per_bar.get(), "Parts Per Bar")
                    cost_per_container = _to_float(self.cost_per_bar.get(), "Cost Per Bar")
                except ValueError as error:
                    messagebox.showerror("Add Expense", str(error), parent=self._dialog)
                    return
                extra_fields = dict(
                    bar_length_ft=bar_length_ft,
                    bar_length_in=bar_length_in,
                    cut_length_in=cut_length_in,
                )
            else:
                try:
                    part_x = _to_float(self.part_dimension_x.get(), "Part Dimension X")
                    part_y = _to_float(self.part_dimension_y.get(), "Part Dimension Y")
                    plate_x = _to_float(self.plate_dimension_x.get(), "Plate Dimension X")
                    plate_y = _to_float(self.plate_dimension_y.get(), "Plate Dimension Y")
                    parts_per_container = _to_float(self.parts_per_plate.get(), "Parts Per Plate")
                    cost_per_container = _to_float(self.cost_per_plate.get(), "Cost Per Plate")
                except ValueError as error:
                    messagebox.showerror("Add Expense", str(error), parent=self._dialog)
                    return
                extra_fields = dict(
                    part_dimension_x=part_x,
                    part_dimension_y=part_y,
                    plate_dimension_x=plate_x,
                    plate_dimension_y=plate_y,
                )
            if parts_per_container <= 0:
                messagebox.showerror(
                    "Add Expense", "Parts Per Bar/Plate must be greater than zero.", parent=self._dialog
                )
                return
            self.result = ExpenseLine(
                name=name,
                parts_per_container=parts_per_container,
                cost_per_container=cost_per_container,
                stock_kind=mode,
                **extra_fields,
                **identity_fields,
            )
        else:
            try:
                cost = _to_float(self.cost.get(), "Cost")
            except ValueError as error:
                messagebox.showerror("Add Expense", str(error), parent=self._dialog)
                return
            self.result = ExpenseLine(name=name, cost=cost, **identity_fields)
        self._dialog.destroy()



class _SubComponentDialog(simpledialog.Dialog):
    def __init__(
        self, parent, rates: OperationRates, expense: ExpenseLine, assembly: PartBuild, store=PartBuildStore,
    ):
        self._rates = rates
        self._expense = expense
        self._assembly = assembly
        self._store = store
        self._component_id = expense.component_build_id or ""
        super().__init__(parent, title="Edit Sub Component")

    def body(self, master):
        ttk.Label(master, text=self._expense.name, font=("", 10, "bold")).grid(
            row=0, column=0, columnspan=2, sticky=tk.W, padx=8, pady=8
        )
        self.part_label = ttk.Label(master, wraplength=460)
        self.part_label.grid(row=1, column=0, sticky=tk.W, padx=8, pady=8)
        choose = ttk.Button(master, text="Select Part...", command=self._pick_part)
        choose.grid(row=1, column=1, padx=8, pady=8)
        ttk.Label(master, text="Quantity per assembly").grid(row=2, column=0, sticky=tk.W, padx=8)
        self.quantity_var = tk.StringVar(self, value=str(self._expense.component_quantity))
        ttk.Entry(master, textvariable=self.quantity_var, width=12).grid(row=2, column=1, padx=8)
        self.cost_label = ttk.Label(master, wraplength=560, justify=tk.LEFT)
        self.cost_label.grid(row=3, column=0, columnspan=2, sticky=tk.W, padx=8, pady=8)
        ttk.Label(master, text=(
            "Uses the saved component's current build costs, not its selling price.\n"
            "Outside services are priced at the required quantity in Quote Builder."
        ), style="Hint.TLabel").grid(row=4, column=0, columnspan=2, sticky=tk.W, padx=8, pady=8)
        self.quantity_var.trace_add("write", lambda *_: self._refresh_preview())
        self._refresh_preview()
        return choose

    def buttonbox(self):
        box = ttk.Frame(self, padding=8)
        box.pack(fill=tk.X)
        ttk.Button(box, text="Cancel", command=self.cancel).pack(side=tk.RIGHT)
        SaveButton(box, text="Save", command=self.ok).pack(side=tk.RIGHT, padx=8)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    def _pick_part(self):
        try:
            selected = (
                choose_part_build(self) if self._store is PartBuildStore
                else choose_part_build(self, self._store)
            )
            if selected:
                self._component_id = selected
                self._refresh_preview()
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Select Sub Component", str(error), parent=self)
        finally:
            self.grab_set()

    def _read_component(self) -> tuple[ExpenseLine, PartBuild]:
        expense = replace(
            self._expense, component_build_id=self._component_id,
            component_quantity=component_quantity(self.quantity_var.get()),
        )
        component = expense.load_component(self._store.load)
        requirements = component.component_requirements(self._store.load)
        if any(build.entity_id == self._assembly.entity_id for build, _quantity in requirements):
            raise ValueError("Circular Sub Component link: an assembly cannot contain itself.")
        return expense, component

    def _refresh_preview(self):
        try:
            expense, component = self._read_component()
            self.part_label.configure(
                text=f"{component.customer}\n{component.part_number} Rev {component.revision}\n{component.description}"
            )
            with self._rates.snapshot():
                value_add = component.value_add_cost(self._rates, self._store.load)
                other = component.non_value_add_cost(self._rates, self._store.load)
            self.cost_label.configure(text=(
                f"Build cost each: ${value_add + other:.2f}\n"
                f"Contribution per assembly ({expense.component_quantity}): "
                f"${(value_add + other) * expense.component_quantity:.2f}\n"
                f"Value add: ${value_add * expense.component_quantity:.2f}    "
                f"Other charges: ${other * expense.component_quantity:.2f}"
            ))
        except (RuntimeError, OSError, ValueError) as error:
            self.part_label.configure(text="Select a saved part and revision.")
            self.cost_label.configure(text=str(error))

    def validate(self):
        try:
            self._candidate, _component = self._read_component()
            self._candidate.total_cost(self._rates, load_component=self._store.load)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Sub Component", str(error), parent=self)
            return False
        return True

    def apply(self):
        self.result = self._candidate


class _PartBuildPicker(RecordPicker):
    """Load saved part summaries into the shared record picker."""

    _COLUMNS: tuple[tuple[str, str, int], ...] = (
        ("customer", "Customer", 160),
        ("part_number", "Part #", 140),
        ("revision", "Revision", 80),
        ("description", "Description", 230),
        ("status", "Status", 90),
        ("updated_at", "Last Saved", 170),
    )

    def __init__(
        self, parent: tk.Misc, *, title: str = "Open Part Build", action_label: str = "Open",
        store=PartBuildStore,
    ) -> None:
        super().__init__(
            parent, title, store.list_summaries(), self._COLUMNS,
            action_label=action_label,
            filter_toggle=("Show obsolete", lambda record: record.get("status", "Active") == "Active"),
        )


def choose_part_build(parent: tk.Misc, store=PartBuildStore) -> str | None:
    """Use the saved-part picker without opening the selected build in Part Builder."""
    entity_id = _PartBuildPicker(parent, title="Select Part", action_label="Select", store=store).result
    if entity_id:
        build = store.load(entity_id)
        if build is None:
            raise ValueError("The selected part build no longer exists.")
        if not confirm_part_use(parent, build, store):
            return None
    return entity_id


class _WorkCenterDialog(simpledialog.Dialog):
    def body(self, master):
        ttk.Label(master, text="Default work-center type (blank = unassigned).\n"
                  "Add custom types in Master Schedule > Board > Add Work Center.").pack(padx=12, pady=8)
        self.choice = ttk.Combobox(master, values=("", *self.choices), state="readonly", width=32)
        self.choice.set(self.initial_center)
        self.choice.pack(padx=12, pady=8)
        ttk.Label(master, text="Default Routing Min/Piece (used when the build time is 0).\n"
                  "Planning only; does not change build costs or standard times.").pack(padx=12, pady=8)
        self.minutes = ttk.Entry(master, width=16)
        self.minutes.insert(0, f"{self.initial_minutes:g}")
        self.minutes.pack(padx=12, pady=8)
        return self.choice

    def __init__(self, parent, initial_center, initial_minutes=0.0, choices=None):
        self.initial_center = initial_center
        self.initial_minutes = initial_minutes
        self.choices = choices if choices is not None else work_center_choices()
        super().__init__(parent, title="Default Work Center")

    def validate(self):
        try:
            validate_routing_minutes(self.minutes.get())
        except ValueError as error:
            messagebox.showerror("Default Work Center", str(error), parent=self)
            return False
        return True

    def apply(self):
        self.result = (self.choice.get(), validate_routing_minutes(self.minutes.get()))


class _OperationRateDialog(simpledialog.Dialog):
    def __init__(self, parent: tk.Misc, initial: OperationRate | None,
                 other_names: list[str], save: Callable[[OperationRate], None],
                 work_centers: tuple[str, ...] | None = None) -> None:
        self.initial = initial or OperationRate("", 1.0, value_add=False)
        self.other_names = {name.strip().casefold() for name in other_names}
        self.save_operation = save
        self.work_centers = work_centers if work_centers is not None else work_center_choices()
        self.candidate: OperationRate | None = None
        super().__init__(parent, title="Edit Operation" if initial else "Add Operation")

    def body(self, master):
        master.columnconfigure(1, weight=1)
        self.fields: dict[str, ttk.Entry] = {}
        labels = (
            ("name", "Op Type"),
            ("shop_rate_ratio", "Shop Rate Ratio"),
            ("min_charge", "Minimum Charge"),
            ("min_cost", "Minimum Cost / Piece"),
            ("markup", "Markup Multiplier"),
            ("standard_minutes", "Standard Min / Piece"),
            ("standard_line_charge", "Standard Charge / Piece"),
            ("routing_minutes", "Default Routing Min / Piece"),
        )
        self.field_labels = dict(labels)
        for row, (key, label) in enumerate(labels):
            ttk.Label(master, text=label).grid(row=row, column=0, sticky=tk.W, padx=(8, 16), pady=4)
            entry = ttk.Entry(master, width=32)
            value = getattr(self.initial, key)
            entry.insert(0, value if isinstance(value, str) else f"{value:g}")
            entry.grid(row=row, column=1, sticky=tk.EW, padx=8, pady=4)
            self.fields[key] = entry
        ttk.Label(master, text="Value Add?").grid(row=8, column=0, sticky=tk.W, padx=8, pady=4)
        self.classification = ttk.Combobox(master, values=("Yes", "No", "Service"), state="readonly", width=29)
        self.classification.set("Service" if self.initial.is_service else "Yes" if self.initial.value_add else "No")
        self.classification.grid(row=8, column=1, sticky=tk.EW, padx=8, pady=4)
        ttk.Label(master, text="Work Center Type").grid(row=9, column=0, sticky=tk.W, padx=8, pady=4)
        choices = list(self.work_centers)
        if self.initial.work_center and self.initial.work_center not in choices:
            choices += (self.initial.work_center,)
        self.work_center = ttk.Combobox(master, values=("", *choices), state="readonly", width=29)
        self.work_center.set(self.initial.work_center)
        self.work_center.grid(row=9, column=1, sticky=tk.EW, padx=8, pady=4)
        ttk.Label(
            master, text="Yes = value-add; No = non-value-add; Service = outside service with minimums.\n"
            "Ratio x shop rate determines hourly cost. Markup 1.1 means +10%.\n"
            "Standard time/charge are copied with Use Standard Time / Charge in a build.\n"
            "Default routing time is planning only, used when the build time is 0.",
            wraplength=510, justify=tk.LEFT, style="Hint.TLabel",
        ).grid(row=10, column=0, columnspan=2, sticky=tk.W, padx=8, pady=(8, 4))
        return self.fields["name"]

    def buttonbox(self):
        actions = ttk.Frame(self, padding=8)
        actions.pack(fill=tk.X)
        ttk.Button(actions, text="Cancel", command=self.cancel).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save", command=self.ok).pack(side=tk.RIGHT, padx=(0, 8))
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    def validate(self):
        try:
            name = self.fields["name"].get().strip()
            if not name:
                raise ValueError("Op Type is required.")
            if name.casefold() in self.other_names:
                raise ValueError("An operation with that name already exists.")
            values: dict[str, float] = {}
            for key, entry in self.fields.items():
                if key == "name":
                    continue
                label = self.field_labels[key]
                if not entry.get().strip():
                    raise ValueError(f"{label} is required; enter 0 for none.")
                value = _to_float(entry.get(), label)
                if not math.isfinite(value) or value < 0:
                    raise ValueError(f"{label} must be finite and non-negative.")
                values[key] = value
            classification = self.classification.get()
            if classification not in ("Yes", "No", "Service"):
                raise ValueError("Choose Yes, No or Service for Value Add?")
            candidate = OperationRate(
                name=name, shop_rate_ratio=values["shop_rate_ratio"], min_charge=values["min_charge"],
                min_cost=values["min_cost"], markup=values["markup"],
                standard_minutes=values["standard_minutes"], standard_line_charge=values["standard_line_charge"],
                routing_minutes=values["routing_minutes"],
                value_add=classification == "Yes", is_service=classification == "Service",
                work_center=validate_work_center(self.work_center.get()),
            )
            self.save_operation(candidate)
        except (RuntimeError, ValueError, OSError) as error:
            messagebox.showerror(self.title(), str(error), parent=self)
            return False
        self.candidate = candidate
        return True

    def apply(self):
        self.result = self.candidate


class _OperationRateEditor(ttk.Frame):
    """Shop Rate + editable table of Op Type -> Shop Rate Ratio, inside the Manage Operation
    Rates dialog. Cost $/Hr and $/Min are shown read-only, computed live from the Shop Rate."""

    def __init__(self, parent: tk.Misc, rates: OperationRates) -> None:
        super().__init__(parent)
        self._rates_store = rates
        self._shop_rate, self._operations = rates.load()

        shop_rate_row = ttk.Frame(self)
        shop_rate_row.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(shop_rate_row, text="Shop Rate ($/hr):", font=("", 10, "bold")).pack(side=tk.LEFT)
        self.shop_rate_var = tk.StringVar(value=f"{self._shop_rate:g}")
        shop_rate_entry = ttk.Entry(shop_rate_row, textvariable=self.shop_rate_var, width=12)
        shop_rate_entry.pack(side=tk.LEFT, padx=(8, 8))
        ttk.Label(
            shop_rate_row,
            text=(
                "Every Op Type's cost is Shop Rate x its Shop Rate Ratio. Update this once "
                "(e.g. yearly) to re-price everything."
            ),
            style="Hint.TLabel",
            wraplength=420,
            justify=tk.LEFT,
        ).pack(side=tk.LEFT)
        shop_rate_entry.bind("<FocusOut>", lambda _event: self._on_shop_rate_changed())
        shop_rate_entry.bind("<Return>", lambda _event: self._on_shop_rate_changed())

        columns = (
            "name",
            "value_add",
            "shop_rate_ratio",
            "cost_per_hour",
            "cost_per_min",
            "min_charge",
            "min_cost",
            "markup",
            "standard_minutes",
            "standard_line_charge",
            "work_center",
            "routing_minutes",
        )
        table = ttk.Frame(self)
        table.pack(fill=tk.BOTH, expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(table, columns=columns, show="headings", height=12, selectmode="browse")
        headings = {
            "name": "Op Type",
            "value_add": "Value Add?",
            "shop_rate_ratio": "Shop Rate Ratio",
            "cost_per_hour": "Cost $/Hr",
            "cost_per_min": "Cost $/Min",
            "min_charge": "Min Charge",
            "min_cost": "Min Cost",
            "markup": "Markup",
            "standard_minutes": "Std Min",
            "standard_line_charge": "Std Charge",
            "work_center": "Work Center Type",
            "routing_minutes": "Default Routing Min/Piece",
        }
        widths = {
            "name": 210,
            "value_add": 85,
            "shop_rate_ratio": 100,
            "cost_per_hour": 90,
            "cost_per_min": 90,
            "min_charge": 90,
            "min_cost": 80,
            "markup": 80,
            "standard_minutes": 80,
            "standard_line_charge": 95,
            "work_center": 140,
            "routing_minutes": 180,
        }
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=widths[column], minwidth=70, anchor=tk.W)

        self.vertical_scrollbar = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=self.vertical_scrollbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        self.horizontal_scrollbar = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(xscrollcommand=self.horizontal_scrollbar.set)
        self.horizontal_scrollbar.grid(row=1, column=0, sticky="ew")

        buttons = ttk.Frame(self)
        buttons.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(buttons, text="Add...", command=self._add).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Edit...", command=self._edit).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(buttons, text="Remove", command=self._remove).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(buttons, text="Work Center...", command=self._set_work_center).pack(side=tk.LEFT, padx=(8, 0))
        self.move_up_button = ttk.Button(buttons, text="Move Up", command=lambda: self._move(-1))
        self.move_up_button.pack(side=tk.LEFT, padx=(16, 0))
        self.move_down_button = ttk.Button(buttons, text="Move Down", command=lambda: self._move(1))
        self.move_down_button.pack(side=tk.LEFT, padx=(4, 0))
        ttk.Label(self, text="Move operations into your preferred order; Add/Edit Step uses this saved order.",
                  style="Hint.TLabel").pack(fill=tk.X, pady=(8, 0))
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_move_buttons())
        self.tree.bind("<Double-1>", lambda _event: self._edit())
        self._refresh_tree()

    def _refresh_tree(self) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)
        for index, operation in enumerate(self._operations):
            cost_per_hour = self._shop_rate * operation.shop_rate_ratio
            if operation.is_service:
                classification = "Service"
            elif operation.value_add:
                classification = "Yes"
            else:
                classification = "No"
            self.tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(
                    operation.name,
                    classification,
                    f"{operation.shop_rate_ratio:g}",
                    f"{cost_per_hour:.2f}",
                    f"{cost_per_hour / 60.0:.2f}",
                    f"{operation.min_charge:.2f}",
                    f"{operation.min_cost:.2f}",
                    f"{operation.markup:.2f}",
                    f"{operation.standard_minutes:g}",
                    f"{operation.standard_line_charge:.2f}",
                    operation.work_center or "(unassigned)",
                    f"{operation.routing_minutes:g}",
                ),
            )
        self._update_move_buttons()

    def _update_move_buttons(self) -> None:
        index = self._selected_index()
        self.move_up_button.state(["!disabled"] if index is not None and index > 0 else ["disabled"])
        self.move_down_button.state(
            ["!disabled"] if index is not None and index < len(self._operations) - 1 else ["disabled"]
        )

    def _set_work_center(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Default Work Center", "Select an operation type first.", parent=self)
            return
        try:
            operation = self._operations[index]
            result = _WorkCenterDialog(
                self, operation.work_center, operation.routing_minutes,
                _rate_work_center_choices(self._rates_store),
            ).result
            if result is None:
                return
            center, minutes = result
            operations = list(self._operations)
            operations[index] = replace(operations[index], work_center=center, routing_minutes=minutes)
            self._rates_store.save(self._shop_rate, operations)
        except (RuntimeError, ValueError, OSError) as error:
            messagebox.showerror("Default Work Center", str(error), parent=self)
            return
        self._operations = operations
        self._refresh_tree()
        self.tree.selection_set(str(index))

    def _move(self, offset: int) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Move Operation", "Select an operation to move first.", parent=self)
            return
        target = index + offset
        if not 0 <= target < len(self._operations):
            return
        reordered = list(self._operations)
        reordered[index], reordered[target] = reordered[target], reordered[index]
        try:
            self._rates_store.save(self._shop_rate, reordered)
        except (RuntimeError, ValueError) as error:
            messagebox.showerror("Move Operation", str(error), parent=self)
            return
        self._operations = reordered
        self._refresh_tree()
        self.tree.selection_set(str(target))
        self.tree.focus(str(target))
        self.tree.see(str(target))
        self._update_move_buttons()

    def _selected_index(self) -> int | None:
        selection = self.tree.selection()
        return int(selection[0]) if selection else None

    def _persist(self) -> None:
        try:
            self._rates_store.save(self._shop_rate, self._operations)
        except (RuntimeError, ValueError) as error:
            messagebox.showerror("Manage Operation Rates", str(error), parent=self)

    def _on_shop_rate_changed(self) -> None:
        try:
            self._shop_rate = _to_float(self.shop_rate_var.get(), "Shop Rate")
        except ValueError as error:
            messagebox.showerror("Manage Operation Rates", str(error), parent=self)
            self.shop_rate_var.set(f"{self._shop_rate:g}")
            return
        self.shop_rate_var.set(f"{self._shop_rate:g}")
        self._refresh_tree()
        self._persist()

    def _prompt_rate(self, initial: OperationRate | None) -> OperationRate | None:
        index = next((i for i, operation in enumerate(self._operations) if operation is initial), None)

        def save(operation: OperationRate) -> None:
            proposed = list(self._operations)
            if index is None:
                proposed.append(operation)
            else:
                proposed[index] = operation
            self._rates_store.save(self._shop_rate, proposed)

        return _OperationRateDialog(
            self, initial, [op.name for i, op in enumerate(self._operations) if i != index], save,
            _rate_work_center_choices(self._rates_store),
        ).result

    def _add(self) -> None:
        operation = self._prompt_rate(None)
        if operation is None:
            return
        self._operations.append(operation)
        self._refresh_tree()

    def _edit(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Manage Operation Rates", "Select a rate to edit first.", parent=self)
            return
        operation = self._prompt_rate(self._operations[index])
        if operation is None:
            return
        self._operations[index] = operation
        self._refresh_tree()
        self.tree.selection_set(str(index))

    def _remove(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Manage Operation Rates", "Select a rate to remove first.", parent=self)
            return
        operation = self._operations[index]
        if not messagebox.askyesno("Remove Rate", f'Remove "{operation.name}" from the list?', parent=self):
            return
        del self._operations[index]
        self._refresh_tree()
        self._persist()


def open_manage_operation_rates_dialog(parent: tk.Misc, rates: OperationRates | None = None) -> None:
    """Open a dialog for setting the Shop Rate and each Op Type's Shop Rate Ratio, persisting
    every change immediately to the selected Open ERP database."""
    dialog = tk.Toplevel(parent)
    dialog.title("Manage Operation Rates")
    dialog.transient(parent)
    dialog.resizable(False, False)

    container = ttk.Frame(dialog, padding=16)
    container.pack(fill=tk.BOTH, expand=True)

    ttk.Label(
        container,
        text=(
            "Set whether each Op Type is value-add. Quote Builder quantity markups apply only "
            "to value-add work; non-value-add operation charges use their Service Markup. "
            "Minimum charges are shown here but are not yet allocated across quote quantities. "
            "Each operation's hourly cost is Shop Rate x its ratio. Changes save immediately "
            "to the selected Open ERP database."
        ),
        wraplength=560,
        justify=tk.LEFT,
    ).pack(fill=tk.X, pady=(0, 12))

    editor = _OperationRateEditor(container, rates or OperationRates())
    editor.pack(fill=tk.BOTH, expand=True)

    actions = ttk.Frame(container)
    actions.pack(fill=tk.X, pady=(12, 0))
    ttk.Button(actions, text="Close", command=dialog.destroy).pack(side=tk.RIGHT)

    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    center_window(dialog, parent)
    dialog.grab_set()
    dialog.wait_window()


class _PartBuildSaveAsDialog:
    def __init__(
        self, parent: tk.Misc, part_number: str, revision: str, has_saved_source: bool,
        save: Callable[[str, str, bool], bool],
    ) -> None:
        dialog = tk.Toplevel(parent)
        self._dialog = dialog
        dialog.title("Save Part Build As")
        dialog.transient(parent)
        dialog.resizable(False, False)
        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            form, text="Copy the current customer, description, build steps and expenses.\n"
            "The original part build will not be changed.",
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 12))
        self.part_number = tk.StringVar(dialog, value=part_number)
        self.revision = tk.StringVar(dialog, value=revision)
        self.copy_drawings = tk.BooleanVar(dialog, value=False)
        ttk.Label(form, text="New Part #").grid(row=1, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        part_entry = ttk.Entry(form, textvariable=self.part_number, width=32)
        part_entry.grid(row=1, column=1, sticky=tk.EW, pady=4)
        ttk.Label(form, text="New Revision").grid(row=2, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        ttk.Entry(form, textvariable=self.revision, width=32).grid(row=2, column=1, sticky=tk.EW, pady=4)
        ttk.Checkbutton(
            form, text="Copy manufacturing drawings to the new part/revision",
            variable=self.copy_drawings, state="normal" if has_saved_source else "disabled",
        ).grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(12, 0))
        ttk.Label(
            form, text="Off by default. Other documents and inspection plans are not copied.",
            style="Hint.TLabel",
        ).grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(4, 12))

        def submit() -> None:
            if save(self.part_number.get().strip(), self.revision.get().strip(), self.copy_drawings.get()):
                dialog.destroy()

        actions = ttk.Frame(form)
        actions.grid(row=5, column=0, columnspan=2, sticky=tk.E)
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save As", command=submit).pack(side=tk.RIGHT, padx=(0, 8))
        dialog.bind("<Return>", lambda _event: submit())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        part_entry.focus_set()
        part_entry.selection_range(0, tk.END)
        dialog.wait_window()


class PartBuilderFrame(ttk.Frame):
    """The Part Builder tab: Part Info, Operations, and Additional Expenses - describing how a
    part is built and its part-specific costs, independent of customer/quantity pricing."""

    def __init__(
        self, parent: tk.Misc, *, store=PartBuildStore, rates: OperationRates | None = None, deletion=None,
        tooling_store=None,
    ) -> None:
        super().__init__(parent, padding=16)
        self.store = store
        if tooling_store is None:
            from tooling_library.persistence import ToolingStore

            tooling_store = ToolingStore
        self.tooling_store = tooling_store
        self.rates = rates or OperationRates()
        self.deletion = deletion
        self.delete_enabled = store is PartBuildStore or deletion is not None
        self.part_build = PartBuild()
        self.current_build_id: str | None = None
        self._build_ui()
        register_file_drop(self, self._documents, include_children=True)
        self._refresh_operations()
        self._refresh_expenses()
        self._set_session_saved()

    # ==================================================
    # UI
    # ==================================================

    def _apply_op_tree_colors(self, colors: dict[str, str]) -> None:
        self.op_tree.tag_configure("note", foreground=colors["note"])
        self.op_tree.tag_configure("charge", foreground=colors["charge"])
        self.op_tree.tag_configure("purchase_stock", foreground=colors["purchase_stock"])

    def _build_ui(self) -> None:
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 12))
        ttk.Button(toolbar, text="New Part Build", command=self._new_part_build).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="Open...", command=self._open_part_build).pack(side=tk.LEFT, padx=(8, 0))
        self.save_button = SaveButton(toolbar, text="Save", command=self._save_part_build)
        self.save_button.pack(side=tk.LEFT, padx=(8, 0))
        self.save_menu = tk.Menu(self.save_button, tearoff=False)
        self.save_menu.add_command(label="Save As...", command=self._save_as_part_build)
        self.save_button.bind("<Button-3>", self._show_save_menu)
        Tooltip(self.save_button, "Save this part build (Ctrl+S). Right-click for Save As...")
        ttk.Button(toolbar, text="Documents...", command=self._documents).pack(side=tk.LEFT, padx=(8, 0))
        self.file_label = ttk.Label(toolbar, text="(unsaved part build)", style="Hint.TLabel")
        self.file_label.pack(side=tk.RIGHT, padx=(0, 12))

        header = ttk.LabelFrame(self, text="Part Info", padding=12)
        header.pack(fill=tk.X, pady=(0, 12))
        self.lifecycle_label = ttk.Label(header, text="", font=("", 10, "bold"), wraplength=1000)
        self.lifecycle_label.grid(row=4, column=0, columnspan=4, sticky=tk.W, pady=(5, 0))
        header.columnconfigure(1, weight=1)
        header.columnconfigure(3, weight=1)

        self.part_number_var = tk.StringVar()
        self.revision_var = tk.StringVar()
        self.customer_var = tk.StringVar()
        self.description_var = tk.StringVar()
        self.show_obsolete_var = tk.BooleanVar(self, value=False)

        ttk.Label(header, text="Part #").grid(row=0, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        self.part_search = SearchField(
            header, textvariable=self.part_number_var, width=28,
            search=RecordSearch(
                lambda: self.store.list_summaries(include_obsolete=self.show_obsolete_var.get()),
                value_key="part_number",
                label_keys=("part_number", "revision", "customer", "description", "status"),
            ),
            on_pick=lambda result: self._pick_saved_part(result.id),
        )
        self.show_obsolete_var.trace_add("write", lambda *_: self.part_search.suggestions.search.reset())
        self.part_search.grid(
            row=0, column=1, sticky=tk.EW, padx=(0, 24), pady=4
        )
        ttk.Label(header, text="Revision").grid(row=0, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(header, textvariable=self.revision_var, width=28).grid(row=0, column=3, sticky=tk.EW, pady=4)

        ttk.Label(header, text="Customer").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        customer_combobox(header, self.customer_var).grid(row=1, column=1, sticky=tk.EW, padx=(0, 24), pady=4)
        self.lifecycle_button = ttk.Button(header, text="Mark Obsolete...", command=self._change_status)
        self.lifecycle_button.grid(row=1, column=3, sticky=tk.W, pady=4)

        ttk.Label(header, text="Description").grid(row=2, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(header, textvariable=self.description_var, width=28).grid(
            row=2, column=1, columnspan=3, sticky=tk.EW, pady=4
        )
        self._build_drawings(header)
        self._refresh_lifecycle()

        operations = ttk.LabelFrame(self, text="Ordered Build Steps", padding=12)
        operations.pack(fill=tk.BOTH, expand=True, pady=(0, 12))

        op_columns = ("op_num", "op_type", "description", "total_minutes", "cost_per_min", "line_charge", "op_total")
        self.op_tree = ttk.Treeview(operations, columns=op_columns, show="headings", height=8, selectmode="browse")
        op_headings = {
            "op_num": "Op #",
            "op_type": "Op Type",
            "description": "Description",
            "total_minutes": "Total Min.",
            "cost_per_min": "$/Min",
            "line_charge": "Line Charge",
            "op_total": "Op Total",
        }
        op_widths = {
            "op_num": 50,
            "op_type": 150,
            "description": 200,
            "total_minutes": 80,
            "cost_per_min": 70,
            "line_charge": 90,
            "op_total": 90,
        }
        for column in op_columns:
            self.op_tree.heading(column, text=op_headings[column])
            anchor = tk.CENTER if column in ("op_num", "total_minutes", "cost_per_min") else tk.W
            self.op_tree.column(column, width=op_widths[column], minwidth=50, anchor=anchor)
        add_theme_listener(self.op_tree, self._apply_op_tree_colors)

        op_scrollbar = ttk.Scrollbar(operations, orient=tk.VERTICAL, command=self.op_tree.yview)
        self.op_tree.configure(yscrollcommand=op_scrollbar.set)
        self.op_tree.grid(row=0, column=0, sticky="nsew")
        op_scrollbar.grid(row=0, column=1, sticky="ns")
        operations.columnconfigure(0, weight=1)
        operations.rowconfigure(0, weight=1)
        self.op_tree.bind("<Double-1>", lambda _event: self._edit_operation())

        op_buttons = ttk.Frame(operations)
        op_buttons.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(op_buttons, text="Add Step...", command=self._add_operation).pack(side=tk.LEFT)
        ttk.Button(op_buttons, text="Edit...", command=self._edit_operation).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(op_buttons, text="Remove", command=self._remove_operation).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(op_buttons, text="Move Up", command=lambda: self._move_operation(-1)).pack(
            side=tk.LEFT, padx=(16, 0)
        )
        ttk.Button(op_buttons, text="Move Down", command=lambda: self._move_operation(1)).pack(
            side=tk.LEFT, padx=(8, 0)
        )

        self.labor_summary_label = ttk.Label(operations, text="Total Min.: 0    Total Op Cost: $0.00")
        self.labor_summary_label.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.expense_requirement_label = ttk.Label(operations, style="Warning.TLabel")
        self.expense_requirement_label.grid(row=3, column=0, columnspan=2, sticky="w")

        expenses = ttk.LabelFrame(self, text="Additional Expenses", padding=12)
        expenses.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            expenses,
            text=(
                "Materials, other charges and linked Sub Components. Operation-linked rows appear "
                "automatically; edit each row to choose its component or define its cost."
            ),
            wraplength=760,
            justify=tk.LEFT,
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(0, 8))

        expense_columns = ("name", "basis", "cost")
        self.expense_tree = ttk.Treeview(
            expenses, columns=expense_columns, show="headings", height=5, selectmode="browse"
        )
        self.expense_tree.heading("name", text="Name")
        self.expense_tree.heading("basis", text="Basis")
        self.expense_tree.heading("cost", text="Cost")
        self.expense_tree.column("name", width=220, minwidth=120, anchor=tk.W)
        self.expense_tree.column("basis", width=180, minwidth=120, anchor=tk.W)
        self.expense_tree.column("cost", width=100, minwidth=80, anchor=tk.CENTER)

        expense_scrollbar = ttk.Scrollbar(expenses, orient=tk.VERTICAL, command=self.expense_tree.yview)
        self.expense_tree.configure(yscrollcommand=expense_scrollbar.set)
        self.expense_tree.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        expense_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.expense_tree.bind("<Double-1>", lambda _event: self._edit_expense())

        expense_buttons = ttk.Frame(expenses)
        expense_buttons.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(expense_buttons, text="Add Expense...", command=self._add_expense).pack(side=tk.LEFT)
        ttk.Button(expense_buttons, text="Edit...", command=self._edit_expense).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(expense_buttons, text="Remove", command=self._remove_expense).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(expense_buttons, text="Tooling Churn...", command=self._tooling_churn).pack(
            side=tk.LEFT, padx=(16, 0)
        )

        self.part_cost_label = ttk.Label(
            expenses, text="Total Build Cost: $0.00", font=("", 10, "bold")
        )
        self.part_cost_label.pack(anchor="w", pady=(8, 0))
        self.value_add_cost_label = ttk.Label(expenses, text="Value Add Operations: $0.00")
        self.value_add_cost_label.pack(anchor="w")
        self.other_cost_label = ttk.Label(expenses, text="Other Charges: $0.00")
        self.other_cost_label.pack(anchor="w")
        self.assembly_policy_frame = ttk.Frame(expenses)
        self.assembly_policy_var = tk.StringVar(
            self, value=ASSEMBLY_PRICING_POLICIES[self.part_build.assembly_pricing_policy]
        )
        ttk.Label(self.assembly_policy_frame, text="Assembly pricing:").pack(side=tk.LEFT)
        ttk.Combobox(
            self.assembly_policy_frame, textvariable=self.assembly_policy_var,
            values=tuple(ASSEMBLY_PRICING_POLICIES.values()), state="readonly", width=25,
        ).pack(side=tk.LEFT, padx=8)
        self.expense_hint_label = ttk.Label(
            expenses,
            text="Purchase Stock steps require at least one Additional Expense before saving.",
            style="Hint.TLabel",
        )
        self.expense_hint_label.pack(anchor="w", pady=(4, 0))
        self.assembly_policy_var.trace_add("write", lambda *_: self._refresh_assembly_policy_hint())

    # ==================================================
    # Header <-> model sync
    # ==================================================

    def _read_header_into_part_build(self) -> None:
        self.part_build.part_number = self.part_number_var.get().strip()
        self.part_build.revision = self.revision_var.get().strip()
        self.part_build.customer = self.customer_var.get().strip()
        self.part_build.description = self.description_var.get().strip()
        self.part_build.assembly_pricing_policy = next(
            key for key, label in ASSEMBLY_PRICING_POLICIES.items() if label == self.assembly_policy_var.get()
        )

    def _part_variables(self) -> dict[str, tk.Variable]:
        return {
            "part_number": self.part_number_var,
            "revision": self.revision_var,
            "customer": self.customer_var,
            "description": self.description_var,
            "assembly_pricing_policy": self.assembly_policy_var,
        }

    # ==================================================
    # Manufacturing drawings
    # ==================================================

    def _build_drawings(self, header: ttk.Frame) -> None:
        ttk.Label(header, text="Manufacturing\nDrawings").grid(row=3, column=0, sticky=tk.NW, padx=(0, 8), pady=(8, 4))
        box = ttk.Frame(header)
        box.grid(row=3, column=1, columnspan=3, sticky=tk.EW, pady=(8, 4))
        box.columnconfigure(0, weight=1)
        self.drawing_tree = ttk.Treeview(box, columns=("modified",), height=3, selectmode="extended")
        self.drawing_tree.heading("#0", text="File")
        self.drawing_tree.heading("modified", text="Modified")
        self.drawing_tree.column("#0", width=320, stretch=True)
        self.drawing_tree.column("modified", width=130, stretch=False)
        self.drawing_tree.grid(row=0, column=0, rowspan=4, sticky=tk.NSEW)
        self.drawing_tree.bind("<Double-1>", lambda _event: self._open_drawings())
        for row, (text, command) in enumerate((
            ("Add Drawings...", self._browse_drawings),
            ("Open", self._open_drawings),
            ("Show in Explorer", self._show_drawings),
            ("Remove Selected...", self._remove_drawings),
        )):
            ttk.Button(box, text=text, command=command).grid(row=row, column=1, sticky=tk.EW, padx=(8, 0), pady=(0, 2))
        self.drawing_status = ttk.Label(box, style="Hint.TLabel")
        self.drawing_status.grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(2, 0))
        register_file_drop(self.drawing_tree, self._add_drawings, include_children=True)
        self._refresh_drawings()

    def _refresh_drawings(self) -> None:
        self.drawing_tree.delete(*self.drawing_tree.get_children(""))
        message, warn = "", False
        if self.current_build_id is None:
            message = "Save the part build, then drop or add the clean manufacturing drawing(s)."
        else:
            try:
                drawings = customer_drawings(current_document_root(), self.current_build_id)
            except (DocumentStoreError, DatabaseError, OSError):
                drawings = None
                message = "Set up the document folder (Database > Document Folder...) to keep drawings."
            if drawings:
                folder = drawings[0].parent
                for path in drawings:
                    try:
                        modified = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                    except OSError:
                        modified = ""
                    self.drawing_tree.insert("", tk.END, iid=str(path), text=path.name, values=(modified,))
                message = f"{len(drawings)} clean drawing(s) in {folder}"
            elif not message:
                message, warn = "No manufacturing drawing on file - drop the clean drawing(s) here.", True
        self.drawing_status.configure(text=message, style="Warning.TLabel" if warn else "Hint.TLabel")

    def _drawings_folder(self) -> Path | None:
        title = "Manufacturing Drawings"
        if self.current_build_id is None:
            messagebox.showinfo(title, "Save the part build first.", parent=self)
            return None
        build_id = self.current_build_id
        folder = resolve_record_folder(self, title, lambda root: ensure_part_build_folder_by_id(root, build_id))
        return None if folder is None else folder / DRAWINGS_FOLDER

    def _add_drawings(self, files) -> None:
        drawings = self._drawings_folder()
        if drawings is None:
            return
        results = add_documents(drawings.parent, files, drawings)
        self._refresh_drawings()
        if any(item.result is None for item in results):
            messagebox.showwarning("Manufacturing Drawings", describe_added(results, drawings.parent), parent=self)

    def _browse_drawings(self) -> None:
        if self.current_build_id is None:
            messagebox.showinfo("Manufacturing Drawings", "Save the part build first.", parent=self)
            return
        chosen = filedialog.askopenfilenames(parent=self, title="Add Manufacturing Drawings")
        if chosen:
            self._add_drawings([Path(item) for item in chosen])

    def _selected_drawings(self) -> list[Path]:
        selected = [Path(item) for item in self.drawing_tree.selection()]
        if not selected:
            messagebox.showinfo("Manufacturing Drawings", "Select a drawing first.", parent=self)
        return selected

    def _open_drawings(self) -> None:
        for path in self._selected_drawings():
            try:
                open_file(path)
            except OSError as error:
                messagebox.showerror("Manufacturing Drawings", str(error), parent=self)

    def _remove_drawings(self) -> None:
        selected = self._selected_drawings()
        if not selected:
            return
        folder = self._drawings_folder()
        if folder is None:
            return
        names = "\n".join(path.name for path in selected)
        if not messagebox.askyesno(
            "Remove Manufacturing Drawings",
            f"Permanently delete these stored drawing copies from this part revision?\n\n{names}\n\n"
            "This cannot be undone and affects the shared document folder on all computers. "
            "Original source files and Inspection Plan working copies are left untouched.",
            parent=self,
            default=messagebox.NO,
        ):
            return
        errors = []
        for path in selected:
            try:
                if path.parent.resolve() != folder.resolve() or not path.is_file():
                    raise OSError("The selected drawing is no longer a file in this part's DRAWINGS folder.")
                path.unlink()
            except OSError as error:
                errors.append(f"{path.name}: {error}")
        self._refresh_drawings()
        if errors:
            messagebox.showerror(
                "Remove Manufacturing Drawings",
                "Could not remove the following drawing(s):\n\n" + "\n".join(errors),
                parent=self,
            )

    def _show_drawings(self) -> None:
        selected = list(self.drawing_tree.selection())
        if selected:
            target = Path(selected[0])
        else:
            target = self._drawings_folder()
            if target is None:
                return
        try:
            show_in_file_manager(target)
        except OSError as error:
            messagebox.showerror("Manufacturing Drawings", str(error), parent=self)

    def _write_header_from_part_build(self) -> None:
        self.part_number_var.set(self.part_build.part_number)
        self.revision_var.set(self.part_build.revision)
        self.customer_var.set(self.part_build.customer)
        self.description_var.set(self.part_build.description)
        self.assembly_policy_var.set(ASSEMBLY_PRICING_POLICIES[self.part_build.assembly_pricing_policy])
        self._refresh_drawings()
        self._refresh_lifecycle()

    def _refresh_lifecycle(self) -> None:
        build = self.part_build
        self.lifecycle_label.configure(text=(
            f"OBSOLETE - {build.status_reason or 'No reason recorded'}\n"
            f"Changed {build.status_changed_at} by {build.status_changed_by}"
        ) if build.is_obsolete else "ACTIVE")
        self.lifecycle_button.configure(
            text="Reactivate..." if build.is_obsolete else "Mark Obsolete...",
            state="normal" if self.current_build_id else "disabled",
        )

    def _lifecycle_ready(self) -> bool:
        if not self.current_build_id:
            messagebox.showinfo("Part Lifecycle", "Save the part build first.", parent=self)
            return False
        if self.has_unsaved_changes():
            messagebox.showinfo(
                "Part Lifecycle", "Save or discard your changes before changing status or deleting.", parent=self,
            )
            return False
        return True

    def _change_status(self) -> None:
        if not self._lifecycle_ready():
            return
        status = "Active" if self.part_build.is_obsolete else "Obsolete"
        reason = simpledialog.askstring(
            "Reactivate Part" if status == "Active" else "Mark Part Obsolete",
            f"Change {self.part_build.part_number} Rev {self.part_build.revision or '-'} to {status}?\n"
            "History and documents will be kept.\n\nReason (optional):",
            parent=self,
        )
        if reason is None:
            return
        try:
            self.store.set_status(
                self.current_build_id,
                status,
                reason,
                expected_version=self.part_build.loaded_version,
            )
            self._load_part_build(self.current_build_id)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Part Lifecycle", str(error), parent=self)

    def _delete_part_build(self) -> None:
        if not self.delete_enabled:
            messagebox.showinfo(
                "Delete Part", "Permanent part deletion is not yet available through the API. "
                "Mark the part Obsolete instead.", parent=self,
            )
            return
        if not self._lifecycle_ready():
            return
        try:
            if self.deletion is None:
                used, expected_version = deletion_check(self.current_build_id)
            else:
                used, expected_version = self.deletion.references(self.current_build_id)
            if expected_version != self.part_build.loaded_version:
                raise ValueError("This part changed on another computer. Reopen it and try again.")
            if used:
                details = "\n".join(used)
                if messagebox.askyesno(
                    "Part Is Used - Cannot Delete",
                    f"This part has references/history:\n\n{details}\n\n"
                    "Its records and documents must be preserved. Mark it Obsolete instead?",
                    parent=self,
                ):
                    if not self.part_build.is_obsolete:
                        self._change_status()
                return
            typed = simpledialog.askstring(
                "Permanently Delete Part",
                f"Delete {self.part_build.part_number} Rev {self.part_build.revision or '-'}?\n"
                "A recovery snapshot will be created first. Document files/folders will NOT be deleted.\n"
                "Only database and known part-folder history can be checked; externally stored files remain untouched.\n\n"
                "Type DELETE to confirm:",
                parent=self,
            )
            if typed != "DELETE":
                return
            if self.deletion is None:
                folder = document_folder(self.part_build)
                snapshot = delete_unused(self.current_build_id, expected_version)
            else:
                snapshot, folder = self.deletion.delete_unused(self.current_build_id, expected_version)
                folder = Path(folder) if folder else None
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Delete Part", str(error), parent=self)
            return
        self.part_build = PartBuild()
        self.current_build_id = None
        self.file_label.configure(text="(unsaved part build)")
        self._write_header_from_part_build()
        self._refresh_operations()
        self._refresh_expenses()
        self._set_session_saved()
        messagebox.showinfo("Part Deleted", f"Recovery snapshot:\n{snapshot}\n\nDocument folders were kept.", parent=self)
        if folder is not None and folder.is_dir() and messagebox.askyesno(
            "Part Documents Kept", "Show the retained part folder in File Explorer?", parent=self,
        ):
            try:
                show_in_file_manager(folder)
            except OSError as error:
                messagebox.showerror("Part Documents", str(error), parent=self)

    def _session_snapshot(self) -> tuple[str, tuple[tuple[str, object], ...]]:
        self._read_header_into_part_build()
        return (
            json.dumps(jsonable(self.part_build.to_dict()), sort_keys=True),
            tuple(sorted(read_variables(self._part_variables()).items())),
        )

    def _set_session_saved(self) -> None:
        self._session_saved = self._session_snapshot()
        self._saved_snapshot = self._session_saved

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "part_builder.part"

    def has_unsaved_changes(self) -> bool:
        return self._session_snapshot() != self._session_saved

    def session_title(self) -> str:
        part_number = self.part_number_var.get().strip() or self.part_build.part_number.strip()
        revision = self.revision_var.get().strip() or self.part_build.revision.strip()
        return f"Part - {part_number or 'new part'}" + (f" Rev {revision}" if revision else "")

    def session_save(self) -> None:
        self._save_part_build()

    def session_draft(self) -> dict:
        self._read_header_into_part_build()
        return {
            "entity_id": self.current_build_id,
            "part_build": jsonable(self.part_build),
            "fields": read_variables(self._part_variables()),
        }

    def session_restore(self, draft: dict) -> None:
        self.part_build = PartBuild.from_dict(dict(draft.get("part_build", {})))
        self.current_build_id = draft.get("entity_id")
        self.file_label.configure(text="Recovered draft - check it, then Save")
        self._write_header_from_part_build()
        write_variables(self._part_variables(), draft.get("fields", {}))
        self._refresh_operations()
        self._refresh_expenses()
        self._session_saved = None
        self._saved_snapshot = None

    # ==================================================
    # Operations table
    # ==================================================

    @_with_rate_snapshot
    def _refresh_operations(self) -> None:
        self.part_build.sync_non_value_add_expenses(self.rates)
        for row in self.op_tree.get_children():
            self.op_tree.delete(row)
        linked_operation_ids = {
            expense.linked_operation_id
            for expense in self.part_build.expense_lines
            if expense.linked_operation_id is not None
        }
        for index, line in enumerate(self.part_build.operation_lines, start=1):
            step_kind = line.step_kind
            display_type = line.op_type if step_kind == "operation" else step_kind.title()
            is_purchase_stock = line.is_purchase_stock or line.is_sub_component
            self.op_tree.insert(
                "",
                tk.END,
                iid=str(index - 1),
                values=(
                    index,
                    display_type,
                    line.description,
                    f"{line.total_minutes:g}" if step_kind == "operation" and not is_purchase_stock else "",
                    f"{line.cost_per_min(self.rates):.2f}" if not is_purchase_stock else "",
                    f"{line.line_charge:.2f}" if not is_purchase_stock else "",
                    "See Expenses"
                    if is_purchase_stock or line.entity_id in linked_operation_ids
                    else f"{line.op_total(self.rates):.2f}",
                ),
                tags=("purchase_stock",) if is_purchase_stock else (step_kind,),
            )
        total_minutes = self.part_build.total_minutes()
        value_add_operation_cost = self.part_build.own_value_add_cost(self.rates)
        linked_operation_cost = sum(
            expense.total_cost(self.rates)
            for expense in self.part_build.expense_lines
            if expense.linked_operation_id is not None and not expense.is_sub_component
        )
        other_operation_cost = (
            self.part_build.non_value_add_operation_cost(self.rates) + linked_operation_cost
        )
        self.labor_summary_label.configure(
            text=(
                f"Total Min.: {total_minutes:g}    "
                f"Value Add: ${value_add_operation_cost:.2f}    "
                f"Other Op Charges (in Expenses): ${other_operation_cost:.2f}"
            )
        )
        self._refresh_expenses()

    def _selected_operation_index(self) -> int | None:
        selection = self.op_tree.selection()
        return int(selection[0]) if selection else None

    def _add_operation(self) -> None:
        result = _OperationLineDialog(self, self.rates).result
        if result is None:
            return
        self.part_build.operation_lines.append(result)
        self._refresh_operations()

    def _edit_operation(self) -> None:
        index = self._selected_operation_index()
        if index is None:
            messagebox.showinfo("Edit Operation", "Select an operation to edit first.", parent=self)
            return
        result = _OperationLineDialog(self, self.rates, self.part_build.operation_lines[index]).result
        if result is None:
            return
        self.part_build.operation_lines[index] = result
        self._refresh_operations()

    def review_operation_edit(self, position: int, current: dict[str, str], changes: dict) -> bool:
        """Show a proposed step edit in the normal Edit Build Step dialog; only Save writes it.

        ``current`` is the step's Op Type and description as the proposer read them, so a step
        that changed (or unsaved work on this screen) is never overwritten. Returns False when
        the reviewer cancels.
        """
        index = position - 1
        lines = self.part_build.operation_lines
        if not 0 <= index < len(lines):
            raise ValueError(f"Build step {position} no longer exists.")
        line = lines[index]
        if (line.op_type, line.description) != (current["op_type"], current["description"]):
            raise ValueError(f"Build step {position} changed since it was read; read the steps again.")
        op_type = changes.get("op_type", line.op_type).strip()
        if "op_type" in changes and op_type and op_type.casefold() not in {
            name.casefold() for name in self.rates.get_step_names()
        }:
            raise ValueError(f"{op_type!r} is not an Op Type in Operation Rates.")
        proposed = replace(line, **{**changes, "op_type": op_type})
        row = str(index)
        self.op_tree.selection_set(row)
        self.op_tree.focus(row)
        self.op_tree.see(row)
        result = _OperationLineDialog(
            self,
            self.rates,
            proposed,
            title="Review Assistant's Step Edit",
            instructions=(
                f"The assistant proposes this change to step {position} and is waiting for you. "
                "Click Save to put it on the Part Builder screen, or Cancel to discard it. "
                "Then click Save in Part Builder to keep it."
            ),
        ).result
        if result is None:
            return False
        lines[index] = result
        self._refresh_operations()
        self.op_tree.selection_set(row)
        self.op_tree.focus(row)
        self.op_tree.see(row)
        return True

    def _remove_operation(self) -> None:
        index = self._selected_operation_index()
        if index is None:
            messagebox.showinfo("Remove Operation", "Select an operation to remove first.", parent=self)
            return
        del self.part_build.operation_lines[index]
        self._refresh_operations()

    def _move_operation(self, offset: int) -> None:
        index = self._selected_operation_index()
        if index is None:
            messagebox.showinfo("Move Build Step", "Select a build step to move first.", parent=self)
            return
        destination = index + offset
        if destination < 0 or destination >= len(self.part_build.operation_lines):
            return
        lines = self.part_build.operation_lines
        lines[index], lines[destination] = lines[destination], lines[index]
        self._refresh_operations()
        self.op_tree.selection_set(str(destination))
        self.op_tree.focus(str(destination))

    # ==================================================
    # Additional Expenses table
    # ==================================================

    @_with_rate_snapshot
    def _refresh_expenses(self) -> None:
        for row in self.expense_tree.get_children():
            self.expense_tree.delete(row)
        for index, expense in enumerate(self.part_build.expense_lines):
            cost_text = ""
            if expense.is_sub_component:
                try:
                    component = expense.load_component(self.store.load)
                    basis = f"{expense.component_quantity} x {component.part_number} Rev {component.revision}"
                    cost_text = f"{expense.total_cost(self.rates, load_component=self.store.load):.2f}"
                except (RuntimeError, OSError, ValueError) as error:
                    basis = str(error)
                    cost_text = "--"
            elif expense.is_purchased_component:
                markup = expense.markup_factor(self.rates)
                basis = (
                    f"{expense.assembly_quantity:g} of {expense.package_quantity:g} "
                    f"@ ${expense.cost_per_package:.2f}/pkg"
                )
                if markup != 1.0:
                    basis += f" (\u00d7{markup:.2f} markup)"
            elif expense.is_container_stock:
                markup = expense.markup_factor(self.rates)
                container = "plate" if expense.stock_kind == "plate" else "bar"
                basis = (
                    f"{expense.parts_per_container:g} parts/{container} "
                    f"@ ${expense.cost_per_container:.2f}/{container}"
                )
                if markup != 1.0:
                    basis += f" (\u00d7{markup:.2f} markup)"
            else:
                basis = ""
            if expense.linked_operation_id is not None:
                linked_operation = next(
                    (
                        line
                        for line in self.part_build.operation_lines
                        if line.entity_id == expense.linked_operation_id
                    ),
                    None,
                )
                if linked_operation is not None and linked_operation.is_service(self.rates):
                    basis = "Priced per quantity in Quote Builder"
                else:
                    basis = f"Linked to build step - {basis}" if basis else "Linked to build step"
            self.expense_tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(
                    expense.name, basis,
                    cost_text or f"{expense.total_cost(self.rates, load_component=self.store.load):.2f}",
                ),
            )
        for index, profile in enumerate(self.part_build.tooling_churn):
            minutes = self.part_build.minutes_for_type(profile.op_type)
            self.expense_tree.insert("", tk.END, iid=f"churn:{index}", values=(
                f"Tooling Churn - {profile.op_type}",
                f"{minutes:g} min x wear estimate; {profile.assigned_percent():.2f}% assigned (no extra markup)",
                f"{profile.cost(minutes):.4f}",
            ))
        self._refresh_expense_requirement()
        if any(line.is_sub_component for line in self.part_build.operation_lines):
            self.assembly_policy_frame.pack(anchor="w", pady=(4, 0))
        else:
            self.assembly_policy_frame.pack_forget()
        refit_scroll_area(self.assembly_policy_frame)
        self._refresh_assembly_policy_hint()
        self._refresh_part_cost()

    def _refresh_assembly_policy_hint(self) -> None:
        if not any(line.is_sub_component for line in self.part_build.operation_lines):
            text = "Purchase Stock steps require at least one Additional Expense before saving."
        elif self.assembly_policy_var.get() == ASSEMBLY_PRICING_POLICIES["commodity"]:
            text = (
                "Commodity: only assembly labor gets quantity markup; components pass through at build cost.\n"
                "All outside services use Min Cost/Piece x Service Markup, assuming batches large enough to reach the floor."
            )
        else:
            text = "Component labor remains value-add. Quantity-dependent outside services are included in Quote Builder."
        self.expense_hint_label.configure(text=text)

    def _refresh_expense_requirement(self) -> None:
        has_purchase_stock = any(line.is_purchase_stock for line in self.part_build.operation_lines)
        if any(line.is_sub_component for line in self.part_build.operation_lines):
            self.expense_requirement_label.configure(
                text="Sub Component: edit its linked expense to select a saved part and quantity per assembly.",
                style="Hint.TLabel",
            )
        elif has_purchase_stock:
            self.expense_requirement_label.configure(
                text=(
                    "Purchase Stock has no built-in time/line cost - set its cost on the linked "
                    "Additional Expense row below, using the Flat/Purchased Component/Bar Stock/"
                    "Plate Stock calculators."
                ),
                style="Success.TLabel",
            )
        else:
            self.expense_requirement_label.configure(text="")

    def _selected_expense_index(self) -> int | None:
        selection = self.expense_tree.selection()
        return int(selection[0]) if selection and selection[0].isdigit() else None

    def _tooling_churn(self) -> None:
        from .tooling_churn_gui import ToolingChurnDialog

        try:
            result = ToolingChurnDialog(self, self.part_build, self.tooling_store).show(self)
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self)
            return
        if result is not None:
            self.part_build.tooling_churn = result
            self._refresh_expenses()

    def _add_expense(self) -> None:
        result = _ExpenseLineDialog(self, self.rates).result
        if result is None:
            return
        self.part_build.expense_lines.append(result)
        self._refresh_expenses()

    def _edit_expense(self) -> None:
        if any(row.startswith("churn:") for row in self.expense_tree.selection()):
            self._tooling_churn()
            return
        index = self._selected_expense_index()
        if index is None:
            messagebox.showinfo("Edit Expense", "Select an expense to edit first.", parent=self)
            return
        expense = self.part_build.expense_lines[index]
        if expense.is_sub_component:
            self._read_header_into_part_build()
            result = _SubComponentDialog(self, self.rates, expense, self.part_build, self.store).result
        else:
            result = _ExpenseLineDialog(self, self.rates, expense).result
        if result is None:
            return
        self.part_build.expense_lines[index] = result
        self._refresh_expenses()

    def _remove_expense(self) -> None:
        if any(row.startswith("churn:") for row in self.expense_tree.selection()):
            self._tooling_churn()
            return
        index = self._selected_expense_index()
        if index is None:
            messagebox.showinfo("Remove Expense", "Select an expense to remove first.", parent=self)
            return
        if self.part_build.expense_lines[index].linked_operation_id is not None:
            messagebox.showinfo(
                "Remove Expense",
                "This expense is generated from a non-value-add operation. Remove or change the operation instead.",
                parent=self,
            )
            return
        del self.part_build.expense_lines[index]
        self._refresh_expenses()

    @_with_rate_snapshot
    def _refresh_part_cost(self) -> None:
        try:
            requirements = self.part_build.component_requirements(self.store.load)
            value_add_cost = sum(build.own_value_add_cost(self.rates) * quantity for build, quantity in requirements)
            other_cost = sum(
                build.own_non_value_add_cost(self.rates, self.store.load) * quantity
                for build, quantity in requirements
            )
        except (RuntimeError, OSError, ValueError) as error:
            self.value_add_cost_label.configure(text="")
            self.other_cost_label.configure(text="")
            self.part_cost_label.configure(text=f"Build cost unavailable: {error}")
            return
        part_cost = value_add_cost + other_cost
        self.value_add_cost_label.configure(text=f"Value Add Operations: ${value_add_cost:.2f}")
        self.other_cost_label.configure(text=f"Other Charges: ${other_cost:.2f}")
        self.part_cost_label.configure(text=f"Total Build Cost: ${part_cost:.2f}")

    # ==================================================
    # File actions
    # ==================================================

    def _confirm_discard_changes(self, title: str) -> bool:
        """Ask what to do with unsaved work; False means stay on this part build."""
        if not self.has_unsaved_changes():
            return True
        return confirm_unsaved_changes(
            self, title, "part build", self._save_part_build, lambda: not self.has_unsaved_changes()
        )

    def _new_part_build(self) -> None:
        if not self._confirm_discard_changes("New Part Build"):
            return
        self.part_build = PartBuild()
        self.current_build_id = None
        self.file_label.configure(text="(unsaved part build)")
        self._write_header_from_part_build()
        self._refresh_operations()
        self._refresh_expenses()
        self._set_session_saved()

    def _open_part_build(self) -> None:
        try:
            picker = _PartBuildPicker(self) if self.store is PartBuildStore else _PartBuildPicker(
                self, store=self.store,
            )
            entity_id = picker.result
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Open Part Build", f"Could not list saved part builds:\n{error}", parent=self)
            return
        if entity_id is None:
            return
        self._pick_saved_part(entity_id)

    def _load_part_build(self, entity_id: str) -> bool:
        try:
            part_build = self.store.load(entity_id)
            if part_build is None:
                raise RuntimeError("The selected part build no longer exists in this database.")
            self.part_build = part_build
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open Part Build", f"Could not open part build:\n{error}", parent=self)
            return False
        self.current_build_id = self.part_build.entity_id
        self.file_label.configure(text=self._build_label())
        self._write_header_from_part_build()
        self._refresh_operations()
        self._refresh_expenses()
        self._set_session_saved()
        return True

    def _pick_saved_part(self, entity_id: str) -> bool:
        if not self._confirm_discard_changes("Open Part Build"):
            return False
        return self._load_part_build(entity_id)

    def open_part_for(
        self,
        customer: str,
        part_number: str,
        revision: str,
        part_build_id: str = "",
        *,
        require_existing: bool = False,
    ) -> bool:
        """Show the build for a part, or start a new one with its Part Info filled in.

        Used by Master Schedule's "Open in Part Builder..." so a part with no build method can go
        through the proper process. ``part_build_id`` (a PO line's link) wins when it still
        exists; otherwise the newest build for the part/revision, preferring ``customer``'s.
        Returns False if the user keeps the build they were working on.
        """
        try:
            if part_build_id and self.store.load(part_build_id) is None:
                if require_existing:
                    raise RuntimeError("The selected saved part build no longer exists.")
                part_build_id = ""
            entity_id = part_build_id or self.store.find_id(customer, part_number, revision)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open in Part Builder", f"Could not look up part builds:\n{error}", parent=self)
            return False
        if entity_id is not None and entity_id == self.current_build_id:
            return True
        if not self._confirm_discard_changes("Open in Part Builder"):
            return False
        if entity_id is not None:
            return self._load_part_build(entity_id)
        self.part_build = PartBuild(part_number=part_number, revision=revision, customer=customer)
        self.current_build_id = None
        self.file_label.configure(text="(new part build - not saved yet)")
        self._write_header_from_part_build()
        self._refresh_operations()
        self._refresh_expenses()
        self._set_session_saved()
        return True

    def _save_part_build(self) -> None:
        self._write_to(as_new=self.current_build_id is None)

    def _show_save_menu(self, event) -> str:
        try:
            self.save_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.save_menu.grab_release()
        return "break"

    def _save_as_part_build(self) -> None:
        _PartBuildSaveAsDialog(
            self, self.part_number_var.get(), self.revision_var.get(),
            self.current_build_id is not None, self._save_part_build_as,
        )

    def _save_part_build_as(self, part_number: str, revision: str, copy_drawings: bool) -> bool:
        self._read_header_into_part_build()
        candidate = deepcopy(self.part_build)
        candidate.part_number = part_number
        candidate.revision = revision
        candidate.status = "Active"
        candidate.status_changed_at = ""
        candidate.status_changed_by = ""
        candidate.status_reason = ""
        drawings: list[Path] = []
        root: Path | None = None
        if copy_drawings:
            try:
                root = current_document_root()
                drawings = customer_drawings(root, self.current_build_id or "") or []
                if not drawings:
                    raise ValueError("No manufacturing drawings are on file for the original build. "
                                     "Uncheck Copy manufacturing drawings to save without them.")
                part_build_target(root, candidate)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Save Part Build As", str(error), parent=self)
                return False
        if not self._write_to(as_new=True, candidate=candidate):
            return False
        if root is not None:
            try:
                folder = ensure_part_build_folder_by_id(root, self.part_build.entity_id)
                results = add_documents(folder, drawings, folder / DRAWINGS_FOLDER)
                if any(item.error for item in results):
                    raise DocumentStoreError(describe_added(results, folder))
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showwarning(
                    "Save Part Build As",
                    f"The new part build was saved, but some or all drawings could not be copied:\n{error}\n\n"
                    "Use Add Drawings on this new build to finish; do not create another copy.",
                    parent=self,
                )
            self._refresh_drawings()
        return True

    def _build_label(self) -> str:
        customer_prefix = f"{self.part_build.customer} - " if self.part_build.customer.strip() else ""
        return f"{customer_prefix}{self.part_build.part_number} Rev {self.part_build.revision} [{self.part_build.entity_id[:8]}]"

    def _write_to(self, as_new: bool = False, candidate: PartBuild | None = None) -> bool:
        if candidate is None:
            self._read_header_into_part_build()
        build = candidate if candidate is not None else self.part_build
        build.sync_non_value_add_expenses(self.rates)
        if not build.part_number.strip():
            messagebox.showerror("Save Part Build", "Part # is required before saving.", parent=self)
            return False
        try:
            def identity(customer: str, part_number: str, revision: str) -> tuple[str, str, str]:
                return customer.strip().casefold(), part_number.strip().casefold(), revision.strip().casefold()

            build_identity = identity(
                build.customer, build.part_number, build.revision
            )
            summaries = self.store.list_summaries()
            saved_identity = next(
                (identity(summary["customer"], summary["part_number"], summary["revision"])
                 for summary in summaries if summary["id"] == self.current_build_id),
                None,
            )
            # Legacy duplicates remain editable in place, but cannot create new conflicts.
            if (as_new or build_identity != saved_identity) and any(
                (as_new or summary["id"] != self.current_build_id)
                and identity(summary["customer"], summary["part_number"], summary["revision"]) == build_identity
                for summary in summaries
            ):
                raise ValueError(
                    "A part build already exists for this customer, part number and revision. "
                    "Open that part build and use Save to update it; no duplicate was saved."
                )
            build_id = self.store.save(build, as_new=as_new)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Save Part Build", f"Could not save part build:\n{error}", parent=self)
            return False
        self.part_build = build
        self.current_build_id = build_id
        if candidate is not None:
            self._write_header_from_part_build()
            self._refresh_operations()
            self._refresh_expenses()
        self.file_label.configure(text=self._build_label())
        if not as_new:
            part_build = self.part_build
            offer_folder_move(self, "Save Part Build", PART_BUILD, part_build.entity_id,
                              lambda root: part_build_target(root, part_build))
        self._refresh_drawings()
        self._refresh_lifecycle()
        self._set_session_saved()
        return True

    def _documents(self, files=()):
        title = "Part Documents"
        if self.current_build_id is None:
            messagebox.showinfo(title, "Save the part build first.", parent=self)
            return
        build_id = self.current_build_id
        window = open_record_documents(self, title, lambda root: ensure_part_build_folder_by_id(root, build_id), files)
        if window is not None:
            window.window.bind(
                "<Destroy>", lambda event: self._refresh_drawings() if event.widget is window.window else None, add="+"
            )
        return window
