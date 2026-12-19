"""Shared physical-machine identities; work-center types remain separate board data."""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from uuid import uuid4

from .database import (
    DatabaseError, begin_write, initialize_database, open_connection, schema_setup, table_columns, table_exists,
)
from .database_adapter import PostgreSQLConnection

MACHINE_TABLE = "shop_board_machines"
ALIAS_TABLE = "machine_name_aliases"
EXPORT_VERSION_KEY = "machine_registry_version"


def daily_hours(value: str | float) -> float:
    try:
        hours = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("Available hours per day must be between 0 and 24.") from error
    if not math.isfinite(hours) or not 0 <= hours <= 24:
        raise ValueError("Available hours per day must be between 0 and 24.")
    return hours


@dataclass(frozen=True)
class Machine:
    name: str
    station: str
    hours_per_day: float = 8
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip() or self.name != self.name.strip() or (
            len(self.name) > 80 or any(ord(char) < 32 for char in self.name)
        ):
            raise ValueError("Machine name must be 1 to 80 characters without surrounding whitespace.")
        if not isinstance(self.entity_id, str) or not self.entity_id.strip():
            raise ValueError("Machine identity is required.")
        if not isinstance(self.station, str):
            raise ValueError("Work-center type must be a name or blank for an unclassified machine.")
        hours = daily_hours(self.hours_per_day)
        if (not isinstance(self.weekdays, tuple)
                or any(type(day) is not int or not 0 <= day <= 6 for day in self.weekdays)
                or len(set(self.weekdays)) != len(self.weekdays)):
            raise ValueError("Working weekdays must be distinct days from Monday through Sunday.")
        if hours > 0 and not self.weekdays:
            raise ValueError("Select at least one working weekday, or set available hours to zero.")
        if not self.station and hours:
            raise ValueError("An unclassified machine must have zero available hours until its type is configured.")

    @property
    def weekly_hours(self) -> float:
        return self.hours_per_day * len(self.weekdays)

    def hours_on(self, day: date) -> float:
        return self.hours_per_day if day.weekday() in self.weekdays else 0


def machine_from_record(record) -> Machine:
    mask = record["weekdays"]
    if type(mask) is not int or not 0 <= mask <= 127:
        raise ValueError("Machine working weekdays must be a valid seven-day mask.")
    return Machine(record["name"], record["station"], daily_hours(record["hours_per_day"]),
                   tuple(day for day in range(7) if mask & (1 << day)), record["id"])


def _key(name: str) -> str:
    return name.strip().casefold()


def _alias(connection: sqlite3.Connection, name: str, machine_id: str) -> None:
    key = _key(name)
    found = connection.execute(f"SELECT machine_id FROM {ALIAS_TABLE} WHERE name_key=?", (key,)).fetchone()
    if found is not None and found["machine_id"] != machine_id:
        raise ValueError(f"A machine with the name {name!r} already exists, or used that name previously.")
    connection.execute(
        f"INSERT INTO {ALIAS_TABLE}(name_key,machine_id) VALUES (?,?) ON CONFLICT DO NOTHING", (key, machine_id),
    )


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    name_collation = "" if isinstance(connection, PostgreSQLConnection) else " COLLATE NOCASE"
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {MACHINE_TABLE} (
            id TEXT PRIMARY KEY, name TEXT NOT NULL{name_collation} UNIQUE,
            station TEXT NOT NULL,
            hours_per_day REAL NOT NULL CHECK(hours_per_day >= 0 AND hours_per_day <= 24),
            weekdays INTEGER NOT NULL CHECK(weekdays >= 0 AND weekdays <= 127)
        )
    """)
    if isinstance(connection, PostgreSQLConnection):
        connection.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {MACHINE_TABLE}_name_ci_idx "
            f"ON {MACHINE_TABLE}(LOWER(name))"
        )
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {ALIAS_TABLE} (
            name_key TEXT PRIMARY KEY,
            machine_id TEXT NOT NULL REFERENCES {MACHINE_TABLE}(id) ON DELETE CASCADE
        )
    """)
    reconcile_machine_links(connection)


def load_machines(connection: sqlite3.Connection) -> list[Machine]:
    return [machine_from_record(row) for row in connection.execute(
        f"SELECT * FROM {MACHINE_TABLE} ORDER BY station,LOWER(name)"
    )]


def resolve_machine(
    connection: sqlite3.Connection, name: str, machine_id: str = "", *, create: bool = False,
) -> Machine | None:
    if machine_id:
        row = connection.execute(f"SELECT * FROM {MACHINE_TABLE} WHERE id=?", (machine_id,)).fetchone()
        if row is None:
            raise ValueError("The selected machine no longer exists. Refresh and choose a machine.")
        return machine_from_record(row)
    if not name.strip():
        return None
    row = connection.execute(
        f"SELECT m.* FROM {MACHINE_TABLE} m JOIN {ALIAS_TABLE} a ON a.machine_id=m.id WHERE a.name_key=?",
        (_key(name),),
    ).fetchone()
    if row is not None:
        return machine_from_record(row)
    machine = Machine(name.strip(), "", 0, ())
    if not create:
        return None
    connection.execute(
        f"INSERT INTO {MACHINE_TABLE}(id,name,station,hours_per_day,weekdays) VALUES (?,?,'',0,0)",
        (machine.entity_id, machine.name),
    )
    _alias(connection, machine.name, machine.entity_id)
    return machine


def reconcile_machine_links(connection: sqlite3.Connection) -> None:
    """Backfill exact names only; preserve IDs and reject ambiguous/colliding records."""
    try:
        machines = {machine.entity_id: machine for machine in load_machines(connection)}
        for alias in connection.execute(f"SELECT * FROM {ALIAS_TABLE}"):
            if (not alias["name_key"] or alias["name_key"] != _key(alias["name_key"])
                    or alias["machine_id"] not in machines):
                raise ValueError("Machine aliases contain an invalid name or missing machine.")
        for machine in machines.values():
            _alias(connection, machine.name, machine.entity_id)
        if not table_exists(connection, "tooling_assemblies"):
            return
        if "machine_id" not in table_columns(connection, "tooling_assemblies"):
            connection.execute(
                f"ALTER TABLE tooling_assemblies ADD COLUMN machine_id TEXT REFERENCES {MACHINE_TABLE}(id)"
            )
        updates, guids, numbers = [], set(), set()
        for row in connection.execute("SELECT id,machine,machine_id,fusion_guid,tool_number FROM tooling_assemblies"):
            machine = resolve_machine(connection, row["machine"], row["machine_id"] or "", create=True)
            identity, name = (machine.entity_id, machine.name) if machine is not None else (None, "")
            if row["fusion_guid"]:
                key = (identity, row["fusion_guid"])
                if key in guids:
                    raise ValueError(f"Duplicate Fusion identity on machine {name!r}; review the existing assemblies.")
                guids.add(key)
            if identity and row["tool_number"]:
                key = (identity, row["tool_number"])
                if key in numbers:
                    raise ValueError(f"Duplicate T{row['tool_number']} on machine {name!r}; review the existing assemblies.")
                numbers.add(key)
            if identity != row["machine_id"] or name != row["machine"]:
                updates.append((identity, name, row["id"]))
        connection.executemany("UPDATE tooling_assemblies SET machine_id=?,machine=? WHERE id=?", updates)
        if isinstance(connection, PostgreSQLConnection):
            columns = [
                row[0]
                for row in connection.execute(
                    """SELECT a.attname
                    FROM pg_index i
                    JOIN pg_class idx ON idx.oid=i.indexrelid
                    JOIN pg_class tbl ON tbl.oid=i.indrelid
                    JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, position) ON TRUE
                    JOIN pg_attribute a ON a.attrelid=tbl.oid AND a.attnum=k.attnum
                    WHERE idx.relname=? AND tbl.relname=? AND i.indisvalid
                    ORDER BY k.position""",
                    ("tooling_assemblies_fusion_idx", "tooling_assemblies"),
                )
            ]
        else:
            columns = [
                row["name"]
                for row in connection.execute("PRAGMA index_info(tooling_assemblies_fusion_idx)")
            ]
        if columns and columns != ["machine_id", "fusion_guid"]:
            connection.execute("DROP INDEX tooling_assemblies_fusion_idx")
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS tooling_assemblies_fusion_idx
            ON tooling_assemblies(machine_id,fusion_guid) WHERE fusion_guid <> ''
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS tooling_assemblies_unassigned_fusion_idx
            ON tooling_assemblies(fusion_guid) WHERE fusion_guid <> '' AND machine_id IS NULL
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS tooling_assemblies_machine_id_idx ON tooling_assemblies(machine_id)")
    except ValueError as error:
        raise DatabaseError(f"Could not link shared machines: {error}") from error


def save_machine(connection: sqlite3.Connection, machine: Machine) -> None:
    if machine.station and (
        not table_exists(connection, "shop_board_stages")
        or machine.station in ("New", "Complete", "Invoiced", "Delivered")
        or connection.execute("SELECT 1 FROM shop_board_stages WHERE name=?", (machine.station,)).fetchone() is None
    ):
        raise ValueError("Select an existing work-center type for the machine.")
    duplicate = resolve_machine(connection, machine.name)
    if duplicate is not None and duplicate.entity_id != machine.entity_id:
        raise ValueError("A machine with that name already exists, or used that name previously.")
    connection.execute(f"""
        INSERT INTO {MACHINE_TABLE}(id,name,station,hours_per_day,weekdays) VALUES (?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET name=excluded.name,station=excluded.station,
            hours_per_day=excluded.hours_per_day,weekdays=excluded.weekdays
    """, (machine.entity_id, machine.name, machine.station, machine.hours_per_day,
          sum(1 << day for day in machine.weekdays)))
    _alias(connection, machine.name, machine.entity_id)
    if table_exists(connection, "tooling_assemblies"):
        connection.execute("UPDATE tooling_assemblies SET machine=? WHERE machine_id=?", (machine.name, machine.entity_id))
    if table_exists(connection, "shop_board_assignments"):
        connection.execute("""
            DELETE FROM shop_board_assignments WHERE machine_id=? AND NOT EXISTS (
                SELECT 1 FROM shop_board_steps s WHERE s.line_id=shop_board_assignments.line_id
                AND s.position=shop_board_assignments.position AND s.station=?)
        """, (machine.entity_id, machine.station))


def delete_machine(connection: sqlite3.Connection, entity_id: str) -> None:
    if table_exists(connection, "tooling_assemblies"):
        uses = connection.execute("SELECT COUNT(*) FROM tooling_assemblies WHERE machine_id=?", (entity_id,)).fetchone()[0]
        if uses:
            raise ValueError(f"This machine is used by {uses} tooling assembl{'y' if uses == 1 else 'ies'}. "
                             "Keep it with zero available hours, or remove those machine references first.")
    if connection.execute(f"DELETE FROM {MACHINE_TABLE} WHERE id=?", (entity_id,)).rowcount != 1:
        raise ValueError("This machine no longer exists. Reopen Machine Capacity.")
    if table_exists(connection, "shop_board_assignments"):
        connection.execute("DELETE FROM shop_board_assignments WHERE machine_id=?", (entity_id,))


@contextmanager
def _connection(*, write: bool = False):
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        if write:
            begin_write(connection)
        else:
            connection.execute("BEGIN")
        yield connection


class MachineStore:
    @staticmethod
    def load() -> list[Machine]:
        with _connection() as connection:
            return load_machines(connection)

    @staticmethod
    def save(machine: Machine) -> None:
        with _connection(write=True) as connection:
            save_machine(connection, machine)

    @staticmethod
    def find(name: str) -> Machine | None:
        with _connection() as connection:
            return resolve_machine(connection, name)
