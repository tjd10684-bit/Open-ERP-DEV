"""Master Schedule's Quotes tab: sent quotes and when to follow up on them."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Sequence
from datetime import date
from tkinter import messagebox, ttk
from typing import Protocol

from qms_common.administrator import restricted_to_self, signed_in_employee
from qms_common.database import DatabaseError
from qms_common.theme import add_theme_listener
from quote_builder.followup import CLOSED_STATUSES, OPEN, FollowUp, FollowUpStore
from quote_builder.followup_window import open_follow_up
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote

NEEDS_FOLLOW_UP = "Needs follow-up"
ALL_OPEN = "All open"
ALL = "All"
STATUS_FILTERS = (NEEDS_FOLLOW_UP, ALL_OPEN, *CLOSED_STATUSES, ALL)
ANY_SALESPERSON = "(All salespeople)"
NO_SALESPERSON = "(No salesperson)"
ANY_CUSTOMER = "(All customers)"
SOON_DAYS = 3

COLUMNS = (
    ("quote", "Quote #", 100, tk.W),
    ("customer", "Customer", 170, tk.W),
    ("parts", "Part(s)", 190, tk.W),
    ("salesperson", "Salesperson", 130, tk.W),
    ("sent", "Sent", 115, tk.CENTER),
    ("due", "Next reminder", 125, tk.CENTER),
    ("when", "", 115, tk.CENTER),
    ("status", "Status", 105, tk.CENTER),
)
TAG_LATE, TAG_SOON, TAG_CLOSED = "late", "soon", "closed"
QUOTE_COLOR_ROLES = {TAG_LATE: "warning", TAG_SOON: "purchase_stock", TAG_CLOSED: "note"}


def days_until(due: str, today: date) -> int | None:
    try:
        return (date.fromisoformat(due) - today).days
    except ValueError:
        return None


def when_text(record: dict[str, str], today: date) -> str:
    if record["status"] != OPEN:
        return ""
    days = days_until(record["follow_up_date"], today)
    if days is None:
        return ""
    if days < 0:
        return f"{-days} day{'s' if days != -1 else ''} late"
    return "Today" if days == 0 else f"in {days} day{'s' if days != 1 else ''}"


def needs_follow_up(record: dict[str, str], today: date) -> bool:
    return record["status"] == OPEN and bool(record["follow_up_date"]) and record["follow_up_date"] <= today.isoformat()


def quote_tag(record: dict[str, str], today: date) -> str:
    days = days_until(record["follow_up_date"], today)
    return (TAG_CLOSED if record["status"] != OPEN else TAG_LATE if days is not None and days < 0
            else TAG_SOON if days is not None and days <= SOON_DAYS else "")


def visible_to(records: Sequence[dict[str, str]], *, only_salesperson: str | None) -> list[dict[str, str]]:
    """Everything for administrators (and when sign-in is off); only their own quotes for a
    signed-in employee who is not an administrator."""
    if only_salesperson is None:
        return list(records)
    return [record for record in records if record["salesperson_id"] == only_salesperson]


def filter_quotes(
    records: Sequence[dict[str, str]], *, status: str = ALL, salesperson_id: str = "", customer: str = "",
    search: str = "", today: date | None = None,
) -> list[dict[str, str]]:
    today = today or date.today()
    words = search.casefold().split()
    result = []
    for record in records:
        if status == NEEDS_FOLLOW_UP and not needs_follow_up(record, today):
            continue
        if status == ALL_OPEN and record["status"] != OPEN:
            continue
        if status in CLOSED_STATUSES and record["status"] != status:
            continue
        if salesperson_id == NO_SALESPERSON and record["salesperson_id"]:
            continue
        if salesperson_id not in ("", NO_SALESPERSON) and record["salesperson_id"] != salesperson_id:
            continue
        if customer and record["customer"].strip().casefold() != customer.casefold():
            continue
        haystack = " ".join((record["quote_number"], record["customer"], record["parts"],
                             record["salesperson"], record["status"])).casefold()
        if all(word in haystack for word in words):
            result.append(record)
    return result


class FollowUpQuoteLookup(Protocol):
    def load(self, entity_id: str) -> Quote | None: ...


class QuoteFollowUpActions(Protocol):
    def list_sent(self) -> list[dict[str, str]]: ...
    def get(self, quote_id: str) -> FollowUp | None: ...
    def save(self, quote_id: str, *, sent_date: str, follow_up_date: str, status: str) -> FollowUp: ...
    def clear(self, quote_id: str) -> None: ...


class QuotesView(ttk.Frame):
    """The list. Double-click or Follow-up... opens the quote's follow-up window."""

    def __init__(
        self, parent: tk.Misc, on_open_quote: Callable[[str], None] | None = None,
        on_count: Callable[[int], None] | None = None,
        *, on_records: Callable[[list[dict[str, str]]], None] | None = None,
        quote_store: FollowUpQuoteLookup | None = None,
        follow_up_store: QuoteFollowUpActions | None = None,
    ) -> None:
        super().__init__(parent, padding=(0, 8, 0, 0))
        self._on_open_quote = on_open_quote
        self._on_count = on_count
        self._on_records = on_records
        self._quote_store = quote_store if quote_store is not None else QuoteStore
        self._follow_up_store = follow_up_store if follow_up_store is not None else FollowUpStore
        self._records: list[dict[str, str]] = []
        self._names: dict[str, str] = {}
        self._sort_column = "due"
        self._sort_reverse = False

        filters = ttk.Frame(self)
        filters.pack(fill=tk.X, pady=(0, 8))
        self.search_var = tk.StringVar(self)
        self.status_var = tk.StringVar(self, value=NEEDS_FOLLOW_UP)
        self.salesperson_var = tk.StringVar(self, value=ANY_SALESPERSON)
        self.customer_var = tk.StringVar(self, value=ANY_CUSTOMER)
        ttk.Label(filters, text="Search").pack(side=tk.LEFT)
        ttk.Entry(filters, textvariable=self.search_var, width=22).pack(side=tk.LEFT, padx=(6, 14))
        ttk.Label(filters, text="Show").pack(side=tk.LEFT)
        ttk.Combobox(filters, textvariable=self.status_var, values=STATUS_FILTERS, width=15,
                     state="readonly").pack(side=tk.LEFT, padx=(6, 14))
        self.salesperson_label = ttk.Label(filters, text="Salesperson")
        self.salesperson_label.pack(side=tk.LEFT)
        self.salesperson_combo = ttk.Combobox(filters, textvariable=self.salesperson_var, width=20, state="readonly")
        self.salesperson_combo.pack(side=tk.LEFT, padx=(6, 14))
        ttk.Label(filters, text="Customer").pack(side=tk.LEFT)
        self.customer_combo = ttk.Combobox(filters, textvariable=self.customer_var, width=22, state="readonly")
        self.customer_combo.pack(side=tk.LEFT, padx=(6, 14))
        ttk.Button(filters, text="Refresh", command=self.refresh).pack(side=tk.RIGHT)
        for variable in (self.search_var, self.status_var, self.salesperson_var, self.customer_var):
            variable.trace_add("write", lambda *_args: self._populate())

        table = ttk.Frame(self)
        table.pack(fill=tk.BOTH, expand=True)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(table, columns=[c[0] for c in COLUMNS], show="headings", selectmode="browse")
        for column, heading, width, anchor in COLUMNS:
            self.tree.heading(column, text=heading, command=lambda key=column: self._sort_by(key))
            self.tree.column(column, width=width, minwidth=40, anchor=anchor, stretch=column == "parts")
        scroll = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky=tk.NSEW)
        scroll.grid(row=0, column=1, sticky=tk.NS)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_buttons())
        self.tree.bind("<Double-1>", lambda _event: self.open_selected_follow_up())
        self.tree.bind("<Return>", lambda _event: self.open_selected_follow_up())
        self.tree.bind("<Button-3>", self._show_menu)
        add_theme_listener(self.tree, self._apply_colors)

        actions = ttk.Frame(self)
        actions.pack(fill=tk.X, pady=(8, 0))
        self.follow_up_button = ttk.Button(actions, text="Follow-up...", command=self.open_selected_follow_up)
        self.follow_up_button.pack(side=tk.LEFT)
        self.open_button = ttk.Button(actions, text="Open in Quote Builder...", command=self.open_selected_quote)
        if on_open_quote is not None:
            self.open_button.pack(side=tk.LEFT, padx=(8, 0))
        self.summary_var = tk.StringVar(self)
        ttk.Label(actions, textvariable=self.summary_var, style="Hint.TLabel").pack(side=tk.RIGHT)
        ttk.Label(
            actions, text="Red = reminder is late   Amber = due within 3 days   Gray = closed", style="Hint.TLabel",
        ).pack(side=tk.RIGHT, padx=(0, 16))
        self.menu = tk.Menu(self, tearoff=False)
        self.menu.add_command(label="Follow-up...", command=self.open_selected_follow_up)
        if on_open_quote is not None:
            self.menu.add_command(label="Open in Quote Builder...", command=self.open_selected_quote)
        self._update_buttons()
        self.bind("<Map>", lambda event: self.refresh() if event.widget is self else None)

    # -- data ---------------------------------------------------------------------------

    def _only_salesperson(self) -> str | None:
        return signed_in_employee(self).employee_id if restricted_to_self(self) else None

    def refresh(self) -> None:
        try:
            records = self._follow_up_store.list_sent()
        except (DatabaseError, OSError, RuntimeError) as error:
            messagebox.showerror("Quotes", f"Could not load the quotes:\n{error}", parent=self)
            records = []
        self._records = visible_to(records, only_salesperson=self._only_salesperson())
        self._update_choices()
        self._populate()
        if self._on_count is not None:
            today = date.today()
            self._on_count(sum(needs_follow_up(record, today) for record in self._records))
        if self._on_records is not None:
            self._on_records(self._records)

    def _update_choices(self) -> None:
        restricted = self._only_salesperson() is not None
        for widget in (self.salesperson_label, self.salesperson_combo):
            if restricted:
                widget.pack_forget()
        self._names = {record["salesperson_id"]: record["salesperson"] for record in self._records
                       if record["salesperson_id"]}
        people = sorted(self._names.values(), key=str.casefold)
        has_unassigned = any(not record["salesperson_id"] for record in self._records)
        self.salesperson_combo.configure(values=(ANY_SALESPERSON, *people, *([NO_SALESPERSON] if has_unassigned else [])))
        customers = sorted({r["customer"].strip() for r in self._records if r["customer"].strip()}, key=str.casefold)
        self.customer_combo.configure(values=(ANY_CUSTOMER, *customers))
        if self.salesperson_var.get() not in (ANY_SALESPERSON, NO_SALESPERSON, *people):
            self.salesperson_var.set(ANY_SALESPERSON)
        if self.customer_var.get() not in (ANY_CUSTOMER, *customers):
            self.customer_var.set(ANY_CUSTOMER)

    def _salesperson_filter(self) -> str:
        chosen = self.salesperson_var.get()
        if chosen == ANY_SALESPERSON:
            return ""
        if chosen == NO_SALESPERSON:
            return NO_SALESPERSON
        return next((identity for identity, name in self._names.items() if name == chosen), "")

    def visible_records(self) -> list[dict[str, str]]:
        customer = self.customer_var.get()
        records = filter_quotes(
            self._records, status=self.status_var.get(), salesperson_id=self._salesperson_filter(),
            customer="" if customer == ANY_CUSTOMER else customer, search=self.search_var.get(),
        )
        keys = {"quote": "quote_number", "customer": "customer", "parts": "parts", "salesperson": "salesperson",
                "sent": "sent_date", "due": "follow_up_date", "status": "status"}
        key = keys.get(self._sort_column, "follow_up_date")
        records.sort(key=lambda r: (r[key] == "", r[key].casefold()), reverse=self._sort_reverse)
        return records

    def _populate(self) -> None:
        today = date.today()
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        shown = self.visible_records()
        for record in shown:
            tag = quote_tag(record, today)
            self.tree.insert("", tk.END, iid=record["quote_id"], tags=(tag,) if tag else (), values=(
                record["quote_number"], record["customer"], record["parts"], record["salesperson"],
                record["sent_date"], record["follow_up_date"], when_text(record, today), record["status"],
            ))
        keep = [item for item in selected if self.tree.exists(item)]
        if keep:
            self.tree.selection_set(keep)
        for column, heading, _width, _anchor in COLUMNS:
            mark = (" [v]" if self._sort_reverse else " [^]") if column == self._sort_column and heading else ""
            self.tree.heading(column, text=heading + mark)
        self.summary_var.set(f"{len(shown)} of {len(self._records)} quotes")
        self._update_buttons()

    def _sort_by(self, column: str) -> None:
        if column == "when":
            column = "due"
        self._sort_reverse = not self._sort_reverse if self._sort_column == column else False
        self._sort_column = column
        self._populate()

    def _apply_colors(self, colors: dict[str, str]) -> None:
        for tag, role in QUOTE_COLOR_ROLES.items():
            self.tree.tag_configure(tag, foreground=colors[role])

    # -- actions ------------------------------------------------------------------------

    def selected_id(self) -> str | None:
        selection = self.tree.selection()
        return selection[0] if selection else None

    def _update_buttons(self) -> None:
        state = tk.NORMAL if self.selected_id() else tk.DISABLED
        self.follow_up_button.configure(state=state)
        self.open_button.configure(state=state)

    def _show_menu(self, event: tk.Event) -> None:
        item = self.tree.identify_row(event.y)
        if not item:
            return
        self.tree.selection_set(item)
        self.menu.tk_popup(event.x_root, event.y_root)

    def open_selected_follow_up(self):
        identity = self.selected_id()
        if identity:
            return self.open_follow_up(identity)
        return None

    def open_follow_up(self, identity: str):
        if not self._can_open(identity):
            return None
        return open_follow_up(
            self, identity, on_change=self.refresh,
            quote_store=self._quote_store, follow_up_store=self._follow_up_store,
        )

    def _can_open(self, identity: str) -> bool:
        if any(record["quote_id"] == identity
               for record in visible_to(self._records, only_salesperson=self._only_salesperson())):
            return True
        messagebox.showerror("Quotes", "This quote is no longer available to you. Refresh the list.", parent=self)
        return False

    def open_selected_quote(self) -> None:
        identity = self.selected_id()
        if identity:
            self.open_quote(identity)

    def open_quote(self, identity: str) -> None:
        if self._on_open_quote is not None and self._can_open(identity):
            try:
                self._on_open_quote(identity)
            except (DatabaseError, OSError, RuntimeError, ValueError) as error:
                messagebox.showerror("Quotes", str(error), parent=self)
