"""PO Builder's screen: PO header (PO #, Customer, Date Received) and a list of ordered
part/quantity/due-date lines, each sourced from a saved Part Builder part build.

PO Builder is the front door for new work entering the shop (see ``po_model`` module docstring):
it records what was ordered, including an optional quoted or estimated unit price.
"""

from __future__ import annotations

import calendar
import sqlite3
import tkinter as tk
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from customer_registry.picker import customer_combobox, is_registered
from part_builder.persistence import PartBuildStore
from part_builder.lifecycle import confirm_part_id, confirm_part_identity, confirm_part_use
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError, current_document_root
from qms_common.document_window import open_record_documents
from qms_common.documents import add_documents, describe_added, open_file
from qms_common.file_field import register_file_drop
from qms_common.folder_actions import offer_folder_move, resolve_record_folder
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.number_input import positive_whole_number
from qms_common.part_stock import part_key
from qms_common.record_picker import RecordPicker as _RecordPicker
from qms_common.search_field import RecordSearch, SearchField, searchable_combobox
from qms_common.record_folders import PURCHASE_ORDER
from qms_common.session import jsonable, read_variables, write_variables
from qms_common.unsaved_changes import confirm_unsaved_changes
from qms_common.tooltip import Tooltip
from quote_builder.persistence import QuoteStore

from . import deletion as po_deletion
from .folders import customer_documents, ensure_purchase_order_folder_by_id, purchase_order_target
from .persistence import PurchaseOrderStore
from .po_model import (
    PurchaseOrder,
    PurchaseOrderLineItem,
    default_date_received,
    optional_unit_price,
    without_typed_release_suffix,
)


def _to_int(text: str, label: str) -> int:
    return positive_whole_number(text, label)


def _quoted_unit_price(customer: str, part: str, revision: str, quantity: int) -> str | None:
    match = QuoteStore.find_line_item(customer, part, revision, quantity)
    return str(match["price_each"]) if match is not None else None


def _blanket_unit_price(blanket_id: str, customer: str, part: str, revision: str) -> str | None:
    """Use the first priced matching parent line in PO order, as on the Blankets tab."""
    blanket = PurchaseOrderStore.load(blanket_id)
    if blanket is None or blanket.order_type != "Blanket":
        raise ValueError("The selected parent is no longer a saved Blanket. Select another parent.")
    key = part_key(customer, part, revision)
    for line in blanket.line_items:
        if part_key(blanket.customer, line.part_number, line.revision) != key:
            continue
        if line.unit_price is not None:
            return str(line.unit_price)
        price = _quoted_unit_price(blanket.customer, line.part_number, line.revision, line.quantity)
        if price is not None:
            return price
    return None


class _DatePicker:
    """Small dependency-free calendar dialog that writes an ISO date to its caller."""

    def __init__(self, parent: tk.Misc, initial_date: str, on_select, title: str = "Choose Date") -> None:
        self._on_select = on_select
        try:
            selected = date.fromisoformat(initial_date)
        except ValueError:
            selected = date.today()
        self._year = selected.year
        self._month = selected.month

        self._dialog = tk.Toplevel(parent)
        self._dialog.title(title)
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



class POBuilderFrame(ttk.Frame):
    """The PO Builder tab: PO header and a list of ordered part/quantity/due-date lines."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, padding=16)
        self.purchase_order = PurchaseOrder()
        self.current_po_id: str | None = None
        self._staged_part_build_id = ""
        self._last_auto_loaded_po_id: str | None = None
        self._pending_customer_files: list[Path] = []
        self._restoring_price = False
        self._unit_price_context: tuple[tuple[str, ...], str | None] | None = None
        self._build_ui()
        for variable in (self.customer_var, self.part_number_var, self.revision_var, self.line_quantity_var,
                         self.order_type_var, self.blanket_var):
            variable.trace_add("write", self._refresh_unit_price)
        register_file_drop(self, self._documents, include_children=True)
        self.scroll_area.bind_wheel()
        self._write_header_from_po()
        self._refresh_line_items()
        self._saved_snapshot = self._current_snapshot()
        self.bind("<Map>", self._on_shown, add="+")

    def _on_shown(self, event: tk.Event) -> None:
        if event.widget is self:
            self.after_idle(self.auto_load_newest_po)

    def _form_is_blank(self) -> bool:
        return (
            self.current_po_id is None
            and not self.purchase_order.line_items
            and not self.po_number_var.get().strip()
            and not self.customer_var.get().strip()
            and not self._staged_part_build_id
            and self._current_snapshot() == self._saved_snapshot
        )

    def auto_load_newest_po(self) -> None:
        """Open the most recently created PO when the screen is shown with a blank form, so
        returning to finish a PO takes no clicks. Each PO is auto-loaded only once (opening or
        saving one counts), so a deliberately cleared "New PO" form is never overwritten."""
        if not self._form_is_blank():
            return
        try:
            newest_id = PurchaseOrderStore.newest_id(exclude_prefix="INT")
        except (DatabaseError, RuntimeError, OSError):
            return
        if newest_id is None or newest_id == self._last_auto_loaded_po_id:
            return
        self._load_po(newest_id)

    # ==================================================
    # UI
    # ==================================================

    def _build_ui(self) -> None:
        from qms_common.report_widgets import ScrollableTab
        self.scroll_area = ScrollableTab(self)
        self.scroll_area.pack(fill=tk.BOTH, expand=True)
        body = self.scroll_area.content
        body.configure(padding=0)
        toolbar = ttk.Frame(body)
        toolbar.pack(fill=tk.X, pady=(0, 12))
        ttk.Button(toolbar, text="New PO", command=self._new_po).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="Open...", command=self._open_po).pack(side=tk.LEFT, padx=(8, 0))
        SaveButton(toolbar, text="Save", command=self._save_po).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="Documents...", command=self._documents).pack(side=tk.LEFT, padx=(8, 0))
        self.file_label = ttk.Label(toolbar, text="(unsaved PO)", style="Hint.TLabel")
        self.file_label.pack(side=tk.RIGHT, padx=(0, 12))

        header = ttk.LabelFrame(body, text="Customer / PO Info", padding=12)
        header.pack(fill=tk.X, pady=(0, 12))
        header.columnconfigure(1, weight=1)
        header.columnconfigure(3, weight=1)

        self.po_number_var = tk.StringVar()
        self.customer_var = tk.StringVar()
        self.date_received_var = tk.StringVar()
        self.order_type_var = tk.StringVar(value="Standard")
        self.blanket_var = tk.StringVar()
        self._blanket_choices = {}

        po_label = ttk.Label(header, text="Customer PO #")
        po_label.grid(row=0, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        Tooltip(po_label, "Keep the customer's PO number. Release references (e.g. 78051-R01) are assigned on Save and shown above.")
        self.po_search = SearchField(
            header, textvariable=self.po_number_var, width=28,
            search=RecordSearch(
                lambda: PurchaseOrderStore.list_summaries(), value_key="po_number",
                label_keys=("display_number", "customer", "date_received"),
            ),
            on_pick=lambda result: self._load_po(result.id),
        )
        self.po_search.grid(
            row=0, column=1, sticky=tk.EW, padx=(0, 24), pady=4
        )
        ttk.Label(header, text="Customer").grid(row=0, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        customer_combobox(header, self.customer_var).grid(row=0, column=3, sticky=tk.EW, pady=4)

        date_received_label = ttk.Label(header, text="Date Received")
        date_received_label.grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        date_entry_frame = ttk.Frame(header)
        date_entry_frame.grid(row=1, column=1, sticky=tk.EW, pady=4)
        date_entry_frame.columnconfigure(0, weight=1)
        self.date_received_entry = ttk.Entry(date_entry_frame, textvariable=self.date_received_var, width=20)
        self.date_received_entry.grid(row=0, column=0, sticky=tk.EW)
        ttk.Button(date_entry_frame, text="Choose...", command=self._choose_date_received).grid(
            row=0, column=1, padx=(6, 0)
        )
        date_hint = "Default: today; enter YYYY-MM-DD or choose a date."
        Tooltip(date_received_label, date_hint)
        Tooltip(self.date_received_entry, date_hint)
        ttk.Label(header, text="Order Type").grid(row=1, column=2, sticky=tk.W)
        ttk.Combobox(header, textvariable=self.order_type_var, values=("Standard", "Blanket", "Release"),
                     state="readonly", width=20).grid(row=1, column=3, sticky=tk.EW)
        self.blanket_label = ttk.Label(header, text="Parent Blanket (Release)")
        self.blanket_label.grid(row=2, column=0, sticky=tk.W)
        self.blanket_combo = ttk.Combobox(header, textvariable=self.blanket_var, state="readonly",
                                          postcommand=self._refresh_blanket_choices)
        self.blanket_combo.grid(row=2, column=1, columnspan=3, sticky=tk.EW)
        searchable_combobox(self.blanket_combo, self.blanket_var)
        blanket_hint = "Blanket lines are total commitments; linked releases consume quantities by part/revision."
        Tooltip(self.blanket_label, blanket_hint)
        Tooltip(self.blanket_combo, blanket_hint)
        self.order_type_var.trace_add("write", lambda *_: self._update_blanket_visibility())
        self._update_blanket_visibility()
        self._build_customer_documents(header)

        add_line_frame = ttk.LabelFrame(body, text="Add PO Line", padding=12)
        add_line_frame.pack(fill=tk.X, pady=(0, 12))
        add_line_frame.columnconfigure(0, weight=1)

        ttk.Button(add_line_frame, text="Load Part Build...", command=self._load_part_build).grid(
            row=0, column=0, sticky=tk.W, padx=(0, 12)
        )
        self.part_build_label = ttk.Label(add_line_frame, text="No part build loaded.", style="Hint.TLabel")
        self.part_build_label.grid(row=0, column=1, columnspan=2, sticky=tk.W)
        self.line_unit_price_var = tk.StringVar()
        price_frame = ttk.Frame(add_line_frame)
        price_frame.grid(row=0, column=3, sticky=tk.W)
        ttk.Label(price_frame, text="Unit Price").pack(side=tk.LEFT, padx=(0, 6))
        self.line_unit_price_entry = ttk.Entry(price_frame, textvariable=self.line_unit_price_var, width=14)
        self.line_unit_price_entry.pack(side=tk.LEFT)
        Tooltip(self.line_unit_price_entry,
                "A Release uses the matching parent Blanket line's price, or its original-quantity quote. "
                "Otherwise an exact customer/part/revision/quantity quote fills it in. "
                "Override or clear the price before Add to PO.")

        self.part_number_var = tk.StringVar()
        self.revision_var = tk.StringVar()
        ttk.Label(add_line_frame, text="Part #").grid(row=1, column=0, sticky=tk.W, pady=(8, 4))
        self.part_search = SearchField(
            add_line_frame, textvariable=self.part_number_var, width=24,
            search=RecordSearch(
                lambda: PartBuildStore.list_summaries(include_obsolete=False), value_key="part_number",
                label_keys=("part_number", "revision", "customer", "description"),
            ),
            on_pick=lambda result: self._stage_part_build_id(result.id),
            on_edit=self._part_search_edited,
        )
        self.part_search.grid(
            row=2, column=0, sticky="new", padx=(0, 12)
        )
        ttk.Label(add_line_frame, text="Revision").grid(row=1, column=1, sticky=tk.W, pady=(8, 4))
        ttk.Entry(add_line_frame, textvariable=self.revision_var, width=10, state="readonly").grid(
            row=2, column=1, sticky=tk.NW, padx=(0, 12)
        )

        self.line_quantity_var = tk.StringVar()
        self.line_due_date_var = tk.StringVar()
        ttk.Label(add_line_frame, text="Quantity").grid(row=1, column=2, sticky=tk.W, pady=(8, 4))
        ttk.Entry(add_line_frame, textvariable=self.line_quantity_var, width=10).grid(
            row=2, column=2, sticky=tk.NW, padx=(0, 12)
        )
        ttk.Label(add_line_frame, text="Due Date").grid(row=1, column=3, sticky=tk.W, pady=(8, 4))
        due_date_entry_frame = ttk.Frame(add_line_frame)
        due_date_entry_frame.grid(row=2, column=3, sticky=tk.NW)
        self.line_due_date_entry = ttk.Entry(
            due_date_entry_frame, textvariable=self.line_due_date_var, width=16
        )
        self.line_due_date_entry.pack(side=tk.LEFT)
        ttk.Button(due_date_entry_frame, text="Choose...", command=self._choose_line_due_date).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(add_line_frame, text="Add to PO", command=self._add_to_po).grid(
            row=2, column=4, sticky=tk.NE, padx=(16, 0)
        )

        lines_frame = ttk.LabelFrame(body, text="PO Lines", padding=12)
        lines_frame.pack(fill=tk.BOTH, expand=True)

        line_columns = ("part_number", "revision", "quantity", "unit_price", "due_date")
        self.line_items_tree = ttk.Treeview(
            lines_frame, columns=line_columns, show="headings", height=10, selectmode="browse"
        )
        line_headings = {
            "part_number": "Part #",
            "revision": "Revision",
            "quantity": "Qty",
            "unit_price": "Unit Price",
            "due_date": "Due Date",
        }
        for column in line_columns:
            self.line_items_tree.heading(column, text=line_headings[column])
            self.line_items_tree.column(column, width=150, minwidth=80, anchor=tk.CENTER)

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
        ttk.Button(line_items_buttons, text="Edit Unit Price...", command=self._edit_unit_price).pack(
            side=tk.LEFT, padx=(6, 0)
        )

    # ==================================================
    # Header <-> model sync
    # ==================================================

    def _selected_blanket_id(self) -> str:
        if self.order_type_var.get() != "Release":
            return ""
        return self._blanket_choices.get(self.blanket_var.get(), "")

    def _read_header_into_po(self) -> None:
        self.purchase_order.po_number = self.po_number_var.get().strip()
        self.purchase_order.customer = self.customer_var.get().strip()
        self.purchase_order.date_received = self.date_received_var.get().strip()
        self.purchase_order.order_type = self.order_type_var.get()
        self.purchase_order.blanket_order_id = self._selected_blanket_id()

    def _write_header_from_po(self) -> None:
        self.po_number_var.set(self.purchase_order.po_number)
        self.customer_var.set(self.purchase_order.customer)
        self.date_received_var.set(self.purchase_order.date_received or default_date_received())
        self.order_type_var.set(self.purchase_order.order_type)
        self._refresh_blanket_choices()
        self.blanket_var.set(next(
            (name for name, identity in self._blanket_choices.items()
             if identity == self.purchase_order.blanket_order_id), ""
        ))

    def _refresh_blanket_choices(self) -> None:
        try:
            records = PurchaseOrderStore.list_summaries()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Blanket Orders", str(error), parent=self)
            return
        self._blanket_choices = {
            f"{row['display_number']} | {row['customer']} [{row['id'][:8]}]": row["id"]
            for row in records if row["order_type"] == "Blanket" and row["id"] != self.purchase_order.entity_id
        }
        self.blanket_combo.configure(values=("", *self._blanket_choices))

    def _update_blanket_visibility(self) -> None:
        if self.order_type_var.get() == "Release":
            self.blanket_label.grid()
            self.blanket_combo.grid()
            self.blanket_combo.configure(state="readonly")
        else:
            self.blanket_combo.configure(state="disabled")
            self.blanket_label.grid_remove()
            self.blanket_combo.grid_remove()

    def _choose_date_received(self) -> None:
        _DatePicker(
            self, self.date_received_var.get(), self.date_received_var.set, title="Choose Date Received"
        )

    def _choose_line_due_date(self) -> None:
        _DatePicker(
            self, self.line_due_date_var.get(), self.line_due_date_var.set, title="Choose Due Date"
        )

    # ==================================================
    # Part build loading / PO lines
    # ==================================================

    def _clear_staged_part(self) -> None:
        self._staged_part_build_id = ""
        self.part_number_var.set("")
        self.revision_var.set("")
        self.part_build_label.configure(text="No part build loaded.")
        self.line_quantity_var.set("")
        self.line_due_date_var.set("")
        self.line_unit_price_var.set("")

    def _price_context(self) -> tuple[str, str, str, str]:
        return (self._selected_blanket_id(), self.customer_var.get().strip(),
                self.part_number_var.get().strip() if self._staged_part_build_id else "",
                self.revision_var.get().strip())

    def _refresh_unit_price(self, *_args) -> None:
        if self._restoring_price:
            return
        context = self._price_context()
        quantity_text = self.line_quantity_var.get().strip()
        # A blanket price (and any manual override of it) doesn't depend on release quantity.
        if self._unit_price_context in ((context, None), (context, quantity_text)):
            return
        self._unit_price_context = (context, quantity_text)
        self.line_unit_price_var.set("")
        blanket_id, customer, part, revision = context
        if not customer or not part:
            return
        try:
            if blanket_id:
                price = _blanket_unit_price(blanket_id, customer, part, revision)
                if price is not None:
                    self._unit_price_context = (context, None)
                    self.line_unit_price_var.set(price)
                    return
            try:
                quantity = _to_int(quantity_text, "Quantity")
            except (ValueError, OverflowError):
                return
            price = _quoted_unit_price(customer, part, revision, quantity)
        except (RuntimeError, OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("PO Unit Price", f"Could not look up unit price:\n{error}", parent=self)
            return
        if price is not None:
            self.line_unit_price_var.set(price)

    def _edit_unit_price(self) -> None:
        selection = self.line_items_tree.selection()
        if not selection:
            messagebox.showinfo("Edit Unit Price", "Select a PO line first.", parent=self)
            return
        line = self.purchase_order.line_items[int(selection[0])]
        value = simpledialog.askstring(
            "Edit Unit Price", "Unit price per piece (leave blank to omit):",
            initialvalue="" if line.unit_price is None else str(line.unit_price), parent=self,
        )
        if value is None:
            return
        try:
            line.unit_price = optional_unit_price(value)
        except ValueError as error:
            messagebox.showerror("Edit Unit Price", str(error), parent=self)
            return
        self._refresh_line_items()
        self.line_items_tree.selection_set(selection[0])

    def _load_part_build(self) -> None:
        try:
            records = PartBuildStore.list_summaries()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Load Part Build", f"Could not list part builds:\n{error}", parent=self)
            return
        entity_id = _RecordPicker(
            self,
            "Open Part Build",
            records,
            (
                ("customer", "Customer", 160),
                ("part_number", "Part #", 150),
                ("revision", "Revision", 90),
                ("description", "Description", 270),
                ("status", "Status", 90),
                ("updated_at", "Last Saved", 170),
            ),
            search_keys=("part_number", "customer"),
            search_label="Search (Part # or Customer):",
            action_label="Open",
            filter_toggle=("Show obsolete", lambda record: record.get("status", "Active") == "Active"),
        ).result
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
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Load Part Build", f"Could not load part build:\n{error}", parent=self)
            return False
        self._staged_part_number = part_build.part_number
        self._staged_part_build_id = part_build.entity_id
        self.part_number_var.set(part_build.part_number)
        self.revision_var.set(part_build.revision)
        self.part_build_label.configure(
            text=f"{part_build.part_number} (Rev {part_build.revision or '-'})"
        )
        return True

    def _part_search_edited(self) -> None:
        if self.part_number_var.get() != getattr(self, "_staged_part_number", ""):
            self._staged_part_build_id = ""
            self.revision_var.set("")
            self.part_build_label.configure(text="Select a saved part from the suggestions or Load Part Build.")

    def _add_to_po(self) -> None:
        if not self.part_number_var.get().strip() or not self._staged_part_build_id:
            messagebox.showinfo("Add to PO", "Load a part build first.", parent=self)
            return
        try:
            if not confirm_part_id(self, self._staged_part_build_id):
                return
            quantity = _to_int(self.line_quantity_var.get(), "Quantity")
            unit_price = optional_unit_price(self.line_unit_price_var.get())
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Add to PO", str(error), parent=self)
            return
        due_date = self.line_due_date_var.get().strip()
        if not due_date:
            messagebox.showerror("Add to PO", "Enter or choose a Due Date for this line.", parent=self)
            return
        try:
            datetime.strptime(due_date, "%Y-%m-%d")
        except ValueError:
            messagebox.showerror("Add to PO", "Due Date must use YYYY-MM-DD format.", parent=self)
            return
        self.purchase_order.add_line_item(
            part_number=self.part_number_var.get().strip(),
            revision=self.revision_var.get().strip(),
            quantity=quantity,
            due_date=due_date,
            part_build_id=self._staged_part_build_id,
            unit_price=unit_price,
        )
        self._unit_price_context = None
        self.line_quantity_var.set("")
        self.line_due_date_var.set("")
        self._refresh_line_items()

    def _refresh_line_items(self) -> None:
        for row in self.line_items_tree.get_children():
            self.line_items_tree.delete(row)
        for index, line_item in enumerate(self.purchase_order.line_items):
            self.line_items_tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(
                    line_item.part_number,
                    line_item.revision,
                    line_item.quantity,
                    "" if line_item.unit_price is None else f"{line_item.unit_price:,.2f}",
                    line_item.due_date,
                ),
            )

    def _remove_line_item(self) -> None:
        selection = self.line_items_tree.selection()
        if not selection:
            messagebox.showinfo("Remove Line", "Select a PO line to remove first.", parent=self)
            return
        index = int(selection[0])
        line_id = self.purchase_order.line_items[index].entity_id
        if self.current_po_id:
            try:
                used_by = PurchaseOrderStore.line_usage([line_id]).get(line_id)
            except (DatabaseError, OSError) as error:
                messagebox.showerror("Remove Line", f"Could not check this line:\n{error}", parent=self)
                return
            if used_by:
                messagebox.showerror(
                    "Remove Line",
                    f"This line is used by {used_by}, so it cannot be removed.\n"
                    "Change its quantity or due date instead.",
                    parent=self,
                )
                return
        del self.purchase_order.line_items[index]
        self._refresh_line_items()

    # ==================================================
    # File actions
    # ==================================================

    def _new_po(self) -> None:
        if not self._confirm_discard_changes("New PO"):
            return
        self.purchase_order = PurchaseOrder()
        self.current_po_id = None
        self._obsolete_part_approvals = set()
        self.file_label.configure(text="(unsaved PO)")
        self._clear_staged_part()
        self._pending_customer_files = []
        self._write_header_from_po()
        self._refresh_line_items()
        self._refresh_customer_documents()
        self._saved_snapshot = self._current_snapshot()

    def delete_po(self) -> None:
        """Permanently delete the open PO (e.g. one entered twice with a typo'd PO #)."""
        if self.current_po_id is None:
            messagebox.showinfo("Delete PO", "Open a saved PO first.", parent=self)
            return
        label = self.purchase_order.display_number or "(unnumbered PO)"
        try:
            blockers, version = po_deletion.references(self.current_po_id)
            stored = PurchaseOrderStore.load(self.current_po_id)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Delete PO", str(error), parent=self)
            return
        if blockers:
            messagebox.showerror(
                "PO Is Used - Cannot Delete",
                f"{label} is used by:\n\n" + "\n".join(blockers)
                + "\n\nThose records must keep their PO. To fix a typo'd PO #, correct the number and Save instead.",
                parent=self,
            )
            return
        if stored is None:
            messagebox.showerror("Delete PO", "This PO no longer exists.", parent=self)
            return
        lines = len(stored.line_items)
        typed = simpledialog.askstring(
            "Permanently Delete PO",
            f"Delete {label} for {stored.customer} ({lines} line{'s' if lines != 1 else ''})?\n\n"
            "Also removed: the jobs/travelers made from its lines, their shop-board cards and history, "
            "schedule comments and closed-line marks.\n"
            "A recovery snapshot is created first. Document files and folders are NOT deleted.\n"
            + ("Unsaved changes on this screen will be discarded.\n" if self.has_unsaved_changes() else "")
            + "\nType DELETE to confirm:",
            parent=self,
        )
        if typed != "DELETE":
            return
        try:
            snapshot, folder = po_deletion.delete_order(self.current_po_id, version)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Delete PO", str(error), parent=self)
            return
        self._saved_snapshot = self._current_snapshot()
        self._pending_customer_files = []
        self._new_po()
        kept = f"\n\nIts document folder was kept:\n{folder}" if folder else ""
        messagebox.showinfo("PO Deleted", f"{label} was deleted.\n\nRecovery snapshot:\n{snapshot}{kept}", parent=self)

    def _open_po(self) -> None:
        try:
            records = PurchaseOrderStore.list_summaries()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Open PO", f"Could not list purchase orders:\n{error}", parent=self)
            return
        entity_id = _RecordPicker(
            self,
            "Open Purchase Order",
            records,
            (
                ("display_number", "PO / Release", 170),
                ("customer", "Customer", 200),
                ("date_received", "Date Received", 140),
                ("updated_at", "Last Saved", 170),
            ),
            search_keys=("display_number", "po_number", "customer"),
            search_label="Search (PO # or Customer):",
            action_label="Open",
        ).result
        if entity_id is None:
            return
        self._load_po(entity_id)

    def _current_snapshot(self) -> dict:
        self._read_header_into_po()
        return {
            "purchase_order": jsonable(self.purchase_order),
            "staged_part_build_id": self._staged_part_build_id,
            "staged_part_number": self.part_number_var.get().strip(),
            "staged_revision": self.revision_var.get().strip(),
            "staged_quantity": self.line_quantity_var.get().strip(),
            "staged_unit_price": self.line_unit_price_var.get().strip(),
            "staged_due_date": self.line_due_date_var.get().strip(),
            "pending_customer_files": [str(path) for path in self._pending_customer_files],
        }

    def _confirm_discard_changes(self, title: str) -> bool:
        if not self.has_unsaved_changes():
            return True
        return confirm_unsaved_changes(
            self, title, "purchase order", self._save_po, lambda: not self.has_unsaved_changes()
        )

    def _load_po(self, entity_id: str) -> bool:
        return self.open_po_id(entity_id)

    def _session_variables(self) -> dict[str, tk.Variable]:
        return {
            "po_number": self.po_number_var,
            "customer": self.customer_var,
            "date_received": self.date_received_var,
            "order_type": self.order_type_var,
            "blanket": self.blanket_var,
            "part_number": self.part_number_var,
            "revision": self.revision_var,
            "line_quantity": self.line_quantity_var,
            "line_unit_price": self.line_unit_price_var,
            "line_due_date": self.line_due_date_var,
        }

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "po_builder.purchase_order"

    def has_unsaved_changes(self) -> bool:
        return bool(self._pending_customer_files) or self._current_snapshot() != self._saved_snapshot

    def session_title(self) -> str:
        po_number = self.po_number_var.get().strip() or self.purchase_order.po_number or "new PO"
        return f"PO - {po_number}"

    def session_save(self) -> None:
        self._save_po()

    def session_draft(self) -> dict:
        return {
            "entity_id": self.current_po_id,
            "purchase_order": jsonable(self.purchase_order),
            "fields": read_variables(self._session_variables()),
            "staged_part_build_id": self._staged_part_build_id,
            "blanket_price_applies": self._unit_price_context == (self._price_context(), None),
            "pending_customer_files": [str(path) for path in self._pending_customer_files],
        }

    def session_restore(self, draft: dict) -> None:
        data = dict(draft.get("purchase_order", {}))
        lines = [PurchaseOrderLineItem(**line) for line in data.pop("line_items", [])]
        self.purchase_order = PurchaseOrder(**data, line_items=lines)
        self.current_po_id = draft.get("entity_id") or None
        self.file_label.configure(text=self._po_label() if self.current_po_id else "(unsaved PO)")
        self._staged_part_build_id = str(draft.get("staged_part_build_id") or "")
        self._pending_customer_files = [
            Path(item) for item in draft.get("pending_customer_files", [])
        ]
        self._staged_part_number = str(draft.get("fields", {}).get("part_number", ""))
        self._restoring_price = True
        try:
            self._write_header_from_po()
            self.line_unit_price_var.set("")
            write_variables(self._session_variables(), draft.get("fields", {}))
        finally:
            self._restoring_price = False
        context = self._price_context()
        quantity = None if context[0] and draft.get("blanket_price_applies") else self.line_quantity_var.get().strip()
        self._unit_price_context = (context, quantity)
        self._refresh_line_items()
        self._refresh_customer_documents()
        self._saved_snapshot = None
        self.file_label.configure(text="Recovered draft - check it, then Save")

    def open_po_id(self, entity_id: str) -> bool:
        """Open a saved PO for source drill-down, preserving unsaved edits."""
        if not self._confirm_discard_changes("Open PO"):
            return False
        try:
            purchase_order = PurchaseOrderStore.load(entity_id)
            if purchase_order is None:
                raise RuntimeError("The selected purchase order no longer exists in this database.")
            self.purchase_order = purchase_order
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open PO", f"Could not open purchase order:\n{error}", parent=self)
            return False
        self.current_po_id = self.purchase_order.entity_id
        self._last_auto_loaded_po_id = self.current_po_id
        self.file_label.configure(text=self._po_label())
        self._clear_staged_part()
        self._pending_customer_files = []
        self._write_header_from_po()
        self._refresh_line_items()
        self._refresh_customer_documents()
        self._saved_snapshot = self._current_snapshot()
        return True

    def _save_po(self) -> None:
        self._write_to(as_new=self.current_po_id is None)

    def _confirm_release_po_number(self, as_new: bool) -> bool:
        """Offer to drop a release suffix typed into a Release's PO # (Open ERP adds it).

        Asks only when the PO # is new or was changed since the last save, so a release the
        user chose to keep as typed is not questioned again on every save. Returns False to
        cancel the save.
        """
        order = self.purchase_order
        if order.order_type != "Release":
            return True
        typed = order.po_number.strip()
        base = without_typed_release_suffix(typed)
        if base is None:
            return True
        saved = (self._saved_snapshot or {}).get("purchase_order") or {}
        if self.current_po_id and not as_new and str(saved.get("po_number", "")).strip() == typed:
            return True
        answer = messagebox.askyesnocancel(
            "Save Release",
            f'The Customer PO # "{typed}" ends in a release reference. Open ERP adds the release reference '
            "(like -R04) to every release automatically, so type only the customer's PO number.\n\n"
            f'Yes: save the Customer PO # as "{base}" (recommended)\n'
            f'No: keep "{typed}" because the customer\'s PO number really ends that way\n'
            "Cancel: go back without saving",
            parent=self,
        )
        if answer is None:
            return False
        if answer:
            self.po_number_var.set(base)
            order.po_number = base
        return True

    def _po_label(self) -> str:
        return f"{self.purchase_order.display_number or '(unnumbered PO)'} [{self.purchase_order.entity_id[:8]}]"

    def _write_to(self, as_new: bool = False) -> None:
        self._read_header_into_po()
        if not self.purchase_order.po_number.strip():
            messagebox.showerror("Save PO", "PO # is required before saving.", parent=self)
            return
        if not self._confirm_release_po_number(as_new):
            return
        if not self.purchase_order.customer.strip():
            messagebox.showerror("Save PO", "Customer is required before saving.", parent=self)
            return
        if self.purchase_order.date_received.strip():
            try:
                datetime.strptime(self.purchase_order.date_received, "%Y-%m-%d")
            except ValueError:
                messagebox.showerror(
                    "Save PO",
                    "Date Received must use YYYY-MM-DD format, or be left blank.",
                    parent=self,
                )
                self.date_received_entry.focus_set()
                return
        if not is_registered(self.purchase_order.customer) and not messagebox.askyesno(
            "Save PO",
            f'"{self.purchase_order.customer}" is not marked as a Customer in Contact Registry. '
            "Register it as a customer to keep customer choices, addresses and terms consistent.\n\nSave anyway?",
            parent=self,
        ):
            return
        try:
            for summary in PurchaseOrderStore.list_summaries():
                if summary["id"] == self.current_po_id:
                    continue
                if (
                    summary["customer"].strip().casefold(),
                    summary["po_number"].strip().casefold(), summary["order_type"],
                ) != (
                    self.purchase_order.customer.strip().casefold(),
                    self.purchase_order.po_number.strip().casefold(), self.purchase_order.order_type,
                ):
                    continue
                if self.purchase_order.order_type == "Release":
                    existing = PurchaseOrderStore.load(summary["id"])
                    if existing is None:
                        raise ValueError("The matching PO changed. Refresh before saving.")
                    def release_lines(order):
                        return sorted(
                            (line.part_number.strip().casefold(), line.revision.strip().casefold(),
                             line.quantity, line.due_date.strip())
                            for line in order.line_items
                        )
                    if (existing.blanket_order_id != self.purchase_order.blanket_order_id
                            or existing.date_received != self.purchase_order.date_received
                            or release_lines(existing) != release_lines(self.purchase_order)):
                        continue
                raise ValueError(
                    "A matching PO already exists for this customer and PO number"
                    + (" with the same release details." if self.purchase_order.order_type == "Release" else ".")
                    + " Open the existing PO and use Save; no duplicate was saved. "
                    "Existing invoice and traveler links have not been changed."
                )
            previous = PurchaseOrderStore.load(self.current_po_id) if self.current_po_id and not as_new else None
            old_lines = {line.entity_id: line for line in previous.line_items} if previous else {}
            for line in self.purchase_order.line_items:
                if (previous and previous.customer == self.purchase_order.customer
                        and old_lines.get(line.entity_id) == line):
                    continue
                if line.part_build_id:
                    if not confirm_part_id(self, line.part_build_id):
                        return
                elif not confirm_part_identity(
                    self, self.purchase_order.customer, line.part_number, line.revision,
                ):
                    return
            self.current_po_id = PurchaseOrderStore.save(self.purchase_order, as_new=as_new)
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Save PO", f"Could not save purchase order:\n{error}", parent=self)
            return
        self._last_auto_loaded_po_id = self.current_po_id
        self.file_label.configure(text=self._po_label())
        if not as_new:
            purchase_order = self.purchase_order
            offer_folder_move(self, "Save PO", PURCHASE_ORDER, purchase_order.entity_id,
                              lambda root: purchase_order_target(root, purchase_order))
        if self._pending_customer_files:
            self._pending_customer_files = self._file_customer_documents(self._pending_customer_files)
        self._saved_snapshot = {**self._current_snapshot(), "pending_customer_files": []}
        self._refresh_customer_documents()

    def _documents(self, files=()):
        title = "PO Documents"
        if self.current_po_id is None:
            if files:
                self._add_customer_documents(files)
                return
            messagebox.showinfo(title, "Save the PO first.", parent=self)
            return
        po_id = self.current_po_id
        result = open_record_documents(
            self, title, lambda root: ensure_purchase_order_folder_by_id(root, po_id), files
        )
        self._refresh_customer_documents()
        return result

    # ==================================================
    # Customer documents
    # ==================================================

    def _build_customer_documents(self, header: ttk.Frame) -> None:
        ttk.Label(header, text="Customer Documents").grid(row=3, column=0, sticky=tk.NW, padx=(0, 8), pady=(8, 4))
        box = ttk.Frame(header)
        box.grid(row=3, column=1, columnspan=3, sticky=tk.EW, pady=(8, 4))
        box.columnconfigure(0, weight=1)
        self.customer_document_tree = ttk.Treeview(box, columns=("modified",), height=2, selectmode="extended")
        self.customer_document_tree.heading("#0", text="File")
        self.customer_document_tree.heading("modified", text="Modified")
        self.customer_document_tree.column("#0", width=320, stretch=True)
        self.customer_document_tree.column("modified", width=130, stretch=False)
        self.customer_document_tree.grid(row=0, column=0, rowspan=3, sticky=tk.NSEW)
        self.customer_document_tree.bind("<Double-1>", lambda _event: self._open_customer_documents())
        for row, (text, command) in enumerate((
            ("Add Documents...", self._browse_customer_documents),
            ("Open", self._open_customer_documents),
            ("Remove Selected...", self._remove_customer_documents),
        )):
            ttk.Button(box, text=text, command=command).grid(row=row, column=1, sticky=tk.EW, padx=(8, 0), pady=(0, 2))
        self.customer_document_status = ttk.Label(box, style="Hint.TLabel")
        self.customer_document_status.grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(2, 0))
        register_file_drop(self.customer_document_tree, self._add_customer_documents, include_children=True)
        self._refresh_customer_documents()

    def _refresh_customer_documents(self) -> None:
        tree = self.customer_document_tree
        tree.delete(*tree.get_children(""))
        message, warn = "", False
        if self.current_po_id is None:
            message = "Drop or add the customer's PO PDF now; it will be copied into the order folder on Save."
        else:
            try:
                documents = customer_documents(current_document_root(), self.current_po_id)
            except (DocumentStoreError, DatabaseError, OSError):
                documents = None
                message = "Set up the document folder (Database > Document Folder...) to keep documents."
            if documents:
                for path in documents:
                    try:
                        modified = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                    except OSError:
                        modified = ""
                    tree.insert("", tk.END, iid=str(path), text=path.name, values=(modified,))
                message = f"{len(documents)} document(s) in {documents[0].parent}"
            elif not message:
                message, warn = "No customer documents on file - drop the customer's PO PDF here.", True
        for path in self._pending_customer_files:
            if not tree.exists(str(path)):
                status = "Filed on Save" if path.is_file() else "Missing source - remove or restore"
                tree.insert("", tk.END, iid=str(path), text=path.name, values=(status,))
        if self._pending_customer_files:
            message = (
                f"{len(self._pending_customer_files)} document(s) pending - copied into the order folder on Save. "
                "Keep the source files in place until saved."
            )
            if any(not path.is_file() for path in self._pending_customer_files):
                message += " A source file is missing; restore it or remove it from this list."
                warn = True
        self.customer_document_status.configure(text=message, style="Warning.TLabel" if warn else "Hint.TLabel")

    def _customer_documents_folder(self) -> Path | None:
        title = "Customer Documents"
        if self.current_po_id is None:
            messagebox.showinfo(title, "Save the PO first.", parent=self)
            return None
        po_id = self.current_po_id
        return resolve_record_folder(self, title, lambda root: ensure_purchase_order_folder_by_id(root, po_id))

    def _add_customer_documents(self, files) -> None:
        files = [Path(item) for item in files]
        if not files:
            return
        if self.current_po_id is None or self._pending_customer_files:
            known = {path.resolve() for path in self._pending_customer_files}
            errors = []
            for path in files:
                if not path.is_file():
                    errors.append(f"{path}: Select an existing file, not a folder.")
                elif path.resolve() not in known:
                    self._pending_customer_files.append(path.resolve())
                    known.add(path.resolve())
            self._refresh_customer_documents()
            if errors:
                messagebox.showwarning("Customer Documents", "\n".join(errors), parent=self)
            return
        self._file_customer_documents(files)
        self._refresh_customer_documents()

    def _file_customer_documents(self, files: list[Path]) -> list[Path]:
        """Return sources that still need filing, including cancelled folder setup."""
        folder = self._customer_documents_folder()
        if folder is None:
            return list(files)
        results = add_documents(folder, files, folder)
        failed = [item.source for item in results if item.result is None]
        if failed:
            messagebox.showwarning("Customer Documents", describe_added(results, folder), parent=self)
        return failed

    def _browse_customer_documents(self) -> None:
        chosen = filedialog.askopenfilenames(parent=self, title="Add Customer Documents")
        if chosen:
            self._add_customer_documents([Path(item) for item in chosen])

    def _selected_customer_documents(self) -> list[Path]:
        selected = [Path(item) for item in self.customer_document_tree.selection()]
        if not selected:
            messagebox.showinfo("Customer Documents", "Select a document first.", parent=self)
        return selected

    def _open_customer_documents(self) -> None:
        for path in self._selected_customer_documents():
            try:
                open_file(path)
            except OSError as error:
                messagebox.showerror("Customer Documents", str(error), parent=self)

    def _remove_customer_documents(self) -> None:
        selected = self._selected_customer_documents()
        if not selected:
            return
        pending = set(self._pending_customer_files)
        self._pending_customer_files = [
            path for path in self._pending_customer_files if path not in selected
        ]
        selected = [path for path in selected if path not in pending]
        self._refresh_customer_documents()
        if not selected:
            return
        folder = self._customer_documents_folder()
        if folder is None:
            return
        names = "\n".join(path.name for path in selected)
        if not messagebox.askyesno(
            "Remove Customer Documents",
            f"Permanently delete these stored document copies from this PO?\n\n{names}\n\n"
            "This cannot be undone and affects the shared document folder on all computers. "
            "Original source files are left untouched.",
            parent=self,
            default=messagebox.NO,
        ):
            return
        errors = []
        for path in selected:
            try:
                if path.parent.resolve() != folder.resolve() or not path.is_file():
                    raise OSError("The selected document is no longer a file in this PO's folder.")
                path.unlink()
            except OSError as error:
                errors.append(f"{path.name}: {error}")
        self._refresh_customer_documents()
        if errors:
            messagebox.showerror(
                "Remove Customer Documents",
                "Could not remove the following document(s):\n\n" + "\n".join(errors),
                parent=self,
            )
