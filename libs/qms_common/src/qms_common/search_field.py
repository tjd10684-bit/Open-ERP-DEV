"""Non-modal type-ahead suggestions for record input fields."""

from __future__ import annotations

import logging
import tkinter as tk
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from tkinter import messagebox, ttk

from . import window_geometry

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SearchResult:
    id: str
    label: str
    value: str


def record_matches(query: str, record: Mapping[str, object], keys: Sequence[str]) -> bool:
    text = " ".join(str(record.get(key, "") or "") for key in keys).casefold()
    return all(word in text for word in query.casefold().split())


def matching_records(
    query: str, records: Iterable[Mapping[str, object]], *, value_key: str, label_keys: Sequence[str],
) -> list[SearchResult]:
    results = []
    for record in records:
        label = " | ".join(str(record.get(key, "") or "") for key in label_keys)
        if record_matches(query, record, label_keys):
            results.append(SearchResult(str(record["id"]), label, str(record.get(value_key, "") or "")))
    return results


class RecordSearch:
    """A search callback that reads its records once per visit to the field, then filters in memory.

    ``Suggestions`` calls :meth:`reset` whenever its field gains focus, so records saved since
    (here or on another PC) show up the next time the user clicks into the field.
    """

    def __init__(
        self, load: Callable[[], Iterable[Mapping[str, object]]], *, value_key: str, label_keys: Sequence[str],
    ) -> None:
        self.load = load
        self.value_key = value_key
        self.label_keys = label_keys
        self._records: list[Mapping[str, object]] | None = None

    def reset(self) -> None:
        self._records = None

    def __call__(self, query: str) -> list[SearchResult]:
        if self._records is None:
            self._records = list(self.load())
        return matching_records(query, self._records, value_key=self.value_key, label_keys=self.label_keys)


class SearchField(ttk.Entry):
    def __init__(
        self, parent: tk.Misc, *, textvariable: tk.StringVar,
        search: Callable[[str], Sequence[SearchResult]],
        on_pick: Callable[[SearchResult], bool | None],
        on_edit: Callable[[], None] | None = None, **kwargs,
    ) -> None:
        super().__init__(parent, textvariable=textvariable, **kwargs)
        self.suggestions = Suggestions(self, textvariable, search, on_pick, on_edit=on_edit)


class Suggestions:
    """Attach suggestions that follow their entry on its owner's monitor without taking focus."""

    def __init__(
        self, widget: ttk.Entry, variable: tk.StringVar,
        search: Callable[[str], Sequence[SearchResult]],
        on_pick: Callable[[SearchResult], bool | None], *,
        on_edit: Callable[[], None] | None = None,
    ) -> None:
        self.widget = widget
        self.variable = variable
        self.search = search
        self.on_pick = on_pick
        self.on_edit = on_edit
        self.selected: SearchResult | None = None
        self.results: list[SearchResult] = []
        self.popup: tk.Toplevel | None = None
        self.pending: str | None = None
        self._owner = widget.winfo_toplevel()
        self._position_bindings: list[tuple[str, str]] = []
        self._picking = False
        self.trace = variable.trace_add("write", self._changed)
        widget.bind("<Down>", lambda event: self.move(1), add="+")
        widget.bind("<Up>", lambda event: self.move(-1), add="+")
        widget.bind("<Return>", self.accept, add="+")
        widget.bind("<KP_Enter>", self.accept, add="+")
        widget.bind("<Escape>", self.escape, add="+")
        widget.bind("<FocusOut>", lambda event: self.hide(), add="+")
        widget.bind("<FocusIn>", self._focused, add="+")
        widget.bind("<Destroy>", self._destroy, add="+")

    def _focused(self, _event=None) -> None:
        reset = getattr(self.search, "reset", None)
        if reset is not None:
            reset()

    def _changed(self, *_args) -> None:
        if self._picking:
            return
        self.selected = None
        self.hide()
        if self.on_edit is not None:
            self.on_edit()
        if self._has_focus() and self.variable.get().strip():
            self.pending = self.widget.after(150, self.show)

    def _has_focus(self) -> bool:
        # Native combobox popdowns have Tcl paths but no Python widget objects.
        return str(self.widget.tk.call("focus")) == str(self.widget)

    def show(self) -> None:
        if self.pending is not None:
            self.widget.after_cancel(self.pending)
            self.pending = None
        if not self.widget.winfo_exists() or not self.widget.winfo_ismapped() or not self._has_focus():
            return
        try:
            results = self.search(self.variable.get())
        except (RuntimeError, OSError, ValueError, tk.TclError) as error:
            logger.exception("Type-ahead record search failed")
            self.hide()
            messagebox.showerror("Record Search", f"Could not search records:\n{error}", parent=self.widget)
            return
        self.results = list(results[:50])
        if not self.results:
            self.hide()
            return
        if self.popup is None:
            self.popup = tk.Toplevel(self.widget)
            self.popup.withdraw()
            self.popup.overrideredirect(True)
            self.popup.transient(self._owner)
            self.listbox = tk.Listbox(self.popup, exportselection=False, takefocus=False)
            self.listbox.pack(fill=tk.BOTH, expand=True)
            self.status = ttk.Label(self.popup, padding=3)
            self.status.pack(fill=tk.X)
            self.listbox.bind("<ButtonPress-1>", self._click)
            # Toplevel bindings also see layout/unmap events from their child widgets.
            for sequence in ("<Configure>", "<Unmap>"):
                binding = self._owner.bind(sequence, self._position_popup, add="+")
                self._position_bindings.append((sequence, binding))
        self.status.configure(text=(
            f"Showing 50 of {len(results)} matches - keep typing to narrow the list."
            if len(results) > 50 else f"{len(results)} match(es)"
        ))
        self.listbox.delete(0, tk.END)
        for result in self.results:
            self.listbox.insert(tk.END, result.label)
        self.listbox.selection_set(0)
        self._position_popup()
        if self.popup is not None:
            self.popup.deiconify()
            self.popup.lift()

    def _position_popup(self, _event=None) -> None:
        if self.popup is None:
            return
        if not self.widget.winfo_ismapped():
            self.hide()
            return
        left, top, right, bottom = window_geometry._work_area(self.widget)
        width = min(max(self.widget.winfo_width(), 580), right - left)
        height = min(min(len(self.results), 8) * 22 + 30, bottom - top)
        x = max(left, min(self.widget.winfo_rootx(), right - width))
        y = self.widget.winfo_rooty() + self.widget.winfo_height()
        if y + height > bottom:
            y = self.widget.winfo_rooty() - height
        y = max(top, min(y, bottom - height))
        self.popup.geometry(f"{width}x{height}+{x}+{y}")

    def move(self, step: int) -> str:
        if self.popup is None:
            self.show()
            return "break"
        selected = self.listbox.curselection()
        index = max(0, min(len(self.results) - 1, (selected[0] if selected else 0) + step))
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(index)
        self.listbox.see(index)
        return "break"

    def accept(self, _event=None) -> str | None:
        if self.popup is None:
            return None
        selected = self.listbox.curselection()
        if not selected:
            return "break"
        result = self.results[selected[0]]
        before = self.variable.get()
        self.hide()
        self._picking = True
        try:
            if self.on_pick(result) is not False:
                if self.variable.get() == before:
                    self.variable.set(result.value)
                self.selected = SearchResult(result.id, result.label, self.variable.get())
                self.widget.icursor(tk.END)
        except (RuntimeError, OSError, ValueError, tk.TclError) as error:
            logger.exception("Type-ahead record selection failed")
            messagebox.showerror("Record Search", f"Could not load the selected record:\n{error}", parent=self.widget)
        finally:
            self._picking = False
        return "break"

    def _click(self, event: tk.Event) -> str:
        index = self.listbox.nearest(event.y)
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(index)
        self.accept()
        self.widget.focus_set()
        return "break"

    def escape(self, _event=None) -> str | None:
        visible = self.popup is not None or self.pending is not None
        self.hide()
        return "break" if visible else None

    def hide(self) -> None:
        if self.pending is not None:
            self.widget.after_cancel(self.pending)
            self.pending = None
        for sequence, binding in self._position_bindings:
            self._owner.unbind(sequence, binding)
        self._position_bindings.clear()
        if self.popup is not None:
            self.popup.destroy()
            self.popup = None

    def _destroy(self, event: tk.Event) -> None:
        if event.widget == self.widget:
            self.hide()
            self.variable.trace_remove("write", self.trace)


def searchable_combobox(combo: ttk.Combobox, variable: tk.StringVar) -> Suggestions:
    """Keep the original full dropdown and selection callback, adding contains-search."""
    combo.configure(state="normal")

    def search(query: str) -> list[SearchResult]:
        command = str(combo.cget("postcommand"))
        if command:
            controller._picking = True
            try:
                combo.tk.call("eval", command)
                variable.set(query)
            finally:
                controller._picking = False
        return matching_records(
            query, [dict(id=str(i), value=value) for i, value in enumerate(combo.cget("values"))],
            value_key="value", label_keys=("value",),
        )

    def pick(result: SearchResult) -> None:
        values = combo.cget("values")
        if int(result.id) >= len(values) or values[int(result.id)] != result.value:
            raise ValueError("The dropdown changed. Search again to choose a current record.")
        combo.current(int(result.id))
        combo.event_generate("<<ComboboxSelected>>")

    controller = Suggestions(combo, variable, search, pick)
    combo.suggestions = controller
    return controller
