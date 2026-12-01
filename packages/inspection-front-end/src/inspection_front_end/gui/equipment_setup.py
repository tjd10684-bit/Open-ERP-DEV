"""Review all equipment assignments before starting an inspection."""

from __future__ import annotations

import copy
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton

from ..modules.excel_storage import TWO_GAUGE_MEASUREMENT_TYPE, VISUAL_MEASUREMENT_TYPE, Characteristic
from ..modules.tool_lookup import asset_option_matches, asset_options_for_method, load_asset_tag_options

VISUAL_STATUS = "Visual - no gauge needed"
MAIN_FIELDS = ("inspection_method", "asset_tag", "asset_id")
INDICATOR_FIELDS = ("indicator_method", "indicator_asset_tag", "indicator_asset_id")


def _is_visual(characteristic):
    return characteristic.measurement_type.strip().casefold() == VISUAL_MEASUREMENT_TYPE


def _is_two_gauge(characteristic):
    return characteristic.measurement_type.strip().casefold() == TWO_GAUGE_MEASUREMENT_TYPE


class EquipmentSetup(tk.Toplevel):
    def __init__(
        self, parent, characteristics: list[Characteristic], *,
        requires_category: bool, starting: bool, save: Callable[[list[Characteristic]], bool],
        configure_devices: Callable[[tk.Misc], None],
    ):
        super().__init__(parent)
        self.characteristics = copy.deepcopy(sorted(characteristics, key=lambda item: item.balloon))
        self.requires_category = requires_category
        self.save_assignments = save
        self.configure_devices = configure_devices
        self.saved = False
        self.options = []
        self.choices = []
        self.title("Assign Equipment")
        self.transient(parent.winfo_toplevel())
        self.geometry(f"{min(900, self.winfo_screenwidth() - 80)}x{min(560, self.winfo_screenheight() - 100)}")
        self.minsize(650, 400)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        ttk.Label(
            self, text="Review equipment for the whole inspection before taking readings.\n"
            "Select one or more characteristics, then choose an asset. Ctrl/Shift selects multiple rows.",
        ).grid(row=0, column=0, sticky="w", padx=12, pady=12)
        table = ttk.Frame(self)
        table.grid(row=1, column=0, sticky="nsew", padx=12)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ("balloon", "description", "method", "asset", "status")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended")
        for column, heading, width in zip(
            columns, ("Balloon", "Description", "Equipment Category", "Assigned Asset", "Status"),
            (60, 200, 150, 200, 180),
        ):
            self.tree.heading(column, text=heading)
            self.tree.column(column, width=width, minwidth=50, stretch=column != "balloon")
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        xscroll.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._selection_changed)
        # One row per gauge: a two-gauge balloon also gets a row for its indicator.
        self.slots = {}
        for index, characteristic in enumerate(self.characteristics):
            self.slots[str(index)] = (characteristic, MAIN_FIELDS)
            self.tree.insert("", "end", iid=str(index), values=(
                characteristic.balloon, characteristic.description, characteristic.inspection_method, "", "",
            ))
            if _is_two_gauge(characteristic):
                row = f"{index}-indicator"
                self.slots[row] = (characteristic, INDICATOR_FIELDS)
                self.tree.insert("", "end", iid=row, values=(
                    f"{characteristic.balloon} (indicator)", characteristic.description,
                    characteristic.indicator_method, "", "",
                ))
        selection = ttk.Frame(self)
        selection.grid(row=2, column=0, sticky="ew", padx=12, pady=10)
        selection.columnconfigure(1, weight=1)
        ttk.Label(selection, text="Asset for selected:").grid(row=0, column=0, sticky="w")
        self.asset_var = tk.StringVar(self)
        self.asset_combo = ttk.Combobox(selection, textvariable=self.asset_var, state="readonly")
        self.asset_combo.grid(row=0, column=1, sticky="ew", padx=8)
        self.asset_combo.bind("<<ComboboxSelected>>", self._assign_selected)
        ttk.Button(selection, text="Clear Assignment", command=self.clear_selected).grid(row=0, column=2)
        self.hint_var = tk.StringVar(self)
        ttk.Label(self, textvariable=self.hint_var, wraplength=800).grid(
            row=3, column=0, sticky="w", padx=12, pady=(0, 8),
        )
        buttons = ttk.Frame(self)
        buttons.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 12))
        ttk.Button(buttons, text="Refresh Assets", command=self.refresh_assets).pack(side="left")
        ttk.Button(buttons, text="Measurement Devices...", command=self.setup_devices).pack(side="left", padx=8)
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        self.save_button = SaveButton(buttons, text="Save & Start" if starting else "Save", command=self.save)
        self.save_button.pack(side="right", padx=8)
        self.bind("<Escape>", lambda _event: self.destroy())
        self.refresh_assets()
        if self.characteristics:
            self.tree.selection_set("0")
            self._selection_changed()
        center_window(self, parent)

    def _options_for(self, slot):
        characteristic, (method, _tag, _id) = slot
        if _is_visual(characteristic):
            return []
        return asset_options_for_method(
            self.options, getattr(characteristic, method), requires_category=self.requires_category,
        )

    def _match(self, slot):
        characteristic, (_method, tag_field, id_field) = slot
        tag, asset_id = getattr(characteristic, tag_field), getattr(characteristic, id_field)
        if not tag and not asset_id:
            return None
        matches = [
            option for option in self._options_for(slot) if asset_option_matches(option, tag, asset_id)
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _assign(slot, tag, asset_id):
        characteristic, (_method, tag_field, id_field) = slot
        setattr(characteristic, tag_field, tag)
        setattr(characteristic, id_field, asset_id)

    def refresh_assets(self):
        try:
            self.options = load_asset_tag_options()
        except (RuntimeError, OSError) as error:
            self.options = []
            self._update_rows()
            self.save_button.configure(state="disabled")
            self.hint_var.set(str(error))
            messagebox.showerror("Inspection Assets", str(error), parent=self)
            return False
        self.save_button.configure(state="normal")
        self._update_rows()
        return True

    def _update_rows(self):
        for row, slot in self.slots.items():
            characteristic, (method, tag_field, id_field) = slot
            option = self._match(slot)
            assigned = bool(getattr(characteristic, tag_field) or getattr(characteristic, id_field))
            if _is_visual(characteristic):
                status = VISUAL_STATUS
            elif self.requires_category and not getattr(characteristic, method).strip():
                status = "Indicator Method missing" if method == "indicator_method" else "Inspection Method missing"
            elif option:
                status = "Ready"
            elif assigned:
                status = "Asset not eligible"
            elif not self._options_for(slot):
                status = "No eligible assets"
            else:
                status = "Not assigned"
            self.tree.set(row, "asset", option["display"] if option else (
                getattr(characteristic, tag_field) or getattr(characteristic, id_field)
            ))
            self.tree.set(row, "status", status)
        self._selection_changed()

    def _selection_changed(self, _event=None):
        selected = [self.slots[row] for row in self.tree.selection()]
        self.choices = [
            option for option in self.options
            if selected and all(option in self._options_for(slot) for slot in selected)
        ]
        self.asset_combo.configure(
            values=[option["display"] for option in self.choices],
            state="readonly" if self.choices else "disabled",
        )
        common = [self._match(slot) for slot in selected]
        self.asset_var.set(
            common[0]["display"] if common and common[0] and all(item == common[0] for item in common) else ""
        )
        ready = sum(
            self.tree.set(row, "status") in ("Ready", VISUAL_STATUS) for row in self.tree.get_children()
        )
        hint = f"{ready} of {len(self.slots)} rows have eligible equipment or need none."
        if selected and not self.choices:
            hint += " No eligible asset fits all selected rows; select rows with compatible categories."
        if not self.requires_category:
            hint += " In Process assignments are temporary."
        self.hint_var.set(hint)

    def _assign_selected(self, _event=None):
        option = next((item for item in self.choices if item["display"] == self.asset_var.get()), None)
        if option is None:
            return
        for row in self.tree.selection():
            self._assign(self.slots[row], option["tag"], option["id"])
        self._update_rows()

    def clear_selected(self):
        for row in self.tree.selection():
            self._assign(self.slots[row], "", "")
        self._update_rows()

    def setup_devices(self):
        try:
            self.configure_devices(self)
        finally:
            if self.winfo_exists():
                self.grab_set()
                self.refresh_assets()

    def save(self):
        if not self.refresh_assets():
            return
        incomplete = [
            str(self.tree.set(row, "balloon")) for row, slot in self.slots.items()
            if not _is_visual(slot[0]) and self._match(slot) is None
        ]
        if incomplete and not messagebox.askyesno(
            "Unassigned Equipment",
            "These characteristics still need eligible equipment:\n"
            + ", ".join(incomplete)
            + "\n\nContinue and assign it later? Native capture requires an eligible asset; "
            "Final Inspection still checks equipment before recording Pass/Fail.",
            parent=self, default="no",
        ):
            return
        for slot in self.slots.values():
            option = self._match(slot)
            if option:
                self._assign(slot, option["tag"], option["id"])
        if self.save_assignments(self.characteristics):
            self.saved = True
            self.destroy()

    def run(self) -> bool:
        self.grab_set()
        self.tree.focus_set()
        self.wait_window()
        return self.saved
