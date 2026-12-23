"""Minute-precision local work sessions and midnight-split totals."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from uuid import uuid4

from employee_registry.persistence import ensure_schema as ensure_employee_schema
from qms_common.database import StaleRecordError, open_connection, record_schema_version, schema_setup
from qms_common.database_adapter import PostgreSQLConnection


@dataclass
class WorkSession:
    employee_id: str = ""
    start: str = ""
    end: str = ""
    notes: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))


def parse_timestamp(value: str) -> datetime:
    try:
        result = datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except ValueError as error:
        raise ValueError("Use valid dates (YYYY-MM-DD) and times to the minute.") from error
    if result.isoformat(timespec="minutes") != value:
        raise ValueError("Use dates in YYYY-MM-DD format and times to the minute.")
    return result


def validate_session(session: WorkSession) -> tuple[datetime, datetime]:
    if not session.employee_id:
        raise ValueError("Select an employee.")
    start, end = parse_timestamp(session.start), parse_timestamp(session.end)
    if not (2 <= start.year <= 9998 and 2 <= end.year <= 9998):
        raise ValueError("Work session dates must be in years 2 through 9998.")
    if end <= start:
        raise ValueError("End must be after start. For overnight work, set the next end date.")
    return start, end


def daily_minutes(sessions: list[WorkSession], first: date, last: date) -> dict[date, int]:
    """Allocate [start, end) minutes to actual dates in inclusive requested bounds."""
    totals: dict[date, int] = defaultdict(int)
    lower = datetime.combine(first, time.min)
    upper = (datetime.combine(last + timedelta(days=1), time.min)
             if last < date.max else datetime.max)
    for session in sessions:
        start, end = validate_session(session)
        cursor, stop = max(start, lower), min(end, upper)
        while cursor < stop:
            midnight = (datetime.combine(cursor.date() + timedelta(days=1), time.min)
                        if cursor.date() < date.max else datetime.max)
            boundary = min(stop, midnight)
            totals[cursor.date()] += int((boundary - cursor).total_seconds() // 60)
            cursor = boundary
    return dict(totals)


def hours_text(minutes: int) -> str:
    return f"{minutes // 60}h {minutes % 60:02d}m"


def week_number(day: date) -> tuple[int, int]:
    """(year, number) of the Sunday-Saturday week containing ``day``.

    Week 1 is the week containing January 1 (Excel WEEKNUM / Outlook style). The week
    spanning New Year is week 1 of the new year, so all seven days share one number.
    """
    saturday = day + timedelta(days=(5 - day.weekday()) % 7)
    return saturday.year, (saturday.timetuple().tm_yday - 1) // 7 + 1


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    ensure_employee_schema(connection)
    if isinstance(connection, PostgreSQLConnection):
        connection.execute(
            """CREATE TABLE IF NOT EXISTS work_sessions (
                id TEXT PRIMARY KEY,
                employee_id TEXT NOT NULL REFERENCES employees(id),
                start TEXT NOT NULL CHECK (
                    start ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}$'
                    AND to_char(start::timestamp, 'YYYY-MM-DD"T"HH24:MI') = start
                ),
                "end" TEXT NOT NULL CHECK (
                    "end" ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}$'
                    AND to_char("end"::timestamp, 'YYYY-MM-DD"T"HH24:MI') = "end"
                ),
                notes TEXT NOT NULL DEFAULT '',
                CHECK ("end" > start)
            )"""
        )
    else:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS work_sessions (
                id TEXT PRIMARY KEY,
                employee_id TEXT NOT NULL REFERENCES employees(id),
                start TEXT NOT NULL,
                "end" TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                CHECK (length(start)=16 AND strftime('%Y-%m-%dT%H:%M',start) IS NOT NULL
                       AND start=strftime('%Y-%m-%dT%H:%M',start)),
                CHECK (length("end")=16 AND strftime('%Y-%m-%dT%H:%M',"end") IS NOT NULL
                       AND "end"=strftime('%Y-%m-%dT%H:%M',"end")),
                CHECK ("end" > start)
            )"""
        )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS work_sessions_employee_start ON work_sessions(employee_id,start)"
    )
    if isinstance(connection, PostgreSQLConnection):
        connection.execute(
            """CREATE OR REPLACE FUNCTION prevent_work_session_overlap()
            RETURNS trigger AS $open_erp$
            BEGIN
                PERFORM pg_advisory_xact_lock(hashtext(NEW.employee_id));
                IF EXISTS (
                    SELECT 1 FROM work_sessions
                    WHERE employee_id=NEW.employee_id AND id<>NEW.id
                      AND start<NEW."end" AND "end">NEW.start
                ) THEN
                    RAISE EXCEPTION
                        'Work session overlaps an existing session for this employee.'
                        USING ERRCODE = '23P01';
                END IF;
                RETURN NEW;
            END;
            $open_erp$ LANGUAGE plpgsql"""
        )
        if not connection.execute(
            "SELECT 1 FROM pg_trigger WHERE tgname='work_sessions_overlap' AND NOT tgisinternal"
        ).fetchone():
            connection.execute(
                """CREATE TRIGGER work_sessions_overlap
                BEFORE INSERT OR UPDATE ON work_sessions
                FOR EACH ROW EXECUTE FUNCTION prevent_work_session_overlap()"""
            )
    else:
        # Enforce half-open intervals in SQLite too, including concurrent saves and recovery.
        for action in ("INSERT", "UPDATE"):
            connection.execute(
                f"""CREATE TRIGGER IF NOT EXISTS work_sessions_overlap_{action.lower()}
                    BEFORE {action} ON work_sessions
                    WHEN EXISTS (
                        SELECT 1 FROM work_sessions
                        WHERE employee_id=NEW.employee_id AND id<>NEW.id
                          AND start<NEW."end" AND "end">NEW.start
                    )
                    BEGIN SELECT RAISE(ABORT, 'Work session overlaps an existing session for this employee.');
                    END"""
            )
    record_schema_version(connection, "time_tracker", 1)


def _session(row: sqlite3.Row) -> WorkSession:
    return WorkSession(entity_id=row["id"], employee_id=row["employee_id"],
                       start=row["start"], end=row["end"], notes=row["notes"])


class SessionStore:
    @staticmethod
    def list_sessions(employee_id: str, first: date, last: date) -> list[WorkSession]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """SELECT * FROM work_sessions WHERE employee_id=?
                   AND start<? AND "end">? ORDER BY start,id""",
                (employee_id, datetime.combine(last, time.max).isoformat(),
                 datetime.combine(first, time.min).isoformat(timespec="minutes")),
            ).fetchall()
        return [_session(row) for row in rows]

    @staticmethod
    def load(entity_id: str) -> WorkSession | None:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM work_sessions WHERE id=?", (entity_id,)).fetchone()
        return _session(row) if row else None

    @staticmethod
    def save(session: WorkSession) -> str:
        validate_session(session)
        with open_connection() as connection:
            ensure_schema(connection)
            if not connection.execute("SELECT 1 FROM employees WHERE id=?", (session.employee_id,)).fetchone():
                raise ValueError("This employee no longer exists. Refresh the employee list.")
            overlap = connection.execute(
                """SELECT start,"end" FROM work_sessions WHERE employee_id=? AND id<>?
                   AND start<? AND "end">? LIMIT 1""",
                (session.employee_id, session.entity_id, session.end, session.start),
            ).fetchone()
            if overlap:
                raise ValueError(f"Overlaps an existing session: {overlap['start']} to {overlap['end']}.")
            connection.execute(
                """INSERT INTO work_sessions(id,employee_id,start,"end",notes) VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET employee_id=excluded.employee_id,
                   start=excluded.start,"end"=excluded."end",notes=excluded.notes""",
                (session.entity_id, session.employee_id, session.start, session.end, session.notes.strip()),
            )
        return session.entity_id

    @staticmethod
    def save_checked(session: WorkSession, baseline: WorkSession | None) -> str:
        """Insert a new session or atomically replace the saved values that were opened."""
        validate_session(session)
        if baseline is not None and baseline.entity_id != session.entity_id:
            raise ValueError("The original work session ID does not match.")
        values = (session.employee_id, session.start, session.end, session.notes.strip())
        with open_connection() as connection:
            ensure_schema(connection)
            if not connection.execute("SELECT 1 FROM employees WHERE id=?", (session.employee_id,)).fetchone():
                raise ValueError("This employee no longer exists. Refresh the employee list.")
            if baseline is None:
                result = connection.execute(
                    """INSERT INTO work_sessions(id,employee_id,start,"end",notes) VALUES (?,?,?,?,?)
                       ON CONFLICT(id) DO NOTHING""",
                    (session.entity_id, *values),
                )
            else:
                result = connection.execute(
                    """UPDATE work_sessions SET employee_id=?,start=?,"end"=?,notes=?
                       WHERE id=? AND employee_id=? AND start=? AND "end"=? AND notes=?""",
                    (*values, session.entity_id, baseline.employee_id, baseline.start, baseline.end, baseline.notes),
                )
            if result.rowcount != 1:
                raise StaleRecordError("This work session changed or was deleted. Reopen it before saving.")
        return session.entity_id

    @staticmethod
    def delete(entity_id: str, *, employee_id: str | None = None) -> None:
        """Delete a session; with ``employee_id``, only while it still belongs to that employee."""
        query, params = "DELETE FROM work_sessions WHERE id=?", (entity_id,)
        if employee_id is not None:
            query, params = query + " AND employee_id=?", (*params, employee_id)
        with open_connection() as connection:
            ensure_schema(connection)
            if connection.execute(query, params).rowcount != 1:
                raise ValueError("This session no longer exists. Refresh the calendar.")
