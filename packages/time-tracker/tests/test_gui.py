import json
import tkinter as tk
from datetime import date

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from qms_common import database
from qms_common.session import autosave
from time_tracker.gui import TimePicker, TimeTrackerFrame
from time_tracker.persistence import SessionStore, WorkSession


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "test.sqlite3"))
    employee = Employee(name="Alex", employee_number="EMP-1")
    EmployeeStore.save(employee)
    root = tk.Tk()
    root.withdraw()
    frame = TimeTrackerFrame(root)
    frame.pack(fill=tk.BOTH, expand=True)
    frame._select_day(date(2026, 10, 17))
    yield frame
    root.destroy()


def set_times(frame, start="2026-10-17T09:00", end="2026-10-17T11:30"):
    frame.start_date.set(start[:10])
    frame.end_date.set(end[:10])
    frame.start_picker.set_time(start)
    frame.end_picker.set_time(end)


@pytest.mark.parametrize("hour,period,expected", [
    ("12", "AM", "00:00"), ("12", "PM", "12:00"), ("01", "PM", "13:00"), ("11", "AM", "11:00"),
])
def test_time_picker_noon_midnight(frame, hour, period, expected):
    picker = frame.start_picker
    picker.hour.set(hour)
    picker.minute.set("00")
    picker.period.set(period)
    assert picker.time_text() == expected


def test_picker_independent_steps_and_invalid_raw_input(frame, monkeypatch):
    picker = frame.start_picker
    picker.set_time("2026-10-17T11:59")
    picker.step("minute", 1)
    assert picker.snapshot() == dict(hour="11", minute="00", period="AM")
    picker.hour.set("12")
    picker.step("hour", 1)
    assert picker.hour.get() == "01"
    picker.step("hour", -1)
    assert picker.hour.get() == "12"
    picker.step("period", 1)
    assert picker.period.get() == "PM"
    errors = []
    monkeypatch.setattr("time_tracker.gui.messagebox.showerror", lambda *a, **kw: errors.append(a))
    picker.minute.set("bad")
    picker.step("minute", 1)
    assert picker.minute.get() == "bad" and errors
    with pytest.raises(ValueError):
        picker.time_text()
    picker.minute.set("1" * 5000)
    picker.normalize("minute")
    assert len(picker.minute.get()) == 5000


def test_set_current_time_fills_only_its_own_section(frame, monkeypatch):
    import time_tracker.gui as gui

    class FixedNow(gui.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 23, 22, 41, 37)

    monkeypatch.setattr(gui, "datetime", FixedNow)
    set_times(frame)
    buttons = [w for w in _walk(frame.editor) if isinstance(w, tk.ttk.Button) and w.cget("text") == "Set Current Time"]
    assert len(buttons) == 2
    buttons[1].invoke()
    assert frame.end_date.get() == "2026-10-23"
    assert frame.end_picker.snapshot() == dict(hour="10", minute="41", period="PM")
    assert frame.start_date.get() == "2026-10-17"
    assert frame.start_picker.snapshot() == dict(hour="09", minute="00", period="AM")
    buttons[0].invoke()
    assert frame.start_date.get() == "2026-10-23"
    assert frame.start_picker.time_text() == "22:41"


def _walk(widget):
    for child in widget.winfo_children():
        yield child
        yield from _walk(child)


def test_save_multiple_sessions_and_calendar_totals(frame):
    assert not frame.has_unsaved_changes()
    assert frame.weeks[0][0].weekday() == 6
    frame._new()
    set_times(frame)
    frame.notes.insert("1.0", "Morning")
    frame._save()
    assert not frame.has_unsaved_changes()
    assert frame.totals[date(2026, 10, 17)] == 150
    first_id = frame.current.entity_id
    frame._new()
    assert frame.current.entity_id != first_id
    set_times(frame, "2026-10-17T18:00", "2026-10-17T21:00")
    frame._save()
    assert len(frame.tree.get_children()) == 2
    assert "5h 30m" in frame.day_total.get()
    assert "5h 30m" in frame.month_total.get()
    frame.tree.selection_set(first_id)
    frame._open()
    assert frame.notes.get("1.0", "end-1c") == "Morning"
    frame.end_picker.minute.set("45")
    frame._save()
    assert frame.totals[date(2026, 10, 17)] == 345


def test_overlap_invalid_dates_draft_and_refresh_preserve_raw_edits(frame):
    SessionStore.save(WorkSession(employee_id=frame.employee_id,
                                 start="2026-10-17T09:00", end="2026-10-17T10:00"))
    set_times(frame)
    result = autosave(frame)
    assert result.status == "draft"
    assert "Overlaps" in result.reason
    frame.start_picker.hour.set("invalid")
    frame.end_date.set("unfinished")
    frame.notes.insert("1.0", "Unfinished note")
    draft = json.loads(json.dumps(frame.session_draft()))
    frame._use()
    frame.session_restore(draft)
    frame.refresh()
    assert frame.start_picker.hour.get() == "invalid"
    assert frame.end_date.get() == "unfinished"
    assert frame.notes.get("1.0", "end-1c") == "Unfinished note"
    assert frame.has_unsaved_changes()
    assert frame.current.entity_id == draft["entity_id"]


def test_dirty_guards_and_employee_identity(frame, monkeypatch):
    second = Employee(name="Alex", employee_number="EMP-2")
    EmployeeStore.save(second)
    frame.refresh()
    original = frame.employee_id
    frame.notes.insert("1.0", "Unsaved")
    monkeypatch.setattr("time_tracker.gui.messagebox.askyesno", lambda *a, **kw: False)
    frame._select_day(date(2026, 10, 18))
    assert frame.selected_day == date(2026, 10, 17)
    frame.employee_var.set(next(label for label, identity in frame.employees.items() if identity == second.entity_id))
    frame._change_employee()
    assert frame.employee_id == original
    frame._new()
    assert frame.notes.get("1.0", "end-1c") == "Unsaved"
    monkeypatch.setattr("time_tracker.gui.messagebox.askyesno", lambda *a, **kw: True)
    frame._cancel()
    assert not frame.has_unsaved_changes()
    frame.employee_var.set(next(label for label, identity in frame.employees.items() if identity == second.entity_id))
    frame._change_employee()
    assert frame.employee_id == second.entity_id
    assert len(frame.employees) == 2


def test_overnight_split_week_month_and_delete(frame, monkeypatch):
    frame._select_day(date(2026, 10, 31))
    set_times(frame, "2026-10-31T23:00", "2026-11-01T02:00")
    frame._save()
    identity = frame.current.entity_id
    assert frame.month_total.get() == "Month: 1h 00m"
    week_totals = [frame.calendar.itemcget(item, "text") for item in frame.calendar.find_withtag("week_total")]
    assert week_totals[-1] == "1h 00m"
    frame._select_day(date(2026, 11, 1))
    assert frame.month_total.get() == "Month: 2h 00m"
    assert "2h 00m" in frame.day_total.get()
    week_totals = [frame.calendar.itemcget(item, "text") for item in frame.calendar.find_withtag("week_total")]
    assert week_totals[0] == "2h 00m"
    frame.tree.selection_set(identity)
    monkeypatch.setattr("time_tracker.gui.messagebox.askyesno", lambda *a, **kw: False)
    frame._delete()
    assert SessionStore.load(identity) is not None
    monkeypatch.setattr("time_tracker.gui.messagebox.askyesno", lambda *a, **kw: True)
    frame._delete()
    assert SessionStore.load(identity) is None
    assert frame.totals == {}


def test_calendar_rows_and_selected_day_show_week_numbers(frame):
    frame._select_day(date(2026, 12, 29))
    labels = [frame.calendar.itemcget(item, "text") for item in frame.calendar.find_withtag("week_number")]
    assert labels == ["Week 49", "Week 50", "Week 51", "Week 52", "Week 1 (2027)"]
    assert "Week 1 (2027)" in frame.day_total.get()
    frame._select_day(date(2027, 1, 1))
    assert frame.calendar.itemcget(frame.calendar.find_withtag("week_number")[0], "text") == "Week 1"
    assert frame.day_total.get() == "Friday, January 01, 2027 - Week 1 - 0h 00m"


def test_calendar_and_editor_at_shell_minimum(frame):
    root = frame.winfo_toplevel()
    root.geometry("780x570")
    root.deiconify()
    root.update()
    assert frame.calendar.winfo_height() > 100
    frame.notebook.select(1)
    root.update()
    assert frame.editor.canvas.winfo_height() > 200
    frame.editor.canvas.yview_moveto(1)
    root.update()
    assert frame.editor.canvas.yview()[1] == 1
    assert isinstance(frame.start_picker, TimePicker)


def test_empty_employee_registry_needs_employee_and_refresh_loads_one(frame, monkeypatch):
    with database.open_connection() as connection:
        connection.execute("DELETE FROM employees")
    empty = TimeTrackerFrame(frame.winfo_toplevel())
    try:
        infos = []
        monkeypatch.setattr("time_tracker.gui.messagebox.showinfo", lambda *a, **kw: infos.append(a))
        assert empty.employee_id == ""
        assert not empty.has_unsaved_changes()
        empty._new()
        assert "Add an employee" in infos[0][1]
        employee = Employee(name="New employee")
        EmployeeStore.save(employee)
        empty.refresh()
        assert empty.employee_id == employee.entity_id
        assert not empty.has_unsaved_changes()
    finally:
        empty.destroy()


def test_locked_tracker_shows_and_saves_only_the_signed_in_employee(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "lock.sqlite3"))
    alex = EmployeeStore.save(Employee(name="Alex", employee_number="EMP-1"))
    sam = EmployeeStore.save(Employee(name="Sam", employee_number="EMP-2"))
    SessionStore.save(WorkSession(employee_id=alex, start="2026-10-17T09:00", end="2026-10-17T10:00"))
    root = tk.Tk()
    root.withdraw()
    try:
        frame = TimeTrackerFrame(root, employee_id=sam)
        frame._select_day(date(2026, 10, 17))
        assert frame.employee_id == sam
        assert list(frame.employees.values()) == [sam]
        assert str(frame.employee_box.cget("state")) == "disabled"
        assert frame.employee_var.get() == "Sam - EMP-2"
        assert frame.tree.get_children() == ()
        other = dict(entity_id="x", fields=dict(frame._snapshot(), employee_id=alex))
        with pytest.raises(ValueError, match="another employee"):
            frame.session_restore(other)
        set_times(frame)
        frame._save()
        assert [s.employee_id for s in SessionStore.list_sessions(sam, date(2026, 10, 1), date(2026, 10, 31))] == [sam]
    finally:
        root.destroy()
