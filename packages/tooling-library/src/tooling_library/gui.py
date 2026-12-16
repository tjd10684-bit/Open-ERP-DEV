"""Tool catalog, assemblies, tooling-churn profiles, Fusion import and build sheets."""

from __future__ import annotations

import copy
import json
import re
import tkinter as tk
import webbrowser
from datetime import date
from fractions import Fraction
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from customer_registry.picker import supplier_combobox
from qms_common.machines import Machine
from qms_common.date_picker import DatePicker
from qms_common.document_store import PRODUCTION_FOLDER, ensure_folder
from qms_common.generated_files import (
    complete_generated_files, confirm_generated_replacement, generated_destination,
)
from qms_common.record_picker import RecordList
from qms_common.save_shortcut import SaveButton
from qms_common.search_field import SearchField, SearchResult

from .fusion import machine_from_filename, read_library
from .model import (
    CUTTER_TYPES, ROLES, Component, SupplierPrice, ToolAssembly, ToolItem, assembly_from_dict, assembly_to_dict,
    default_role, format_inches, format_money, is_builtin_type, item_to_dict, item_types,
)
from .persistence import ToolingStore
from .report import write_build_sheets
from .editor_helpers import _ERRORS, _TITLE, _EditorTab, _dialog, _price, _run, _scrolled_tree
from .churn_gui import ChurnProfilesTab

_ALL_TYPES = "All types"
_ALL_MACHINES = "All machines"
_ALL_SERIES = "All series"
_NO_SERIES = "(no series)"
_GROUP = "\x00"  # Group-row iids start with this; catalog item iids are UUIDs.
_CATALOG_HEADINGS = {
    "#0": "Description", "size": "Size", "supplier": "Preferred supplier", "part": "Supplier part #",
    "price": "Price", "used": "Used in", "check": "Check",
}
SIZE_SEARCH_TOLERANCE_IN = 0.005


def _natural_key(text: str) -> tuple:
    """Case-insensitive key that orders embedded numbers by value (#2 before #10, ER11 before ER16)."""
    return tuple(
        (0, float(part), "") if part[:1].isdigit() else (1, 0.0, part)
        for part in re.split(r"(\d+(?:\.\d+)?)", text.strip().casefold())
        if part
    )


def search_size(text: str) -> float | None:
    """Inches when the search box holds just a size (``.201``, ``0.201"``, ``13/64``, ``5mm``), else None."""
    if not re.fullmatch(r'\s*((\d+\.\d*|\.\d+|\d+\s*/\s*\d+|\d+[- ]\d+\s*/\s*\d+)\s*(mm|in|")?'
                        r'|\d+\s*(mm|in|"))\s*', text):
        return None
    try:
        value = parse_length(text.replace(" mm", "mm"), "Size")
    except ValueError:
        return None
    return value or None


def sort_catalog_items(items: list[ToolItem], column: str, descending: bool = False,
                       usage: dict[str, int] | None = None) -> list[ToolItem]:
    """Sort by a catalog column (default size = diameter); blanks always last, ties by description."""
    usage = usage or {}

    def value(item: ToolItem):
        supplier = item.preferred_supplier()
        if column == "size":
            return item.diameter_in
        if column == "price":
            return item.unit_price()
        if column == "used":
            return usage.get(item.entity_id, 0)
        text = {
            "#0": item.label(), "supplier": supplier.supplier if supplier else "",
            "part": supplier.supplier_part if supplier else "", "check": "; ".join(item.problems()),
        }.get(column, item.label())
        return _natural_key(text) if text.strip() else None

    keyed = [(value(item), _natural_key(item.label()), item) for item in items]
    filled = sorted((entry for entry in keyed if entry[0] is not None), key=lambda entry: entry[1])
    filled.sort(key=lambda entry: entry[0], reverse=descending)
    blank = sorted((entry for entry in keyed if entry[0] is None), key=lambda entry: entry[1])
    return [entry[2] for entry in filled + blank]


def parse_length(text: str, label: str) -> float | None:
    """Inches from ``0.25``, ``1/4``, ``1-1/2``, ``.375"``, ``0.5 in`` or ``6mm``; blank is ``None``."""
    value = text.strip().lower()
    if not value:
        return None
    scale = 1.0
    if value.endswith("mm"):
        value, scale = value[:-2], 1 / 25.4
    value = re.sub(r'(in|inch|inches|")$', "", value).strip()
    try:
        whole, _sep, fraction = value.replace(" ", "-").rpartition("-") if "/" in value else ("", "", value)
        number = float(Fraction(whole or 0) + Fraction(fraction))
    except (ValueError, ZeroDivisionError):
        raise ValueError(f"{label} must be a length, e.g. 0.25, 1/4, 6mm.") from None
    if number < 0:
        raise ValueError(f"{label} can't be negative.")
    return round(number * scale, 5)


def _optional_int(text: str, label: str) -> int | None:
    if not text.strip():
        return None
    try:
        value = int(text.strip().upper().removeprefix("T"))
    except ValueError:
        raise ValueError(f"{label} must be a whole number.") from None
    if value < 0:
        raise ValueError(f"{label} can't be negative.")
    return value


class SupplierDialog:
    def __init__(self, parent: tk.Misc, supplier: SupplierPrice | None, supplier_store=None) -> None:
        self.result: SupplierPrice | None = None
        self.original = supplier or SupplierPrice(price_date=date.today().isoformat())
        self.window = _dialog(parent, "Supplier Price")
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        self.supplier = tk.StringVar(self.window, value=self.original.supplier)
        self.part = tk.StringVar(self.window, value=self.original.supplier_part)
        self.price = tk.StringVar(self.window, value="" if self.original.price is None else f"{self.original.price:.2f}")
        self.price_date = tk.StringVar(self.window, value=self.original.price_date)
        self.pack_qty = tk.StringVar(self.window, value="" if self.original.pack_qty is None
                                     else str(self.original.pack_qty))
        self.preferred = tk.BooleanVar(self.window, value=self.original.is_preferred)
        ttk.Label(body, text="Supplier").grid(row=0, column=0, sticky=tk.W, pady=2)
        store_options = {} if supplier_store is None else {"store": supplier_store}
        self.supplier_combo = supplier_combobox(body, self.supplier, width=34, **store_options)
        self.supplier_combo.grid(row=0, column=1, sticky=tk.EW, pady=2)
        for row, (label, variable) in enumerate((
            ("Supplier part #", self.part), ("Price (per pack)", self.price),
            ("Pack qty (this part #)", self.pack_qty), ("Price date", self.price_date),
        ), start=1):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=2)
            ttk.Entry(body, textvariable=variable, width=36).grid(row=row, column=1, sticky=tk.EW, pady=2)
        ttk.Label(body, text="blank = item's pack qty", style="Hint.TLabel").grid(
            row=3, column=2, sticky=tk.W, padx=(6, 0), pady=2)
        ttk.Button(body, text="Choose...", command=self.choose_price_date).grid(
            row=4, column=2, sticky=tk.W, padx=(6, 0), pady=2)
        ttk.Checkbutton(body, text="Preferred supplier", variable=self.preferred).grid(
            row=5, column=1, sticky=tk.W, pady=2)
        ttk.Label(body, text="Choices are active suppliers from Contact Registry; saved or typed names are kept.",
                  style="Hint.TLabel").grid(row=6, column=0, columnspan=3, sticky=tk.W, pady=(4, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=7, column=0, columnspan=3, sticky=tk.E, pady=(10, 0))
        ttk.Button(buttons, text="OK", command=self.accept).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.LEFT)
        self.window.bind("<Return>", lambda _event: self.accept())
        self.window.bind("<Escape>", lambda _event: self.window.destroy())

    def build(self) -> SupplierPrice:
        if not self.supplier.get().strip():
            raise ValueError("Choose a supplier.")
        pack_qty = _optional_int(self.pack_qty.get(), "Pack qty")
        if pack_qty == 0:
            raise ValueError("Pack qty must be at least 1.")
        return SupplierPrice(
            entity_id=self.original.entity_id, supplier=self.supplier.get(), supplier_part=self.part.get(),
            price=_price(self.price.get()), price_date=self.price_date.get(), is_preferred=self.preferred.get(),
            pack_qty=pack_qty,
        )

    def choose_price_date(self) -> None:
        DatePicker(self.window, self.price_date.get(), self.price_date.set, title="Price Date")
        if self.window.winfo_exists():
            self.window.grab_set()

    def accept(self) -> None:
        try:
            self.result = self.build()
        except ValueError as error:
            messagebox.showerror("Supplier Price", str(error), parent=self.window)
            return
        self.window.destroy()

    def show(self, parent: tk.Misc) -> SupplierPrice | None:
        _run(self.window, parent)
        return self.result



class ComponentDialog:
    """Pick a catalog item (when adding) and set its quantity, role and note."""

    def __init__(self, parent: tk.Misc, items: dict[str, ToolItem], component: Component | None,
                 custom_types: dict[str, bool] | None = None) -> None:
        self.items = items
        self.custom_types = custom_types or {}
        self.result: Component | None = None
        self.original = component
        self._selected_item_id = component.item_id if component else ""
        self.window = _dialog(parent, "Edit Component" if component else "Add Component")
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        self.search = tk.StringVar(self.window)
        self.item_type = tk.StringVar(self.window, value=_ALL_TYPES)
        self.quantity = tk.StringVar(self.window, value=str(component.quantity if component else 1))
        self.role = tk.StringVar(self.window, value=component.role if component else "")
        self.notes = tk.StringVar(self.window, value=component.notes if component else "")
        if component is None:
            filters = ttk.Frame(body)
            filters.pack(fill=tk.X, pady=(0, 6))
            ttk.Label(filters, text="Type:").pack(side=tk.LEFT, padx=(0, 8))
            ttk.Combobox(filters, textvariable=self.item_type, values=(_ALL_TYPES, *item_types(self.custom_types)),
                         state="readonly", width=20).pack(side=tk.LEFT)
            self.item_type.trace_add("write", lambda *_args: self.render())
            self.listing = RecordList(body, [], (
                ("item_type", "Type", 120), ("description", "Description", 260), ("size", "Size", 200),
                ("part", "Supplier part #", 120),
            ), search_keys=("details",))
            self.listing.pack(fill=tk.BOTH, expand=True)
            self.tree = self.listing.tree
            self.search = self.listing.search_var
            self.suggestions = self.listing.enable_typeahead("description")
            self.tree.bind("<<TreeviewSelect>>", self._picked)
            self.tree.bind("<Double-1>", lambda event: self.accept()
                           if self.tree.identify_region(event.x, event.y) in ("cell", "tree") else None)
            self.listing.search_entry.focus_set()
        else:
            item = items.get(component.item_id)
            ttk.Label(body, text=item.label() if item else "(no longer in the catalog)",
                      font=("TkDefaultFont", 10, "bold")).pack(anchor=tk.W, pady=(0, 6))
        fields = ttk.Frame(body)
        fields.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(fields, text="Qty").grid(row=0, column=0, sticky=tk.W)
        ttk.Spinbox(fields, from_=1, to=999, textvariable=self.quantity, width=6).grid(row=0, column=1, sticky=tk.W,
                                                                                       padx=(4, 12))
        ttk.Label(fields, text="Role").grid(row=0, column=2, sticky=tk.W)
        ttk.Combobox(fields, textvariable=self.role, values=ROLES, width=12).grid(row=0, column=3, padx=(4, 12))
        ttk.Label(fields, text="Note").grid(row=0, column=4, sticky=tk.W)
        ttk.Entry(fields, textvariable=self.notes, width=34).grid(row=0, column=5, sticky=tk.EW, padx=(4, 0))
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="OK", command=self.accept).pack(side=tk.RIGHT, padx=(0, 8))
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self.window.bind("<Return>", lambda _event: self.accept())
        if component is None:
            self.render()

    def render(self) -> None:
        item_type = self.item_type.get()
        records = []
        for item in self.items.values():
            if not item.is_active or (item_type != _ALL_TYPES and item.item_type != item_type):
                continue
            haystack = " ".join((item.item_type, item.series, item.description, item.size_text(),
                                 *(f"{s.supplier} {s.supplier_part}" for s in item.suppliers))).casefold()
            supplier = item.preferred_supplier()
            records.append(dict(
                id=item.entity_id, item_type=item.item_type, description=item.label(), size=item.size_text(),
                part=supplier.supplier_part if supplier else "", details=haystack,
            ))
        self.listing.records = records
        self.listing.refresh()

    def _picked(self, _event: object = None) -> None:
        selected = self.tree.selection()
        if selected and selected[0] != self._selected_item_id:
            self._selected_item_id = selected[0]
            self.role.set(default_role(self.items[selected[0]].item_type, self.custom_types))

    def build(self) -> Component:
        try:
            quantity = int(self.quantity.get())
        except ValueError:
            raise ValueError("Qty must be a whole number.") from None
        if self.original is not None:
            return Component(item_id=self.original.item_id, quantity=quantity, role=self.role.get(),
                             notes=self.notes.get(), from_fusion=self.original.from_fusion,
                             entity_id=self.original.entity_id)
        selected = self.tree.selection()
        if not selected:
            raise ValueError("Choose a catalog item.")
        item_type = self.items[selected[0]].item_type
        return Component(item_id=selected[0], quantity=quantity,
                         role=self.role.get() or default_role(item_type, self.custom_types), notes=self.notes.get())

    def accept(self) -> None:
        try:
            self.result = self.build()
        except ValueError as error:
            messagebox.showerror(self.window.title(), str(error), parent=self.window)
            return
        self.window.destroy()

    def show(self, parent: tk.Misc) -> Component | None:
        _run(self.window, parent)
        return self.result


class ImportDialog:
    """Preview what a Fusion library import will do, then apply it."""

    def __init__(self, parent: tk.Misc, path: Path, machines: list[str], store=ToolingStore) -> None:
        self.store = store
        self.tools = read_library(path)
        self.result = None
        self.window = _dialog(parent, f"Import Fusion Library - {Path(path).name}")
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        top = ttk.Frame(body)
        top.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(top, text="Machine").pack(side=tk.LEFT)
        self.machine = tk.StringVar(self.window, value=machine_from_filename(path))
        self.machine_box = ttk.Combobox(
            top, textvariable=self.machine, values=machines, width=24, postcommand=self.refresh_machine_names,
        )
        self.machine_box.pack(side=tk.LEFT, padx=(4, 8))
        ttk.Button(top, text="Refresh Preview", command=self.render).pack(side=tk.LEFT)
        ttk.Label(body, text=(
            f"{len(self.tools)} tool(s) in the library. Fusion updates geometry, stick-out and tool #; your prices, "
            "suppliers, notes, names and added components are kept. Nothing is saved until you click Import. "
            "New machine names stay unclassified with zero capacity until configured in Machine Capacity."
        ), style="Hint.TLabel", wraplength=820).pack(anchor=tk.W, pady=(0, 6))
        self.tree = _scrolled_tree(body, (
            ("kind", "Kind", 80), ("action", "Action", 120), ("description", "Description", 330),
            ("detail", "Detail", 320),
        ), height=18)
        self.summary = tk.StringVar(self.window)
        ttk.Label(body, textvariable=self.summary).pack(anchor=tk.W, pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Import", command=self.accept).pack(side=tk.RIGHT, padx=(0, 8))
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self.render()

    def render(self) -> None:
        try:
            known = self.store.find_machine(self.machine.get())
            if known is not None:
                self.machine.set(known.name)
            preview = self.store.preview_import(self.tools, self.machine.get())
        except _ERRORS as error:
            self.tree.delete(*self.tree.get_children(""))
            self.summary.set("Preview unavailable.")
            messagebox.showerror("Import Fusion Library", str(error), parent=self.window)
            return
        self.tree.delete(*self.tree.get_children(""))
        for row in preview.rows:
            self.tree.insert("", tk.END, values=(row.kind, row.action, row.description, row.detail))
        self.summary.set(preview.summary() + (
            f"\nShared machine: {known.name}" if known is not None else
            "\nNew machine: unclassified, zero capacity until configured."
        ))

    def refresh_machine_names(self) -> None:
        try:
            self.machine_box.configure(values=self.store.machines())
        except _ERRORS as error:
            self.machine_box.configure(values=[])
            messagebox.showerror("Import Fusion Library", str(error), parent=self.window)

    def accept(self) -> None:
        try:
            self.result = self.store.apply_import(self.tools, self.machine.get())
        except _ERRORS as error:
            messagebox.showerror("Import Fusion Library", str(error), parent=self.window)
            return
        self.window.destroy()

    def show(self, parent: tk.Misc):
        _run(self.window, parent)
        return self.result


class WhereUsedDialog:
    """The assemblies a catalog item is used in; Go to Assembly returns the chosen one."""

    def __init__(self, parent: tk.Misc, message: str, assemblies: list[ToolAssembly], item_id: str) -> None:
        self.result: str | None = None
        self.window = _dialog(parent, "Where Used")
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=message, wraplength=520, justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 8))
        self.tree = _scrolled_tree(body, (
            ("tool", "Tool #", 60), ("name", "Assembly", 260), ("machine", "Machine", 120), ("qty", "Qty", 50),
        ), height=min(max(len(assemblies), 3), 12), selectmode="browse")
        for assembly in assemblies:
            quantity = sum(c.quantity for c in assembly.components if c.item_id == item_id)
            self.tree.insert("", tk.END, iid=assembly.entity_id, values=(
                f"T{assembly.tool_number}" if assembly.tool_number else "", assembly.name, assembly.machine,
                f"{quantity:g}",
            ))
        if assemblies:
            self.tree.selection_set(assemblies[0].entity_id)
            self.tree.focus(assemblies[0].entity_id)
        self.tree.bind("<Double-1>", lambda _event: self.accept())
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Close", command=self.window.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Go to Assembly", command=self.accept).pack(side=tk.RIGHT, padx=(0, 8))
        self.window.bind("<Return>", lambda _event: self.accept())
        self.window.bind("<Escape>", lambda _event: self.window.destroy())

    def accept(self) -> None:
        selected = self.tree.selection()
        if selected:
            self.result = selected[0]
            self.window.destroy()

    def show(self, parent: tk.Misc) -> str | None:
        _run(self.window, parent)
        return self.result


class TypeDialog:
    """Name and kind of a custom item type."""

    def __init__(self, parent: tk.Misc, title: str, name: str = "", is_component: bool = False) -> None:
        self.result: tuple[str, bool] | None = None
        self.window = _dialog(parent, title)
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        self.name = tk.StringVar(self.window, value=name)
        self.kind = tk.StringVar(self.window, value="component" if is_component else "cutter")
        ttk.Label(body, text="Name").grid(row=0, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        entry = ttk.Entry(body, textvariable=self.name, width=34)
        entry.grid(row=0, column=1, sticky=tk.EW, pady=2)
        ttk.Label(body, text="Kind").grid(row=1, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        kinds = ttk.Frame(body)
        kinds.grid(row=1, column=1, sticky=tk.W, pady=2)
        ttk.Radiobutton(kinds, text="Cutter", variable=self.kind, value="cutter").pack(side=tk.LEFT)
        ttk.Radiobutton(kinds, text="Component (holding, extension, etc.)", variable=self.kind,
                        value="component").pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(body, text="Cutters default to the Cutter role in assemblies and can be picked in Tooling Churn; "
                             "components default to the Other role.", style="Hint.TLabel", wraplength=420,
                  justify=tk.LEFT).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, columnspan=2, sticky=tk.EW, pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="OK", command=self.accept).pack(side=tk.RIGHT, padx=(0, 8))
        self.window.bind("<Return>", lambda _event: self.accept())
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        entry.focus_set()
        entry.select_range(0, tk.END)

    def accept(self) -> None:
        name = " ".join(self.name.get().split())
        if not name:
            messagebox.showerror(self.window.title(), "Enter a type name.", parent=self.window)
            return
        self.result = (name, self.kind.get() == "component")
        self.window.destroy()

    def show(self, parent: tk.Misc) -> tuple[str, bool] | None:
        _run(self.window, parent)
        return self.result


class ManageTypesDialog:
    """Add, rename, merge and remove custom item types, and the series under any type."""

    def __init__(self, parent: tk.Misc, store=ToolingStore) -> None:
        self.store = store
        self.changed = False
        self.items: dict[str, ToolItem] = {}
        self.custom_types: dict[str, bool] = {}
        self.stored_series: dict[str, list[str]] = {}
        self.window = _dialog(parent, "Types & Series")
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=(
            "Built-in types are fixed because Fusion imports and tool assemblies rely on them; add your own types "
            "here. Series can be added under any type. Renaming onto a name that already exists merges the two."
        ), style="Hint.TLabel", wraplength=760, justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 8))
        panes = ttk.Frame(body)
        panes.pack(fill=tk.BOTH, expand=True)
        types_frame = ttk.LabelFrame(panes, text="Types", padding=6)
        types_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        buttons = ttk.Frame(types_frame)
        buttons.pack(fill=tk.X, pady=(0, 4))
        for text, command in (("Add...", self.prompt_add_type), ("Edit...", self.prompt_edit_type),
                              ("Remove", self.prompt_remove_type)):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        self.type_tree = _scrolled_tree(types_frame, (
            ("type", "Type", 190), ("kind", "Kind", 150), ("items", "Items", 60),
        ), height=16, selectmode="browse")
        self.type_tree.bind("<<TreeviewSelect>>", lambda _event: self.render_series())
        self.type_tree.bind("<Double-1>", lambda _event: self.prompt_edit_type())
        self.series_frame = ttk.LabelFrame(panes, text="Series", padding=6)
        self.series_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))
        buttons = ttk.Frame(self.series_frame)
        buttons.pack(fill=tk.X, pady=(0, 4))
        for text, command in (("Add...", self.prompt_add_series), ("Rename...", self.prompt_rename_series),
                              ("Remove", self.prompt_remove_series)):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        self.series_tree = _scrolled_tree(self.series_frame, (("series", "Series", 280), ("items", "Items", 60)),
                                          height=16, selectmode="browse")
        self.series_tree.bind("<Double-1>", lambda _event: self.prompt_rename_series())
        close = ttk.Frame(body)
        close.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(close, text="Close", command=self.window.destroy).pack(side=tk.RIGHT)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self.reload()

    # ----- display -----
    def reload(self, select_type: str | None = None, select_series: str | None = None) -> None:
        try:
            self.items = self.store.items()
            self.custom_types = self.store.custom_types()
            self.stored_series = self.store.stored_series()
        except _ERRORS as error:
            messagebox.showerror(self.window.title(), str(error), parent=self.window)
            return
        select_type = select_type or self.selected_type()
        self.type_tree.delete(*self.type_tree.get_children(""))
        counts: dict[str, int] = {}
        for item in self.items.values():
            counts[item.item_type] = counts.get(item.item_type, 0) + 1
        for name in item_types(self.custom_types):
            if is_builtin_type(name):
                kind = "Cutter (built-in)" if name in CUTTER_TYPES else "Component (built-in)"
            else:
                kind = "Component" if self.custom_types[name] else "Cutter"
            self.type_tree.insert("", tk.END, iid=name, values=(name, kind, counts.get(name, 0)))
        if select_type and self.type_tree.exists(select_type):
            self.type_tree.selection_set(select_type)
            self.type_tree.see(select_type)
        self.render_series(select_series)

    def render_series(self, select: str | None = None) -> None:
        item_type = self.selected_type()
        select = select or self.selected_series()
        self.series_tree.delete(*self.series_tree.get_children(""))
        self.series_frame.configure(text=f"Series - {item_type}" if item_type else "Series (choose a type)")
        if not item_type:
            return
        counts: dict[str, int] = {}
        for item in self.items.values():
            if item.series and item.item_type == item_type:
                counts[item.series] = counts.get(item.series, 0) + 1
        names = set(counts)
        for stored_type, series in self.stored_series.items():
            if stored_type.casefold() == item_type.casefold():
                names.update(series)
        for name in sorted(names, key=_natural_key):
            self.series_tree.insert("", tk.END, iid=name, values=(name, counts.get(name, 0)))
        if select and self.series_tree.exists(select):
            self.series_tree.selection_set(select)
            self.series_tree.see(select)

    def selected_type(self) -> str | None:
        selected = self.type_tree.selection()
        return selected[0] if selected else None

    def selected_series(self) -> str | None:
        selected = self.series_tree.selection()
        return selected[0] if selected else None

    def _apply(self, action, *, select_type: str | None = None, select_series: str | None = None) -> bool:
        try:
            action()
        except _ERRORS as error:
            messagebox.showerror(self.window.title(), str(error), parent=self.window)
            return False
        self.changed = True
        self.reload(select_type, select_series)
        return True

    def _confirm(self, message: str) -> bool:
        return messagebox.askyesno(self.window.title(), message, parent=self.window)

    # ----- types -----
    def _existing_type(self, name: str) -> str | None:
        key = " ".join(name.split()).casefold()
        return next((item_type for item_type in item_types(self.custom_types) if item_type.casefold() == key), None)

    def add_type(self, name: str, is_component: bool) -> bool:
        return self._apply(lambda: self.store.add_type(name, is_component), select_type=" ".join(name.split()))

    def edit_type(self, old: str, new: str, is_component: bool) -> bool:
        new = " ".join(new.split())
        target = self._existing_type(new)
        merging = target is not None and target.casefold() != old.casefold()
        if merging:
            moving = sum(item.item_type == old for item in self.items.values())
            if not self._confirm(f"{target} already exists. Merge {old} into {target}?\n\n{moving} catalog "
                                 f"item{'s' if moving != 1 else ''} and the {old} series move to {target}, and "
                                 f"{old} is removed. This can't be undone."):
                return False
        return self._apply(lambda: self.store.update_type(old, new, is_component),
                           select_type=target if merging else new)

    def remove_type(self, name: str) -> bool:
        if is_builtin_type(name):
            messagebox.showerror(self.window.title(), f"{name} is a built-in type and can't be removed.",
                                 parent=self.window)
            return False
        if not self._confirm(f"Remove the type {name}?"):
            return False
        return self._apply(lambda: self.store.remove_type(name))

    # ----- series -----
    def add_series(self, item_type: str, name: str) -> bool:
        return self._apply(lambda: self.store.add_series(item_type, name), select_type=item_type,
                           select_series=" ".join(name.split()))

    def rename_series(self, item_type: str, old: str, new: str) -> bool:
        new = " ".join(new.split())
        if new == old:
            return False
        key = new.casefold()
        target = next((name for name in self.series_tree.get_children("") if name.casefold() == key), None)
        if target is not None and target.casefold() != old.casefold():
            moving = sum(item.item_type == item_type and item.series == old for item in self.items.values())
            if not self._confirm(f"{target} already exists. Merge {old} into {target}?\n\n{moving} catalog "
                                 f"item{'s' if moving != 1 else ''} move to {target}. This can't be undone."):
                return False
            new = target
        return self._apply(lambda: self.store.rename_series(item_type, old, new), select_type=item_type,
                           select_series=new)

    def remove_series(self, item_type: str, name: str) -> bool:
        count = sum(item.item_type == item_type and item.series == name for item in self.items.values())
        message = f"Remove the series {name}?"
        if count:
            message += (f"\n\n{count} catalog item{'s stay' if count != 1 else ' stays'} in {item_type} "
                        "with no series.")
        if not self._confirm(message):
            return False
        return self._apply(lambda: self.store.remove_series(item_type, name), select_type=item_type)

    # ----- prompts -----
    def _regrab(self) -> None:
        if self.window.winfo_exists():
            self.window.grab_set()

    def prompt_add_type(self) -> None:
        result = TypeDialog(self.window, "Add Type").show(self.window)
        self._regrab()
        if result is not None:
            self.add_type(*result)

    def prompt_edit_type(self) -> None:
        old = self.selected_type()
        if old is None:
            messagebox.showinfo(self.window.title(), "Select a type first.", parent=self.window)
            return
        if is_builtin_type(old):
            messagebox.showinfo(self.window.title(), f"{old} is a built-in type and can't be renamed or changed.",
                                parent=self.window)
            return
        result = TypeDialog(self.window, "Edit Type", old, self.custom_types.get(old, False)).show(self.window)
        self._regrab()
        if result is not None and result != (old, self.custom_types.get(old, False)):
            self.edit_type(old, *result)

    def prompt_remove_type(self) -> None:
        name = self.selected_type()
        if name is None:
            messagebox.showinfo(self.window.title(), "Select a type first.", parent=self.window)
            return
        self.remove_type(name)

    def prompt_add_series(self) -> None:
        item_type = self.selected_type()
        if item_type is None:
            messagebox.showinfo(self.window.title(), "Select a type first.", parent=self.window)
            return
        name = simpledialog.askstring("Add Series", f"New series for {item_type}:", parent=self.window)
        self._regrab()
        if name and name.strip():
            self.add_series(item_type, name)

    def prompt_rename_series(self) -> None:
        item_type, old = self.selected_type(), self.selected_series()
        if item_type is None or old is None:
            messagebox.showinfo(self.window.title(), "Select a series first.", parent=self.window)
            return
        new = simpledialog.askstring("Rename Series", f"New name for {old}:", initialvalue=old, parent=self.window)
        self._regrab()
        if new and new.strip():
            self.rename_series(item_type, old, new)

    def prompt_remove_series(self) -> None:
        item_type, name = self.selected_type(), self.selected_series()
        if item_type is None or name is None:
            messagebox.showinfo(self.window.title(), "Select a series first.", parent=self.window)
            return
        self.remove_series(item_type, name)

    def show(self, parent: tk.Misc) -> bool:
        _run(self.window, parent)
        return self.changed


class CatalogTab(_EditorTab):
    session_key = "tooling_library.item"
    noun = "catalog item"

    def __init__(self, parent: tk.Misc, library: "ToolingLibraryFrame") -> None:
        super().__init__(parent, library)
        self.item = ToolItem()
        self.suppliers: list[SupplierPrice] = []

        filters = ttk.Frame(self)
        filters.pack(fill=tk.X, pady=(0, 6))
        self.search = tk.StringVar(self)
        self.type_filter = tk.StringVar(self, value=_ALL_TYPES)
        self.series_filter = tk.StringVar(self, value=_ALL_SERIES)
        self.needs_info = tk.BooleanVar(self, value=False)
        self.show_discontinued = tk.BooleanVar(self, value=False)
        self.sort_column = "size"
        self.sort_descending = False
        ttk.Label(filters, text="Search").pack(side=tk.LEFT)
        self.search_entry = SearchField(
            filters, textvariable=self.search, width=30,
            search=self._search_items, on_pick=self._pick_item,
        )
        self.search_entry.pack(side=tk.LEFT, padx=(4, 12))
        self.type_combo = ttk.Combobox(filters, textvariable=self.type_filter, state="readonly", width=20,
                                       values=(_ALL_TYPES, *self.library.item_types),
                                       postcommand=lambda: self.type_combo.configure(
                                           values=(_ALL_TYPES, *self.library.item_types)))
        self.type_combo.pack(side=tk.LEFT, padx=(0, 6))
        self.series_combo = ttk.Combobox(filters, textvariable=self.series_filter, state="readonly", width=26,
                                         postcommand=self._refresh_series_choices)
        self.series_combo.pack(side=tk.LEFT, padx=(0, 12))
        ttk.Checkbutton(filters, text="Needs info / no price", variable=self.needs_info).pack(side=tk.LEFT)
        ttk.Checkbutton(filters, text="Show discontinued", variable=self.show_discontinued).pack(side=tk.LEFT,
                                                                                               padx=(12, 0))
        self.list_info = tk.StringVar(self)
        ttk.Label(filters, textvariable=self.list_info, style="Hint.TLabel").pack(side=tk.LEFT, padx=(12, 0))
        ttk.Button(filters, text="Collapse All", command=lambda: self.expand_all(False)).pack(side=tk.RIGHT)
        ttk.Button(filters, text="Expand All", command=lambda: self.expand_all(True)).pack(side=tk.RIGHT,
                                                                                          padx=(0, 6))
        ttk.Button(filters, text="Types & Series...", command=self.manage_types).pack(side=tk.RIGHT, padx=(0, 12))
        self.type_filter.trace_add("write", lambda *_args: self.series_filter.set(_ALL_SERIES))
        for variable in (self.search, self.type_filter, self.series_filter, self.needs_info,
                         self.show_discontinued):
            variable.trace_add("write", lambda *_args: self.render_list())

        panes = ttk.PanedWindow(self, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True)
        top = ttk.Frame(panes)
        panes.add(top, weight=3)
        self.tree = _scrolled_tree(top, (
            ("size", "Size", 230), ("supplier", "Preferred supplier", 140), ("part", "Supplier part #", 120),
            ("price", "Price", 90), ("used", "Used in", 60), ("check", "Check", 260),
        ), height=12, selectmode="browse")
        self.tree.configure(show="tree headings")
        self.tree.column("#0", width=340, minwidth=120, stretch=False)
        self.tree.tag_configure("group", font=("TkDefaultFont", 9, "bold"))
        self._group_open: dict[str, bool] = {}
        for column in _CATALOG_HEADINGS:
            self.tree.heading(column, command=lambda c=column: self.sort_by(c))
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._catalog_selected())
        self.tree.bind("<<TreeviewOpen>>", lambda _event: self._remember_open(True))
        self.tree.bind("<<TreeviewClose>>", lambda _event: self._remember_open(False))
        self.tree.bind("<Button-3>", self._show_item_menu)

        editor = ttk.LabelFrame(panes, text="Catalog Item", padding=8)
        panes.add(editor, weight=2)
        toolbar = ttk.Frame(editor)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        for text, command in (("New Item", self.new_item), ("Save", self.save), ("Duplicate", self.duplicate),
                              ("Delete", self.delete)):
            button = SaveButton if text == "Save" else ttk.Button
            button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        self.title_label = ttk.Label(toolbar, style="Hint.TLabel")
        self.title_label.pack(side=tk.LEFT, padx=(8, 0))

        columns = ttk.Frame(editor)
        columns.pack(fill=tk.BOTH, expand=True)
        general = ttk.Frame(columns)
        general.pack(side=tk.LEFT, fill=tk.Y, anchor=tk.N)
        self.vars: dict[str, tk.Variable] = {
            name: tk.StringVar(self) for name in (
                "item_type", "series", "description", "pack_qty", "product_link", "notes",
                "diameter_in", "shank_in", "flutes", "flute_length_in", "overall_length_in", "corner_radius_in",
                "grade", "taper", "collet_system", "gauge_length_in",
            )
        }
        self.discontinued = tk.BooleanVar(self)
        ttk.Label(general, text="Type").grid(row=0, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        self.type_entry = ttk.Combobox(general, textvariable=self.vars["item_type"], state="readonly", width=28,
                                       values=self.library.item_types,
                                       postcommand=lambda: self.type_entry.configure(values=self.library.item_types))
        self.type_entry.grid(row=0, column=1, sticky=tk.W, pady=2)
        ttk.Label(general, text="Series").grid(row=1, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        self.series_entry = ttk.Combobox(general, textvariable=self.vars["series"], width=38,
                                         postcommand=self._refresh_series_entry)
        self.series_entry.grid(row=1, column=1, sticky=tk.W, pady=2)
        for row, (label, name) in enumerate((
            ("Description", "description"),
            ("Pack qty", "pack_qty"), ("Product link", "product_link"), ("Notes", "notes"),
        ), start=2):
            ttk.Label(general, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 6), pady=2)
            ttk.Entry(general, textvariable=self.vars[name], width=40).grid(row=row, column=1, sticky=tk.W, pady=2)
        ttk.Button(general, text="Open", width=6, command=self.open_link).grid(row=4, column=2, padx=(4, 0))
        ttk.Checkbutton(general, text="Discontinued (keep the record, hide it from new assemblies)",
                        variable=self.discontinued).grid(row=6, column=0, columnspan=3, sticky=tk.W, pady=(4, 0))

        geometry = ttk.LabelFrame(columns, text="Geometry (inches; 1/4, 6mm ok)", padding=6)
        geometry.pack(side=tk.LEFT, fill=tk.Y, anchor=tk.N, padx=(12, 0))
        for index, (label, name) in enumerate((
            ("Diameter / size", "diameter_in"), ("Shank", "shank_in"), ("Flutes", "flutes"),
            ("Flute length", "flute_length_in"), ("Overall length", "overall_length_in"),
            ("Corner radius", "corner_radius_in"), ("Grade / coating", "grade"), ("Taper (holder)", "taper"),
            ("Collet system", "collet_system"), ("Gauge length (holder)", "gauge_length_in"),
        )):
            row, column = index % 5, (index // 5) * 2
            ttk.Label(geometry, text=label).grid(row=row, column=column, sticky=tk.W, padx=(8 if column else 0, 4),
                                                 pady=2)
            ttk.Entry(geometry, textvariable=self.vars[name], width=12).grid(row=row, column=column + 1, pady=2)

        suppliers = ttk.LabelFrame(columns, text="Suppliers", padding=6)
        suppliers.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))
        buttons = ttk.Frame(suppliers)
        buttons.pack(fill=tk.X, pady=(0, 4))
        for text, command in (("Add...", self.add_supplier), ("Edit...", self.edit_supplier),
                              ("Remove", self.remove_supplier), ("Set Preferred", self.set_preferred)):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        self.supplier_tree = _scrolled_tree(suppliers, (
            ("preferred", "Pref", 40), ("supplier", "Supplier", 150), ("part", "Supplier part #", 120),
            ("pack", "Pack", 45), ("price", "Price", 80), ("date", "Price date", 90),
        ), height=5, selectmode="browse")
        self.supplier_tree.bind("<Double-1>", lambda _event: self.edit_supplier())

        self.status = tk.StringVar(self)
        ttk.Label(editor, textvariable=self.status, style="Hint.TLabel").pack(anchor=tk.W, pady=(6, 0))
        self.display(ToolItem(), persisted=False)

    # ----- state -----
    def form_state(self) -> str:
        return json.dumps({
            "fields": {name: variable.get() for name, variable in self.vars.items()},
            "discontinued": self.discontinued.get(),
            "suppliers": [vars(supplier) for supplier in self.suppliers],
        }, sort_keys=True)

    def collect(self) -> ToolItem:
        values = {name: self.vars[name].get() for name in (
            "item_type", "series", "description", "product_link", "notes", "grade",
            "taper", "collet_system")}
        for name, label in (("diameter_in", "Diameter"), ("shank_in", "Shank"), ("flute_length_in", "Flute length"),
                            ("overall_length_in", "Overall length"), ("corner_radius_in", "Corner radius"),
                            ("gauge_length_in", "Gauge length")):
            values[name] = parse_length(self.vars[name].get(), label)
        values["flutes"] = _optional_int(self.vars["flutes"].get(), "Flutes")
        pack = _optional_int(self.vars["pack_qty"].get(), "Pack qty")
        if not values["item_type"]:
            raise ValueError("Choose the item type.")
        return ToolItem(
            entity_id=self.item.entity_id, pack_qty=pack or 1, is_active=not self.discontinued.get(),
            manufacturer=self.item.manufacturer, manufacturer_part=self.item.manufacturer_part,
            fusion_type=self.item.fusion_type, suppliers=copy.deepcopy(self.suppliers), **values,
        )

    def display(self, item: ToolItem, *, persisted: bool) -> None:
        self.item = item
        self.persisted = persisted
        self.suppliers = copy.deepcopy(item.suppliers)
        for name, variable in self.vars.items():
            value = getattr(item, name)
            if name.endswith("_in"):
                value = format_inches(value)
            variable.set("" if value is None else str(value))
        self.discontinued.set(not item.is_active)
        self.render_suppliers()
        self.saved = self.form_state()
        uses = self.library.usage.get(item.entity_id, 0)
        self.title_label.configure(text=(
            f"{item.label()} - used in {uses} assembl{'y' if uses == 1 else 'ies'}"
            + (" - from Fusion" if item.fusion_type else "")) if persisted else "(new catalog item)")
        self.status.set("")

    def load_item(self, entity_id: str) -> None:
        item = self.library.items.get(entity_id)
        if item is not None:
            self.display(copy.deepcopy(item), persisted=True)

    def select(self, entity_id: str) -> None:
        if entity_id not in self.library.items:
            return
        if not self.tree.exists(entity_id):
            self.search.set("")
            self.type_filter.set(_ALL_TYPES)
            self.series_filter.set(_ALL_SERIES)
            self.needs_info.set(False)
            self.show_discontinued.set(True)
        if self.tree.exists(entity_id):
            self.tree.selection_set(entity_id)
            self.tree.see(entity_id)

    def session_title(self) -> str:
        return f"Tool catalog - {self.vars['description'].get().strip() or 'new item'}"

    def session_draft(self) -> dict:
        return {"entity_id": self.item.entity_id, "persisted": self.persisted, "state": json.loads(self.form_state()),
                "fusion_type": self.item.fusion_type, "manufacturer": self.item.manufacturer,
                "manufacturer_part": self.item.manufacturer_part}

    def session_restore(self, draft: dict) -> None:
        state = draft.get("state", {})
        item = ToolItem(entity_id=draft.get("entity_id") or ToolItem().entity_id,
                        fusion_type=draft.get("fusion_type", ""),
                        manufacturer=draft.get("manufacturer", state.get("fields", {}).get("manufacturer", "")),
                        manufacturer_part=draft.get("manufacturer_part",
                                                    state.get("fields", {}).get("manufacturer_part", "")))
        self.display(item, persisted=bool(draft.get("persisted")))
        for name, value in state.get("fields", {}).items():
            if name in self.vars:
                self.vars[name].set(value)
        self.discontinued.set(bool(state.get("discontinued")))
        self.suppliers = [SupplierPrice(**supplier) for supplier in state.get("suppliers", [])]
        self.render_suppliers()
        self.saved = ""
        self.status.set("Recovered draft - check it, then Save.")

    # ----- list -----
    def _search_items(self, query: str) -> list[SearchResult]:
        return [
            SearchResult(item.entity_id, " | ".join((
                item.label(), item.item_type, item.series, item.size_text(),
                ", ".join(f"{supplier.supplier} {supplier.supplier_part}" for supplier in item.suppliers),
            )), item.description)
            for item in self._list_items(search=query)
        ]

    def _pick_item(self, result: SearchResult) -> bool:
        if not any(item.entity_id == result.id for item in self._list_items(search="")):
            raise ValueError("This tooling item no longer matches the filters. Refresh and search again.")
        if self.item.entity_id != result.id and not self.confirm_discard():
            return False
        self.load_item(result.id)
        self.search.set(self.item.description)
        self.select(result.id)
        return True

    def _list_items(self, *, search: str | None = None) -> list[ToolItem]:
        """Items passing every filter; a size search (e.g. ``.201``, ``13/64``, ``5mm``) also matches nearby
        diameters."""
        text = (self.search.get() if search is None else search).strip().casefold()
        size = search_size(text)
        item_type, series = self.type_filter.get(), self.series_filter.get()
        matches = []
        for item in self.library.items.values():
            if not item.is_active and not self.show_discontinued.get():
                continue
            if item_type != _ALL_TYPES and item.item_type != item_type:
                continue
            if series != _ALL_SERIES and (item.series or _NO_SERIES) != series:
                continue
            if self.needs_info.get() and not item.problems():
                continue
            haystack = " ".join((item.item_type, item.series, item.description,
                                 item.notes, item.size_text(),
                                 *(f"{s.supplier} {s.supplier_part}" for s in item.suppliers))).casefold()
            near = (size is not None and item.diameter_in is not None
                    and abs(item.diameter_in - size) <= SIZE_SEARCH_TOLERANCE_IN)
            if size is not None:  # Notes like clamping ranges would otherwise drown out a size search.
                haystack = " ".join((item.description, *(s.supplier_part for s in item.suppliers))).casefold()
            if text and not near and not all(word in haystack for word in text.split()):
                continue
            matches.append(item)
        return matches

    def _row_values(self, item: ToolItem) -> tuple:
        problems = item.problems()
        supplier = item.preferred_supplier()
        price = format_money(supplier.price) if supplier and supplier.price is not None else ""
        pack = item.line_pack_qty(supplier) if supplier else item.pack_qty
        if price and pack > 1:
            price += f" / {pack}"
        check = "; ".join(problems) or "OK"
        if not item.is_active:
            check = "DISCONTINUED; " + check
        return (item.size_text(), supplier.supplier if supplier else "", supplier.supplier_part if supplier else "",
                price, self.library.usage.get(item.entity_id, 0), check)

    def render_list(self) -> None:
        for iid in self._group_ids():
            self._group_open[iid] = bool(self.tree.item(iid, "open"))
        self.tree.delete(*self.tree.get_children(""))
        items = sort_catalog_items(self._list_items(), self.sort_column, self.sort_descending, self.library.usage)
        expand = bool(self.search.get().strip()) or self.needs_info.get()
        groups: dict[str, dict[str, list[ToolItem]]] = {}
        for item in items:
            groups.setdefault(item.item_type or "(no type)", {}).setdefault(item.series, []).append(item)
        for item_type in sorted(groups, key=_natural_key):
            by_series = groups[item_type]
            type_iid = f"{_GROUP}type{_GROUP}{item_type}"
            self.tree.insert("", tk.END, iid=type_iid, tags=("group",),
                             text=f"{item_type}  ({sum(map(len, by_series.values()))})",
                             open=expand or self.type_filter.get() == item_type
                             or self._group_open.get(type_iid, False))
            named = sorted((name for name in by_series if name), key=_natural_key)
            for series in [*named, ""] if named else []:
                if series not in by_series:
                    continue
                series_iid = f"{_GROUP}series{_GROUP}{item_type}{_GROUP}{series}"
                label = series or _NO_SERIES
                self.tree.insert(type_iid, tk.END, iid=series_iid, tags=("group",),
                                 text=f"{label}  ({len(by_series[series])})",
                                 open=expand or self.series_filter.get() == label
                                 or self._group_open.get(series_iid, False))
                for item in by_series[series]:
                    self.tree.insert(series_iid, tk.END, iid=item.entity_id, text=item.label(),
                                     values=self._row_values(item))
            if not named:
                for item in by_series[""]:
                    self.tree.insert(type_iid, tk.END, iid=item.entity_id, text=item.label(),
                                     values=self._row_values(item))
        for column, heading in _CATALOG_HEADINGS.items():
            arrow = (" \u25bc" if self.sort_descending else " \u25b2") if column == self.sort_column else ""
            self.tree.heading(column, text=heading + arrow)
        size = search_size(self.search.get().strip())
        note = f"{len(items)} item{'s' if len(items) != 1 else ''}"
        sized = [item for item in items if item.diameter_in is not None]
        if size is not None and sized:
            nearest = min(sized, key=lambda item: abs(item.diameter_in - size))
            note += f' - nearest to {format_inches(size)}": {nearest.label()}'
            self.tree.see(nearest.entity_id)
        self.list_info.set(note)
        if self.persisted and self.tree.exists(self.item.entity_id):
            self._selecting = True
            self.tree.selection_set(self.item.entity_id)
            self.tree.see(self.item.entity_id)
            self.after_idle(lambda: setattr(self, "_selecting", False))

    def _group_ids(self, parent: str = "") -> list[str]:
        ids = []
        for iid in self.tree.get_children(parent):
            if iid.startswith(_GROUP):
                ids.append(iid)
                ids.extend(self._group_ids(iid))
        return ids

    def visible_items(self, parent: str = "") -> list[str]:
        """Catalog item ids in list order (group rows skipped, collapsed groups included)."""
        ids = []
        for iid in self.tree.get_children(parent):
            ids.extend(self.visible_items(iid) if iid.startswith(_GROUP) else [iid])
        return ids

    def expand_all(self, open_: bool = True) -> None:
        for iid in self._group_ids():
            self.tree.item(iid, open=open_)
            self._group_open[iid] = open_

    def _remember_open(self, open_: bool) -> None:
        iid = self.tree.focus()
        if iid.startswith(_GROUP):
            self._group_open[iid] = open_

    def sort_by(self, column: str) -> None:
        """Sort items within each group by a column; clicking the same heading again reverses."""
        if column == self.sort_column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column, self.sort_descending = column, False
        self.render_list()

    def _catalog_selected(self) -> None:
        selected = self.tree.selection()
        if selected and selected[0].startswith(_GROUP):
            return
        self._list_selected(self.tree, self.item.entity_id, self.load_item)

    def _series_names(self, item_type: str, *, include_stored: bool = False) -> list[str]:
        names = {item.series for item in self.library.items.values()
                 if item.series and (item_type == _ALL_TYPES or item.item_type == item_type)}
        if include_stored:
            for stored_type, series in self.library.stored_series.items():
                if item_type == _ALL_TYPES or stored_type.casefold() == item_type.casefold():
                    names.update(series)
        return sorted(names, key=_natural_key)

    def _refresh_series_choices(self) -> None:
        names = self._series_names(self.type_filter.get())
        has_blank = any(not item.series for item in self.library.items.values()
                        if self.type_filter.get() in (_ALL_TYPES, item.item_type))
        self.series_combo.configure(values=(_ALL_SERIES, *names, *([_NO_SERIES] if names and has_blank else [])))

    def refresh_type_choices(self) -> None:
        self.type_combo.configure(values=(_ALL_TYPES, *self.library.item_types))
        self.type_entry.configure(values=self.library.item_types)

    def _refresh_series_entry(self) -> None:
        self.series_entry.configure(values=self._series_names(self.vars["item_type"].get() or _ALL_TYPES,
                                                              include_stored=True))

    def manage_types(self) -> None:
        if not self.confirm_discard():
            return
        dialog = ManageTypesDialog(self, self.library.store)
        dialog.show(self)
        if not dialog.changed:
            return
        self.library.reload()
        if self.type_filter.get() not in (_ALL_TYPES, *self.library.item_types):
            self.type_filter.set(_ALL_TYPES)
        if self.persisted and self.item.entity_id in self.library.items:
            self.load_item(self.item.entity_id)
        else:
            self.display(ToolItem(), persisted=False)

    # ----- suppliers -----
    def render_suppliers(self) -> None:
        self.supplier_tree.delete(*self.supplier_tree.get_children(""))
        for supplier in self.suppliers:
            pack = supplier.pack_qty or (self.vars["pack_qty"].get().strip() or "1")
            self.supplier_tree.insert("", tk.END, iid=supplier.entity_id, values=(
                "Yes" if supplier.is_preferred else "", supplier.supplier, supplier.supplier_part, pack,
                format_money(supplier.price), supplier.price_date,
            ))

    def _selected_supplier(self) -> SupplierPrice | None:
        selected = self.supplier_tree.selection()
        return next((supplier for supplier in self.suppliers if selected and supplier.entity_id == selected[0]), None)

    def _store_supplier(self, supplier: SupplierPrice) -> None:
        if supplier.is_preferred:
            for other in self.suppliers:
                other.is_preferred = False
        index = next((i for i, other in enumerate(self.suppliers) if other.entity_id == supplier.entity_id), None)
        if index is None:
            self.suppliers.append(supplier)
        else:
            self.suppliers[index] = supplier
        self.render_suppliers()

    def add_supplier(self) -> None:
        supplier = SupplierDialog(self, None, self.library.supplier_store).show(self)
        if supplier is not None:
            if not self.suppliers:
                supplier.is_preferred = True
            self._store_supplier(supplier)

    def edit_supplier(self) -> None:
        current = self._selected_supplier()
        if current is None:
            messagebox.showinfo(_TITLE, "Select a supplier line first.", parent=self)
            return
        supplier = SupplierDialog(self, current, self.library.supplier_store).show(self)
        if supplier is not None:
            self._store_supplier(supplier)

    def remove_supplier(self) -> None:
        current = self._selected_supplier()
        if current is not None:
            self.suppliers.remove(current)
            self.render_suppliers()

    def set_preferred(self) -> None:
        current = self._selected_supplier()
        if current is not None:
            current.is_preferred = True
            self._store_supplier(current)

    # ----- actions -----
    def new_item(self) -> None:
        if self.confirm_discard():
            self.display(ToolItem(), persisted=False)
            self.tree.selection_remove(*self.tree.selection())

    def duplicate(self) -> None:
        try:
            item = self.collect()
        except ValueError as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        copy_item = ToolItem(**{**item_to_dict(item), "suppliers": [], "entity_id": ToolItem().entity_id,
                                "fusion_type": "", "manufacturer": "", "manufacturer_part": "",
                                "description": f"{item.description} (copy)".strip()})
        copy_item.suppliers = [SupplierPrice(**{**vars(supplier), "entity_id": SupplierPrice().entity_id})
                               for supplier in item.suppliers]
        self.display(copy_item, persisted=False)
        self.saved = ""
        self.tree.selection_remove(*self.tree.selection())
        self.status.set("Copy - update the description and suppliers, then Save.")

    def save(self) -> bool:
        try:
            item = self.collect()
            self.library.store.save_item(item)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return False
        self.library.reload()
        self.display(self.library.items.get(item.entity_id, item), persisted=True)
        self.render_list()
        self.status.set("Saved.")
        return True

    def delete(self) -> None:
        if not self.persisted:
            self.display(ToolItem(), persisted=False)
            return
        if self.library.assemblies_using(self.item.entity_id):
            self.where_used(self.item.entity_id, blocked=True)
            return
        if not messagebox.askyesno(_TITLE, f"Delete {self.item.label()} from the catalog?", parent=self):
            return
        try:
            self.library.store.delete_item(self.item.entity_id)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            self.library.reload()
            return
        self.library.reload()
        self.display(ToolItem(), persisted=False)

    def where_used(self, item_id: str, *, blocked: bool = False) -> None:
        item = self.library.items.get(item_id)
        assemblies = self.library.assemblies_using(item_id)
        if item is None:
            return
        if not assemblies:
            messagebox.showinfo(_TITLE, f"{item.label()} is not used in any tool assembly.", parent=self)
            return
        count = f"{len(assemblies)} tool assembl{'y' if len(assemblies) == 1 else 'ies'}"
        message = (f"{item.label()} can't be deleted because it is used in {count}. Remove it from them, "
                   "or mark it Discontinued instead." if blocked else f"{item.label()} is used in {count}.")
        chosen = WhereUsedDialog(self, message, assemblies, item_id).show(self)
        if chosen is not None:
            self.library.show_assembly(chosen)

    def item_menu(self, item_id: str) -> tk.Menu:
        menu = tk.Menu(self, tearoff=False)
        assemblies = self.library.assemblies_using(item_id)
        used_in = tk.Menu(menu, tearoff=False)
        for assembly in assemblies:
            used_in.add_command(label=assembly.label() + (f"  ({assembly.machine})" if assembly.machine else ""),
                                command=lambda entity_id=assembly.entity_id: self.library.show_assembly(entity_id))
        if assemblies:
            menu.add_cascade(label=f"Used In ({len(assemblies)})", menu=used_in)
            menu.add_command(label="Where Used...", command=lambda: self.where_used(item_id))
        else:
            menu.add_command(label="Not used in any assembly", state=tk.DISABLED)
        return menu

    def _show_item_menu(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        if not row or row.startswith(_GROUP):
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        menu = self.item_menu(row)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def open_link(self) -> None:
        link = self.vars["product_link"].get().strip()
        if link:
            webbrowser.open(link if "://" in link else f"https://{link}")


class AssembliesTab(_EditorTab):
    session_key = "tooling_library.assembly"
    noun = "tool assembly"

    def __init__(self, parent: tk.Misc, library: "ToolingLibraryFrame") -> None:
        super().__init__(parent, library)
        self.assembly = ToolAssembly()
        self.components: list[Component] = []

        filters = ttk.Frame(self)
        filters.pack(fill=tk.X, pady=(0, 6))
        self.machine_filter = tk.StringVar(self, value=_ALL_MACHINES)
        self._filter_machine_id: str | None = None
        self.search = tk.StringVar(self)
        ttk.Label(filters, text="Machine").pack(side=tk.LEFT)
        self.machine_combo = ttk.Combobox(
            filters, textvariable=self.machine_filter, state="readonly", width=20,
            postcommand=self.refresh_machine_choices,
        )
        self.machine_combo.pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(filters, text="Search").pack(side=tk.LEFT)
        self.search_entry = SearchField(
            filters, textvariable=self.search, width=30,
            search=self._search_assemblies, on_pick=self._pick_assembly,
        )
        self.search_entry.pack(side=tk.LEFT, padx=(4, 12))
        ttk.Button(filters, text="Build Sheet PDF...", command=self.build_sheets).pack(side=tk.LEFT)
        self.include_cost = tk.BooleanVar(self, value=False)
        ttk.Checkbutton(filters, text="Include cost", variable=self.include_cost).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(filters, text="Select several assemblies to print one sheet each.", style="Hint.TLabel").pack(
            side=tk.LEFT, padx=(12, 0))
        self.machine_filter.trace_add("write", self._machine_filter_changed)
        self.search.trace_add("write", lambda *_args: self.render_list())

        panes = ttk.PanedWindow(self, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True)
        top = ttk.Frame(panes)
        panes.add(top, weight=3)
        self.tree = _scrolled_tree(top, (
            ("tool", "Tool #", 60), ("name", "Assembly", 250), ("machine", "Machine", 100),
            ("stick_out", "Stick-out", 90), ("cutter", "Cutter", 200), ("holder", "Holder", 170),
            ("cost", "Cost", 80), ("check", "Check", 300),
        ), height=10)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._list_selected(
            self.tree, self.assembly.entity_id, self.load_assembly))

        editor = ttk.LabelFrame(panes, text="Tool Assembly", padding=8)
        panes.add(editor, weight=3)
        toolbar = ttk.Frame(editor)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        for text, command in (("New Assembly", self.new_assembly), ("Save", self.save),
                              ("Duplicate", self.duplicate), ("Delete", self.delete)):
            button = SaveButton if text == "Save" else ttk.Button
            button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        self.fusion_label = ttk.Label(toolbar, style="Hint.TLabel")
        self.fusion_label.pack(side=tk.LEFT, padx=(8, 0))

        header = ttk.Frame(editor)
        header.pack(fill=tk.X)
        self.vars = {name: tk.StringVar(self) for name in ("name", "machine", "tool_number", "stick_out", "notes")}
        ttk.Label(header, text="Name").grid(row=0, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        ttk.Entry(header, textvariable=self.vars["name"], width=44).grid(row=0, column=1, sticky=tk.W, pady=2)
        ttk.Label(header, text="Machine").grid(row=0, column=2, sticky=tk.W, padx=(12, 6))
        self.machine_entry = ttk.Combobox(header, textvariable=self.vars["machine"], width=18,
                                          postcommand=self.refresh_machine_choices)
        self.machine_entry.grid(row=0, column=3, sticky=tk.W)
        ttk.Label(header, text="Tool #").grid(row=0, column=4, sticky=tk.W, padx=(12, 6))
        ttk.Entry(header, textvariable=self.vars["tool_number"], width=6).grid(row=0, column=5, sticky=tk.W)
        ttk.Label(header, text="Stick-out override").grid(row=1, column=2, sticky=tk.W, padx=(12, 6))
        ttk.Entry(header, textvariable=self.vars["stick_out"], width=10).grid(row=1, column=3, sticky=tk.W)
        self.fusion_stick_out = ttk.Label(header, style="Hint.TLabel")
        self.fusion_stick_out.grid(row=1, column=4, columnspan=3, sticky=tk.W, padx=(12, 0))
        ttk.Label(header, text="Notes").grid(row=1, column=0, sticky=tk.W, padx=(0, 6), pady=2)
        ttk.Entry(header, textvariable=self.vars["notes"], width=44).grid(row=1, column=1, sticky=tk.W, pady=2)
        ttk.Label(
            header, text="Shared machine name, not a work-center type. New names have zero capacity; "
            "configure their type and hours in Master Schedule > Machine Capacity.",
            style="Hint.TLabel", wraplength=1000,
        ).grid(row=2, column=0, columnspan=7, sticky=tk.W, pady=(4, 0))

        parts = ttk.Frame(editor)
        parts.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
        buttons = ttk.Frame(parts)
        buttons.pack(fill=tk.X, pady=(0, 4))
        for text, command in (
            ("Add Component...", self.add_component), ("Edit...", self.edit_component),
            ("Remove", self.remove_components), ("Move Up", lambda: self.move_component(-1)),
            ("Move Down", lambda: self.move_component(1)), ("Open in Catalog", self.open_in_catalog),
        ):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        self.component_tree = _scrolled_tree(parts, (
            ("quantity", "Qty", 45), ("role", "Role", 80), ("description", "Description", 260),
            ("size", "Size", 220), ("part", "Supplier part #", 120), ("supplier", "Supplier", 130),
            ("each", "Each", 75), ("ext", "Ext", 75), ("note", "Note", 160),
        ), height=6)
        self.component_tree.bind("<Double-1>", lambda _event: self.edit_component())
        self.component_tree.bind("<Button-3>", self._show_component_menu)
        self.component_tree.bind("<Alt-Up>", lambda _event: self.move_component(-1) or "break")
        self.component_tree.bind("<Alt-Down>", lambda _event: self.move_component(1) or "break")
        self.totals = tk.StringVar(self)
        ttk.Label(editor, textvariable=self.totals, wraplength=1100).pack(anchor=tk.W, pady=(6, 0))
        self.status = tk.StringVar(self)
        ttk.Label(editor, textvariable=self.status, style="Hint.TLabel").pack(anchor=tk.W)
        self.vars["stick_out"].trace_add("write", lambda *_args: self.render_totals())
        self.display(ToolAssembly(), persisted=False)

    # ----- state -----
    def form_state(self) -> str:
        return json.dumps({
            "fields": {name: variable.get() for name, variable in self.vars.items()},
            "components": [vars(component) for component in self.components],
        }, sort_keys=True)

    def collect(self) -> ToolAssembly:
        name = self.vars["machine"].get().strip()
        return ToolAssembly(
            entity_id=self.assembly.entity_id, name=self.vars["name"].get(), machine=name,
            machine_id=self.assembly.machine_id if name.casefold() == self.assembly.machine.casefold() else "",
            tool_number=_optional_int(self.vars["tool_number"].get(), "Tool #") or None,
            stick_out_in=self.assembly.stick_out_in,
            stick_out_override_in=parse_length(self.vars["stick_out"].get(), "Stick-out override"),
            notes=self.vars["notes"].get(), fusion_guid=self.assembly.fusion_guid,
            fusion_missing=self.assembly.fusion_missing, components=copy.deepcopy(self.components),
        )

    def display(self, assembly: ToolAssembly, *, persisted: bool) -> None:
        self.assembly = assembly
        self.persisted = persisted
        self.components = copy.deepcopy(assembly.components)
        self.vars["name"].set(assembly.name)
        self.vars["machine"].set(assembly.machine)
        self.vars["tool_number"].set(str(assembly.tool_number) if assembly.tool_number else "")
        self.vars["stick_out"].set(format_inches(assembly.stick_out_override_in))
        self.vars["notes"].set(assembly.notes)
        self.fusion_stick_out.configure(text=(
            f'Fusion stick-out: {format_inches(assembly.stick_out_in)}" (blank override uses it)'
            if assembly.stick_out_in is not None else "No Fusion stick-out - enter one."))
        if not assembly.fusion_guid:
            fusion = "Built in Open ERP" if persisted else "(new assembly)"
        elif assembly.fusion_missing:
            fusion = "From Fusion - NO LONGER IN THE FUSION LIBRARY"
        else:
            fusion = "From Fusion - cutter, holder, stick-out and tool # update on re-import"
        self.fusion_label.configure(text=fusion)
        self.render_components()
        self.saved = self.form_state()
        self.status.set("")

    def load_assembly(self, entity_id: str) -> None:
        assembly = next((a for a in self.library.assemblies if a.entity_id == entity_id), None)
        if assembly is not None:
            self.display(copy.deepcopy(assembly), persisted=True)

    def select(self, entity_id: str) -> bool:
        """Load and highlight an assembly, clearing list filters that hide it."""
        if not any(a.entity_id == entity_id for a in self.library.assemblies):
            return False
        if not (self.persisted and self.assembly.entity_id == entity_id):
            if not self.confirm_discard():
                return False
            self.load_assembly(entity_id)
        if not self.tree.exists(entity_id):
            self.search.set("")
            self.machine_filter.set(_ALL_MACHINES)
        self._selecting = True
        try:
            self.tree.selection_set(entity_id)
            self.tree.see(entity_id)
        finally:
            self.after_idle(lambda: setattr(self, "_selecting", False))
        return True

    def session_title(self) -> str:
        return f"Tool assembly - {self.vars['name'].get().strip() or 'new assembly'}"

    def session_draft(self) -> dict:
        return {"assembly": assembly_to_dict(self.assembly), "persisted": self.persisted,
                "state": json.loads(self.form_state())}

    def session_restore(self, draft: dict) -> None:
        self.display(assembly_from_dict(draft.get("assembly", {})), persisted=bool(draft.get("persisted")))
        state = draft.get("state", {})
        for name, value in state.get("fields", {}).items():
            if name in self.vars:
                self.vars[name].set(value)
        self.components = [Component(**component) for component in state.get("components", [])]
        self.render_components()
        self.saved = ""
        self.status.set("Recovered draft - check it, then Save.")

    # ----- rendering -----
    def _machine_filter_changed(self, *_args) -> None:
        self._filter_machine_id = next(
            (machine.entity_id for machine in self.library.machine_records if machine.name == self.machine_filter.get()),
            None,
        )
        self.render_list()

    def refresh_machine_choices(self) -> None:
        try:
            self.library.refresh_machine_names()
        except _ERRORS as error:
            self.machine_entry.configure(values=[])
            self.machine_combo.configure(values=[])
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        self.machine_entry.configure(values=self.library.machines)
        self.render_list()

    def _role_label(self, assembly: ToolAssembly, role: str) -> str:
        return ", ".join(self.library.items[component.item_id].label() for component in assembly.components
                         if component.role == role and component.item_id in self.library.items)

    def _list_assemblies(self, query: str) -> list[ToolAssembly]:
        machine = self.machine_filter.get()
        text = query.strip().casefold()
        items = self.library.items
        matches = []
        for assembly in self.library.assemblies:
            if machine != _ALL_MACHINES and assembly.machine_id != self._filter_machine_id:
                continue
            labels = [items[c.item_id].label() for c in assembly.components if c.item_id in items]
            haystack = " ".join((assembly.name, assembly.machine, assembly.notes, *labels,
                                 *(f"{s.supplier} {s.supplier_part}" for c in assembly.components
                                   if c.item_id in items for s in items[c.item_id].suppliers))).casefold()
            if text and not all(word in haystack for word in text.split()):
                continue
            matches.append(assembly)
        return matches

    def _search_assemblies(self, query: str) -> list[SearchResult]:
        return [
            SearchResult(assembly.entity_id, " | ".join((
                assembly.name, assembly.machine,
                f"T{assembly.tool_number}" if assembly.tool_number else "",
                self._role_label(assembly, "Cutter"), self._role_label(assembly, "Holder"),
            )), assembly.name)
            for assembly in self._list_assemblies(query)
        ]

    def _pick_assembly(self, result: SearchResult) -> bool:
        if not any(assembly.entity_id == result.id for assembly in self._list_assemblies("")):
            raise ValueError("This assembly no longer matches the filters. Refresh and search again.")
        if not self.select(result.id):
            return False
        self.search.set(self.assembly.name)
        return True

    def render_list(self) -> None:
        machines = self.library.machines
        if self._filter_machine_id:
            selected = next((machine for machine in self.library.machine_records
                             if machine.entity_id == self._filter_machine_id), None)
            label = selected.name if selected is not None else _ALL_MACHINES
            if self.machine_filter.get() != label:
                self.machine_filter.set(label)
                return
        self.machine_combo.configure(values=(_ALL_MACHINES, *machines))
        selection = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children(""))
        items = self.library.items
        for assembly in self._list_assemblies(self.search.get()):
            cost, complete = assembly.cost(items)
            stick_out = assembly.stick_out()
            self.tree.insert("", tk.END, iid=assembly.entity_id, values=(
                f"T{assembly.tool_number}" if assembly.tool_number else "", assembly.name, assembly.machine,
                (f'{format_inches(stick_out)}"' + (" *" if assembly.stick_out_override_in is not None else ""))
                if stick_out is not None else "",
                self._role_label(assembly, "Cutter"), self._role_label(assembly, "Holder"),
                format_money(cost) + ("" if complete else " +?"), "; ".join(assembly.problems(items)) or "OK",
            ))
        keep = [iid for iid in selection if self.tree.exists(iid)]
        if self.persisted and self.tree.exists(self.assembly.entity_id) and self.assembly.entity_id not in keep:
            keep = [self.assembly.entity_id]
        if keep:
            self._selecting = True
            self.tree.selection_set(keep)
            self.after_idle(lambda: setattr(self, "_selecting", False))

    def render_components(self) -> None:
        selection = set(self.component_tree.selection())
        self.component_tree.delete(*self.component_tree.get_children(""))
        for component in self.components:
            item = self.library.items.get(component.item_id)
            if item is None:
                values = (component.quantity, component.role, "(no longer in the catalog)", "", "", "", "", "",
                          component.notes)
            else:
                supplier = item.preferred_supplier()
                each = item.unit_price()
                values = (
                    component.quantity, component.role,
                    item.label() + ("" if item.is_active else " (DISCONTINUED)"), item.size_text(),
                    supplier.supplier_part if supplier else "", supplier.supplier if supplier else "", format_money(each),
                    format_money(each * component.quantity) if each is not None else "", component.notes,
                )
            self.component_tree.insert("", tk.END, iid=component.entity_id, values=values)
        keep = [iid for iid in selection if self.component_tree.exists(iid)]
        if keep:
            self.component_tree.selection_set(keep)
        self.render_totals()

    def render_totals(self) -> None:
        try:
            assembly = self.collect()
        except ValueError as error:
            self.totals.set(str(error))
            return
        cost, complete = assembly.cost(self.library.items)
        problems = assembly.problems(self.library.items)
        stick_out = assembly.stick_out()
        self.totals.set(
            f"Stick-out: {format_inches(stick_out) + chr(34) if stick_out is not None else '-'}"
            f"{' (override)' if assembly.stick_out_override_in is not None else ''}    "
            f"Cost: {format_money(cost)}{'' if complete else ' (some prices missing)'}    "
            f"Check: {'; '.join(problems) or 'OK'}"
        )

    # ----- components -----
    def _selected_components(self) -> list[Component]:
        selected = set(self.component_tree.selection())
        return [component for component in self.components if component.entity_id in selected]

    def add_component(self) -> None:
        component = ComponentDialog(self, self.library.items, None, self.library.custom_types).show(self)
        if component is not None:
            self.components.append(component)
            self.render_components()
            self.component_tree.selection_set(component.entity_id)

    def edit_component(self) -> None:
        selected = self._selected_components()
        if len(selected) != 1:
            messagebox.showinfo(_TITLE, "Select one component first.", parent=self)
            return
        updated = ComponentDialog(self, self.library.items, selected[0], self.library.custom_types).show(self)
        if updated is not None:
            self.components[self.components.index(selected[0])] = updated
            self.render_components()

    def remove_components(self) -> None:
        selected = self._selected_components()
        if selected:
            self.components = [component for component in self.components if component not in selected]
            self.render_components()

    def move_component(self, step: int) -> None:
        selected = self._selected_components()
        if not selected:
            return
        indexes = [self.components.index(component) for component in selected]
        if min(indexes) + step < 0 or max(indexes) + step >= len(self.components):
            return
        for index in sorted(indexes, reverse=step > 0):
            self.components.insert(index + step, self.components.pop(index))
        self.render_components()

    def open_in_catalog(self) -> None:
        selected = self._selected_components()
        if len(selected) == 1:
            self.library.show_item(selected[0].item_id)

    def component_menu(self) -> tk.Menu:
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Open in Catalog", command=self.open_in_catalog)
        menu.add_command(label="Edit...", command=self.edit_component)
        menu.add_command(label="Move Up", command=lambda: self.move_component(-1))
        menu.add_command(label="Move Down", command=lambda: self.move_component(1))
        menu.add_separator()
        menu.add_command(label="Remove", command=self.remove_components)
        return menu

    def _show_component_menu(self, event: tk.Event) -> None:
        row = self.component_tree.identify_row(event.y)
        if not row:
            return
        if row not in self.component_tree.selection():
            self.component_tree.selection_set(row)
        menu = self.component_menu()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ----- actions -----
    def new_assembly(self) -> None:
        if self.confirm_discard():
            machine = self.machine_filter.get()
            self.display(ToolAssembly(machine="" if machine == _ALL_MACHINES else machine), persisted=False)
            self.tree.selection_remove(*self.tree.selection())

    def duplicate(self) -> None:
        try:
            assembly = self.collect()
        except ValueError as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        duplicate = ToolAssembly(
            name=f"{assembly.name} (copy)", machine=assembly.machine, stick_out_in=assembly.stick_out(),
            notes=assembly.notes, components=[
                Component(item_id=c.item_id, quantity=c.quantity, role=c.role, notes=c.notes)
                for c in assembly.components
            ],
        )
        self.display(duplicate, persisted=False)
        self.saved = ""
        self.tree.selection_remove(*self.tree.selection())
        self.status.set("Copy - set the tool # and Save. It is not linked to Fusion.")

    def save(self) -> bool:
        try:
            assembly = self.collect()
            self.library.store.save_assembly(assembly)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return False
        self.library.reload()
        saved = next((a for a in self.library.assemblies if a.entity_id == assembly.entity_id), assembly)
        self.display(copy.deepcopy(saved), persisted=True)
        self.render_list()
        self.status.set("Saved.")
        return True

    def delete(self) -> None:
        if not self.persisted:
            self.display(ToolAssembly(), persisted=False)
            return
        if not messagebox.askyesno(_TITLE, f"Delete the tool assembly {self.assembly.label()}?", parent=self):
            return
        try:
            self.library.store.delete_assembly(self.assembly.entity_id)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        self.library.reload()
        self.display(ToolAssembly(), persisted=False)

    def assemblies_to_print(self) -> list[ToolAssembly]:
        """The selected saved assemblies (the editor's unsaved version for the one being edited)."""
        selected = list(self.tree.selection())
        if not selected:
            return [self.collect()] if self.components else []
        by_id = {assembly.entity_id: assembly for assembly in self.library.assemblies}
        current = self.collect() if self.assembly.entity_id in selected else None
        return [current if current is not None and iid == current.entity_id else by_id[iid]
                for iid in selected if iid in by_id]

    def build_sheets(self) -> None:
        try:
            assemblies = self.assemblies_to_print()
        except ValueError as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        if not assemblies:
            messagebox.showinfo(_TITLE, "Select one or more tool assemblies to print.", parent=self)
            return
        name = assemblies[0].label() if len(assemblies) == 1 else f"{len(assemblies)} assemblies"
        safe_name = re.sub(r'[<>:"/\\|?*]+', "-", name).strip()
        result = generated_destination(
            self, "Tool Build Sheet",
            lambda root: ensure_folder(root, f"{PRODUCTION_FOLDER}/TOOL BUILD SHEETS"),
            f"Tool Build Sheet {safe_name}.pdf", extension=".pdf", filetypes=[("PDF files", "*.pdf")],
        )
        if result is None:
            return
        target, managed = result
        if not confirm_generated_replacement(self, "Replace Tool Build Sheet", [target]):
            return
        try:
            path = write_build_sheets(assemblies, self.library.items, target,
                                      include_cost=self.include_cost.get())
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        complete_generated_files(
            self, "Tool Build Sheet Generated", [path], downloads_subfolder="Open ERP - Tool Build Sheets",
            erp_message=("ERP copy saved under Production / Tool Build Sheets." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{path}"),
            open_output=True,
        )


class ToolingLibraryFrame(ttk.Frame):
    def __init__(self, parent: tk.Misc, store=ToolingStore, supplier_store=None) -> None:
        super().__init__(parent, padding=12)
        self.store = store
        self.supplier_store = supplier_store
        self.items: dict[str, ToolItem] = {}
        self.assemblies: list[ToolAssembly] = []
        self.usage: dict[str, int] = {}
        self.machines: list[str] = []
        self.machine_records: list[Machine] = []
        self.custom_types: dict[str, bool] = {}
        self.stored_series: dict[str, list[str]] = {}
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(toolbar, text="Import Fusion Library...", command=self.import_fusion).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="Refresh", command=self.refresh).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(toolbar, text="Fusion 360 stays the master for tool geometry; prices and suppliers live here.",
                  style="Hint.TLabel").pack(side=tk.LEFT, padx=(12, 0))
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.load_data(show_errors=True)
        self.catalog = CatalogTab(self.notebook, self)
        self.assemblies_tab = AssembliesTab(self.notebook, self)
        self.churn_tab = ChurnProfilesTab(self.notebook, self)
        self.notebook.add(self.catalog, text="Tool Catalog")
        self.notebook.add(self.assemblies_tab, text="Tool Assemblies")
        self.notebook.add(self.churn_tab, text="Tooling Churn")
        self.render()
        self.bind("<Map>", self._refresh_machine_map, add="+")

    def _refresh_machine_map(self, event) -> None:
        if event.widget is self:
            self.assemblies_tab.refresh_machine_choices()

    def refresh_machine_names(self) -> None:
        self.machine_records = self.store.machine_records()
        self.machines = sorted((machine.name for machine in self.machine_records), key=str.casefold)
        names = {machine.entity_id: machine.name for machine in self.machine_records}
        for assembly in self.assemblies:
            if assembly.machine_id in names:
                assembly.machine = names[assembly.machine_id]

    def load_data(self, *, show_errors: bool = False) -> bool:
        try:
            self.items = self.store.items()
            self.assemblies = self.store.assemblies()
            self.usage = self.store.usage()
            self.refresh_machine_names()
            self.custom_types = self.store.custom_types()
            self.stored_series = self.store.stored_series()
        except _ERRORS as error:
            if show_errors:
                messagebox.showerror(_TITLE, str(error), parent=self)
            return False
        return True

    @property
    def item_types(self) -> tuple[str, ...]:
        return item_types(self.custom_types)

    def render(self) -> None:
        self.catalog.refresh_type_choices()
        self.catalog.render_list()
        self.assemblies_tab.render_list()
        self.assemblies_tab.render_components()

    def reload(self) -> None:
        self.load_data(show_errors=True)
        self.render()
        self.churn_tab.refresh_profiles()

    def refresh(self) -> None:
        self.reload()

    def has_unsaved_changes(self) -> bool:
        return (self.catalog.has_unsaved_changes() or self.assemblies_tab.has_unsaved_changes()
                or self.churn_tab.has_unsaved_changes())

    def confirm_discard(self) -> bool:
        return (self.catalog.confirm_discard() and self.assemblies_tab.confirm_discard()
                and self.churn_tab.confirm_discard())

    def show_item(self, item_id: str) -> None:
        self.notebook.select(self.catalog)
        self.catalog.select(item_id)

    def assemblies_using(self, item_id: str) -> list[ToolAssembly]:
        return [assembly for assembly in self.assemblies
                if any(component.item_id == item_id for component in assembly.components)]

    def show_assembly(self, assembly_id: str) -> bool:
        self.notebook.select(self.assemblies_tab)
        return self.assemblies_tab.select(assembly_id)

    def import_fusion(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="Import Fusion 360 Tool Library",
            filetypes=[("Fusion tool library", "*.tools *.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            dialog = ImportDialog(self, Path(path), self.machines, self.store)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        result = dialog.show(self)
        if result is None:
            return
        self.reload()
        messagebox.showinfo(_TITLE, f"Fusion library imported.\n\n{result.summary()}", parent=self)
