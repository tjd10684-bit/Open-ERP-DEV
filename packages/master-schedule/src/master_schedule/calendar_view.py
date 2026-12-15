"""Monthly PO, invoice and quote follow-up calendars."""

from __future__ import annotations

import calendar
import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from tkinter import ttk

from invoicing.invoice_model import invoice_due_date
from qms_common.pill_switch import PillSwitch
from qms_common.theme import add_theme_listener, palette
from qms_common.tooltip import Tooltip

from .quotes_view import ALL_OPEN, QUOTE_COLOR_ROLES, filter_quotes, quote_tag, when_text
from .schedule_model import (
    DUE_SOON_DAYS, SCHEDULE_COLOR_ROLES,
    TAG_CLOSED, TAG_DONE, TAG_INVOICE_SOON, TAG_LATE, InvoiceRef, ScheduleRow, highest_priority_tag,
)

PO_DUE = "PO Due"
INVOICE_DUE = "Invoice Due"
QUOTES = "Quotes"

_SCHEDULE_HINT = (
    "PO lines and component jobs grouped by due date. Hover for details; right-click for actions. "
    "Scroll within a busy day to see every PO. Invoice Due: dark green = paid and closed; "
    "bright green = paid; bright red = overdue / out of sync; orange = due today through 5 days. "
    "Beyond 5 days retains existing colors. Closed paid entries included automatically. "
    "Projections use customer terms, then NET30."
)
_QUOTES_HINT = (
    "Open, sent quotes on their next follow-up date. Hover for customer, parts and salesperson; "
    "right-click for Follow-up or Quote Builder. Red = reminder late; amber = due within 3 days. "
    "Search and Customer apply; Production, Billing and Show closed do not. "
    "Won, Lost, No response and unsent quotes are not shown."
)


@dataclass
class InvoiceDueItem:
    row: ScheduleRow
    due: date | None
    quantity: int
    invoice: InvoiceRef | None = None
    fallback_terms: bool = False

    def tag(self, today: date) -> str:
        if self.row.traveler_out_of_sync:
            return "traveler_out_of_sync"
        if self.row.closed:
            return TAG_CLOSED
        if self.invoice is None:
            return self.row.tag(today, include_invoice_soon=False)
        if self.invoice.is_past_due(today):
            return TAG_LATE
        if self.invoice.is_due_soon(today):
            return TAG_INVOICE_SOON
        return TAG_DONE


def invoice_due_items(rows: list[ScheduleRow]) -> list[InvoiceDueItem]:
    items = []
    for row in rows:
        if row.is_component_job:
            continue
        for invoice in row.invoices:
            items.append(InvoiceDueItem(row, _due_date(invoice.due_date or ""), invoice.quantity, invoice))
        remaining = max(0, row.quantity - row.quantity_invoiced)
        if remaining and not row.closed and not row.cancellation_state and not row.is_blanket_balance:
            try:
                projected = invoice_due_date(row.due_date, row.terms)
            except (ValueError, OverflowError):
                projected = None
            fallback = projected is None
            if fallback:
                try:
                    projected = invoice_due_date(row.due_date, "NET30")
                except OverflowError:
                    projected = None
            items.append(InvoiceDueItem(row, _due_date(projected or ""), remaining, fallback_terms=fallback))
    return items


def _due_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


@dataclass
class DueGroup:
    purchase_order_id: str
    due: date | None
    rows: list[ScheduleRow]
    invoice_items: list[InvoiceDueItem] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.rows[0].display_number or "(No PO number)"

    @property
    def details(self) -> str:
        lines = [
            self.label,
            f"Customer: {self.rows[0].customer}",
            f"Due: {self.due.isoformat() if self.due else 'Missing or invalid due date'}",
        ]
        for row in ([] if self.invoice_items else self.rows):
            revision = f" Rev {row.revision}" if row.revision else ""
            lines.append(f"{row.part_number}{revision} | Qty {row.quantity:,} | {row.status}"
                         f" | Billing: {row.billing_status}"
                         + (f" | Component of {row.assembly_context}" if row.is_component_job else "")
                         + (f" | {row.readiness} (informational)" if row.readiness else "")
                         + (" | OUT OF SYNC" if row.traveler_out_of_sync else ""))
        for item in self.invoice_items:
            row = item.row
            revision = f" Rev {row.revision}" if row.revision else ""
            lines.append(f"{row.part_number}{revision} | Qty {item.quantity:,} | {row.status}"
                         f" | Billing: {row.billing_status}")
            due = item.due.isoformat() if item.due else "Unknown"
            if item.invoice is not None:
                invoice = item.invoice
                lines.append(f"Invoice {invoice.invoice_number} | Invoice due date: {due}"
                             + (" | Paid" if invoice.is_paid else " | Unpaid"))
            else:
                terms = "NET30 fallback" if item.fallback_terms else row.terms
                lines.append(f"Projected invoice due date: {due}")
                lines.append(f"PO due date: {row.due_date or 'Unknown'} + {terms}; not yet invoiced.")
                if not item.fallback_terms:
                    lines.append("Terms from Contact Registry.")
            if row.traveler_out_of_sync:
                lines.append("OUT OF SYNC")
        lines.append("Right-click for PO and individual line actions.")
        return "\n".join(lines)

    def color(self, colors: dict[str, str]) -> str:
        if self.invoice_items:
            today = date.today()
            if any(item.row.traveler_out_of_sync for item in self.invoice_items):
                return colors["calendar_overdue"]
            unpaid = [item for item in self.invoice_items if item.invoice is None or not item.invoice.is_paid]
            if not unpaid:
                return colors["calendar_paid_closed" if all(row.closed for row in self.rows)
                              else "calendar_paid"]
            if any(item.due and item.due < today for item in unpaid):
                return colors["calendar_overdue"]
            if any(item.due and 0 <= (item.due - today).days <= DUE_SOON_DAYS for item in unpaid):
                return colors["calendar_due_soon"]
            # Paid siblings cannot turn a still-unpaid group green.
            tags = {item.tag(today) for item in unpaid}
        else:
            tags = {row.tag(date.today()) for row in self.rows}
        return colors[SCHEDULE_COLOR_ROLES.get(highest_priority_tag(tags), "fg")]


def group_due_rows(rows: list[ScheduleRow], mode: str = PO_DUE) -> list[DueGroup]:
    groups: dict[tuple[str, date | None], DueGroup] = {}
    entries = ([(item.row, item.due, item) for item in invoice_due_items(rows)] if mode == INVOICE_DUE
               else [(row, _due_date(row.due_date), None) for row in rows])
    for row, due, item in entries:
        key = row.purchase_order_id, due
        if key not in groups:
            groups[key] = DueGroup(row.purchase_order_id, due, [])
        if not any(existing.line_id == row.line_id for existing in groups[key].rows):
            groups[key].rows.append(row)
        if item is not None:
            groups[key].invoice_items.append(item)
    return sorted(groups.values(), key=lambda group: (
        group.due or date.max, group.label.casefold(), group.purchase_order_id,
    ))


@dataclass
class QuoteReminder:
    record: dict[str, str]

    @property
    def due(self) -> date | None:
        return _due_date(self.record["follow_up_date"])

    @property
    def label(self) -> str:
        return self.record["quote_number"] or "(No quote number)"

    @property
    def details(self) -> str:
        record = self.record
        return "\n".join((
            self.label,
            f"Customer: {record['customer']}",
            f"Part(s): {record['parts']}",
            f"Salesperson: {record['salesperson'] or '(No salesperson)'}",
            f"Sent: {record['sent_date']}",
            f"Next reminder: {record['follow_up_date'] if self.due else 'Missing or invalid reminder date'}",
            f"Status: {record['status']}",
            when_text(record, date.today()),
            "Right-click for follow-up and quote actions.",
        ))

    def color(self, colors: dict[str, str]) -> str:
        return colors[QUOTE_COLOR_ROLES.get(quote_tag(self.record, date.today()), "fg")]


def quote_reminders(records: list[dict[str, str]]) -> list[QuoteReminder]:
    return sorted(
        (QuoteReminder(record) for record in filter_quotes(records, status=ALL_OPEN) if record["sent_date"]),
        key=lambda item: (item.due or date.max, item.label.casefold(), item.record["quote_id"]),
    )


CalendarEntry = DueGroup | QuoteReminder


class ScheduleCalendar(ttk.Frame):
    def __init__(
        self, parent: tk.Misc, on_context: Callable[[CalendarEntry, tk.Event], None], *, show_quotes: bool = True,
    ):
        super().__init__(parent)
        self.on_context = on_context
        self.month = date.today().replace(day=1)
        self.groups: list[CalendarEntry] = []
        self.rows: list[ScheduleRow] = []
        self.invoice_rows: list[ScheduleRow] = []
        self.quote_records: list[dict[str, str]] = []
        self.tooltips: list[Tooltip] = []
        self.day_lists: dict[date, tk.Listbox] = {}
        nav = ttk.Frame(self)
        nav.pack(fill=tk.X, pady=8)
        ttk.Button(nav, text="<", width=4, command=lambda: self.move_month(-1)).pack(side=tk.LEFT)
        self.month_var = tk.StringVar(self)
        ttk.Label(nav, textvariable=self.month_var, font=("Segoe UI", 14, "bold")).pack(side=tk.LEFT, padx=12)
        ttk.Button(nav, text=">", width=4, command=lambda: self.move_month(1)).pack(side=tk.LEFT)
        ttk.Button(nav, text="Today", command=self.today).pack(side=tk.LEFT, padx=8)
        self.mode_var = tk.StringVar(self, PO_DUE)
        modes = (PO_DUE, INVOICE_DUE, QUOTES) if show_quotes else (PO_DUE, INVOICE_DUE)
        self.mode_switch = PillSwitch(nav, self.mode_var, modes)
        self.mode_switch.pack(side=tk.LEFT, padx=5)
        self.mode_var.trace_add("write", lambda *_: self._change_mode())
        self.hint_var = tk.StringVar(self, _SCHEDULE_HINT)
        ttk.Label(self, textvariable=self.hint_var, style="Hint.TLabel",
                  wraplength=700).pack(anchor=tk.W, pady=(0, 6))
        self.grid_frame = ttk.Frame(self)
        self.grid_frame.pack(fill=tk.BOTH, expand=True)
        self.undated_frame = ttk.LabelFrame(self, text="Undated / invalid due dates", padding=4)
        self.undated_frame.pack(fill=tk.X, pady=(6, 0))
        # The first draw waits for set_rows; after that, redraw in the new colors.
        add_theme_listener(self, lambda _colors: self.render() if self.grid_frame.winfo_children() else None)

    def set_rows(
        self, rows: list[ScheduleRow], *, invoice_rows: list[ScheduleRow] | None = None,
        quote_records: list[dict[str, str]] | None = None,
    ) -> None:
        self.rows = rows
        self.invoice_rows = rows if invoice_rows is None else invoice_rows
        if quote_records is not None:
            self.quote_records = quote_records
        if self.mode_var.get() == QUOTES:
            self.groups = list(quote_reminders(self.quote_records))
            self.hint_var.set(_QUOTES_HINT)
            self.undated_frame.configure(text="Undated / invalid reminder dates")
        else:
            self.groups = list(group_due_rows(
                self.invoice_rows if self.mode_var.get() == INVOICE_DUE else rows, self.mode_var.get(),
            ))
            self.hint_var.set(_SCHEDULE_HINT)
            self.undated_frame.configure(text="Undated / invalid due dates")
        self.render()

    def set_quotes(self, records: list[dict[str, str]]) -> None:
        self.quote_records = records
        if self.mode_var.get() == QUOTES:
            self._change_mode()

    def _change_mode(self) -> None:
        self.set_rows(self.rows, invoice_rows=self.invoice_rows)

    def today(self) -> None:
        self.month = date.today().replace(day=1)
        self.render()

    def move_month(self, delta: int) -> None:
        year, index = divmod(self.month.year * 12 + self.month.month - 1 + delta, 12)
        if 2 <= year <= 9998:
            self.month = date(year, index + 1, 1)
            self.render()

    def _list(self, parent: ttk.Frame, groups: list[CalendarEntry], height: int) -> tk.Listbox:
        colors = palette()
        parent.rowconfigure(0, weight=1)
        parent.columnconfigure(0, weight=1)
        listing = tk.Listbox(parent, height=height, width=1, exportselection=False,
                             background=colors["field"], foreground=colors["fg"],
                             selectbackground=colors["select_bg"], selectforeground=colors["select_fg"],
                             highlightthickness=0, borderwidth=0)
        listing.grid(row=0, column=0, sticky=tk.NSEW)
        scrollbar = ttk.Scrollbar(parent, command=listing.yview)

        def scroll_changed(first, last):
            scrollbar.set(first, last)
            if float(first) > 0 or float(last) < 1:
                scrollbar.grid(row=0, column=1, sticky=tk.NS)
            else:
                scrollbar.grid_remove()

        listing.configure(yscrollcommand=scroll_changed)
        for group in groups:
            listing.insert(tk.END, group.label)
            listing.itemconfigure(tk.END, foreground=group.color(colors))
        tip = Tooltip(listing, "")
        self.tooltips.append(tip)
        hovered = None

        def hit(event):
            index = listing.nearest(event.y)
            bounds = listing.bbox(index)
            if bounds and bounds[1] <= event.y < bounds[1] + bounds[3] and 0 <= index < len(groups):
                return index
            return None

        def motion(event):
            nonlocal hovered
            index = hit(event)
            if index != hovered:
                tip.hide()
                hovered = index
                if index is not None:
                    tip.text = groups[index].details
                    tip._schedule()

        def context(event):
            tip.hide()
            index = hit(event)
            if index is not None:
                listing.selection_clear(0, tk.END)
                listing.selection_set(index)
                self.on_context(groups[index], event)
                return "break"

        # Tooltip's widget-enter binding has no row context; motion supplies it.
        listing.unbind("<Enter>")
        listing.bind("<Motion>", motion)
        listing.bind("<Leave>", lambda _event: reset_hover())

        def reset_hover():
            nonlocal hovered
            hovered = None
            tip.hide()

        listing.bind("<Button-3>", context)
        listing.bind("<MouseWheel>", lambda _event: reset_hover(), add="+")
        return listing

    def render(self) -> None:
        for tooltip in self.tooltips:
            tooltip.hide()
        self.tooltips.clear()
        self.day_lists.clear()
        for parent in (self.grid_frame, self.undated_frame):
            for child in parent.winfo_children():
                child.destroy()
        weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(self.month.year, self.month.month)
        self.month_var.set(self.month.strftime("%B %Y"))
        for row in range(1, 7):
            self.grid_frame.rowconfigure(row, weight=0, minsize=0, uniform="")
        for column, label in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")):
            self.grid_frame.columnconfigure(column, weight=1, uniform="days")
            ttk.Label(self.grid_frame, text=label, anchor=tk.CENTER).grid(row=0, column=column, sticky=tk.EW)
        for row, week in enumerate(weeks, 1):
            self.grid_frame.rowconfigure(row, weight=1, uniform="weeks")
            for column, day in enumerate(week):
                cell = ttk.Frame(self.grid_frame, borderwidth=1, relief=tk.SOLID)
                cell.grid(row=row, column=column, sticky=tk.NSEW)
                cell.rowconfigure(1, weight=1)
                cell.columnconfigure(0, weight=1)
                text = str(day.day) + (" *" if day == date.today() else "")
                if day == date.today():
                    colors = palette()
                    tk.Label(cell, text=text, background=colors["select_bg"], foreground=colors["select_fg"],
                             font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky=tk.EW)
                else:
                    ttk.Label(cell, text=text, style="Hint.TLabel" if day.month != self.month.month else "TLabel").grid(
                        row=0, column=0, sticky=tk.W, padx=3,
                    )
                body = ttk.Frame(cell)
                body.grid(row=1, column=0, sticky=tk.NSEW)
                self.day_lists[day] = self._list(body, [group for group in self.groups if group.due == day], 2)
        undated = [group for group in self.groups if group.due is None]
        if undated:
            self.undated_frame.pack(fill=tk.X, pady=(6, 0))
            self.undated_list = self._list(self.undated_frame, undated, 2)
        else:
            self.undated_frame.pack_forget()
