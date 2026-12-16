"""Shared churn-profile editor used by the library and Part Builder."""

from __future__ import annotations

import copy
import json
import tkinter as tk
from tkinter import messagebox, ttk
from qms_common.record_picker import RecordList
from qms_common.save_shortcut import SaveButton

from .churn import ChurnProfile, WearLine, checked_number, duration_minutes
from .editor_helpers import _ERRORS, _EditorTab, _dialog, _price, _run, _scrolled_tree
from .model import COMPONENT_TYPES, ToolItem
from .persistence import ToolingStore


class WearLineDialog:
    def __init__(self, parent: tk.Misc, items: dict[str, ToolItem], line: WearLine | None = None,
                 component_types: set[str] | frozenset[str] = frozenset()) -> None:
        self.result: WearLine | None = None
        self.line = copy.deepcopy(line) if line else WearLine()
        self.items = items
        self.excluded_types = ({*COMPONENT_TYPES, *component_types} - {"Insert"}) | {"Probe", ""}
        self.window = _dialog(parent, "Consumable Wear")
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text="Choose a cutter or insert (not the whole assembly)").pack(anchor=tk.W)
        self.listing = RecordList(body, [], (
            ("type", "Type", 130), ("description", "Consumable", 260),
            ("supplier", "Supplier", 160), ("price", "Unit price", 90),
        ), search_keys=("details",))
        self.listing.pack(fill=tk.BOTH, expand=True)
        self.tree = self.listing.tree
        self.tree.configure(height=7)
        self.search = self.listing.search_var
        self.suggestions = self.listing.enable_typeahead("description")
        self.tree.bind("<<TreeviewSelect>>", self.pick_item)
        self.vars = {name: tk.StringVar(self.window) for name in (
            "description", "price", "life", "usage", "fusion", "quantity", "edges", "notes",
        )}
        self.life_unit = tk.StringVar(self.window, value="Minutes")
        self.fusion_unit = tk.StringVar(self.window, value="Minutes")
        fields = ttk.Frame(body)
        fields.pack(fill=tk.X, pady=8)
        for row, (label, name) in enumerate((
            ("Description", "description"), ("Replacement price / piece", "price"),
            ("Estimated life / usable edge", "life"), ("Usage % of operation-type time", "usage"),
            ("Fusion tool time (optional)", "fusion"), ("Pieces replaced together", "quantity"),
            ("Usable edges per piece", "edges"), ("Notes", "notes"),
        )):
            ttk.Label(fields, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=3)
            ttk.Entry(fields, textvariable=self.vars[name], width=38).grid(row=row, column=1, sticky=tk.EW, pady=3)
        for row, unit in ((2, self.life_unit), (4, self.fusion_unit)):
            ttk.Combobox(fields, textvariable=unit, values=("Minutes", "Hours"), state="readonly", width=10).grid(
                row=row, column=2, padx=8,
            )
        ttk.Label(body, text="Solid cutters: 1 piece, 1 edge. Inserts: enter the usable edges and pieces changed together.",
                  wraplength=700, style="Hint.TLabel").pack(anchor=tk.W)
        self.source = tk.StringVar(self.window)
        ttk.Label(body, textvariable=self.source, style="Hint.TLabel").pack(anchor=tk.W, pady=4)
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="OK", command=self.accept).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT, padx=8)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self.window.bind("<Return>", lambda _event: self.accept())
        self.tree.bind("<Double-1>", lambda event: self.accept()
                       if self.tree.identify_region(event.x, event.y) in ("cell", "tree") else None)
        self.listing.search_entry.focus_set()
        values = {"description": self.line.description, "price": self.line.unit_cost, "life": self.line.life_minutes,
                  "usage": self.line.usage_percent, "fusion": self.line.fusion_minutes, "quantity": self.line.quantity,
                  "edges": self.line.usable_edges, "notes": self.line.notes}
        for name, value in values.items():
            self.vars[name].set("" if value is None else str(value))
        self.render_items()
        self.render_source()

    def render_items(self) -> None:
        records = []
        for item in self.items.values():
            if not item.is_active or item.item_type in self.excluded_types:
                continue
            haystack = " ".join((item.label(), item.size_text(),
                                 *(f"{s.supplier} {s.supplier_part}" for s in item.suppliers))).casefold()
            supplier = item.preferred_supplier()
            price = item.unit_price()
            records.append(dict(
                id=item.entity_id, type=item.item_type, description=item.label(),
                supplier=supplier.supplier if supplier else "",
                price=f"${price:.2f}" if price is not None else "No price", details=haystack,
            ))
        self.listing.records = records
        self.listing.refresh()

    def pick_item(self, _event: object = None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        if selection[0] == self.line.item_id:
            return
        item = self.items[selection[0]]
        snapshot = WearLine.from_item(item)
        self.line.item_id = snapshot.item_id
        self.line.supplier = snapshot.supplier
        self.line.supplier_part = snapshot.supplier_part
        self.vars["description"].set(snapshot.description)
        self.vars["price"].set("" if snapshot.unit_cost is None else str(snapshot.unit_cost))
        self.render_source()

    def render_source(self) -> None:
        self.source.set("Price snapshot from: " + (" / ".join(
            value for value in (self.line.supplier, self.line.supplier_part) if value
        ) or "manual estimate"))

    def build(self) -> WearLine:
        line = copy.deepcopy(self.line)
        line.description = self.vars["description"].get().strip()
        line.unit_cost = _price(self.vars["price"].get())
        line.life_minutes = duration_minutes(self.vars["life"].get(), self.life_unit.get())
        line.fusion_minutes = duration_minutes(self.vars["fusion"].get(), self.fusion_unit.get(), optional=True)
        try:
            line.usage_percent = float(self.vars["usage"].get())
            line.quantity = int(self.vars["quantity"].get())
            line.usable_edges = int(self.vars["edges"].get())
        except ValueError:
            raise ValueError("Usage must be a percentage; pieces and usable edges must be whole numbers.") from None
        line.notes = self.vars["notes"].get().strip()
        line.validate()
        return line

    def accept(self) -> None:
        try:
            self.result = self.build()
        except ValueError as error:
            messagebox.showerror("Consumable Wear", str(error), parent=self.window)
            return
        self.window.destroy()

    def show(self, parent: tk.Misc) -> WearLine | None:
        _run(self.window, parent)
        return self.result


class ChurnEditor(ttk.Frame):
    def __init__(
        self, parent: tk.Misc, profile: ChurnProfile, *, operation_minutes: float | None = None,
        store=ToolingStore,
    ) -> None:
        super().__init__(parent, padding=8)
        self.store = store
        self.operation_minutes = operation_minutes
        self.profile = copy.deepcopy(profile)
        self.name = tk.StringVar(self)
        self.op_type = tk.StringVar(self)
        self.total = tk.StringVar(self)
        self.total_unit = tk.StringVar(self, value="Minutes")
        self.notes = tk.StringVar(self)
        header = ttk.Frame(self)
        header.pack(fill=tk.X)
        ttk.Label(header, text="Profile / estimate name").grid(row=0, column=0, sticky=tk.W)
        ttk.Entry(header, textvariable=self.name, width=36).grid(row=0, column=1, padx=8, sticky=tk.W)
        ttk.Label(header, text="Operation type").grid(row=0, column=2, sticky=tk.W)
        self.op_combo = ttk.Combobox(header, textvariable=self.op_type, values=("Mill", "Turn"), width=18,
                                    state="normal" if operation_minutes is None else "disabled")
        self.op_combo.grid(row=0, column=3, padx=8)
        ttk.Label(header, text="Fusion total program time").grid(row=1, column=0, sticky=tk.W, pady=4)
        ttk.Entry(header, textvariable=self.total, width=14).grid(row=1, column=1, sticky=tk.W, padx=8)
        ttk.Combobox(header, textvariable=self.total_unit, values=("Minutes", "Hours"), state="readonly",
                     width=10).grid(row=1, column=2)
        ttk.Button(header, text="Calculate % from Fusion Times", command=self.calculate).grid(row=1, column=3, padx=8)
        ttk.Label(header, text="Notes").grid(row=2, column=0, sticky=tk.W)
        ttk.Entry(header, textvariable=self.notes, width=90).grid(row=2, column=1, columnspan=3, sticky=tk.EW, padx=8)
        timing = ("Profile percentages only; Part Builder supplies the actual time when this is applied."
                  if operation_minutes is None else
                  f"Part Builder {profile.op_type} time: {operation_minutes:g} min/part (all matching steps combined).")
        ttk.Label(self, text=timing, style="Hint.TLabel").pack(anchor=tk.W, pady=8)
        ttk.Label(self, text="Fusion times establish proportions only. Edit Usage % to apply your judgment.",
                  style="Hint.TLabel").pack(anchor=tk.W, pady=(0, 6))
        buttons = ttk.Frame(self)
        buttons.pack(fill=tk.X, pady=(0, 6))
        for text, command in (("Add Consumable...", self.add), ("Edit...", self.edit), ("Remove", self.remove),
                              ("Update Prices from Catalog", self.update_prices)):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        self.tree = _scrolled_tree(self, (
            ("description", "Consumable", 220), ("source", "Supplier / part #", 180),
            ("price", "$/piece", 75), ("quantity", "Pieces", 55), ("edges", "Edges", 55),
            ("life", "Life/edge min", 95), ("fusion", "Fusion min", 85), ("percent", "Usage %", 85),
            ("minutes", "Use min/part", 100), ("life_used", "Life used %", 95), ("cost", "$/part", 90),
        ), height=9, selectmode="browse")
        self.tree.bind("<Double-1>", lambda _event: self.edit())
        self.summary = tk.StringVar(self)
        ttk.Label(self, textvariable=self.summary, wraplength=1100).pack(anchor=tk.W, pady=8)
        for variable in (self.total, self.total_unit):
            variable.trace_add("write", lambda *_args: self.render())
        self.display(profile)

    def display(self, profile: ChurnProfile) -> None:
        self.profile = copy.deepcopy(profile)
        self.name.set(profile.name)
        self.op_type.set(profile.op_type)
        self.total_unit.set("Minutes")
        self.total.set("" if profile.fusion_total_minutes is None else f"{profile.fusion_total_minutes:g}")
        self.notes.set(profile.notes)
        self.render()

    def form_state(self) -> dict:
        return {"profile": self.profile.to_dict(), "name": self.name.get(), "op_type": self.op_type.get(),
                "total": self.total.get(), "total_unit": self.total_unit.get(), "notes": self.notes.get()}

    def restore_state(self, state: dict) -> None:
        self.display(ChurnProfile.from_dict(state["profile"]))
        for name in ("name", "op_type", "total", "total_unit", "notes"):
            getattr(self, name).set(state[name])
        self.render()

    def collect(self) -> ChurnProfile:
        profile = copy.deepcopy(self.profile)
        profile.name = self.name.get().strip()
        profile.op_type = self.op_type.get().strip()
        profile.fusion_total_minutes = duration_minutes(self.total.get(), self.total_unit.get(), optional=True)
        profile.notes = self.notes.get().strip()
        return profile

    def render(self) -> None:
        if not hasattr(self, "tree"):
            return
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        try:
            profile = self.collect()
            profile.validate()
        except ValueError as error:
            self.summary.set(str(error))
            profile = self.profile
        else:
            percent = profile.assigned_percent()
            summary = f"Assigned: {percent:.2f}%    Non-cutting / unassigned: {max(0, 100 - percent):.2f}%"
            if self.operation_minutes is not None:
                summary += f"    Tooling churn: ${profile.cost(self.operation_minutes):.4f}/part (no extra markup)"
                if self.operation_minutes == 0 and profile.lines:
                    summary += "    No matching timed steps; this breakdown currently contributes $0."
            self.summary.set(summary)
        for line in profile.lines:
            manual = (profile.fusion_total_minutes and line.fusion_minutes is not None
                      and abs(line.usage_percent - line.fusion_minutes / profile.fusion_total_minutes * 100) > 1e-6)
            try:
                line.validate()
                cost = f"${line.cost(self.operation_minutes):.4f}" if self.operation_minutes is not None else "-"
                life_used = f"{line.life_fraction(self.operation_minutes) * 100:.3f}" if (
                    self.operation_minutes is not None) else "-"
            except ValueError:
                cost, life_used = "Incomplete", "-"
            self.tree.insert("", tk.END, iid=line.entity_id, values=(
                line.description, " / ".join(value for value in (line.supplier, line.supplier_part) if value),
                f"${line.unit_cost:.2f}" if line.unit_cost is not None else "Missing", line.quantity, line.usable_edges,
                f"{line.life_minutes:g}" if line.life_minutes is not None else "Missing",
                f"{line.fusion_minutes:g}" if line.fusion_minutes is not None else "",
                f"{line.usage_percent:.2f}" + (" *" if manual else ""),
                f"{line.tool_minutes(self.operation_minutes):.3f}" if self.operation_minutes is not None else "-",
                life_used, cost,
            ))
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])

    def selected(self) -> WearLine | None:
        selection = self.tree.selection()
        return next((line for line in self.profile.lines if selection and line.entity_id == selection[0]), None)

    def add(self) -> None:
        try:
            line = WearLineDialog(self, self.store.items(),
                                  component_types=self.store.component_types()).show(self)
        except _ERRORS as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self)
            return
        if line is not None:
            self.profile.lines.append(line)
            self.render()

    def edit(self) -> None:
        line = self.selected()
        if line is None:
            messagebox.showinfo("Tooling Churn", "Select a consumable first.", parent=self)
            return
        try:
            updated = WearLineDialog(self, self.store.items(), line,
                                     component_types=self.store.component_types()).show(self)
        except _ERRORS as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self)
            return
        if updated is not None:
            self.profile.lines[self.profile.lines.index(line)] = updated
            self.render()

    def remove(self) -> None:
        line = self.selected()
        if line is not None:
            self.profile.lines.remove(line)
            self.render()

    def calculate(self) -> None:
        if not messagebox.askyesno("Calculate Usage %",
                                  "Replace usage percentages for tools with Fusion times? "
                                  "Tools without Fusion times keep their current percentages.", parent=self):
            return
        try:
            profile = self.collect()
            profile.calculate_percentages()
        except ValueError as error:
            messagebox.showerror("Calculate Usage %", str(error), parent=self)
            return
        self.profile.lines = profile.lines
        self.render()

    def update_prices(self) -> None:
        if not messagebox.askyesno("Update Prices",
                                  "Replace all replacement-price snapshots using current catalog unit prices?",
                                  parent=self):
            return
        try:
            items = self.store.items()
            updates = []
            for line in self.profile.lines:
                item = items.get(line.item_id)
                if item is None or item.unit_price() is None:
                    raise ValueError(f"{line.description}: no catalog item or price; edit this estimate manually.")
                price = item.unit_price()
                assert price is not None
                checked_number(price, "Catalog price")
                updates.append((line, WearLine.from_item(item)))
            for line, snapshot in updates:
                line.unit_cost, line.supplier, line.supplier_part = (
                    snapshot.unit_cost, snapshot.supplier, snapshot.supplier_part,
                )
        except _ERRORS as error:
            messagebox.showerror("Update Prices", str(error), parent=self)
            return
        self.render()


class ChurnProfilesTab(_EditorTab):
    session_key = "tooling_library.churn"
    noun = "tooling-churn profile"

    def __init__(self, parent: tk.Misc, library) -> None:
        super().__init__(parent, library)
        self.profiles: list[ChurnProfile] = []
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(toolbar, text="Reusable wear estimates by operation type; Part Builder copies them.",
                  style="Hint.TLabel").pack(side=tk.LEFT)
        for text, command in (("New Profile", self.new), ("Save", self.save),
                              ("Duplicate", self.duplicate), ("Delete", self.delete)):
            button = SaveButton if text == "Save" else ttk.Button
            button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=8)
        self.tree = _scrolled_tree(self, (
            ("name", "Profile", 300), ("type", "Operation type", 140), ("tools", "Consumables", 100),
            ("percent", "Assigned %", 100),
        ), height=4, selectmode="browse")
        self.editor = ChurnEditor(self, ChurnProfile(), store=library.store)
        self.editor.pack(fill=tk.BOTH, expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._list_selected(
            self.tree, self.editor.profile.entity_id, self.load_profile,
        ))
        self.saved = self.form_state()
        self.refresh_profiles()

    def form_state(self) -> str:
        return json.dumps(self.editor.form_state(), sort_keys=True)

    def refresh_profiles(self) -> None:
        try:
            self.profiles = self.library.store.profiles()
        except _ERRORS as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self)
            return
        self.tree.delete(*self.tree.get_children())
        for profile in self.profiles:
            self.tree.insert("", tk.END, iid=profile.entity_id, values=(
                profile.name, profile.op_type, len(profile.lines), f"{profile.assigned_percent():.2f}",
            ))

    def load_profile(self, entity_id: str) -> None:
        profile = next((profile for profile in self.profiles if profile.entity_id == entity_id), None)
        if profile is not None:
            self.editor.display(profile)
            self.persisted = True
            self.saved = self.form_state()

    def new(self) -> None:
        if self.confirm_discard():
            self.editor.display(ChurnProfile())
            self.persisted = False
            self.saved = self.form_state()
            self.tree.selection_remove(*self.tree.selection())

    def save(self) -> bool:
        try:
            profile = self.editor.collect()
            self.library.store.save_profile(profile)
        except _ERRORS as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self)
            return False
        self.editor.display(profile)
        self.persisted = True
        self.saved = self.form_state()
        self.refresh_profiles()
        return True

    def duplicate(self) -> None:
        from .model import new_id

        try:
            profile = self.editor.collect()
        except ValueError as error:
            messagebox.showerror("Tooling Churn", str(error), parent=self)
            return
        profile.entity_id = new_id()
        profile.name += " (copy)"
        for line in profile.lines:
            line.entity_id = new_id()
        self.editor.display(profile)
        self.persisted = False
        self.saved = ""
        self.tree.selection_remove(*self.tree.selection())

    def delete(self) -> None:
        if self.persisted and messagebox.askyesno("Delete Profile",
                                                 "Delete this profile? Saved part copies will be kept.", parent=self):
            try:
                self.library.store.delete_profile(self.editor.profile.entity_id)
            except _ERRORS as error:
                messagebox.showerror("Tooling Churn", str(error), parent=self)
                return
            self.editor.display(ChurnProfile())
            self.persisted = False
            self.saved = self.form_state()
            self.refresh_profiles()

    def session_title(self) -> str:
        return f"Tooling churn - {self.editor.name.get().strip() or 'new profile'}"

    def session_draft(self) -> dict:
        return {"state": self.editor.form_state(), "persisted": self.persisted}

    def session_restore(self, draft: dict) -> None:
        self.editor.restore_state(draft["state"])
        self.persisted = bool(draft.get("persisted"))
        self.saved = ""
