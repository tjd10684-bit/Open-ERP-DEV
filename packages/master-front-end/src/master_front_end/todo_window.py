"""The To Do window: what needs attention soon, shown at startup and from the To Do button."""

from __future__ import annotations

import logging
import tempfile
import tkinter as tk
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING

from qms_common.company_profile import load_company_profile
from qms_common.database import DatabaseError
from qms_common.documents import open_file
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.theme import add_theme_listener

from .todo_summary import (
    COLUMNS, DEFAULT_DAYS, INVOICE, MAX_DAYS, MIN_DAYS, PO, QUOTE, SOON_DAYS, TodoSettings, TodoSummary,
    load_settings, load_summary, pick_message, save_settings, set_skipped_today, skipped_today, write_pdf,
)

logger = logging.getLogger(__name__)
if TYPE_CHECKING:
    from erp_api.client import ApiClient

_TITLE = "To Do"
_ERRORS = (DatabaseError, OSError, RuntimeError, ValueError)
TAG_LATE, TAG_SOON = "late", "soon"

# kind (po / invoice / quote) -> opens that record in its builder
OpenRecord = Callable[[str, str], None]


class TodoWindow:
    """Not modal: move it, or click the main window, and it stays open. Use :func:`show_todo`."""

    _current: "TodoWindow | None" = None

    def __init__(
        self, parent: tk.Misc, *, include_billing: bool, open_record: OpenRecord | None,
        api_client: ApiClient | None = None,
    ) -> None:
        self.parent = parent
        self.include_billing = include_billing
        self.open_record = open_record
        self._api_client = api_client
        self.summary: TodoSummary | None = None
        self.message = ""
        self.window = tk.Toplevel(parent)
        self.window.title(_TITLE)
        self.window.geometry("960x680")
        self.window.minsize(820, 520)
        self.trees: dict[str, ttk.Treeview] = {}
        self._clearing = False
        self._frames: dict[str, ttk.LabelFrame] = {}
        self._scrolls: dict[str, ttk.Scrollbar] = {}
        self._rows: dict[str, int] = {}
        self._record_ids: dict[str, tuple[str, str]] = {}
        self._empty_labels: dict[str, ttk.Label] = {}
        self.message_var = tk.StringVar(self.window)
        self.date_var = tk.StringVar(self.window)
        self.skip_var = tk.BooleanVar(self.window, value=skipped_today())

        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        header = ttk.Frame(frame)
        header.grid(row=0, column=0, sticky=tk.EW)
        ttk.Label(header, textvariable=self.date_var, font=("TkDefaultFont", 13, "bold")).pack(side=tk.LEFT)
        ttk.Label(header, text="Red = overdue   Amber = due within 3 days", style="Hint.TLabel").pack(side=tk.RIGHT)
        self.message_label = ttk.Label(frame, textvariable=self.message_var, font=("TkDefaultFont", 12))
        self.message_label.grid(row=1, column=0, sticky=tk.W, pady=(6, 0))

        body = ttk.Frame(frame)
        body.grid(row=2, column=0, sticky=tk.NSEW, pady=(8, 0))
        body.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        self._body = body
        keys = (PO, INVOICE, QUOTE) if include_billing else (PO,)
        for row, key in enumerate(keys):
            self._build_section(body, row, key)
            self._rows[key] = row

        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, sticky=tk.EW, pady=(10, 0))
        ttk.Checkbutton(buttons, text="Don't show again today", variable=self.skip_var,
                        command=self._skip_changed).pack(side=tk.LEFT)
        self.close_button = ttk.Button(buttons, text="Close", command=self.close)
        self.close_button.pack(side=tk.RIGHT)
        self.print_button = ttk.Button(buttons, text="Print...", command=self.print_summary)
        self.print_button.pack(side=tk.RIGHT, padx=(0, 8))
        self.refresh_button = ttk.Button(buttons, text="Refresh", command=self.refresh)
        self.refresh_button.pack(side=tk.RIGHT, padx=(0, 8))
        self.open_button = ttk.Button(buttons, text="Open...", command=self.open_selected)
        if open_record is not None:
            self.open_button.pack(side=tk.RIGHT, padx=(0, 8))

        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self.refresh()
        center_window(self.window, parent)

    def _build_section(self, parent: ttk.Frame, row: int, key: str) -> None:
        box = ttk.LabelFrame(parent, text="", padding=6)
        box.grid(row=row, column=0, sticky=tk.NSEW, pady=(0, 8))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        columns = COLUMNS[key]
        tree = ttk.Treeview(box, columns=[f"c{index}" for index in range(len(columns))],
                            show="headings", selectmode="browse", height=4)
        for index, (heading, width, anchor, _field) in enumerate(columns):
            tree.heading(f"c{index}", text=heading)
            tree.column(f"c{index}", width=width, minwidth=40, anchor=anchor, stretch=index == 2)
        scroll = ttk.Scrollbar(box, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky=tk.NSEW)
        scroll.grid(row=0, column=1, sticky=tk.NS)
        empty = ttk.Label(box, text="", style="Hint.TLabel")
        empty.grid(row=0, column=0, columnspan=2, sticky=tk.W)
        tree.bind("<Double-1>", lambda _event: self.open_selected(key))
        tree.bind("<Return>", lambda _event: self.open_selected(key))
        tree.bind("<<TreeviewSelect>>", lambda _event, current=key: self._select_only(current))
        add_theme_listener(tree, lambda colors, tree=tree: self._apply_colors(tree, colors))
        self.trees[key], self._frames[key], self._empty_labels[key] = tree, box, empty
        self._scrolls[key] = scroll

    @staticmethod
    def _apply_colors(tree: ttk.Treeview, colors: dict[str, str]) -> None:
        tree.tag_configure(TAG_LATE, foreground=colors["warning"])
        tree.tag_configure(TAG_SOON, foreground=colors["purchase_stock"])

    def _select_only(self, key: str) -> None:
        if self._clearing:
            return
        self._clearing = True
        try:
            for other, tree in self.trees.items():
                if other != key and tree.selection():
                    tree.selection_remove(tree.selection())
        finally:
            self._clearing = False

    # -- data ---------------------------------------------------------------------------

    def refresh(self) -> None:
        try:
            settings = self._api_client.todo_settings() if self._api_client is not None else load_settings()
            self.summary = load_summary(
                self.parent, include_billing=self.include_billing, settings=settings, api_client=self._api_client,
            )
        except _ERRORS as error:
            logger.exception("Could not load the To Do summary")
            self.summary = None
            self.date_var.set(_TITLE)
            self.message_var.set(f"Could not load the To Do list: {error}")
            return
        summary = self.summary
        self.date_var.set(f"To Do - {summary.today.strftime('%A, %B')} {summary.today.day}, {summary.today.year}")
        self.message = pick_message(settings) if summary.is_empty and settings.messages else ""
        self.message_var.set(self.message)
        if self.message:
            self.message_label.grid()
        else:
            self.message_label.grid_remove()
        self._record_ids.clear()
        for section in summary.sections:
            tree = self.trees[section.key]
            tree.delete(*tree.get_children())
            self._frames[section.key].configure(text=f"{section.heading}  -  {section.hint}")
            for item in section.items:
                days = item.days_left(summary.today)
                tag = TAG_LATE if days < 0 else TAG_SOON if days <= SOON_DAYS else ""
                identity = f"{section.key}:{item.item_id or item.record_id}"
                self._record_ids[identity] = (section.key, item.record_id)
                tree.insert("", tk.END, iid=identity, tags=(tag,) if tag else (),
                            values=item.values(section.key, summary.today))
            empty = self._empty_labels[section.key]
            if section.items:
                empty.grid_remove()
                tree.grid()
                self._scrolls[section.key].grid()
                self._body.rowconfigure(self._rows[section.key], weight=1)
            else:
                # An empty section shrinks to one line so the sections that have items get the room.
                tree.grid_remove()
                self._scrolls[section.key].grid_remove()
                empty.configure(text="Nothing to do here.")
                empty.grid()
                self._body.rowconfigure(self._rows[section.key], weight=0)

    # -- actions ------------------------------------------------------------------------

    def _selected(self) -> tuple[str, str] | None:
        for tree in self.trees.values():
            selection = tree.selection()
            if selection:
                return self._record_ids[selection[0]]
        return None

    def open_selected(self, key: str | None = None) -> None:
        if self.open_record is None:
            return
        chosen = self._selected()
        if chosen is None:
            if key is None:
                messagebox.showinfo(_TITLE, "Select an item first.", parent=self.window)
            return
        try:
            self.open_record(*chosen)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, f"Could not open it:\n{error}", parent=self.window)
            return
        # Leave this window open but let the record show: it comes back from the To Do button.
        top = self.parent.winfo_toplevel()
        top.lift()
        top.focus_force()

    def print_summary(self) -> None:
        if self.summary is None:
            messagebox.showinfo(_TITLE, "There is nothing to print yet.", parent=self.window)
            return
        try:
            company = load_company_profile().name
            stamp = datetime.now().strftime("%Y-%m-%d %H%M%S")
            path = Path(tempfile.gettempdir()) / f"Open ERP To Do {stamp}.pdf"
            write_pdf(self.summary, path, company, self.message)
            open_file(path)
        except (*_ERRORS, ImportError) as error:
            messagebox.showerror("Print To Do", f"Could not make the printout:\n{error}", parent=self.window)

    def _skip_changed(self) -> None:
        try:
            set_skipped_today(self.skip_var.get())
        except OSError as error:
            messagebox.showerror(_TITLE, f"Could not remember this choice:\n{error}", parent=self.window)

    def close(self) -> None:
        if TodoWindow._current is self:
            TodoWindow._current = None
        self.window.destroy()

    def bring_forward(self) -> None:
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()
        self.refresh()


def show_todo(
    parent: tk.Misc, *, include_billing: bool, open_record: OpenRecord | None = None, automatic: bool = False,
    api_client: ApiClient | None = None,
) -> TodoWindow | None:
    """Open the To Do window, or bring the open one forward. ``automatic`` is the startup call,
    which stays quiet when the user chose not to see it again today."""
    current = TodoWindow._current
    if current is not None:
        try:
            if current.window.winfo_exists():
                current.bring_forward()
                return current
        except tk.TclError:
            pass
        TodoWindow._current = None
    if automatic and skipped_today():
        return None
    TodoWindow._current = TodoWindow(
        parent, include_billing=include_billing, open_record=open_record, api_client=api_client,
    )
    return TodoWindow._current


class TodoSettingsDialog:
    """Administrators: how many days ahead each section looks, and the all-clear messages."""

    def __init__(self, parent: tk.Misc, *, api_client: ApiClient | None = None) -> None:
        self._api_client = api_client
        self.saved = False
        self.dialog = tk.Toplevel(parent)
        self.dialog.title("To Do Settings")
        self.dialog.transient(parent.winfo_toplevel())
        self.dialog.resizable(False, False)
        try:
            settings = api_client.todo_settings() if api_client is not None else load_settings()
        except _ERRORS as error:
            self.dialog.destroy()
            messagebox.showerror("To Do Settings", f"Could not load the settings:\n{error}", parent=parent)
            return
        frame = ttk.Frame(self.dialog, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="Show items that are due within this many days (overdue items always show).",
                  wraplength=460, justify=tk.LEFT).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))
        self.vars: dict[str, tk.StringVar] = {}
        labels = {PO: "Purchase orders", INVOICE: "Invoices (payment due)", QUOTE: "Quotes (reminder date)"}
        for row, key in enumerate((PO, INVOICE, QUOTE), start=1):
            ttk.Label(frame, text=labels[key]).grid(row=row, column=0, sticky=tk.W, pady=3)
            variable = tk.StringVar(self.dialog, value=str(settings.days(key)))
            ttk.Spinbox(frame, from_=MIN_DAYS, to=MAX_DAYS, width=6, textvariable=variable).grid(
                row=row, column=1, sticky=tk.W, padx=(12, 0))
            self.vars[key] = variable
        ttk.Label(
            frame, text="All-clear messages, one per line. One is picked at random when nothing needs "
                        "attention. Clear all lines for no message.", wraplength=460, justify=tk.LEFT,
        ).grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(12, 4))
        self.messages = tk.Text(frame, width=58, height=9, wrap=tk.WORD, undo=True)
        self.messages.insert("1.0", "\n".join(settings.messages))
        self.messages.grid(row=5, column=0, columnspan=2, sticky=tk.EW)
        actions = ttk.Frame(frame)
        actions.grid(row=6, column=0, columnspan=2, sticky=tk.EW, pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=self.dialog.destroy).pack(side=tk.RIGHT)
        SaveButton(actions, text="Save", command=self._save).pack(side=tk.RIGHT, padx=(0, 8))
        ttk.Button(actions, text="Use Defaults", command=self._defaults).pack(side=tk.LEFT)
        self.dialog.bind("<Escape>", lambda _event: self.dialog.destroy())
        center_window(self.dialog, parent)
        self.dialog.grab_set()
        self.dialog.wait_window()

    def _defaults(self) -> None:
        defaults = TodoSettings()
        for key in (PO, INVOICE, QUOTE):
            self.vars[key].set(str(DEFAULT_DAYS[key]))
        self.messages.delete("1.0", tk.END)
        self.messages.insert("1.0", "\n".join(defaults.messages))

    def _save(self) -> None:
        try:
            days = {key: int(variable.get().strip()) for key, variable in self.vars.items()}
        except ValueError:
            messagebox.showerror("To Do Settings", "Each number of days must be a whole number.",
                                 parent=self.dialog)
            return
        lines = tuple(line.strip() for line in self.messages.get("1.0", "end-1c").splitlines() if line.strip())
        try:
            settings = TodoSettings(days[PO], days[INVOICE], days[QUOTE], lines)
            if self._api_client is None:
                save_settings(settings)
            else:
                self._api_client.save_todo_settings(settings)
        except _ERRORS as error:
            messagebox.showerror("To Do Settings", f"Could not save the settings:\n{error}", parent=self.dialog)
            return
        self.saved = True
        self.dialog.destroy()
