"""Sunday-first monthly calendar and Clock-style manual time entry."""

from __future__ import annotations

import calendar
import tkinter as tk
from datetime import date, datetime
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from employee_registry.persistence import EmployeeStore
from qms_common.database import DatabaseError
from qms_common.save_shortcut import SaveButton
from qms_common.report_widgets import ScrollableTab, report_tree
from qms_common.theme import add_theme_listener, palette

from .persistence import SessionStore, WorkSession, daily_minutes, hours_text, parse_timestamp, week_number


def week_text(day: date, shown_year: int) -> str:
    year, number = week_number(day)
    return f"Week {number}" + (f" ({year})" if year != shown_year else "")


class TimePicker(ttk.Frame):
    """Large independently editable hour/minute/period columns with step arrows."""

    def __init__(self, parent, hour="09", minute="00", period="AM"):
        super().__init__(parent)
        self.hour = tk.StringVar(self, hour)
        self.minute = tk.StringVar(self, minute)
        self.period = tk.StringVar(self, period)
        for column, (key, variable) in enumerate((
            ("hour", self.hour), ("minute", self.minute), ("period", self.period),
        )):
            self.columnconfigure(column * 2, weight=1)
            ttk.Button(self, text="^", width=4, command=lambda k=key: self.step(k, 1)).grid(
                row=0, column=column * 2, pady=(0, 6),
            )
            if key == "period":
                widget = ttk.Combobox(self, textvariable=variable, values=("AM", "PM"),
                                      state="readonly", width=3, justify=tk.CENTER, font=("Segoe UI", 24, "bold"))
            else:
                widget = ttk.Entry(self, textvariable=variable, width=3, justify=tk.CENTER,
                                   font=("Segoe UI", 28, "bold"))
                widget.bind("<FocusOut>", lambda _event, k=key: self.normalize(k))
            widget.grid(row=1, column=column * 2, sticky=tk.EW)
            widget.bind("<Up>", lambda _event, k=key: self._key_step(k, 1))
            widget.bind("<Down>", lambda _event, k=key: self._key_step(k, -1))
            ttk.Button(self, text="v", width=4, command=lambda k=key: self.step(k, -1)).grid(
                row=2, column=column * 2, pady=(6, 0),
            )
            if column < 2:
                ttk.Label(self, text=":" if column == 0 else " ", font=("Segoe UI", 24)).grid(
                    row=1, column=column * 2 + 1, padx=3,
                )

    def normalize(self, key):
        variable = getattr(self, key)
        value = variable.get()
        if len(value) <= 2 and value.isascii() and value.isdigit():
            number = int(value)
            if (key == "hour" and 1 <= number <= 12) or (key == "minute" and 0 <= number <= 59):
                variable.set(f"{number:02d}")

    def step(self, key, direction):
        try:
            self.time_text()
        except ValueError as error:
            messagebox.showerror("Time", str(error), parent=self)
            return
        variable = getattr(self, key)
        if key == "period":
            variable.set("PM" if variable.get() == "AM" else "AM")
        else:
            minimum, span = (1, 12) if key == "hour" else (0, 60)
            variable.set(f"{(int(variable.get()) - minimum + direction) % span + minimum:02d}")

    def _key_step(self, key, direction):
        self.step(key, direction)
        return "break"

    def time_text(self) -> str:
        hour, minute, period = self.hour.get(), self.minute.get(), self.period.get()
        if not (hour.isascii() and hour.isdigit() and minute.isascii() and minute.isdigit()
                and len(hour) <= 2 and len(minute) <= 2
                and 1 <= int(hour) <= 12 and 0 <= int(minute) <= 59 and period in ("AM", "PM")):
            raise ValueError("Enter hour 1-12, minute 00-59, and AM or PM.")
        return f"{int(hour) % 12 + (12 if period == 'PM' else 0):02d}:{int(minute):02d}"

    def set_time(self, timestamp: str):
        value = parse_timestamp(timestamp)
        self.hour.set(f"{value.hour % 12 or 12:02d}")
        self.minute.set(f"{value.minute:02d}")
        self.period.set("AM" if value.hour < 12 else "PM")

    def snapshot(self):
        return dict(hour=self.hour.get(), minute=self.minute.get(), period=self.period.get())

    def restore(self, values):
        for key, value in values.items():
            getattr(self, key).set(value)


class TimeTrackerFrame(ttk.Frame):
    session_key = "time_tracker.session"
    session_module_id = "time_tracker"

    def __init__(self, parent, employee_id: str = "", *, employee_store=None, session_store=None):
        super().__init__(parent, padding=12)
        # Injected stores route this screen through the API; the defaults stay local.
        self._employee_store = employee_store if employee_store is not None else EmployeeStore
        self._session_store = session_store if session_store is not None else SessionStore
        # A signed-in non-admin sees and edits only their own time.
        self.locked_employee_id = employee_id
        self.selected_day = date.today()
        self.month = self.selected_day.replace(day=1)
        self.employee_id = employee_id
        self.current = WorkSession()
        self.employees: dict[str, str] = {}
        self.sessions: list[WorkSession] = []
        self.totals: dict[date, int] = {}
        self.weeks: list[list[date]] = []
        self.employee_var = tk.StringVar(self)
        header = ttk.Frame(self)
        header.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(header, text="Employee").pack(side=tk.LEFT, padx=(0, 8))
        self.employee_box = ttk.Combobox(header, textvariable=self.employee_var, state="readonly", width=34)
        self.employee_box.pack(side=tk.LEFT)
        self.employee_box.bind("<<ComboboxSelected>>", self._change_employee)
        if self.locked_employee_id:
            self.employee_box.configure(state="disabled")
        ttk.Button(header, text="Refresh", command=self.refresh).pack(side=tk.LEFT, padx=8)
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        calendar_tab = ttk.Frame(self.notebook)
        self.notebook.add(calendar_tab, text="Calendar")
        nav = ttk.Frame(calendar_tab)
        nav.pack(fill=tk.X, pady=8)
        ttk.Button(nav, text="<", width=4, command=lambda: self._move_month(-1)).pack(side=tk.LEFT)
        self.month_var = tk.StringVar(self)
        ttk.Label(nav, textvariable=self.month_var, font=("Segoe UI", 14, "bold")).pack(side=tk.LEFT, padx=12)
        ttk.Button(nav, text=">", width=4, command=lambda: self._move_month(1)).pack(side=tk.LEFT)
        ttk.Button(nav, text="Today", command=lambda: self._select_day(date.today())).pack(side=tk.LEFT, padx=8)
        self.month_total = tk.StringVar(self)
        ttk.Label(nav, textvariable=self.month_total).pack(side=tk.RIGHT)
        panes = ttk.Panedwindow(calendar_tab, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True)
        self.calendar = tk.Canvas(panes, height=300, highlightthickness=0)
        panes.add(self.calendar, weight=3)
        self.calendar.bind("<Configure>", lambda _event: self._draw_calendar())
        self.calendar.bind("<Button-1>", self._calendar_click)
        lower = ttk.Frame(panes)
        panes.add(lower, weight=2)
        self.day_total = tk.StringVar(self)
        ttk.Label(lower, textvariable=self.day_total, font=("Segoe UI", 11, "bold")).pack(anchor=tk.W, pady=6)
        actions = ttk.Frame(lower)
        actions.pack(fill=tk.X, pady=(0, 6))
        for text, command in (("New Session", self._new), ("Open Selected", self._open),
                              ("Delete Selected", self._delete)):
            ttk.Button(actions, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        table = ttk.Frame(lower)
        table.pack(fill=tk.BOTH, expand=True)
        self.tree = report_tree(table, (
            ("start", "Start", 175), ("end", "End", 175),
            ("day_hours", "Hours this day", 110), ("notes", "Notes", 220),
        ), height=4)
        self.tree.bind("<Double-1>", lambda _event: self._open())
        ttk.Label(calendar_tab, text="Weekly totals: Sunday-Saturday, including adjacent-month days. "
                  "Week 1 is the week containing January 1. "
                  "Overnight hours count on the actual days worked.", style="Hint.TLabel",
                  wraplength=720).pack(anchor=tk.W, pady=(5, 0))
        self._build_editor()
        self._use()
        self.refresh()
        add_theme_listener(self, lambda _colors: self._draw_calendar())

    def _build_editor(self):
        tab = ScrollableTab(self.notebook, preserve_requested_size=True)
        self.notebook.add(tab, text="Session Entry")
        self.editor = tab
        form = tab.content
        form.columnconfigure(0, weight=1)
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="Enter one work session. Add another for each return to work.",
                  style="Hint.TLabel").grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 12))
        self.start_date = tk.StringVar(self)
        self.end_date = tk.StringVar(self)
        for column, (label, variable, hour, period) in enumerate((
            ("Start", self.start_date, "09", "AM"), ("End", self.end_date, "05", "PM"),
        )):
            box = ttk.LabelFrame(form, text=label, padding=12)
            box.grid(row=1, column=column, sticky=tk.NSEW, padx=(0, 10) if column == 0 else (0, 0))
            header = ttk.Frame(box)
            header.pack(fill=tk.X, pady=(0, 12))
            ttk.Label(header, text="Date (YYYY-MM-DD)").grid(row=0, column=0, sticky=tk.W)
            ttk.Entry(header, textvariable=variable, width=16).grid(row=1, column=0, sticky=tk.W, pady=(4, 0))
            header.columnconfigure(1, weight=1)
            picker = TimePicker(box, hour=hour, period=period)
            picker.pack(fill=tk.X)
            ttk.Button(header, text="Set Current Time",
                       command=lambda v=variable, p=picker: self._set_now(v, p)).grid(
                           row=0, column=1, rowspan=2, sticky=tk.E,
                       )
            if column == 0:
                self.start_picker = picker
            else:
                self.end_picker = picker
        ttk.Label(form, text="Overnight? Set the end date to the following day. Times use local clock "
                  "hours; no automatic daylight-saving adjustment.", style="Hint.TLabel", wraplength=650).grid(
                      row=2, column=0, columnspan=2, sticky=tk.W, pady=10,
                  )
        ttk.Label(form, text="Notes (optional)").grid(row=3, column=0, sticky=tk.W)
        self.notes = ScrolledText(form, height=4, width=40, wrap=tk.WORD, undo=True)
        self.notes.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=6)
        actions = ttk.Frame(form)
        actions.grid(row=5, column=0, columnspan=2, sticky=tk.W, pady=8)
        SaveButton(actions, text="Save Session", command=self._save).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(actions, text="Cancel / Calendar", command=self._cancel).pack(side=tk.LEFT)
        tab.bind_wheel()

    def _snapshot(self):
        return dict(employee_id=self.employee_id, start_date=self.start_date.get(),
                    end_date=self.end_date.get(), start_time=self.start_picker.snapshot(),
                    end_time=self.end_picker.snapshot(), notes=self.notes.get("1.0", "end-1c"))

    def _use(self, session=None):
        self.current = session or WorkSession(employee_id=self.employee_id,
                                             start=f"{self.selected_day}T09:00",
                                             end=f"{self.selected_day}T17:00")
        self.start_date.set(self.current.start[:10])
        self.end_date.set(self.current.end[:10])
        self.start_picker.set_time(self.current.start)
        self.end_picker.set_time(self.current.end)
        self.notes.delete("1.0", tk.END)
        self.notes.insert("1.0", self.current.notes)
        self.notes.edit_reset()
        self._saved_snapshot = self._snapshot()

    def _confirm(self):
        return not self.has_unsaved_changes() or messagebox.askyesno(
            "Time Tracker", "Discard unsaved session changes?", parent=self,
        )

    def _change_employee(self, _event=None):
        identity = self.employees.get(self.employee_var.get(), "")
        if identity == self.employee_id:
            return
        if not self._confirm():
            self._show_employee()
            return
        self.employee_id = identity
        self._use()
        self._reload()

    def _show_employee(self):
        self.employee_var.set(next((label for label, identity in self.employees.items()
                                   if identity == self.employee_id), ""))

    def refresh(self):
        try:
            employees = self._employee_store.list_employees(include_inactive=True)
        except (DatabaseError, OSError) as error:
            messagebox.showerror("Time Tracker", str(error), parent=self)
            return
        if self.locked_employee_id:
            employees = [employee for employee in employees if employee.entity_id == self.locked_employee_id]
        self.employees = {
            f"{employee.name} - {employee.employee_number or employee.entity_id}"
            + (" (inactive)" if not employee.active else ""): employee.entity_id
            for employee in employees
        }
        self.employee_box.configure(values=tuple(self.employees))
        if not self.employee_id and not self.has_unsaved_changes():
            self.employee_id = employees[0].entity_id if employees else ""
            self._use()
        self._show_employee()
        self._reload()

    def _reload(self):
        self.weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(self.month.year, self.month.month)
        try:
            sessions = self._session_store.list_sessions(self.employee_id, self.weeks[0][0], self.weeks[-1][-1])
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Time Tracker", str(error), parent=self)
            return
        self.sessions = sessions
        self.totals = daily_minutes(sessions, self.weeks[0][0], self.weeks[-1][-1])
        self.month_var.set(self.month.strftime("%B %Y"))
        monthly = sum(value for day, value in self.totals.items() if day.month == self.month.month)
        self.month_total.set(f"Month: {hours_text(monthly)}")
        self._draw_calendar()
        self._show_day()

    def _draw_calendar(self):
        self.calendar.delete("all")
        if not self.weeks:
            return
        colors = palette()
        self.calendar.configure(background=colors["field"])
        width, height = self.calendar.winfo_width(), self.calendar.winfo_height()
        column_width = width / 8
        header = 26
        row_height = max(1, (height - header) / len(self.weeks))
        for column, text in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Week total")):
            self.calendar.create_text((column + .5) * column_width, 13, text=text, fill=colors["fg"])
        for row, week in enumerate(self.weeks):
            y = header + row * row_height
            for column, day in enumerate(week):
                x = column * column_width
                selected = day == self.selected_day
                background = colors["select_bg"] if selected else colors["field"]
                foreground = colors["select_fg"] if selected else (
                    colors["fg"] if day.month == self.month.month else colors["hint"]
                )
                self.calendar.create_rectangle(x, y, x + column_width, y + row_height,
                                               fill=background, outline=colors["border"])
                label = str(day.day) + (" *" if day == date.today() else "")
                self.calendar.create_text(x + 7, y + 4, text=label, anchor=tk.NW, fill=foreground)
                if self.totals.get(day):
                    self.calendar.create_text(x + 7, y + row_height - 6, anchor=tk.SW,
                                               text=hours_text(self.totals[day]), fill=foreground)
            x = 7 * column_width
            middle = y + row_height / 2
            self.calendar.create_rectangle(x, y, x + column_width, y + row_height,
                                           fill=colors["field"], outline=colors["border"])
            self.calendar.create_text(x + column_width / 2, middle - 1, anchor=tk.S,
                                      text=week_text(week[0], self.month.year),
                                      fill=colors["hint"], tags=("week_number",))
            self.calendar.create_text(x + column_width / 2, middle + 1, anchor=tk.N,
                                      text=hours_text(sum(self.totals.get(day, 0) for day in week)),
                                      fill=colors["fg"], tags=("week_total", f"week_{row}"))

    def _calendar_click(self, event):
        row_height = (self.calendar.winfo_height() - 26) / max(1, len(self.weeks))
        if event.y < 26 or row_height <= 0:
            return
        column = int(event.x / max(1, self.calendar.winfo_width() / 8))
        row = int((event.y - 26) / row_height)
        if 0 <= column < 7 and 0 <= row < len(self.weeks):
            self._select_day(self.weeks[row][column])

    def _show_day(self):
        self.day_total.set(f"{self.selected_day:%A, %B %d, %Y} - "
                           f"{week_text(self.selected_day, self.selected_day.year)} - "
                           f"{hours_text(self.totals.get(self.selected_day, 0))}")
        self.tree.delete(*self.tree.get_children())
        for session in self.sessions:
            minutes = daily_minutes([session], self.selected_day, self.selected_day).get(self.selected_day, 0)
            if minutes:
                self.tree.insert("", tk.END, iid=session.entity_id, values=(
                    datetime.fromisoformat(session.start).strftime("%Y-%m-%d %I:%M %p"),
                    datetime.fromisoformat(session.end).strftime("%Y-%m-%d %I:%M %p"),
                    hours_text(minutes), session.notes.replace("\n", " "),
                ))

    def _select_day(self, day):
        if not 2 <= day.year <= 9998:
            messagebox.showinfo("Time Tracker", "Calendar supports years 2 through 9998.", parent=self)
            return
        if not self._confirm():
            return
        self.selected_day, self.month = day, day.replace(day=1)
        self._use()
        self._reload()
        self.notebook.select(0)

    def _move_month(self, delta):
        index = self.month.year * 12 + self.month.month - 1 + delta
        year, month = divmod(index, 12)
        if not 2 <= year <= 9998:
            messagebox.showinfo("Time Tracker", "Calendar supports years 2 through 9998.", parent=self)
            return
        self._select_day(date(year, month + 1, 1))

    def _new(self):
        if not self._confirm():
            return
        if not self.employee_id:
            messagebox.showinfo("Time Tracker", "Add an employee in Employee Registry, then Refresh.", parent=self)
            return
        self._use()
        self.notebook.select(1)

    def _open(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Time Tracker", "Select a session first.", parent=self)
            return
        if not self._confirm():
            return
        try:
            session = self._session_store.load(selection[0])
            if session is None:
                raise ValueError("This session no longer exists. Refresh the calendar.")
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Time Tracker", str(error), parent=self)
            return
        self._use(session)
        self.notebook.select(1)

    def _set_now(self, date_variable, picker):
        now = datetime.now().replace(second=0, microsecond=0)
        date_variable.set(now.date().isoformat())
        picker.set_time(now.isoformat(timespec="minutes"))

    def _save(self):
        try:
            session = WorkSession(
                entity_id=self.current.entity_id, employee_id=self.employee_id,
                start=f"{self.start_date.get().strip()}T{self.start_picker.time_text()}",
                end=f"{self.end_date.get().strip()}T{self.end_picker.time_text()}",
                notes=self.notes.get("1.0", "end-1c"),
            )
            self._session_store.save(session)
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Save Session", str(error), parent=self)
            return
        self.selected_day = parse_timestamp(session.start).date()
        self.month = self.selected_day.replace(day=1)
        self._use(session)
        self._reload()
        self.notebook.select(0)

    def _cancel(self):
        if self._confirm():
            self._use()
            self.notebook.select(0)

    def _delete(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Time Tracker", "Select a session first.", parent=self)
            return
        if not self._confirm():
            return
        if not messagebox.askyesno("Delete Session", "Permanently delete this entire session? "
                                  "Overnight sessions will be removed from both days.", parent=self):
            return
        try:
            self._session_store.delete(selection[0])
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Delete Session", str(error), parent=self)
            return
        self._use()
        self._reload()

    def has_unsaved_changes(self):
        return self._snapshot() != self._saved_snapshot

    def session_title(self):
        return f"Work session - {self.start_date.get()}"

    def session_save(self):
        self._save()

    def session_draft(self):
        return dict(entity_id=self.current.entity_id, fields=self._snapshot())

    def session_restore(self, draft):
        fields = draft["fields"]
        if self.locked_employee_id and fields["employee_id"] != self.locked_employee_id:
            raise ValueError("This draft is another employee's time. An administrator can reopen it.")
        self.employee_id = fields["employee_id"]
        self.current = WorkSession(entity_id=draft["entity_id"], employee_id=self.employee_id)
        self.start_date.set(fields["start_date"])
        self.end_date.set(fields["end_date"])
        self.start_picker.restore(fields["start_time"])
        self.end_picker.restore(fields["end_time"])
        self.notes.delete("1.0", tk.END)
        self.notes.insert("1.0", fields["notes"])
        self.notes.edit_reset()
        self._show_employee()
        self._saved_snapshot = None
        self._reload()
        self.notebook.select(1)
