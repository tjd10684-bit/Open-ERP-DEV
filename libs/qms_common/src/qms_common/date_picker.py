"""Shared dependency-free calendar dialog."""

from __future__ import annotations

import calendar
import tkinter as tk
from collections.abc import Callable
from datetime import date
from tkinter import ttk

from .gui_helpers import center_window


class DatePicker:
    """Select an ISO date from a Sunday-first month. Opens on the field's month (or today's),
    highlights today with keyboard focus so Enter picks it, and marks the field's current date."""

    def __init__(
        self, parent: tk.Misc, initial_date: str, on_select: Callable[[str], None],
        title: str = "Choose Date",
    ) -> None:
        self._on_select = on_select
        self._today = date.today()
        self._current = parse_date(initial_date)
        selected = self._current or self._today
        self._year, self._month = selected.year, selected.month
        self._dialog = tk.Toplevel(parent)
        self._dialog.title(title)
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        navigation = ttk.Frame(frame)
        navigation.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(navigation, text="<", width=3, command=lambda: self._change_month(-1)).pack(side=tk.LEFT)
        self._month_label = ttk.Label(navigation, anchor=tk.CENTER, font=("", 10, "bold"))
        self._month_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(navigation, text=">", width=3, command=lambda: self._change_month(1)).pack(side=tk.RIGHT)
        self._calendar_frame = ttk.Frame(frame)
        self._calendar_frame.pack()
        self._refresh()
        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text=f"Today ({self._today.isoformat()})", command=self._select_today).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.RIGHT)
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        self._dialog.bind("<Return>", self._invoke_focused)
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        self._dialog.after_idle(self._focus_day)
        self._dialog.wait_window()

    def _focus_day(self) -> None:
        if self._focus_button is not None and self._focus_button.winfo_exists():
            self._focus_button.focus_force()

    def _invoke_focused(self, event: tk.Event) -> str:
        if isinstance(event.widget, ttk.Button):
            event.widget.invoke()
        return "break"

    def _change_month(self, offset: int) -> None:
        month_index = self._year * 12 + self._month - 1 + offset
        year, month = divmod(month_index, 12)
        if 1 <= year <= 9999:
            self._year, self._month = year, month + 1
            self._refresh()

    def _refresh(self) -> None:
        for child in self._calendar_frame.winfo_children():
            child.destroy()
        self._focus_button = None
        self._month_label.configure(text=f"{calendar.month_name[self._month]} {self._year}")
        # Sunday-Saturday weeks, like the Master Schedule and Time Tracker calendars.
        for column, name in enumerate(("Su", "Mo", "Tu", "We", "Th", "Fr", "Sa")):
            ttk.Label(self._calendar_frame, text=name, width=4, anchor=tk.CENTER).grid(
                row=0, column=column, padx=1, pady=1
            )
        weeks = calendar.Calendar(firstweekday=calendar.SUNDAY).monthdayscalendar(self._year, self._month)
        for row, week in enumerate(weeks, 1):
            for column, day in enumerate(week):
                if day:
                    shown = date(self._year, self._month, day)
                    style = "Today.TButton" if shown == self._today else (
                        "Chosen.TButton" if shown == self._current else "TButton"
                    )
                    button = ttk.Button(
                        self._calendar_frame, text=str(day), width=4, style=style,
                        command=lambda value=day: self._select(value),
                    )
                    button.grid(row=row, column=column, padx=1, pady=1)
                    if shown == self._today or (shown == self._current and self._focus_button is None):
                        self._focus_button = button
        if self._focus_button is not None and self._dialog.winfo_viewable():
            self._focus_button.focus_set()
        elif self._dialog.winfo_viewable():
            self._dialog.focus_set()

    def _select(self, day: int) -> None:
        self._on_select(date(self._year, self._month, day).isoformat())
        self._dialog.destroy()

    def _select_today(self) -> None:
        self._on_select(self._today.isoformat())
        self._dialog.destroy()


def parse_date(text: str) -> date | None:
    """A date from ``YYYY-MM-DD``, ``YYYY/MM/DD`` or ``YYYY.MM.DD``; None when blank or invalid."""
    try:
        return date.fromisoformat(text.strip().replace("/", "-").replace(".", "-"))
    except ValueError:
        return None
