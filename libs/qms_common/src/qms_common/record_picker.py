"""Shared searchable, sortable record lists and modal selection dialogs."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from tkinter import messagebox, ttk

from .gui_helpers import center_window
from .search_field import SearchResult, Suggestions, matching_records, record_matches

Columns = Sequence[tuple[str, str, int]]
Record = Mapping[str, object]


def sort_value(value: object) -> tuple[int, object]:
    text = str(value if value is not None else "").strip()
    try:
        number = Decimal(text.removeprefix("$").replace(",", ""))
        if number.is_finite():
            return (0, number)
    except InvalidOperation:
        pass
    return (1, text.casefold())


ALL_CUSTOMERS = "(All customers)"


class RecordList(ttk.Frame):
    def __init__(
        self, parent: tk.Misc, records: Sequence[Record], columns: Columns,
        search_keys: Sequence[str] | None = None, *, search_label: str = "Search:",
        selectmode: str = "browse", customer_filter: bool = False,
    ) -> None:
        super().__init__(parent)
        self.records = list(records)
        self.columns = columns
        self.search_keys = tuple(dict.fromkeys([*(c[0] for c in columns), *(search_keys or ())]))
        self.sort_column = columns[0][0]
        self.sort_reverse = False
        self.search_var = tk.StringVar(self)
        self.customer_var = tk.StringVar(self, value=ALL_CUSTOMERS)
        self.customer_combo: ttk.Combobox | None = None
        search_row = ttk.Frame(self)
        search_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(search_row, text=search_label).pack(side=tk.LEFT)
        self.search_entry = ttk.Entry(search_row, textvariable=self.search_var)
        self.search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        if customer_filter:
            ttk.Label(search_row, text="Customer:").pack(side=tk.LEFT, padx=(12, 0))
            self.customer_combo = ttk.Combobox(
                search_row, textvariable=self.customer_var, state="readonly", width=26,
                values=[ALL_CUSTOMERS],
            )
            self.customer_combo.pack(side=tk.LEFT, padx=(8, 0))
            self.customer_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        table = ttk.Frame(self)
        table.pack(fill=tk.BOTH, expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            table, columns=[c[0] for c in columns], show="headings", selectmode=selectmode,
        )
        for key, title, width in columns:
            self.tree.heading(key, text=title, command=lambda c=key: self.sort_by(c))
            self.tree.column(key, width=width, minwidth=70, anchor=tk.W)
        self.tree.grid(row=0, column=0, sticky=tk.NSEW)
        vertical = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.tree.yview)
        vertical.grid(row=0, column=1, sticky=tk.NS)
        horizontal = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky=tk.EW)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.search_var.trace_add("write", lambda *_: self.refresh())
        self.search_entry.bind("<Down>", self._focus_results)
        self.refresh()

    def customer_choices(self) -> list[str]:
        """Each customer in the list once (ignoring capitals and spacing), alphabetically."""
        names: dict[str, str] = {}
        for record in self.records:
            name = str(record.get("customer") or "").strip()
            if name:
                names.setdefault(name.casefold(), name)
        return [names[key] for key in sorted(names)]

    def _update_customer_choices(self) -> None:
        if self.customer_combo is None:
            return
        choices = self.customer_choices()
        if self.customer_var.get() not in (ALL_CUSTOMERS, *choices):
            # The chosen customer is no longer in the list, e.g. after changing the other filter.
            self.customer_var.set(ALL_CUSTOMERS)
        values = [ALL_CUSTOMERS, *choices]
        if list(self.customer_combo.cget("values")) != values:
            self.customer_combo.configure(values=values)

    def _customer_matches(self, record: Record) -> bool:
        chosen = self.customer_var.get()
        if self.customer_combo is None or chosen == ALL_CUSTOMERS:
            return True
        return str(record.get("customer") or "").strip().casefold() == chosen.casefold()

    def filtered_records(self) -> list[Record]:
        records = [
            record for record in self.records
            if self._customer_matches(record)
            and record_matches(self.search_var.get(), record, self.search_keys)
        ]
        return sorted(
            records, key=lambda record: sort_value(record.get(self.sort_column, "")),
            reverse=self.sort_reverse,
        )

    def refresh(self) -> None:
        self._update_customer_choices()
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for record in self.filtered_records():
            self.tree.insert(
                "", tk.END, iid=str(record["id"]),
                values=tuple(record.get(key, "") for key, _title, _width in self.columns),
            )
        remaining = [key for key in selected if self.tree.exists(key)]
        if remaining:
            self.tree.selection_set(remaining)
            self.tree.focus(remaining[0])
        for key, title, _width in self.columns:
            suffix = (" [v]" if self.sort_reverse else " [^]") if key == self.sort_column else ""
            self.tree.heading(key, text=title + suffix)

    def sort_by(self, column: str) -> None:
        self.sort_reverse = not self.sort_reverse if self.sort_column == column else False
        self.sort_column = column
        self.refresh()

    def enable_typeahead(self, value_key: str) -> Suggestions:
        def pick(result: SearchResult) -> None:
            if not any(str(record["id"]) == result.id for record in self.records):
                raise ValueError("This record is no longer available. Refresh the list and search again.")
            self.search_var.set(result.value)
            self.tree.selection_set(result.id)
            self.tree.focus(result.id)
            self.tree.see(result.id)

        self.search_entry.unbind("<Down>")
        return Suggestions(
            self.search_entry, self.search_var,
            lambda query: matching_records(
                query, self.records, value_key=value_key, label_keys=self.search_keys,
            ), pick,
        )

    def _focus_results(self, _event: tk.Event) -> str:
        children = self.tree.get_children()
        if children:
            key = self.tree.selection()[0] if self.tree.selection() else children[0]
            self.tree.selection_set(key)
            self.tree.focus(key)
            self.tree.see(key)
            self.tree.focus_set()
        return "break"


class RecordPicker:
    def __init__(
        self, parent: tk.Misc, title: str, records: Sequence[Record], columns: Columns,
        search_keys: Sequence[str] | None = None, search_label: str = "Search:",
        action_label: str = "Select", *, multiple: bool = False,
        preselect: Sequence[str] = (), prompt: str = "",
        filter_toggle: tuple[str, Callable[[Record], bool]] | None = None,
        filter_when_checked: bool = False, filter_checked_by_default: bool = False,
    ) -> None:
        self.result: str | None = None
        self.selected_ids: list[str] = []
        self._dialog = tk.Toplevel(parent)
        self._dialog.title(title)
        self._dialog.transient(parent.winfo_toplevel())
        self._dialog.geometry("820x420")
        self._dialog.minsize(620, 300)
        frame = ttk.Frame(self._dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        if prompt:
            ttk.Label(frame, text=prompt, wraplength=760).pack(anchor=tk.W, pady=(0, 8))
        initial_records = records
        if filter_toggle is not None and filter_checked_by_default == filter_when_checked:
            initial_records = [record for record in records if filter_toggle[1](record)]
        self.listing = RecordList(
            frame, initial_records, columns, search_keys, search_label=search_label,
            selectmode="extended" if multiple else "browse",
            customer_filter=any(key == "customer" for key, _title, _width in columns),
        )
        self.listing.pack(fill=tk.BOTH, expand=True)
        if filter_toggle is not None:
            label, predicate = filter_toggle
            self.show_all = tk.BooleanVar(self._dialog, value=filter_checked_by_default)

            def apply_filter() -> None:
                self.listing.records = [
                    record for record in records
                    if self.show_all.get() != filter_when_checked or predicate(record)
                ]
                self.listing.refresh()

            ttk.Checkbutton(frame, text=label, variable=self.show_all, command=apply_filter).pack(anchor=tk.W)
        self.tree = self.listing.tree
        self.search_var = self.listing.search_var
        self.customer_var = self.listing.customer_var
        if preselect:
            self.tree.selection_set([key for key in preselect if self.tree.exists(key)])
        actions = ttk.Frame(self._dialog, padding=(12, 0, 12, 12))
        actions.pack(fill=tk.X)
        ttk.Button(actions, text="Cancel", command=self._dialog.destroy).pack(side=tk.RIGHT)
        ttk.Button(actions, text=action_label, command=self._select).pack(side=tk.RIGHT, padx=(0, 8))
        self.tree.bind("<Double-1>", self._double_click)
        self._dialog.bind("<Return>", lambda _event: self._select())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        previous_grab = self._dialog.grab_current()
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        self.listing.search_entry.focus_set()
        self._dialog.wait_window()
        if previous_grab is not None and previous_grab.winfo_exists():
            previous_grab.grab_set()

    def _double_click(self, event: tk.Event) -> None:
        if self.tree.identify_region(event.x, event.y) in ("cell", "tree"):
            self._select()

    def _select(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Select Record", "Select a record first.", parent=self._dialog)
            return
        self.selected_ids = list(selection)
        self.result = selection[0]
        self._dialog.destroy()
