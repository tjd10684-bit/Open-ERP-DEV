"""Shop-board tables and work-center lookup, independent of stores and UI."""

import sqlite3
from qms_common.database import DatabaseError, run_script, schema_setup
from qms_common.machines import ensure_schema as ensure_machine_schema

from .board_model import STAGES


@schema_setup
def ensure_capacity_schema(connection: sqlite3.Connection) -> None:
    ensure_machine_schema(connection)
    # Optional machine per route step. A separate table rather than a shop_board_steps column so
    # older clients sharing the database keep saving routes with their positional inserts.
    connection.execute("""
        CREATE TABLE IF NOT EXISTS shop_board_assignments (
            line_id TEXT NOT NULL, position INTEGER NOT NULL CHECK(position >= 0),
            machine_id TEXT NOT NULL,
            PRIMARY KEY(line_id, position)
        )
    """)


@schema_setup
def ensure_board_schema(connection: sqlite3.Connection) -> None:
    run_script(connection, """
        CREATE TABLE IF NOT EXISTS shop_board_stages (
            name TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS shop_board_cards (
            line_id TEXT PRIMARY KEY, location TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version > 0), source TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS shop_board_steps (
            line_id TEXT NOT NULL, position INTEGER NOT NULL CHECK(position >= 0),
            station TEXT NOT NULL, op_type TEXT NOT NULL, description TEXT NOT NULL,
            minutes_each REAL CHECK(minutes_each IS NULL OR minutes_each >= 0),
            completed INTEGER NOT NULL CHECK(completed IN (0,1)),
            operation_number INTEGER NOT NULL CHECK(operation_number > 0),
            PRIMARY KEY(line_id, position)
        );
        CREATE TABLE IF NOT EXISTS shop_board_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, line_id TEXT NOT NULL,
            happened_at TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL
        );
    """)
    if not connection.execute("SELECT 1 FROM shop_board_stages").fetchone():
        connection.executemany("INSERT INTO shop_board_stages VALUES (?,?)",
                               [(name, index) for index, name in enumerate(STAGES)])
    migrate_board_stages(connection)
    ensure_capacity_schema(connection)


def migrate_board_stages(connection: sqlite3.Connection) -> None:
    """Rename legacy endpoints without changing route progress or historical events."""
    for old, new in (("Not Started", "New"), ("Shipped", "Delivered")):
        names = {row[0] for row in connection.execute("SELECT name FROM shop_board_stages")}
        if old not in names:
            continue
        if any(name.casefold() == new.casefold() for name in names):
            raise DatabaseError(
                f"Cannot rename board column {old} to {new}: a work center already uses that name. "
                "Resolve the column conflict before upgrading."
            )
        connection.execute("UPDATE shop_board_stages SET name=? WHERE name=?", (new, old))
        connection.execute("UPDATE shop_board_cards SET location=? WHERE location=?", (new, old))


def board_stages(connection: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(row[0] for row in connection.execute("SELECT name FROM shop_board_stages ORDER BY position"))
