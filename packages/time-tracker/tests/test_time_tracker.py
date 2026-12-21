import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from threading import Barrier

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from qms_common import database
from qms_common.database import StaleRecordError
from time_tracker.persistence import (
    SessionStore, WorkSession, daily_minutes, ensure_schema, hours_text, validate_session, week_number,
)


@pytest.fixture
def employee(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "test.sqlite3"))
    employee = Employee(name="Alex")
    EmployeeStore.save(employee)
    return employee


def work(employee, start="2026-10-17T09:00", end="2026-10-17T11:30", **kwargs):
    return WorkSession(employee_id=employee.entity_id, start=start, end=end, **kwargs)


@pytest.mark.parametrize("day,expected", [
    (date(2026, 12, 13), (2026, 51)),  # Sunday and Saturday of one week share a number
    (date(2026, 12, 19), (2026, 51)),
    (date(2026, 12, 27), (2027, 1)),   # the week containing Jan 1 is week 1 of the new year
    (date(2027, 1, 2), (2027, 1)),
    (date(2027, 1, 3), (2027, 2)),     # Excel WEEKNUM 2; ISO would say week 1
    (date(2027, 12, 25), (2027, 52)),
    (date(2028, 1, 1), (2028, 1)),     # Jan 1 on a Saturday
    (date(2028, 12, 30), (2028, 53)),
    (date(2028, 12, 31), (2029, 1)),
])
def test_week_number_sunday_start_with_january_first_in_week_one(day, expected):
    assert week_number(day) == expected


def test_multiple_sessions_roundtrip_edit_and_delete(employee):
    first = work(employee, notes="Morning")
    second = work(employee, "2026-10-17T18:00", "2026-10-17T21:00", notes="Evening")
    for session in (second, first):
        assert SessionStore.save(session) == session.entity_id
        assert SessionStore.load(session.entity_id) == session
    sessions = SessionStore.list_sessions(employee.entity_id, date(2026, 10, 17), date(2026, 10, 17))
    assert sessions == [first, second]
    assert daily_minutes(sessions, date(2026, 10, 17), date(2026, 10, 17)) == {date(2026, 10, 17): 330}
    first.end = "2026-10-17T12:00"
    SessionStore.save(first)
    assert SessionStore.load(first.entity_id).end == first.end
    SessionStore.delete(first.entity_id)
    assert SessionStore.load(first.entity_id) is None
    assert SessionStore.list_sessions(employee.entity_id, date(2026, 10, 17), date(2026, 10, 17)) == [second]
    with pytest.raises(ValueError, match="no longer exists"):
        SessionStore.delete(first.entity_id)


def test_checked_save_refuses_changed_deleted_or_existing_sessions(employee):
    original = work(employee, notes="Original")
    SessionStore.save_checked(original, None)
    with pytest.raises(StaleRecordError):
        SessionStore.save_checked(original, None)
    changed = replace(original, notes="Changed elsewhere")
    SessionStore.save(changed)
    with pytest.raises(StaleRecordError):
        SessionStore.save_checked(replace(original, notes="Old draft"), original)
    assert SessionStore.load(original.entity_id) == changed
    SessionStore.save_checked(replace(changed, notes="Reviewed"), changed)
    SessionStore.delete(original.entity_id)
    with pytest.raises(StaleRecordError):
        SessionStore.save_checked(original, changed)
    assert SessionStore.load(original.entity_id) is None


def test_checked_saves_allow_only_one_concurrent_editor(employee):
    original = work(employee)
    SessionStore.save(original)
    start = Barrier(2)

    def save(note):
        start.wait()
        try:
            SessionStore.save_checked(replace(original, notes=note), original)
        except StaleRecordError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, ("First", "Second")))
    assert sorted(results) == [False, True]
    assert SessionStore.load(original.entity_id).notes in ("First", "Second")


@pytest.mark.parametrize("start,end", [
    ("2026-10-17T08:00", "2026-10-17T10:00"),
    ("2026-10-17T10:00", "2026-10-17T13:00"),
    ("2026-10-17T09:30", "2026-10-17T10:00"),
    ("2026-10-17T08:00", "2026-10-17T13:00"),
    ("2026-10-17T09:00", "2026-10-17T11:30"),
])
def test_overlaps_rejected_without_changing_existing(employee, start, end):
    first = work(employee)
    SessionStore.save(first)
    with pytest.raises(ValueError, match="Overlaps"):
        SessionStore.save(work(employee, start, end))
    assert SessionStore.load(first.entity_id) == first


def test_adjacent_and_other_employees_allowed_and_edit_overlap_blocked(employee):
    first = work(employee)
    second = work(employee, "2026-10-17T11:30", "2026-10-17T12:00")
    SessionStore.save(first)
    SessionStore.save(second)
    other = Employee(name="Alex")
    EmployeeStore.save(other)
    SessionStore.save(work(other))
    first.end = "2026-10-17T11:31"
    with pytest.raises(ValueError, match="Overlaps"):
        SessionStore.save(first)
    assert SessionStore.load(first.entity_id).end == "2026-10-17T11:30"
    assert len(SessionStore.list_sessions(other.entity_id, date(2026, 10, 17), date(2026, 10, 17))) == 1


@pytest.mark.parametrize("start,end,expected", [
    ("2026-10-17T22:30", "2026-10-18T02:15", {date(2026, 10, 17): 90, date(2026, 10, 18): 135}),
    ("2026-10-31T23:59", "2026-11-01T00:01", {date(2026, 10, 31): 1, date(2026, 11, 1): 1}),
    ("2026-12-31T23:00", "2027-01-01T01:00", {date(2026, 12, 31): 60, date(2027, 1, 1): 60}),
    ("2024-02-28T23:00", "2024-03-01T01:00",
     {date(2024, 2, 28): 60, date(2024, 2, 29): 1440, date(2024, 3, 1): 60}),
    ("2026-10-17T23:59", "2026-10-18T00:00", {date(2026, 10, 17): 1}),
])
def test_midnight_split_totals_and_query_boundaries(employee, start, end, expected):
    session = work(employee, start, end)
    SessionStore.save(session)
    first, last = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    assert daily_minutes([session], first, last) == expected
    for day, minutes in expected.items():
        sessions = SessionStore.list_sessions(employee.entity_id, day, day)
        assert sessions == [session]
        assert daily_minutes(sessions, day, day) == {day: minutes}
    if end.endswith("T00:00"):
        assert SessionStore.list_sessions(employee.entity_id, last, last) == []


@pytest.mark.parametrize("start,end", [
    ("2026-10-17T09:00", "2026-10-17T09:00"),
    ("2026-10-17T09:00", "2026-10-16T09:00"),
    ("2026-02-29T09:00", "2026-03-01T10:00"),
    ("2026-10-17T9:00", "2026-10-17T10:00"),
    ("2026-10-17T24:00", "2026-10-18T10:00"),
    ("2026-10-17T09:00:30", "2026-10-17T10:00"),
    ("", "2026-10-17T10:00"),
    ("0001-01-01T09:00", "0001-01-01T10:00"),
])
def test_invalid_sessions_not_saved(employee, start, end):
    with pytest.raises(ValueError):
        SessionStore.save(work(employee, start, end))
    assert SessionStore.list_sessions(employee.entity_id, date(2026, 1, 1), date(2026, 12, 31)) == []


def test_employee_required_and_inactive_history_retained(employee):
    with pytest.raises(ValueError, match="Select an employee"):
        validate_session(WorkSession(start="2026-10-17T09:00", end="2026-10-17T10:00"))
    missing = work(employee)
    missing.employee_id = "missing"
    with pytest.raises(ValueError, match="no longer exists"):
        SessionStore.save(missing)
    session = work(employee)
    SessionStore.save(session)
    employee.active = False
    employee.name = "Renamed"
    EmployeeStore.save(employee)
    assert SessionStore.load(session.entity_id) == session
    session.notes = "Historical correction"
    SessionStore.save(session)


def test_database_guards_overlap_on_insert_and_update(employee):
    first, second = work(employee), work(employee, "2026-10-17T12:00", "2026-10-17T13:00")
    SessionStore.save(first)
    SessionStore.save(second)
    with sqlite3.connect(database.get_database_path()) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="overlaps"):
            connection.execute("INSERT INTO work_sessions VALUES ('another',?,?,?,'')",
                               (employee.entity_id, first.start, first.end))
        with pytest.raises(sqlite3.IntegrityError, match="overlaps"):
            connection.execute("UPDATE work_sessions SET start=? WHERE id=?",
                               ("2026-10-17T10:00", second.entity_id))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO work_sessions VALUES ('bad',?,'bad','worse','')", (employee.entity_id,))


def test_schema_idempotent_and_hours_display(employee):
    with database.open_connection() as connection:
        ensure_schema(connection)
        ensure_schema(connection)
        assert connection.execute("SELECT version FROM schema_migrations WHERE module='time_tracker'").fetchone()[0] == 1
    assert hours_text(0) == "0h 00m"
    assert hours_text(330) == "5h 30m"
