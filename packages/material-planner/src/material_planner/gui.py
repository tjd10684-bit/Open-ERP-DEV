"""Material Planner screen: order the parts by hand, assign materials, total the bars to buy."""

from __future__ import annotations

import dataclasses
import json
import re
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable, Protocol

from material_certificates.persistence import Certificate, CertificateStore
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from qms_common.database import DatabaseError
from qms_common.document_store import PRODUCTION_FOLDER, DocumentStoreError, ensure_folder
from qms_common.generated_files import (
    complete_generated_files, confirm_generated_replacement, generated_destination,
)
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.record_picker import RecordPicker
from qms_common.unsaved_changes import confirm_unsaved_changes

from .model import (
    UNASSIGNED, MaterialPlan, PlanLine, format_inches, material_colors, material_totals, normalize_material,
    plan_from_dict, plan_to_dict,
)
from .persistence import (
    MaterialPlanStore, check_order_can_be_added, lines_from_purchase_order, part_builder_stock,
    refresh_from_part_builder,
)
from .report import write_plan_pdf

_ERRORS = (DatabaseError, DocumentStoreError, OSError, ValueError)
_TITLE = "Material Planner"
OpenPart = Callable[[str, str, str, str], None]


class MaterialPlanStoreLike(Protocol):
    def list_summaries(self) -> list[dict[str, object]]: ...
    def load(self, entity_id: str) -> MaterialPlan: ...
    def save(self, plan: MaterialPlan) -> None: ...
    def delete(self, entity_id: str) -> None: ...
    def remembered_material(self, part_number: str, revision: str) -> str: ...
    def material_suggestions(self) -> list[str]: ...


class PurchaseOrderStoreLike(Protocol):
    def list_summaries(
        self, exclude_fully_closed: bool = False, exclude_blankets: bool = False,
    ) -> list[dict[str, object]]: ...
    def load(self, entity_id: str) -> object | None: ...
    def closed_line_ids(self) -> set[str]: ...
    def action_history(self, order_id: str) -> list[object]: ...


class PartBuildStoreLike(Protocol):
    def find_id(self, customer: str, part_number: str, revision: str) -> str | None: ...
    def load(self, entity_id: str) -> PartBuild | None: ...


class CertificateStoreLike(Protocol):
    def list_records(self, *, available_only: bool = False) -> list[Certificate]: ...


def _scrolled_tree(parent: tk.Misc, columns: tuple[tuple[str, str, int], ...], *, height: int) -> ttk.Treeview:
    frame = ttk.Frame(parent)
    frame.pack(fill=tk.BOTH, expand=True)
    tree = ttk.Treeview(frame, columns=[name for name, _label, _width in columns], show="headings",
                        height=height, selectmode="extended")
    for name, label, width in columns:
        tree.heading(name, text=label)
        tree.column(name, width=width, minwidth=40, stretch=False)
    vertical = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
    horizontal = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, command=tree.xview)
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    tree.grid(row=0, column=0, sticky=tk.NSEW)
    vertical.grid(row=0, column=1, sticky=tk.NS)
    horizontal.grid(row=1, column=0, sticky=tk.EW)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    return tree


def _number(text: str, label: str) -> float:
    try:
        return float(text.strip() or 0)
    except ValueError:
        raise ValueError(f"{label} must be a number of inches.") from None


def _quantity(text: str) -> int:
    try:
        return int(text.strip())
    except ValueError:
        raise ValueError("Quantity must be a whole number greater than zero.") from None


def ask_material(parent: tk.Misc, initial: str, suggestions: list[str]) -> str | None:
    """The material to assign (blank clears it), or ``None`` if cancelled."""
    window = tk.Toplevel(parent)
    window.title("Set Material")
    window.transient(parent.winfo_toplevel())
    body = ttk.Frame(window, padding=12)
    body.pack(fill=tk.BOTH, expand=True)
    ttk.Label(body, text="Material for the selected parts (e.g. 3/4 x 1 6061 flat bar):").pack(anchor=tk.W)
    value = tk.StringVar(window, value=initial)
    box = ttk.Combobox(body, textvariable=value, values=suggestions, width=50)
    box.pack(fill=tk.X, pady=(4, 4))
    ttk.Label(
        body, text="Type a new material or pick one used before. Leave blank to clear it.", style="Hint.TLabel"
    ).pack(anchor=tk.W)
    result: list[str] = []

    def accept() -> None:
        result.append(" ".join(value.get().split()))
        window.destroy()

    buttons = ttk.Frame(body)
    buttons.pack(fill=tk.X, pady=(10, 0))
    ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="OK", command=accept).pack(side=tk.RIGHT, padx=(0, 8))
    window.bind("<Return>", lambda _event: accept())
    window.bind("<Escape>", lambda _event: window.destroy())
    center_window(window, parent)
    window.grab_set()
    box.focus_set()
    parent.wait_window(window)
    return result[0] if result else None


def parse_bar_length(text: str) -> float:
    """Inches from ``144``, ``144 in``, ``12 ft`` or ``12'``."""
    cleaned = text.strip().casefold().replace('"', "")
    match = re.fullmatch(r"([0-9]*\.?[0-9]+)\s*(ft|feet|foot|'|in|inch|inches)?", cleaned)
    if match is None:
        raise ValueError("Enter the bar length in inches (e.g. 144) or feet (e.g. 12 ft).")
    value = float(match.group(1)) * (12 if match.group(2) in ("ft", "feet", "foot", "'") else 1)
    if value <= 0:
        raise ValueError("The bar length must be greater than zero.")
    return value


def ask_bar_length(parent: tk.Misc, materials: list[str], initial: str) -> float | None:
    """The purchase bar length in inches, or ``None`` if cancelled."""
    window = tk.Toplevel(parent)
    window.title("Set Bar Length")
    window.transient(parent.winfo_toplevel())
    body = ttk.Frame(window, padding=12)
    body.pack(fill=tk.BOTH, expand=True)
    ttk.Label(body, text="Purchase bar length for:\n" + "\n".join(materials), justify=tk.LEFT).pack(anchor=tk.W)
    value = tk.StringVar(window, value=initial)
    entry = ttk.Entry(body, textvariable=value, width=20)
    entry.pack(anchor=tk.W, pady=(6, 4))
    ttk.Label(
        body, text="Inches (144) or feet (12 ft). Saved with this plan only; Part Builder is not changed.",
        style="Hint.TLabel",
    ).pack(anchor=tk.W)
    result: list[float] = []

    def accept() -> None:
        try:
            result.append(parse_bar_length(value.get()))
        except ValueError as error:
            messagebox.showerror("Set Bar Length", str(error), parent=window)
            return
        window.destroy()

    buttons = ttk.Frame(body)
    buttons.pack(fill=tk.X, pady=(10, 0))
    ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="OK", command=accept).pack(side=tk.RIGHT, padx=(0, 8))
    window.bind("<Return>", lambda _event: accept())
    window.bind("<Escape>", lambda _event: window.destroy())
    center_window(window, parent)
    window.grab_set()
    entry.focus_set()
    entry.select_range(0, tk.END)
    parent.wait_window(window)
    return result[0] if result else None


class LineDialog:
    """Add or edit one part line; ``result`` is the new line, or ``None`` if cancelled."""

    _FIELDS = (
        ("customer", "Customer"), ("part_number", "Part #"), ("revision", "Revision"),
        ("quantity", "Quantity"), ("max_cut_in", "Max cut (in)"), ("bar_length_in", "Bar length (in)"),
        ("material", "Material"),
    )

    def __init__(
        self, parent: tk.Misc, line: PlanLine | None, suggestions: list[str], *,
        plan_store: MaterialPlanStoreLike = MaterialPlanStore,
        part_build_store: PartBuildStoreLike = PartBuildStore,
    ) -> None:
        self.original = line
        self.plan_store = plan_store
        self.part_build_store = part_build_store
        self.result: PlanLine | None = None
        self.part_build_id = line.part_build_id if line else ""
        self.stock_description = line.stock_description if line else ""
        self.stock_note = line.stock_note if line else ""
        self.window = window = tk.Toplevel(parent)
        window.title("Edit Line" if line else "Add Line")
        window.transient(parent.winfo_toplevel())
        form = ttk.Frame(window, padding=12)
        form.pack(fill=tk.BOTH, expand=True)
        form.columnconfigure(1, weight=1)
        self.variables = {name: tk.StringVar(window) for name, _label in self._FIELDS}
        for row, (name, label) in enumerate(self._FIELDS):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=3)
            if name == "material":
                widget = ttk.Combobox(form, textvariable=self.variables[name], values=suggestions, width=40)
            else:
                widget = ttk.Entry(form, textvariable=self.variables[name], width=40)
            widget.grid(row=row, column=1, sticky=tk.EW, pady=3)
        if line:
            for name, _label in self._FIELDS:
                value = getattr(line, name)
                self.variables[name].set(format_inches(value) if isinstance(value, float) else str(value))
        else:
            self.variables["quantity"].set("1")
        ttk.Button(form, text="Fill from Part Builder", command=self.fill_from_part_builder).grid(
            row=len(self._FIELDS), column=1, sticky=tk.W, pady=(6, 0)
        )
        self.note = tk.StringVar(window, value=line.note if line else "")
        self.stock = tk.StringVar(window, value=self._stock_text())
        ttk.Label(form, textvariable=self.stock, wraplength=380).grid(
            row=len(self._FIELDS) + 1, column=0, columnspan=2, sticky=tk.W, pady=(6, 0)
        )
        ttk.Label(form, textvariable=self.note, style="Hint.TLabel", wraplength=380).grid(
            row=len(self._FIELDS) + 2, column=0, columnspan=2, sticky=tk.W, pady=(6, 0)
        )
        buttons = ttk.Frame(form)
        buttons.grid(row=len(self._FIELDS) + 3, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="OK", command=self.accept).pack(side=tk.RIGHT, padx=(0, 8))
        window.bind("<Return>", lambda _event: self.accept())
        window.bind("<Escape>", lambda _event: window.destroy())

    def show(self, parent: tk.Misc) -> PlanLine | None:
        center_window(self.window, parent)
        self.window.grab_set()
        parent.wait_window(self.window)
        return self.result

    def _stock_text(self) -> str:
        parts = [text for text in (self.stock_description, self.stock_note) if text]
        return "Part Builder stock: " + " | ".join(parts) if parts else ""

    def fill_from_part_builder(self) -> None:
        values = {name: variable.get().strip() for name, variable in self.variables.items()}
        try:
            stock = part_builder_stock(
                values["customer"], values["part_number"], values["revision"],
                part_build_store=self.part_build_store,
            )
            material = "" if values["material"] else self.plan_store.remembered_material(
                values["part_number"], values["revision"]
            )
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self.window)
            return
        if stock.part_build_id and stock.max_cut_in > 0:
            self.variables["max_cut_in"].set(format_inches(stock.max_cut_in))
        if stock.part_build_id and stock.bar_length_in > 0:
            self.variables["bar_length_in"].set(format_inches(stock.bar_length_in))
        if material:
            self.variables["material"].set(material)
        self.part_build_id = stock.part_build_id
        self.stock_description, self.stock_note = stock.stock_description, stock.stock_note
        self.stock.set(self._stock_text())
        self.note.set(stock.note or "Filled from Part Builder.")

    def build_line(self) -> PlanLine:
        values = {name: variable.get().strip() for name, variable in self.variables.items()}
        if not values["part_number"]:
            raise ValueError("Enter a part number.")
        fields = {
            "customer": values["customer"], "part_number": values["part_number"], "revision": values["revision"],
            "quantity": _quantity(values["quantity"]),
            "max_cut_in": _number(values["max_cut_in"], "Max cut"),
            "bar_length_in": _number(values["bar_length_in"], "Bar length"),
            "material": " ".join(values["material"].split()),
            "part_build_id": self.part_build_id,
            "stock_description": self.stock_description,
            "stock_note": self.stock_note,
            "note": self.note.get() if self.note.get() != "Filled from Part Builder." else "",
        }
        if self.original is None:
            return PlanLine(**fields)
        return dataclasses.replace(self.original, **fields)

    def accept(self) -> None:
        try:
            self.result = self.build_line()
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self.window)
            return
        self.window.destroy()


class MaterialPlannerFrame(ttk.Frame):
    session_key = "material_planner.plan"

    def __init__(
        self, parent: tk.Misc, on_open_part: OpenPart | None = None, *,
        store: MaterialPlanStoreLike = MaterialPlanStore,
        purchase_order_store: PurchaseOrderStoreLike = PurchaseOrderStore,
        part_build_store: PartBuildStoreLike = PartBuildStore,
        certificate_store: CertificateStoreLike = CertificateStore,
        line_loader: Callable[[str], list[PlanLine]] | None = None,
    ) -> None:
        super().__init__(parent, padding=12)
        self.store = store
        self.purchase_order_store = purchase_order_store
        self.part_build_store = part_build_store
        self.certificate_store = certificate_store
        self.line_loader = line_loader or (
            lambda order_id: lines_from_purchase_order(
                order_id, purchase_order_store=self.purchase_order_store,
                part_build_store=self.part_build_store, plan_store=self.store,
            )
        )
        self.plan = MaterialPlan()
        self.persisted = False
        self.certificate_numbers: dict[str, str] = {}
        self._on_open_part = on_open_part

        plans = ttk.LabelFrame(self, text="Saved Plans", padding=8)
        plans.pack(fill=tk.X)
        toolbar = ttk.Frame(plans)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        for text, command in (
            ("New Plan", self.new_plan), ("Save", self.save), ("Delete Plan", self.delete_plan),
            ("Cut Sheet PDF...", self.cut_sheet_pdf), ("Refresh", self.refresh_plans),
        ):
            button = SaveButton if text == "Save" else ttk.Button
            button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        self.plans_tree = _scrolled_tree(plans, (
            ("name", "Plan", 220), ("sources", "Sources", 360), ("line_count", "Lines", 60),
            ("quantity", "Parts", 70), ("updated_at", "Updated", 170),
        ), height=4)
        self.plans_tree.configure(selectmode="browse")
        self.plans_tree.bind("<<TreeviewSelect>>", self.open_selected_plan)

        header = ttk.Frame(self)
        header.pack(fill=tk.X, pady=(10, 0))
        header.columnconfigure(1, weight=1)
        self.name = tk.StringVar(self)
        self.notes = tk.StringVar(self)
        for row, (label, variable) in enumerate((("Plan name", self.name), ("Notes", self.notes))):
            ttk.Label(header, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=2)
            ttk.Entry(header, textvariable=variable).grid(row=row, column=1, sticky=tk.EW, pady=2)

        parts = ttk.LabelFrame(
            self, text="Parts - move lines that share a bar next to each other (use the Stock Note), "
                       "select them and Set Material",
            padding=8,
        )
        parts.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        toolbar = ttk.Frame(parts)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        for text, command in (
            ("Add from PO...", self.add_from_po), ("Add Line...", self.add_line), ("Edit Line...", self.edit_line),
            ("Remove Lines", self.remove_lines), ("Move Up", lambda: self.move_selected(-1)),
            ("Move Down", lambda: self.move_selected(1)), ("Set Material...", self.set_material),
            ("Choose Cert...", self.choose_cert), ("Clear Cert", self.clear_cert),
        ):
            ttk.Button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        self.lines_tree = _scrolled_tree(parts, (
            ("part_number", "Part #", 120), ("revision", "Rev", 50), ("quantity", "Qty", 60),
            ("max_cut_in", "Max cut (in)", 85), ("stock_note", "Stock note (Part Builder)", 260),
            ("material", "Material", 200), ("bar_length_in", "Bar (in)", 65),
            ("stock_description", "Purchase stock (Part Builder)", 240), ("cert", "Cert", 110),
            ("source", "Source", 150), ("check", "Check", 330),
        ), height=12)
        self.lines_tree.bind("<Double-1>", lambda _event: self.edit_line())
        self.lines_tree.bind("<Alt-Up>", lambda _event: self.move_selected(-1) or "break")
        self.lines_tree.bind("<Alt-Down>", lambda _event: self.move_selected(1) or "break")
        self.lines_tree.bind("<Button-3>", self._show_line_menu)

        summary = ttk.LabelFrame(self, text="Material to Order", padding=8)
        summary.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        toolbar = ttk.Frame(summary)
        toolbar.pack(fill=tk.X, pady=(0, 6))
        for text, command in (
            ("Set Bar Length...", self.set_bar_length),
            ("Use Part Builder Bar Length", self.clear_bar_length),
        ):
            ttk.Button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(toolbar, text="Override the purchase bar length per material, e.g. a supplier's bulk bar.",
                  style="Hint.TLabel").pack(side=tk.LEFT)
        self.summary_tree = _scrolled_tree(summary, (
            ("material", "Material", 330), ("bar_length_in", "Bar (in)", 65), ("bars", "Bars", 55),
            ("bar_ft", "Bar ft", 70), ("total_ft", "Total ft", 70), ("quantity", "Parts", 60),
            ("max_cuts", "Max cuts (in)", 110), ("drop_in", "Drop (in)", 75), ("check", "Check", 330),
        ), height=6)
        self.summary_tree.bind("<Button-3>", self._show_summary_menu)
        self.summary_tree.bind("<Double-1>", lambda _event: self.set_bar_length())

        self.status = tk.StringVar(self)
        ttk.Label(self, textvariable=self.status, style="Hint.TLabel", wraplength=1000).pack(
            anchor=tk.W, pady=(8, 0)
        )
        self.refresh_plans()
        self.display(MaterialPlan(), persisted=False)
        # Coming back from Part Builder (or any other screen) picks up its saved changes.
        self.bind("<Map>", self._on_shown, add="+")

    def _on_shown(self, event: tk.Event) -> None:
        if event.widget is self:
            self.after_idle(self.refresh_lines_from_part_builder)

    # ----- state -----
    def collect(self) -> MaterialPlan:
        self.plan.name = self.name.get().strip()
        self.plan.notes = self.notes.get().strip()
        return self.plan

    def snapshot(self) -> str:
        return json.dumps(plan_to_dict(self.collect()), sort_keys=True)

    def has_unsaved_changes(self) -> bool:
        return self.snapshot() != self.saved

    def confirm_discard(self) -> bool:
        if not self.has_unsaved_changes():
            return True
        return confirm_unsaved_changes(
            self, _TITLE, "material plan", self.save, lambda: not self.has_unsaved_changes()
        )

    def display(self, plan: MaterialPlan, *, persisted: bool) -> None:
        self.plan = plan
        self.persisted = persisted
        self.name.set(plan.name)
        self.notes.set(plan.notes)
        self.render()
        self.saved = self.snapshot()
        self.status.set(
            f"Plan saved with {len(plan.lines)} line(s)." if persisted
            else "New plan: add parts from a blanket or release PO, then assign materials."
        )

    # ----- session timeout (qms_common.session.SessionParticipant) -----
    def session_title(self) -> str:
        return f"Material plan - {self.name.get().strip() or 'new plan'}"

    def session_save(self) -> None:
        self.save()

    def session_draft(self) -> dict:
        return {"plan": plan_to_dict(self.collect()), "persisted": self.persisted}

    def session_restore(self, draft: dict) -> None:
        self.display(plan_from_dict(draft.get("plan", {})), persisted=bool(draft.get("persisted")))
        self.saved = ""
        self.status.set("Recovered draft - check it, then Save.")

    # ----- saved plans -----
    def refresh_plans(self) -> None:
        try:
            summaries = self.store.list_summaries()
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        self.plans_tree.delete(*self.plans_tree.get_children(""))
        for summary in summaries:
            self.plans_tree.insert("", tk.END, iid=summary["id"], values=(
                summary["name"], summary["sources"], summary["line_count"], summary["quantity"],
                str(summary["updated_at"])[:19].replace("T", " "),
            ))
        if self.persisted and self.plans_tree.exists(self.plan.entity_id):
            self.plans_tree.selection_set(self.plan.entity_id)

    def open_selected_plan(self, _event: object = None) -> None:
        selected = self.plans_tree.selection()
        if not selected or selected[0] == self.plan.entity_id:
            return
        if not self.confirm_discard():
            self._reselect_current_plan()
            return
        try:
            self.display(self.store.load(selected[0]), persisted=True)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)

    def _reselect_current_plan(self) -> None:
        if self.persisted and self.plans_tree.exists(self.plan.entity_id):
            self.plans_tree.selection_set(self.plan.entity_id)
        else:
            self.plans_tree.selection_remove(*self.plans_tree.selection())

    def new_plan(self) -> None:
        if self.confirm_discard():
            self.plans_tree.selection_remove(*self.plans_tree.selection())
            self.display(MaterialPlan(), persisted=False)

    def has_unsaved_plan_named(self, name: str) -> bool:
        """True while unsaved on-screen work is for the saved or new plan called ``name``."""
        if not self.has_unsaved_changes():
            return False
        name = " ".join(name.split()).casefold()
        if " ".join(self.name.get().split()).casefold() == name:
            return True
        if not self.persisted:
            return False
        saved = next((row for row in self.store.list_summaries() if row["id"] == self.plan.entity_id), None)
        return saved is not None and " ".join(str(saved["name"]).split()).casefold() == name

    def show_saved_plan(self, plan_id: str) -> bool:
        """Show a plan saved outside this screen; unsaved on-screen work is never replaced."""
        if self.has_unsaved_changes():
            self.refresh_plans()
            return False
        self.display(self.store.load(plan_id), persisted=True)
        self.refresh_plans()
        return True

    def save(self) -> bool:
        plan = self.collect()
        try:
            self.store.save(plan)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return False
        self.persisted = True
        self.saved = self.snapshot()
        self.refresh_plans()
        self.status.set(f"Saved {plan.name} with {len(plan.lines)} line(s). Assigned materials are remembered per part.")
        return True

    def delete_plan(self) -> None:
        if not self.persisted:
            messagebox.showinfo(_TITLE, "This plan has not been saved, so there is nothing to delete.", parent=self)
            return
        if not messagebox.askyesno(
            _TITLE, f"Delete the saved plan {self.plan.name!r}? Remembered part materials are kept.", parent=self
        ):
            return
        try:
            self.store.delete(self.plan.entity_id)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        self.display(MaterialPlan(), persisted=False)
        self.refresh_plans()

    # ----- lines -----
    def material_colors(self) -> dict[str, str]:
        return material_colors(self.plan.lines)

    def _color_tag(self, tree: ttk.Treeview, color: str) -> str:
        tag = f"color{color}"
        tree.tag_configure(tag, background=color, foreground="#000000")
        return tag

    def render(self) -> None:
        selected = set(self.lines_tree.selection())
        self._load_certificate_numbers()
        colors = self.material_colors()
        tree = self.lines_tree
        tree.delete(*tree.get_children(""))
        for line in self.plan.lines:
            color = colors.get(normalize_material(line.material))
            tree.insert("", tk.END, iid=line.entity_id, values=(
                line.part_number, line.revision, line.quantity, format_inches(line.max_cut_in),
                line.stock_note, line.material or "-", format_inches(line.bar_length_in),
                line.stock_description, self.certificate_label(line.certificate_id), line.source,
                "; ".join([*line.problems(), *([line.note] if line.note else [])]),
            ), tags=(self._color_tag(tree, color),) if color else ())
        keep = [iid for iid in selected if tree.exists(iid)]
        if keep:
            tree.selection_set(keep)
        summary = self.summary_tree
        selected_rows = set(summary.selection())
        summary.delete(*summary.get_children(""))
        self.summary_rows: dict[str, str] = {}
        for index, total in enumerate(material_totals(self.plan.lines, self.plan.bar_overrides)):
            bars, bar_feet, drop = total.bars, total.bar_feet, total.drop_in
            key = normalize_material(total.material) if total.assigned else ""
            color = colors.get(key) if total.assigned else None
            bar = format_inches(total.bar_length_in) if total.bar_length_in else "-"
            check = "; ".join(total.problems()) or "OK"
            if total.overridden:
                bar += " (override)"
                original = ", ".join(format_inches(length) for length in total.part_builder_lengths) or "none"
                check = f"{check} - bar override; Part Builder bar {original} in"
            iid = f"total:{index}"
            self.summary_rows[iid] = key
            summary.insert("", tk.END, iid=iid, values=(
                total.material if total.assigned else f"{UNASSIGNED} - {len(total.lines)} line(s)",
                bar, "-" if bars is None else bars,
                "-" if bar_feet is None else f"{bar_feet:,.2f}", f"{total.total_ft:,.2f}", total.quantity,
                ", ".join(format_inches(cut) for cut in total.max_cuts),
                "-" if drop is None else f"{drop:,.2f}", check,
            ), tags=(self._color_tag(summary, color),) if color else ())
        keep = [iid for iid in selected_rows if summary.exists(iid)]
        if keep:
            summary.selection_set(keep)

    def move_selected(self, step: int) -> None:
        """Move the selected lines one place up (-1) or down (+1), keeping their order."""
        ids = set(self.lines_tree.selection())
        if not ids:
            return
        lines = self.plan.lines
        indexes = range(len(lines)) if step < 0 else range(len(lines) - 1, -1, -1)
        for index in indexes:
            target = index + step
            if lines[index].entity_id in ids and 0 <= target < len(lines) and lines[target].entity_id not in ids:
                lines[index], lines[target] = lines[target], lines[index]
        self.render()
        self.lines_tree.selection_set(list(ids))
        self.lines_tree.see(next(line.entity_id for line in (lines if step < 0 else reversed(lines))
                                 if line.entity_id in ids))

    def _load_certificate_numbers(self) -> None:
        ids = {line.certificate_id for line in self.plan.lines if line.certificate_id}
        if not ids or ids <= set(self.certificate_numbers):
            return
        try:
            self.certificate_numbers = {
                record.entity_id: record.cert_number for record in self.certificate_store.list_records()
            }
        except _ERRORS:
            self.certificate_numbers = {}

    def certificate_label(self, certificate_id: str) -> str:
        if not certificate_id:
            return ""
        return self.certificate_numbers.get(certificate_id, certificate_id)

    def selected_lines(self) -> list[PlanLine]:
        ids = set(self.lines_tree.selection())
        return [line for line in self.plan.lines if line.entity_id in ids]

    def _require_selection(self) -> list[PlanLine]:
        lines = self.selected_lines()
        if not lines:
            messagebox.showinfo(_TITLE, "Select one or more part lines first.", parent=self)
        return lines

    def _suggestions(self) -> list[str]:
        try:
            saved = self.store.material_suggestions()
        except _ERRORS:
            saved = []
        current = [line.material for line in self.plan.lines if line.material]
        return sorted({material.casefold(): material for material in [*saved, *current]}.values(), key=str.casefold)

    def add_purchase_orders(self, order_ids: list[str]) -> list[str]:
        """Add the open lines of each PO; returns one message per PO (added or refused)."""
        summaries = {row["id"]: row for row in self.purchase_order_store.list_summaries()}
        messages = []
        for order_id in order_ids:
            summary = summaries.get(order_id)
            if summary is None:
                messages.append("A selected PO is no longer saved.")
                continue
            try:
                check_order_can_be_added(
                    self.plan, summary, purchase_order_store=self.purchase_order_store,
                )
                lines = self.line_loader(order_id)
            except _ERRORS as error:
                messages.append(str(error))
                continue
            self.plan.lines.extend(lines)
            flagged = sum(1 for line in lines if line.problems())
            messages.append(
                f"PO {summary['display_number']}: added {len(lines)} open line(s)"
                + (f"; {flagged} need max cut or bar length." if flagged else ".")
            )
        if not self.name.get().strip() and self.plan.lines:
            self.name.set(", ".join(self.plan.sources()))
        self.render()
        return messages

    def add_from_po(self) -> None:
        try:
            summaries = self.purchase_order_store.list_summaries(exclude_fully_closed=True)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        picker = RecordPicker(
            self, "Add Parts from PO", summaries, (
                ("display_number", "PO / Release", 170), ("customer", "Customer", 240), ("order_type", "Type", 90),
                ("date_received", "Received", 110),
            ), multiple=True, action_label="Add Selected",
            prompt="Choose one or more POs. Only open lines are added. Don't add a blanket and its own release.",
        )
        if not picker.selected_ids:
            return
        try:
            messages = self.add_purchase_orders(picker.selected_ids)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        messagebox.showinfo(_TITLE, "\n".join(messages), parent=self)

    def add_line(self) -> None:
        line = LineDialog(
            self, None, self._suggestions(), plan_store=self.store, part_build_store=self.part_build_store,
        ).show(self)
        if line is not None:
            self.plan.lines.append(line)
            self.render()
            self.lines_tree.selection_set(line.entity_id)

    def edit_line(self) -> None:
        lines = self.selected_lines()
        if len(lines) != 1:
            messagebox.showinfo(_TITLE, "Select one part line to edit.", parent=self)
            return
        updated = LineDialog(
            self, lines[0], self._suggestions(), plan_store=self.store, part_build_store=self.part_build_store,
        ).show(self)
        if updated is not None:
            self.replace_line(updated)

    def replace_line(self, updated: PlanLine) -> None:
        self.plan.lines = [updated if line.entity_id == updated.entity_id else line for line in self.plan.lines]
        self.render()
        self.lines_tree.selection_set(updated.entity_id)

    def remove_lines(self) -> None:
        lines = self._require_selection()
        if lines:
            ids = {line.entity_id for line in lines}
            self.plan.lines = [line for line in self.plan.lines if line.entity_id not in ids]
            self.render()

    def set_material(self) -> None:
        lines = self._require_selection()
        if not lines:
            return
        materials = {line.material for line in lines}
        value = ask_material(self, materials.pop() if len(materials) == 1 else "", self._suggestions())
        if value is not None:
            self.assign_material(lines, value)

    def assign_material(self, lines: list[PlanLine], material: str) -> None:
        for line in lines:
            line.material = " ".join(material.split())
        self.render()
        self.lines_tree.selection_set([line.entity_id for line in lines])

    def choose_cert(self) -> None:
        lines = self._require_selection()
        if not lines:
            return
        from material_certificates.gui import choose_certificate

        record = choose_certificate(self, store=self.certificate_store)
        if record is not None:
            self.certificate_numbers[record.entity_id] = record.cert_number
            for line in lines:
                line.certificate_id = record.entity_id
            self.render()

    def clear_cert(self) -> None:
        lines = self._require_selection()
        for line in lines:
            line.certificate_id = ""
        if lines:
            self.render()

    # ----- Part Builder -----
    def open_in_part_builder(self) -> None:
        lines = self.selected_lines()
        if len(lines) != 1 or self._on_open_part is None:
            messagebox.showinfo(_TITLE, "Select one part line to open in Part Builder.", parent=self)
            return
        line = lines[0]
        try:
            self._on_open_part(line.customer, line.part_number, line.revision, line.part_build_id)
        except (*_ERRORS, RuntimeError) as error:
            messagebox.showerror("Open in Part Builder", str(error), parent=self)

    def refresh_lines_from_part_builder(self, lines: list[PlanLine] | None = None) -> list[PlanLine]:
        """Update lengths and stock notes from the saved Part Builder records; returns the changed lines."""
        targets = self.plan.lines if lines is None else lines
        changed = []
        try:
            for line in targets:
                if refresh_from_part_builder(line, part_build_store=self.part_build_store):
                    changed.append(line)
        except (*_ERRORS, RuntimeError) as error:
            self.status.set(f"Could not read Part Builder: {error}")
        if changed:
            self.render()
            names = ", ".join(dict.fromkeys(line.part_number for line in changed))
            self.status.set(f"Updated {len(changed)} line(s) from Part Builder: {names}. Save the plan to keep them.")
        elif lines is not None and targets:
            self.status.set("The selected line(s) already match Part Builder.")
        return changed

    def refresh_selected_from_part_builder(self) -> None:
        lines = self._require_selection()
        if lines:
            self.refresh_lines_from_part_builder(lines)

    def _show_line_menu(self, event: tk.Event) -> None:
        row = self.lines_tree.identify_row(event.y)
        if not row:
            return
        if row not in self.lines_tree.selection():
            self.lines_tree.selection_set(row)
        self.lines_tree.focus(row)
        menu = self.line_menu()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def line_menu(self) -> tk.Menu:
        count = len(self.selected_lines())
        menu = tk.Menu(self, tearoff=False)
        entries: list[tuple[str, Callable[[], None], bool] | None] = []
        if self._on_open_part is not None:
            entries.append(("Open in Part Builder...", self.open_in_part_builder, count == 1))
        entries += [
            ("Refresh from Part Builder", self.refresh_selected_from_part_builder, count > 0),
            None,
            ("Edit Line...", self.edit_line, count == 1),
            ("Set Material...", self.set_material, count > 0),
            ("Choose Cert...", self.choose_cert, count > 0),
            ("Clear Cert", self.clear_cert, count > 0),
            None,
            ("Move Up", lambda: self.move_selected(-1), count > 0),
            ("Move Down", lambda: self.move_selected(1), count > 0),
            None,
            ("Remove Lines", self.remove_lines, count > 0),
        ]
        for entry in entries:
            if entry is None:
                menu.add_separator()
                continue
            label, command, enabled = entry
            menu.add_command(label=label, command=command, state="normal" if enabled else "disabled")
        return menu

    # ----- bar length override (Material to Order) -----
    def selected_materials(self) -> list[str]:
        """Normalized materials of the selected Material to Order rows (unassigned row ignored)."""
        keys = [self.summary_rows.get(iid, "") for iid in self.summary_tree.selection()]
        return list(dict.fromkeys(key for key in keys if key))

    def _material_names(self, keys: list[str]) -> list[str]:
        names = {normalize_material(line.material): " ".join(line.material.split()) for line in self.plan.lines}
        return [names.get(key, key) for key in keys]

    def set_bar_length(self) -> None:
        keys = self.selected_materials()
        if not keys:
            messagebox.showinfo(_TITLE, "Select one or more materials in Material to Order first.", parent=self)
            return
        current = {self.plan.bar_overrides.get(key) for key in keys}
        initial = format_inches(current.pop()) if len(current) == 1 and None not in current else ""
        length = ask_bar_length(self, self._material_names(keys), initial)
        if length is not None:
            self.apply_bar_length(keys, length)

    def apply_bar_length(self, materials: list[str], length: float | None) -> None:
        """Set (or with ``None`` remove) the purchase bar length override for materials."""
        for material in materials:
            key = normalize_material(material)
            if length is None:
                self.plan.bar_overrides.pop(key, None)
            else:
                self.plan.bar_overrides[key] = float(length)
        self.render()
        rows = [iid for iid, key in self.summary_rows.items() if key in {normalize_material(m) for m in materials}]
        if rows:
            self.summary_tree.selection_set(rows)

    def clear_bar_length(self) -> None:
        keys = self.selected_materials()
        if not keys:
            messagebox.showinfo(_TITLE, "Select one or more materials in Material to Order first.", parent=self)
            return
        self.apply_bar_length(keys, None)

    def summary_menu(self) -> tk.Menu:
        keys = self.selected_materials()
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Set Bar Length...", command=self.set_bar_length,
                         state="normal" if keys else "disabled")
        overridden = any(key in self.plan.bar_overrides for key in keys)
        menu.add_command(label="Use Part Builder Bar Length", command=self.clear_bar_length,
                         state="normal" if overridden else "disabled")
        return menu

    def _show_summary_menu(self, event: tk.Event) -> None:
        row = self.summary_tree.identify_row(event.y)
        if not row:
            return
        if row not in self.summary_tree.selection():
            self.summary_tree.selection_set(row)
        menu = self.summary_menu()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ----- output -----
    def cut_sheet_pdf(self) -> None:
        plan = self.collect()
        if not plan.lines:
            messagebox.showinfo(_TITLE, "Add parts to the plan before printing a cut sheet.", parent=self)
            return
        safe_name = re.sub(r'[<>:"/\\|?*]+', "-", plan.name).strip() or "Untitled"
        result = generated_destination(
            self, "Material Plan Cut Sheet",
            lambda root: ensure_folder(root, f"{PRODUCTION_FOLDER}/MATERIAL PLANS"),
            f"Material Plan {safe_name}.pdf", extension=".pdf", filetypes=[("PDF files", "*.pdf")],
        )
        if result is None:
            return
        target, managed = result
        if not confirm_generated_replacement(self, "Replace Material Plan Cut Sheet", [target]):
            return
        try:
            path = write_plan_pdf(plan, target, self.certificate_label)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self)
            return
        complete_generated_files(
            self, "Material Plan Cut Sheet Generated", [path], downloads_subfolder="Open ERP - Material Plans",
            erp_message=("ERP copy saved under Production / Material Plans." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{path}"),
            open_output=True,
        )
