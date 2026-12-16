from __future__ import annotations

import re
import tkinter as tk
from dataclasses import replace
from datetime import date, timedelta
from tkinter import filedialog, messagebox, simpledialog, ttk
from uuid import UUID

from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton

from . import certificates, db
from .models import InspectionTool
from .stores import MetrologyStore, active as active_store



def build_tool_values(fields: dict[str, str]) -> dict[str, object]:
    name = fields["name"].strip()
    category = fields["category"].strip()
    if not name or not category:
        raise ValueError("Name and category are required.")

    interval_text = fields["calibration_interval_days"].strip()
    interval = None
    if interval_text:
        try:
            interval = int(interval_text)
        except ValueError as error:
            raise ValueError("Calibration interval must be a whole number of days.") from error
        if interval <= 0:
            raise ValueError("Calibration interval must be greater than zero.")

    dates: dict[str, date | None] = {}
    for field in ("last_calibrated_on", "next_calibration_due_on"):
        value = fields[field].strip()
        try:
            dates[field] = date.fromisoformat(value) if value else None
        except ValueError as error:
            label = field.replace("_", " ")
            raise ValueError(f"{label.title()} must use YYYY-MM-DD format.") from error

    range_min = _parse_range_value(fields["range_min"], "Range Min")
    range_max = _parse_range_value(fields["range_max"], "Range Max")
    if (range_min is None) != (range_max is None):
        raise ValueError("Provide both a Range Min and Range Max, or leave both blank.")
    if range_min is not None and range_max is not None and range_min > range_max:
        raise ValueError("Range Min must be less than or equal to Range Max.")

    range_unit = fields["range_unit"].strip() or None
    if range_min is not None and range_unit not in ("mm", "in"):
        raise ValueError("Select a Range Unit (mm or in) when providing a size range.")
    if range_min is None:
        range_unit = None

    return {
        "name": name,
        "category": category,
        "manufacturer": fields["manufacturer"].strip() or None,
        "model": fields["model"].strip() or None,
        "serial_number": fields["serial_number"].strip() or None,
        "asset_tag": fields["asset_tag"].strip() or None,
        "description": fields["description"].strip() or None,
        "calibration_interval_days": interval,
        **dates,
        "status": fields["status"],
        "range_min": range_min,
        "range_max": range_max,
        "range_unit": range_unit,
    }


def _parse_range_value(text: str, label: str) -> float | None:
    text = text.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as error:
        raise ValueError(f"{label} must be a number.") from error
    if value < 0:
        raise ValueError(f"{label} cannot be negative.")
    return value


def format_range(range_min: float | None, range_max: float | None, range_unit: str | None) -> str:
    if range_min is None or range_max is None:
        return ""
    return f"{range_min:g}-{range_max:g} {range_unit or ''}".strip()


def _try_parse_float(text: str) -> float | None:
    text = text.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _natural_key(text: str) -> tuple:
    """Case-insensitive key that orders embedded numbers by value (IT-2 before IT-10)."""
    return tuple(
        (0, float(part), "") if part[:1].isdigit() else (1, 0.0, part)
        for part in re.split(r"(\d+(?:\.\d+)?)", text.strip().casefold())
        if part
    )


def tool_sort_key(tool: InspectionTool, column: str) -> tuple[bool, tuple, tuple]:
    """(is_blank, column value, name/asset-tag tiebreak) for one inventory column."""
    if column == "range":
        blank = tool.range_min is None and tool.range_max is None
        value: tuple = (tool.range_min if tool.range_min is not None else float("inf"),
                        tool.range_max if tool.range_max is not None else float("inf"))
    elif column == "calibration_due":
        due = tool.next_calibration_due_on
        blank, value = due is None, (due.isoformat() if due else "",)
    else:
        text = {
            "name": tool.name, "category": tool.category, "serial": tool.serial_number,
            "asset_tag": tool.asset_tag, "status": tool.status,
        }[column] or ""
        blank, value = not text.strip(), _natural_key(text)
    return blank, value, (_natural_key(tool.name or ""), _natural_key(tool.asset_tag or ""))


def sort_tools(tools: list[InspectionTool], column: str, descending: bool = False) -> list[InspectionTool]:
    """Sort by a column (ties by name, then asset tag); blank values always go last."""
    keys = {id(tool): tool_sort_key(tool, column) for tool in tools}
    filled = [tool for tool in tools if not keys[id(tool)][0]]
    blank = [tool for tool in tools if keys[id(tool)][0]]
    filled.sort(key=lambda tool: keys[id(tool)][2])
    filled.sort(key=lambda tool: keys[id(tool)][1], reverse=descending)
    blank.sort(key=lambda tool: keys[id(tool)][2])
    return filled + blank


def build_suggested_name(category: str, manufacturer: str, range_text: str) -> str:
    parts = [part for part in (category.strip(), manufacturer.strip()) if part]
    base = " ".join(parts)
    if not range_text:
        return base
    return f"{base} - ({range_text})" if base else f"({range_text})"


def _make_field_widget(
    form: ttk.Frame, key: str, initial: str = "", *, lookup_lists: dict[str, list[str]],
    store: MetrologyStore | None = None,
) -> tk.Widget:
    """Build the entry/combobox appropriate for a given tool form field."""
    store = store or active_store()
    if key in ("category", "manufacturer"):
        list_key = "categories" if key == "category" else "manufacturers"
        widget = ttk.Combobox(
            form, values=lookup_lists[list_key], state="readonly" if key == "category" else "normal", width=35,
        )
        widget.set(initial)

        def refresh() -> None:
            try:
                values = store.load_lookup_lists()[list_key]
            except (RuntimeError, OSError) as error:
                widget.configure(values=[])
                messagebox.showerror("Unable to load lookup lists", str(error), parent=form)
                return
            widget.configure(values=values)

        widget.configure(postcommand=refresh)
    elif key == "range_unit":
        widget = ttk.Combobox(form, values=("", "mm", "in"), state="readonly", width=35)
        widget.set(initial or "")
    else:
        widget = ttk.Entry(form, width=38)
        widget.insert(0, initial)
    return widget


class _LookupListEditor(ttk.Frame):
    """One editable list (e.g. Categories) inside the Manage Lookup Lists dialog.

    Every add/rename/remove/reorder action is saved to the database immediately, so a
    user's changes are never lost even if the dialog is closed unexpectedly.
    """

    def __init__(
        self,
        parent: tk.Misc,
        title: str,
        items: list[str],
        save_callback,
    ) -> None:
        super().__init__(parent)
        self._save_callback = save_callback
        self._items = list(items)

        ttk.Label(self, text=title, font=("", 10, "bold")).pack(anchor=tk.W)

        list_frame = ttk.Frame(self)
        list_frame.pack(fill=tk.BOTH, expand=True, pady=(4, 8))
        self._listbox = tk.Listbox(list_frame, height=12, exportselection=False)
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self._listbox.yview)
        self._listbox.configure(yscrollcommand=scrollbar.set)
        self._listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._refresh_listbox()

        buttons = ttk.Frame(self)
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="Add...", command=self._add).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Rename...", command=self._rename).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(buttons, text="Remove", command=self._remove).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(buttons, text="Move Up", command=lambda: self._move(-1)).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(buttons, text="Move Down", command=lambda: self._move(1)).pack(side=tk.LEFT, padx=(4, 0))

    def _refresh_listbox(self) -> None:
        self._listbox.delete(0, tk.END)
        for item in self._items:
            self._listbox.insert(tk.END, item)

    def _selected_index(self) -> int | None:
        selection = self._listbox.curselection()
        return selection[0] if selection else None

    def _persist(self, items: list[str], selection: int | None = None) -> None:
        try:
            self._save_callback(list(items))
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Manage Lookup Lists", str(error), parent=self)
            return
        self._items = items
        self._refresh_listbox()
        if selection is not None and 0 <= selection < len(items):
            self._listbox.selection_set(selection)

    def _add(self) -> None:
        value = simpledialog.askstring("Add Entry", "New value:", parent=self)
        if value is None:
            return
        value = value.strip()
        if not value:
            return
        if value in self._items:
            messagebox.showinfo("Manage Lookup Lists", f'"{value}" is already in the list.', parent=self)
            return
        self._persist([*self._items, value], len(self._items))

    def _rename(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Manage Lookup Lists", "Select an entry to rename first.", parent=self)
            return
        current = self._items[index]
        value = simpledialog.askstring("Rename Entry", "New value:", initialvalue=current, parent=self)
        if value is None:
            return
        value = value.strip()
        if not value:
            return
        if value != current and value in self._items:
            messagebox.showinfo("Manage Lookup Lists", f'"{value}" is already in the list.', parent=self)
            return
        items = list(self._items)
        items[index] = value
        self._persist(items, index)

    def _remove(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showinfo("Manage Lookup Lists", "Select an entry to remove first.", parent=self)
            return
        value = self._items[index]
        if not messagebox.askyesno("Remove Entry", f'Remove "{value}" from the list?', parent=self):
            return
        self._persist(self._items[:index] + self._items[index + 1:], index)

    def _move(self, direction: int) -> None:
        index = self._selected_index()
        if index is None:
            return
        new_index = index + direction
        if new_index < 0 or new_index >= len(self._items):
            return
        items = list(self._items)
        items[index], items[new_index] = items[new_index], items[index]
        self._persist(items, new_index)


def open_manage_lookup_lists_dialog(parent: tk.Misc, *, store: MetrologyStore | None = None) -> None:
    """Open a dialog for adding, renaming, removing, and reordering the Category
    and Manufacturer dropdown options, persisting every change to
    the selected database immediately."""
    try:
        store = store or active_store()
        lookup_lists = store.load_lookup_lists()
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Unable to load lookup lists", str(error), parent=parent)
        return
    dialog = tk.Toplevel(parent)
    dialog.title("Manage Lookup Lists")
    dialog.transient(parent)
    dialog.resizable(False, False)

    container = ttk.Frame(dialog, padding=16)
    container.pack(fill=tk.BOTH, expand=True)

    ttk.Label(
        container,
        text=(
            "Add, rename, remove, or reorder the Category and Manufacturer options offered "
            "when adding or editing a tool. Changes save immediately to the selected shared "
            "database and also supply Inspection Method choices. Reopen a dropdown to refresh."
        ),
        wraplength=560,
        justify=tk.LEFT,
    ).pack(fill=tk.X, pady=(0, 12))

    lists_frame = ttk.Frame(container)
    lists_frame.pack(fill=tk.BOTH, expand=True)

    expected_categories = {"value": list(lookup_lists["categories"])}

    def save_categories(items: list[str]) -> None:
        store.set_lookup_list("categories", items, expected=expected_categories["value"])
        expected_categories["value"] = list(items)

    expected_manufacturers = {"value": list(lookup_lists["manufacturers"])}

    def save_manufacturers(items: list[str]) -> None:
        store.set_lookup_list("manufacturers", items, expected=expected_manufacturers["value"])
        expected_manufacturers["value"] = list(items)

    category_editor = _LookupListEditor(
        lists_frame, "Categories", lookup_lists["categories"], save_categories,
    )
    category_editor.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))

    manufacturer_editor = _LookupListEditor(
        lists_frame, "Manufacturers", lookup_lists["manufacturers"], save_manufacturers
    )
    manufacturer_editor.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(8, 0))

    actions = ttk.Frame(container)
    actions.pack(fill=tk.X, pady=(12, 0))
    ttk.Button(actions, text="Close", command=dialog.destroy).pack(side=tk.RIGHT)

    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    center_window(dialog, parent)
    dialog.grab_set()
    dialog.wait_window()


def open_type_codes_dialog(parent: tk.Misc, *, store: MetrologyStore | None = None) -> None:
    """Show each Category's asset-tag type code and let an administrator change it.

    Codes only shape tags assigned from now on; tags already on equipment never change.
    """
    try:
        store = store or active_store()
        categories = store.load_lookup_lists()["categories"]
        rows = store.list_type_codes()
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Unable to load type codes", str(error), parent=parent)
        return
    dialog = tk.Toplevel(parent)
    dialog.title("Asset Tag Type Codes")
    dialog.transient(parent)
    dialog.resizable(False, False)

    container = ttk.Frame(dialog, padding=16)
    container.pack(fill=tk.BOTH, expand=True)
    ttk.Label(
        container,
        text=(
            "New asset tags look like PREFIX-TYPE-0001. Each Category has a short TYPE code "
            "(2 to 4 letters or numbers) that makes labels easier to read during an inventory. "
            "Changing a code affects only tags assigned afterwards; tags already on equipment "
            "never change. A code marked 'suggested' is saved the first time it is used."
        ),
        wraplength=480,
        justify=tk.LEFT,
    ).pack(fill=tk.X, pady=(0, 12))

    tree = ttk.Treeview(container, columns=("category", "code", "note"), show="headings", height=12,
                        selectmode="browse")
    for column, title, width in (("category", "Category", 240), ("code", "Code", 70), ("note", "", 150)):
        tree.heading(column, text=title)
        tree.column(column, width=width, anchor=tk.W)
    tree.pack(fill=tk.BOTH, expand=True)
    current = {"rows": rows}

    def show_rows() -> None:
        tree.delete(*tree.get_children())
        listed = {category.casefold() for category in categories}
        for index, row in enumerate(current["rows"]):
            note = "" if row.stored else "suggested"
            if row.category.casefold() not in listed:
                note = "not in Categories list"
            tree.insert("", tk.END, iid=str(index), values=(row.category, row.code, note))

    def change_code() -> None:
        selection = tree.selection()
        if not selection:
            messagebox.showinfo("Asset Tag Type Codes", "Select a category first.", parent=dialog)
            return
        row = current["rows"][int(selection[0])]
        text = simpledialog.askstring(
            "Type Code", f'Type code for "{row.category}" (2 to 4 letters or numbers):',
            initialvalue=row.code, parent=dialog,
        )
        if text is None:
            return
        try:
            store.set_type_code(row.category, text, expected=row.code)
            current["rows"] = store.list_type_codes()
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Asset Tag Type Codes", str(error), parent=dialog)
            return
        show_rows()

    show_rows()
    actions = ttk.Frame(container)
    actions.pack(fill=tk.X, pady=(12, 0))
    ttk.Button(actions, text="Close", command=dialog.destroy).pack(side=tk.RIGHT)
    ttk.Button(actions, text="Change Code...", command=change_code).pack(side=tk.RIGHT, padx=(0, 8))

    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    center_window(dialog, parent)
    dialog.grab_set()
    dialog.wait_window()


class InspectionToolsTab(ttk.Frame):
    def __init__(self, parent: tk.Misc, *, store: MetrologyStore | None = None) -> None:
        super().__init__(parent, padding=16)
        self.store = store or active_store()
        self.tools_by_id: dict[str, InspectionTool] = {}
        self._active_editor: dict[str, object] | None = None
        self.sort_column = "name"
        self.sort_descending = False

        self._build_layout()
        self.refresh_tools()

    def _build_layout(self) -> None:
        container = ttk.Frame(self)
        container.pack(fill=tk.BOTH, expand=True)

        heading = ttk.Frame(container)
        heading.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(heading, text="Inspection Tool Inventory", font=("", 16, "bold")).pack(side=tk.LEFT)
        ttk.Button(heading, text="Refresh", command=self.refresh_tools).pack(side=tk.RIGHT)
        ttk.Button(heading, text="Add Tool", command=self.open_add_dialog).pack(side=tk.RIGHT, padx=(0, 8))

        scan_bar = ttk.Frame(container)
        scan_bar.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(scan_bar, text="Find by Asset Tag:").pack(side=tk.LEFT, padx=(0, 8))
        self.asset_tag_search = ttk.Entry(scan_bar, width=24)
        self.asset_tag_search.pack(side=tk.LEFT)
        self.asset_tag_search.bind("<Return>", lambda _event: self.find_and_edit_by_asset_tag())
        ttk.Button(scan_bar, text="Find & Edit", command=self.find_and_edit_by_asset_tag).pack(
            side=tk.LEFT, padx=(8, 0)
        )

        columns = ("name", "category", "range", "serial", "asset_tag", "calibration_due", "status")
        self.tree = ttk.Treeview(container, columns=columns, show="headings", selectmode="browse")
        headings = {
            "name": "Name",
            "category": "Category",
            "range": "Size Range",
            "serial": "Serial Number",
            "asset_tag": "Asset Tag",
            "calibration_due": "Calibration Due",
            "status": "Status",
        }
        widths = {
            "name": 190,
            "category": 140,
            "range": 110,
            "serial": 140,
            "asset_tag": 120,
            "calibration_due": 130,
            "status": 110,
        }
        self._headings = headings
        for column in columns:
            self.tree.heading(column, text=headings[column], command=lambda c=column: self.sort_by(c))
            self.tree.column(column, width=widths[column], minwidth=80, anchor=tk.W)
        self.tree.column("status", anchor=tk.CENTER)

        scrollbar = ttk.Scrollbar(container, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.bind("<Double-1>", lambda _event: self.show_selected_tool())

        footer = ttk.Frame(self)
        footer.pack(fill=tk.X)
        self.status_label = ttk.Label(footer, text="Ready")
        self.status_label.pack(side=tk.LEFT)
        ttk.Button(footer, text="View Details", command=self.show_selected_tool).pack(side=tk.RIGHT)
        ttk.Button(footer, text="Edit Tool", command=self.open_edit_dialog_for_selection).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

    def refresh_tools(self) -> None:
        try:
            tools = self.store.list_tools()
        except (RuntimeError, OSError) as error:
            messagebox.showerror(
                "Unable to load inventory",
                f"{error}\n\nIf this database has not been initialized, run: inspection-tools init-db",
                parent=self,
            )
            self.status_label.configure(text="Unable to connect to the inventory database")
            return

        self.tools_by_id = {str(tool.id): tool for tool in tools}
        self._render_tools()
        self.status_label.configure(text=f"{len(tools)} tool{'s' if len(tools) != 1 else ''}")

    def sort_by(self, column: str) -> None:
        """Sort by a column heading; clicking the current column again reverses the order."""
        if column == self.sort_column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column, self.sort_descending = column, False
        self._render_tools()

    def _render_tools(self) -> None:
        selection = self.tree.selection()
        for column, text in self._headings.items():
            arrow = (" \u25bc" if self.sort_descending else " \u25b2") if column == self.sort_column else ""
            self.tree.heading(column, text=text + arrow)
        for row in self.tree.get_children():
            self.tree.delete(row)
        for tool in sort_tools(list(self.tools_by_id.values()), self.sort_column, self.sort_descending):
            self.tree.insert(
                "",
                tk.END,
                iid=str(tool.id),
                values=(
                    tool.name,
                    tool.category,
                    format_range(tool.range_min, tool.range_max, tool.range_unit),
                    tool.serial_number or "",
                    tool.asset_tag or "",
                    tool.next_calibration_due_on.isoformat() if tool.next_calibration_due_on else "",
                    tool.status,
                ),
            )
        keep = [iid for iid in selection if self.tree.exists(iid)]
        if keep:
            self.tree.selection_set(keep)
            self.tree.see(keep[0])

    def find_and_edit_by_asset_tag(self) -> None:
        asset_tag = self.asset_tag_search.get().strip()
        if not asset_tag:
            return
        try:
            tool = self.store.find_tool_by_asset_tag(asset_tag)
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unable to search inventory", str(error), parent=self)
            return
        if tool is None:
            messagebox.showinfo(
                "Tool not found", f'No tool found with asset tag "{asset_tag}".', parent=self
            )
            return
        self.asset_tag_search.delete(0, tk.END)
        self.open_edit_dialog(tool)

    def open_edit_dialog_for_selection(self) -> None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("No tool selected", "Select a tool to edit.", parent=self)
            return
        tool = self.tools_by_id.get(selected[0])
        if tool is not None:
            self.open_edit_dialog(tool)

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "metrology_library.tool"

    def _tool_editor_values(self, editor: dict[str, object] | None = None) -> dict[str, str]:
        editor = editor or self._active_editor
        if editor is None:
            return {}
        entries = editor["entries"]  # type: ignore[assignment]
        values = {key: widget.get() for key, widget in entries.items()}  # type: ignore[attr-defined, union-attr]
        values["description"] = editor["description"].get("1.0", tk.END).strip()  # type: ignore[union-attr]
        values["status"] = editor["status"].get()  # type: ignore[union-attr]
        return values

    def _write_tool_editor_values(self, editor: dict[str, object], values: dict[str, object]) -> None:
        entries = editor["entries"]  # type: ignore[assignment]
        for key, value in values.items():
            text = "" if value is None else str(value)
            if key in entries:
                widget = entries[key]  # type: ignore[index]
                state = str(widget.cget("state")) if hasattr(widget, "cget") else ""
                if state == "readonly":
                    widget.configure(state="normal")
                widget.delete(0, tk.END)
                widget.insert(0, text)
                if state == "readonly":
                    widget.configure(state="readonly")
        if "description" in values:
            editor["description"].delete("1.0", tk.END)  # type: ignore[union-attr]
            editor["description"].insert("1.0", str(values.get("description") or ""))  # type: ignore[union-attr]
        if "status" in values:
            editor["status"].set(str(values["status"]))  # type: ignore[union-attr]

    def _register_tool_editor(
        self,
        *,
        mode: str,
        dialog: tk.Toplevel,
        entries: dict[str, tk.Widget],
        description: tk.Text,
        status: ttk.Combobox,
        save_callback,
        title: str,
        tool_id: str | None = None,
    ) -> dict[str, object]:
        editor: dict[str, object] = {
            "mode": mode,
            "dialog": dialog,
            "entries": entries,
            "description": description,
            "status": status,
            "save": save_callback,
            "title": title,
            "tool_id": tool_id,
        }
        editor["initial"] = self._tool_editor_values(editor)
        self._active_editor = editor
        return editor

    def _wait_for_tool_editor(self, editor: dict[str, object]) -> None:
        try:
            self.wait_window(editor["dialog"])  # type: ignore[arg-type]
        finally:
            if self._active_editor is editor:
                self._active_editor = None

    def _close_active_editor(self) -> None:
        editor = self._active_editor
        self._active_editor = None
        if editor is not None:
            try:
                editor["dialog"].destroy()  # type: ignore[union-attr]
            except tk.TclError:
                pass

    def has_unsaved_changes(self) -> bool:
        return self._active_editor is not None and self._tool_editor_values() != self._active_editor["initial"]

    def session_title(self) -> str:
        if self._active_editor is None:
            return "Metrology tool editor"
        values = self._tool_editor_values()
        return f"Metrology - {values.get('name') or self._active_editor['title']}"

    def session_save(self) -> None:
        if self._active_editor is not None:
            self._active_editor["save"]()  # type: ignore[operator]

    def session_draft(self) -> dict:
        if self._active_editor is None:
            return {}
        return {
            "mode": self._active_editor["mode"],
            "tool_id": self._active_editor["tool_id"],
            "fields": self._tool_editor_values(),
        }

    def session_restore(self, draft: dict) -> None:
        if self._active_editor is not None:
            self._close_active_editor()
        mode = str(draft.get("mode") or "add")
        fields = dict(draft.get("fields", {}))
        if mode == "edit" and draft.get("tool_id"):
            try:
                tool = self.store.get_tool(UUID(str(draft["tool_id"])))
            except (RuntimeError, OSError, ValueError):
                tool = None
            if tool is not None:
                self.open_edit_dialog(tool, initial_fields=fields, wait=False)
            else:
                self.open_add_dialog(initial_fields=fields, wait=False)
        else:
            self.open_add_dialog(initial_fields=fields, wait=False)
        if self._active_editor is not None:
            self._active_editor["initial"] = {}

    def open_add_dialog(self, *, initial_fields: dict[str, object] | None = None, wait: bool = True) -> None:
        parent = self.winfo_toplevel()
        try:
            lookup_lists = self.store.load_lookup_lists()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unable to load lookup lists", str(error), parent=parent)
            return
        dialog = tk.Toplevel(parent)
        dialog.title("Add Inspection Tool")
        dialog.transient(parent)
        dialog.resizable(False, False)

        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)
        fields = (
            ("Asset Tag (assigned on save)", "asset_tag"),
            ("Name *", "name"),
            ("Category *", "category"),
            ("Manufacturer", "manufacturer"),
            ("Model", "model"),
            ("Serial Number", "serial_number"),
            ("Calibration Interval (days)", "calibration_interval_days"),
            ("Last Calibrated (YYYY-MM-DD)", "last_calibrated_on"),
            ("Next Calibration Due (YYYY-MM-DD)", "next_calibration_due_on"),
            ("Range Min", "range_min"),
            ("Range Max", "range_max"),
            ("Range Unit", "range_unit"),
        )
        entries: dict[str, tk.Widget] = {}
        for row, (label, key) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 12), pady=4)
            if key == "asset_tag":
                entry = ttk.Entry(form, width=38)
                entry.configure(state="readonly")
            else:
                entry = _make_field_widget(form, key, lookup_lists=lookup_lists, store=self.store)
            entry.grid(row=row, column=1, sticky=tk.EW, pady=4)
            entries[key] = entry

        def refresh_tag_preview() -> None:
            try:
                preview = self.store.preview_asset_tag(entries["category"].get())
            except (RuntimeError, OSError, ValueError):
                preview = ""
            tag_entry = entries["asset_tag"]
            tag_entry.configure(state="normal")
            tag_entry.delete(0, tk.END)
            tag_entry.insert(0, preview)
            tag_entry.configure(state="readonly")

        suggested_name = {"value": ""}

        def refresh_suggested_name(*_event: object) -> None:
            range_min_value = _try_parse_float(entries["range_min"].get())
            range_max_value = _try_parse_float(entries["range_max"].get())
            range_unit_value = entries["range_unit"].get().strip()
            range_text = format_range(range_min_value, range_max_value, range_unit_value)
            new_suggestion = build_suggested_name(
                entries["category"].get(), entries["manufacturer"].get(), range_text
            )

            current_name = entries["name"].get()
            if current_name.strip() in ("", suggested_name["value"].strip()):
                entries["name"].delete(0, tk.END)
                entries["name"].insert(0, new_suggestion)
            suggested_name["value"] = new_suggestion

        for key in ("category", "manufacturer", "range_min", "range_max", "range_unit"):
            entries[key].bind("<KeyRelease>", refresh_suggested_name)
            entries[key].bind("<<ComboboxSelected>>", refresh_suggested_name)
        for event in ("<KeyRelease>", "<<ComboboxSelected>>"):
            entries["category"].bind(event, lambda _event: refresh_tag_preview(), add="+")
        refresh_suggested_name()
        refresh_tag_preview()

        status_row = len(fields)
        ttk.Label(
            form,
            text="Leave Range Min/Max/Unit blank for comparative instruments (e.g. dial indicators).",
            font=("", 8),
            style="Hint.TLabel",
        ).grid(row=status_row, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))

        status_row += 1
        ttk.Label(form, text="Status").grid(row=status_row, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        status = ttk.Combobox(form, values=("serviceable", "maintenance", "retired"), state="readonly", width=35)
        status.set("serviceable")
        status.grid(row=status_row, column=1, sticky=tk.EW, pady=4)

        description_row = status_row + 1
        ttk.Label(form, text="Description").grid(row=description_row, column=0, sticky=tk.NW, padx=(0, 12), pady=4)
        description = tk.Text(form, width=38, height=4, wrap=tk.WORD)
        description.grid(row=description_row, column=1, sticky=tk.EW, pady=4)
        form.columnconfigure(1, weight=1)

        def save_tool() -> None:
            values = {key: entry.get() for key, entry in entries.items()}
            values["description"] = description.get("1.0", tk.END).strip()
            values["status"] = status.get()
            previewed_tag = values["asset_tag"]
            try:
                tool_values = build_tool_values(values)
                added = self.store.add_tool(tool_values)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Unable to add tool", str(error), parent=dialog)
                return

            if self._active_editor and self._active_editor.get("dialog") is dialog:
                self._active_editor = None
            dialog.destroy()
            self.refresh_tools()
            if added.asset_tag != previewed_tag:
                messagebox.showinfo(
                    "Asset Tag Assigned",
                    f"Another user added a tool first, so this tool was assigned {added.asset_tag}.",
                    parent=parent,
                )

        actions = ttk.Frame(form)
        actions.grid(row=description_row + 1, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save Tool", command=save_tool).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.bind("<Return>", lambda _event: save_tool())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        editor = self._register_tool_editor(
            mode="add",
            dialog=dialog,
            entries=entries,
            description=description,
            status=status,
            save_callback=save_tool,
            title="Add Inspection Tool",
        )
        if initial_fields:
            self._write_tool_editor_values(editor, initial_fields)
            refresh_tag_preview()
            editor["initial"] = self._tool_editor_values(editor)
        entries["name"].focus_set()
        if wait:
            self._wait_for_tool_editor(editor)

    def open_edit_dialog(
        self, tool: InspectionTool, *, initial_fields: dict[str, object] | None = None, wait: bool = True
    ) -> None:
        parent = self.winfo_toplevel()
        try:
            lookup_lists = self.store.load_lookup_lists()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unable to load lookup lists", str(error), parent=parent)
            return
        dialog = tk.Toplevel(parent)
        dialog.title(f"Edit Inspection Tool - {tool.asset_tag or tool.name}")
        dialog.transient(parent)
        dialog.resizable(False, False)

        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)
        initial_values = tool.to_dict()

        ttk.Label(form, text="Asset Tag").grid(row=0, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        asset_tag_entry = ttk.Entry(form, width=38)
        asset_tag_entry.insert(0, tool.asset_tag or "")
        asset_tag_entry.configure(state="readonly")
        asset_tag_entry.grid(row=0, column=1, sticky=tk.EW, pady=4)

        fields = (
            ("Name *", "name"),
            ("Category *", "category"),
            ("Manufacturer", "manufacturer"),
            ("Model", "model"),
            ("Serial Number", "serial_number"),
            ("Calibration Interval (days)", "calibration_interval_days"),
            ("Range Min", "range_min"),
            ("Range Max", "range_max"),
            ("Range Unit", "range_unit"),
        )
        entries: dict[str, tk.Widget] = {"asset_tag": asset_tag_entry}
        for offset, (label, key) in enumerate(fields, start=1):
            ttk.Label(form, text=label).grid(row=offset, column=0, sticky=tk.W, padx=(0, 12), pady=4)
            widget = _make_field_widget(
                form, key, initial_values.get(key) or "", lookup_lists=lookup_lists, store=self.store,
            )
            widget.grid(row=offset, column=1, sticky=tk.EW, pady=4)
            entries[key] = widget

        status_row = len(fields) + 1
        ttk.Label(form, text="Status").grid(row=status_row, column=0, sticky=tk.W, padx=(0, 12), pady=4)
        status = ttk.Combobox(form, values=("serviceable", "maintenance", "retired"), state="readonly", width=35)
        status.set(tool.status)
        status.grid(row=status_row, column=1, sticky=tk.EW, pady=4)

        description_row = status_row + 1
        ttk.Label(form, text="Description").grid(row=description_row, column=0, sticky=tk.NW, padx=(0, 12), pady=4)
        description = tk.Text(form, width=38, height=4, wrap=tk.WORD)
        description.insert("1.0", tool.description or "")
        description.grid(row=description_row, column=1, sticky=tk.EW, pady=4)
        form.columnconfigure(1, weight=1)

        separator_row = description_row + 1
        ttk.Separator(form, orient=tk.HORIZONTAL).grid(
            row=separator_row, column=0, columnspan=2, sticky=tk.EW, pady=(12, 8)
        )

        heading_row = separator_row + 1
        ttk.Label(form, text="Calibration / Qualification History", font=("", 10, "bold")).grid(
            row=heading_row, column=0, columnspan=2, sticky=tk.W
        )

        current_status_row = heading_row + 1
        current_status_label = ttk.Label(form, text="")
        current_status_label.grid(row=current_status_row, column=0, columnspan=2, sticky=tk.W, pady=(4, 8))

        def refresh_current_status_label(current_tool: InspectionTool) -> None:
            last = current_tool.last_calibrated_on.isoformat() if current_tool.last_calibrated_on else "-"
            due = current_tool.next_calibration_due_on.isoformat() if current_tool.next_calibration_due_on else "-"
            current_status_label.configure(text=f"Last Calibrated: {last}    Next Due: {due}")

        refresh_current_status_label(tool)

        history_row = current_status_row + 1
        history_columns = ("performed_on", "next_due_on", "performed_by", "certificate_number", "offset_notes", "pdf")
        history_tree = ttk.Treeview(
            form, columns=history_columns, show="headings", height=5, selectmode="browse"
        )
        history_headings = {
            "performed_on": "Performed",
            "next_due_on": "Next Due",
            "performed_by": "Performed By",
            "certificate_number": "Certificate #",
            "offset_notes": "Offset/Deviation",
            "pdf": "PDF",
        }
        history_widths = {
            "performed_on": 90,
            "next_due_on": 90,
            "performed_by": 110,
            "certificate_number": 110,
            "offset_notes": 150,
            "pdf": 60,
        }
        for column in history_columns:
            history_tree.heading(column, text=history_headings[column])
            history_tree.column(column, width=history_widths[column], minwidth=60, anchor=tk.W)
        history_tree.grid(row=history_row, column=0, columnspan=2, sticky=tk.EW, pady=(0, 8))

        def refresh_history() -> None:
            for row in history_tree.get_children():
                history_tree.delete(row)
            try:
                events = self.store.list_calibration_events(tool.id)
            except (RuntimeError, OSError) as error:
                messagebox.showerror("Unable to load calibration history", str(error), parent=dialog)
                return
            for event in events:
                history_tree.insert(
                    "",
                    tk.END,
                    iid=str(event.id),
                    values=(
                        event.performed_on.isoformat(),
                        event.next_due_on.isoformat() if event.next_due_on else "",
                        event.performed_by or "",
                        event.certificate_number or "",
                        event.offset_notes or "",
                        "Attached" if event.certificate_path else "",
                    ),
                )

        refresh_history()

        def record_new_calibration() -> None:
            updated_tool = self.open_record_calibration_dialog(dialog, tool)
            if updated_tool is not None:
                refresh_current_status_label(updated_tool)
                refresh_history()
                self.refresh_tools()

        record_button_row = history_row + 1
        certificate_actions = ttk.Frame(form)
        certificate_actions.grid(
            row=record_button_row, column=0, columnspan=2, sticky=tk.W, pady=(0, 8)
        )
        ttk.Button(certificate_actions, text="Record New Calibration...", command=record_new_calibration).pack(side=tk.LEFT)

        def certificate_action(*, attach: bool) -> None:
            selected = history_tree.selection()
            if not selected:
                messagebox.showerror("Calibration certificate", "Select a calibration event first.", parent=dialog)
                return
            try:
                event_id = UUID(selected[0])
                if attach:
                    source = filedialog.askopenfilename(
                        parent=dialog, title="Attach Calibration Certificate",
                        filetypes=[("PDF certificates", "*.pdf")],
                    )
                    if not source:
                        return
                    self.store.attach_calibration_certificate(event_id, source)
                    refresh_history()
                    history_tree.selection_set(str(event_id))
                else:
                    event = self.store.get_calibration_event(event_id)
                    if event is None:
                        raise db.DatabaseError("The calibration event no longer exists.")
                    certificates.open_calibration_certificate(event)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Unable to access calibration certificate", str(error), parent=dialog)

        ttk.Button(certificate_actions, text="Attach PDF...", command=lambda: certificate_action(attach=True)).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(certificate_actions, text="View PDF", command=lambda: certificate_action(attach=False)).pack(
            side=tk.LEFT, padx=(8, 0)
        )

        def save_tool() -> None:
            values = {key: entries[key].get() for key in entries if key != "asset_tag"}
            values["asset_tag"] = tool.asset_tag or ""
            values["description"] = description.get("1.0", tk.END).strip()
            values["status"] = status.get()
            values["last_calibrated_on"] = tool.last_calibrated_on.isoformat() if tool.last_calibrated_on else ""
            values["next_calibration_due_on"] = (
                tool.next_calibration_due_on.isoformat() if tool.next_calibration_due_on else ""
            )
            try:
                tool_values = build_tool_values(values)
                self.store.update_tool(tool.id, tool_values, expected_updated_at=tool.updated_at)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Unable to save tool", str(error), parent=dialog)
                return

            if self._active_editor and self._active_editor.get("dialog") is dialog:
                self._active_editor = None
            dialog.destroy()
            self.refresh_tools()

        actions_row = record_button_row + 1
        actions = ttk.Frame(form)
        actions.grid(row=actions_row, column=0, columnspan=2, sticky=tk.E, pady=(4, 0))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save Changes", command=save_tool).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()
        editor = self._register_tool_editor(
            mode="edit",
            dialog=dialog,
            entries=entries,
            description=description,
            status=status,
            save_callback=save_tool,
            title="Edit Inspection Tool",
            tool_id=str(tool.id),
        )
        if initial_fields:
            self._write_tool_editor_values(editor, initial_fields)
            editor["initial"] = self._tool_editor_values(editor)
        entries["name"].focus_set()
        if wait:
            self._wait_for_tool_editor(editor)

    def open_record_calibration_dialog(
        self, parent_dialog: tk.Toplevel, tool: InspectionTool
    ) -> InspectionTool | None:
        dialog = tk.Toplevel(parent_dialog)
        dialog.title("Record New Calibration")
        dialog.transient(parent_dialog)
        dialog.resizable(False, False)

        form = ttk.Frame(dialog, padding=16)
        form.pack(fill=tk.BOTH, expand=True)

        def suggested_next_due(performed_on: date) -> str:
            if not tool.calibration_interval_days:
                return ""
            return (performed_on + timedelta(days=tool.calibration_interval_days)).isoformat()

        default_next_due = suggested_next_due(date.today())

        fields = (
            ("Performed On (YYYY-MM-DD) *", "performed_on", date.today().isoformat()),
            ("Next Due (YYYY-MM-DD)", "next_due_on", default_next_due),
            ("Performed By / Vendor", "performed_by", ""),
            ("Certificate / Reference #", "certificate_number", ""),
            ("Offset / Deviation Notes", "offset_notes", ""),
        )
        entries: dict[str, tk.Entry] = {}
        for row, (label, key, initial) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 12), pady=4)
            entry = ttk.Entry(form, width=38)
            entry.insert(0, initial)
            entry.grid(row=row, column=1, sticky=tk.EW, pady=4)
            entries[key] = entry

        next_due_manually_edited = {"value": False}

        def refresh_next_due(_event=None) -> None:
            if next_due_manually_edited["value"]:
                return
            try:
                performed_on = date.fromisoformat(entries["performed_on"].get().strip())
            except ValueError:
                return
            entries["next_due_on"].delete(0, tk.END)
            entries["next_due_on"].insert(0, suggested_next_due(performed_on))

        entries["performed_on"].bind("<FocusOut>", refresh_next_due)
        entries["performed_on"].bind("<KeyRelease>", refresh_next_due)
        entries["next_due_on"].bind(
            "<KeyRelease>",
            lambda _event: next_due_manually_edited.__setitem__("value", True),
        )

        notes_row = len(fields)
        ttk.Label(form, text="Notes").grid(row=notes_row, column=0, sticky=tk.NW, padx=(0, 12), pady=4)
        notes = tk.Text(form, width=38, height=4, wrap=tk.WORD)
        notes.grid(row=notes_row, column=1, sticky=tk.EW, pady=4)
        form.columnconfigure(1, weight=1)

        certificate_source = tk.StringVar(dialog)
        certificate_row = notes_row + 1
        ttk.Label(form, text="Certificate PDF (optional)").grid(
            row=certificate_row, column=0, sticky=tk.W, padx=(0, 12), pady=4
        )
        certificate_controls = ttk.Frame(form)
        certificate_controls.grid(row=certificate_row, column=1, sticky=tk.EW, pady=4)
        ttk.Entry(certificate_controls, textvariable=certificate_source, width=30).pack(side=tk.LEFT)

        def choose_certificate() -> None:
            source = filedialog.askopenfilename(
                parent=dialog, title="Choose Calibration Certificate",
                filetypes=[("PDF certificates", "*.pdf")],
            )
            if source:
                certificate_source.set(source)

        ttk.Button(certificate_controls, text="Browse...", command=choose_certificate).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(certificate_controls, text="Clear", command=lambda: certificate_source.set("")).pack(side=tk.LEFT)

        result: dict[str, InspectionTool | None] = {"tool": None}

        def save_event() -> None:
            performed_text = entries["performed_on"].get().strip()
            next_due_text = entries["next_due_on"].get().strip()
            try:
                if not performed_text:
                    raise ValueError("Performed On is required.")
                performed_on = date.fromisoformat(performed_text)
                next_due_on = date.fromisoformat(next_due_text) if next_due_text else None
            except ValueError as error:
                messagebox.showerror("Unable to record calibration", str(error), parent=dialog)
                return

            values = {
                "performed_on": performed_on,
                "next_due_on": next_due_on,
                "performed_by": entries["performed_by"].get().strip() or None,
                "certificate_number": entries["certificate_number"].get().strip() or None,
                "offset_notes": entries["offset_notes"].get().strip() or None,
                "notes": notes.get("1.0", tk.END).strip() or None,
            }
            try:
                event = self.store.record_calibration_event(
                    tool.id, values, certificate_source.get().strip() or None
                )
                updated_tool = replace(
                    tool, last_calibrated_on=event.performed_on,
                    next_calibration_due_on=event.next_due_on, updated_at=event.created_at,
                )
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Unable to record calibration", str(error), parent=dialog)
                return

            result["tool"] = updated_tool
            dialog.destroy()

        actions = ttk.Frame(form)
        actions.grid(row=certificate_row + 1, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save Calibration", command=save_event).pack(side=tk.RIGHT, padx=(0, 8))

        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent_dialog)
        dialog.grab_set()
        entries["performed_on"].focus_set()
        self.wait_window(dialog)
        return result["tool"]

    def show_selected_tool(self) -> None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("No tool selected", "Select a tool to view its details.", parent=self)
            return
        tool = self.tools_by_id.get(selected[0])
        if tool is None:
            return

        parent = self.winfo_toplevel()
        dialog = tk.Toplevel(parent)
        dialog.title("Inspection Tool Details")
        dialog.transient(parent)
        details = ttk.Frame(dialog, padding=16)
        details.pack(fill=tk.BOTH, expand=True)
        for row, (name, value) in enumerate(tool.to_dict().items()):
            ttk.Label(details, text=f"{name.replace('_', ' ').title()}:", font=("", 9, "bold")).grid(
                row=row, column=0, sticky=tk.NW, padx=(0, 12), pady=3
            )
            ttk.Label(details, text=value if value is not None else "-", wraplength=420, justify=tk.LEFT).grid(
                row=row, column=1, sticky=tk.W, pady=3
            )
        ttk.Button(details, text="Close", command=dialog.destroy).grid(
            row=len(tool.to_dict()), column=1, sticky=tk.E, pady=(12, 0)
        )
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        center_window(dialog, parent)
        dialog.grab_set()

