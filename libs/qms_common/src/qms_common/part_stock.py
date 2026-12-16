"""Shelf stock counts per part, shared by Crystal Ball and Job Builder.

A count is one hand-counted number per customer + part # + revision (trimmed, case-insensitive)
with the date it was counted. It lives in Crystal Ball's ``crystal_ball_parts`` table, so the
table is created here and both modules read and write the same rows. Parts are matched by name,
not by a foreign key, so a count can exist for a part PO Builder has never seen.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from typing import Protocol
from uuid import uuid4

from .customer_links import ensure_customer_link
from .database import begin_write, initialize_database, open_connection, run_script, schema_setup
from .database_adapter import PostgreSQLConnection

StockCounts = dict[tuple[str, str, str], tuple[int, str]]


class StockStore(Protocol):
    def stock_counts(self) -> StockCounts: ...
    def set_stock(
        self, customer: str, part_number: str, revision: str, stock: int | None, checked: date | None = None,
    ) -> None: ...


def part_key(customer: str, part_number: str, revision: str) -> tuple[str, str, str]:
    return (customer.strip().casefold(), part_number.strip().casefold(), revision.strip().casefold())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@schema_setup
def ensure_part_stock_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    postgresql = isinstance(connection, PostgreSQLConnection)
    collation = "" if postgresql else " COLLATE NOCASE"
    run_script(
        connection,
        f"""
        CREATE TABLE IF NOT EXISTS crystal_ball_parts (
            id TEXT PRIMARY KEY,
            customer TEXT NOT NULL{collation},
            part_number TEXT NOT NULL{collation},
            revision TEXT NOT NULL DEFAULT ''{collation},
            treatment TEXT NOT NULL DEFAULT '',
            stock INTEGER CHECK (stock IS NULL OR stock >= 0),
            stock_checked TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE (customer, part_number, revision)
        );
        """
    )
    if postgresql:
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS crystal_ball_parts_identity "
            "ON crystal_ball_parts (LOWER(customer), LOWER(part_number), LOWER(revision))"
        )
    ensure_customer_link(connection, "crystal_ball_parts")


def ensure_part(connection: sqlite3.Connection, customer: str, part_number: str, revision: str) -> str:
    """The id of the part's row, creating it (with no count) when it is new."""
    customer, part_number, revision = customer.strip(), part_number.strip(), revision.strip()
    if not customer or not part_number:
        raise ValueError("Customer and part number are required.")
    match = (
        "LOWER(customer) = LOWER(?) AND LOWER(part_number) = LOWER(?) AND LOWER(revision) = LOWER(?)"
        if isinstance(connection, PostgreSQLConnection) else "customer = ? AND part_number = ? AND revision = ?"
    )
    row = connection.execute(
        f"SELECT id FROM crystal_ball_parts WHERE {match}", (customer, part_number, revision),
    ).fetchone()
    if row is not None:
        return row[0]
    part_id = str(uuid4())
    connection.execute(
        """
        INSERT INTO crystal_ball_parts (id, customer, part_number, revision, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (part_id, customer, part_number, revision, _now()),
    )
    return part_id


def stock_counts() -> StockCounts:
    """Hand counts keyed by ``part_key``: (stock, date checked). Parts never counted are left out."""
    with open_connection() as connection:
        ensure_part_stock_schema(connection)
        return {
            part_key(row["customer"], row["part_number"], row["revision"]): (row["stock"], row["stock_checked"])
            for row in connection.execute(
                "SELECT customer, part_number, revision, stock, stock_checked FROM crystal_ball_parts"
                " WHERE stock IS NOT NULL"
            )
        }


def set_stock(
    customer: str, part_number: str, revision: str, stock: int | None, checked: date | None = None
) -> None:
    """Record a hand count (``None`` clears it); the check date defaults to today."""
    if stock is not None and stock < 0:
        raise ValueError("Stock can't be negative.")
    checked_text = "" if stock is None else (checked or date.today()).isoformat()
    with open_connection() as connection:
        begin_write(connection)
        ensure_part_stock_schema(connection)
        part_id = ensure_part(connection, customer, part_number, revision)
        connection.execute(
            "UPDATE crystal_ball_parts SET stock = ?, stock_checked = ?, updated_at = ? WHERE id = ?",
            (stock, checked_text, _now(), part_id),
        )
