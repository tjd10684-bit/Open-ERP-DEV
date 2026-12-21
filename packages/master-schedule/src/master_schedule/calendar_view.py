"""Monthly PO, invoice and quote follow-up calendars."""

from __future__ import annotations

import calendar
import tkinter as tk
from collections.abc import Callable
from datetime import date
from tkinter import ttk

from qms_common.pill_switch import PillSwitch
from qms_common.theme import add_theme_listener, palette
from qms_common.tooltip import Tooltip

from .calendar_model import (
    _QUOTES_HINT, _SCHEDULE_HINT, INVOICE_DUE, PO_DUE, QUOTES, CalendarEntry, DueGroup,
    InvoiceDueItem, QuoteReminder, group_due_rows, invoice_due_items, quote_reminders,
)
from .schedule_model import ScheduleRow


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
