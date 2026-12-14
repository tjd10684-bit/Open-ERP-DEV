"""Permanent Customer Registry links on every record that names a customer.

Each customer-bearing table keeps its ``customer`` text (the name as entered or printed) and
gains a nullable ``customer_id`` pointing at ``customers.id``. Database triggers fill the link
whenever a record is saved with a name that matches a registry customer, so the module save code
does not have to know about it. Walk-ins and other unregistered names stay unlinked (NULL).

Renaming a registry customer rewrites the name on working records (part builds, POs, jobs,
travelers, Crystal Ball) but not on issued paperwork or snapshots (quotes, quote history,
invoices, material plan lines), which keep the name they were printed or planned with and stay
linked by ID.
"""

from __future__ import annotations

import sqlite3

from .database import table_columns, table_exists
from .database_adapter import PostgreSQLConnection

LINKED_TABLES = (
    "part_builds",
    "quotes",
    "historical_quote_lines",
    "purchase_orders",
    "jobs",
    "job_travelers",
    "invoices",
    "material_plan_lines",
    "crystal_ball_parts",
)
# Issued paperwork and planning snapshots: the stored name is what was printed or planned,
# so registry renames leave it alone (the ID link still follows the customer).
SNAPSHOT_TABLES = frozenset({"quotes", "historical_quote_lines", "invoices", "material_plan_lines"})

_MATCH = (
    "(SELECT c.id FROM customers c WHERE c.is_customer = 1 AND TRIM(c.name) <> '' "
    "AND LOWER(c.name) = LOWER(TRIM({row}.customer)) "
    "ORDER BY c.updated_at DESC LIMIT 1)"
)


def _registry_ready(connection: sqlite3.Connection) -> bool:
    if not table_exists(connection, "customers"):
        return False
    columns = table_columns(connection, "customers")
    return "is_customer" in columns


def _trigger_name(table: str) -> str:
    # Created last, so its presence means the column, index and both triggers are in place.
    return f"{table}_customer_link_update"


def ensure_customer_link(connection: sqlite3.Connection, table: str) -> None:
    """Add ``customer_id`` and its link triggers to one table (idempotent).

    The triggers need the registry table, so a database that has no registry yet only gets the
    column; the registry's own schema setup calls :func:`ensure_all_customer_links` later.
    """
    if table not in LINKED_TABLES:
        raise ValueError(f"{table} is not a customer-linked table.")
    if isinstance(connection, PostgreSQLConnection):
        trigger_names = {
            row[0]
            for row in connection.execute(
                """SELECT t.tgname FROM pg_trigger t
            JOIN pg_class c ON c.oid=t.tgrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE t.tgname IN (?, ?) AND c.relname=? AND n.nspname=current_schema()
              AND NOT t.tgisinternal""",
                (f"{table}_customer_link_insert", _trigger_name(table), table),
            )
        }
        exists = trigger_names.issuperset(
            {f"{table}_customer_link_insert", _trigger_name(table)}
        )
    else:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?", (_trigger_name(table),)
        ).fetchone() is not None
    if exists:
        return
    _set_up_link(connection, table)


def ensure_all_customer_links(connection: sqlite3.Connection) -> None:
    if isinstance(connection, PostgreSQLConnection):
        for table in LINKED_TABLES:
            _set_up_link(connection, table)
        return
    triggers = connection.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'trigger' "
        "AND (name LIKE '%customer_link_insert' OR name LIKE '%customer_link_update')"
    ).fetchall()
    for name, table in triggers:
        if table not in LINKED_TABLES:
            # Left by a pre-release build on a table without a customer column; it breaks every save there.
            connection.execute(f'DROP TRIGGER IF EXISTS "{name}"')
    done = {name for name, _table in triggers}
    for table in LINKED_TABLES:
        if _trigger_name(table) not in done:
            _set_up_link(connection, table)


def _set_up_link(connection: sqlite3.Connection, table: str) -> None:
    if not table_exists(connection, table):
        return
    columns = table_columns(connection, table)
    if "customer" not in columns:
        raise ValueError(f"{table} has no customer column to link.")
    if "customer_id" not in columns:
        connection.execute(f'ALTER TABLE "{table}" ADD COLUMN customer_id TEXT')
    connection.execute(f'CREATE INDEX IF NOT EXISTS "{table}_customer_id_idx" ON "{table}" (customer_id)')
    if not _registry_ready(connection):
        return
    if isinstance(connection, PostgreSQLConnection):
        connection.execute(
            """CREATE OR REPLACE FUNCTION open_erp_customer_link_sync()
            RETURNS trigger AS $open_erp$
            DECLARE matched_id TEXT;
            BEGIN
                IF TG_OP = 'INSERT' AND NEW.customer_id IS NOT NULL THEN
                    RETURN NEW;
                END IF;
                IF TG_OP = 'UPDATE' AND NEW.customer IS NOT DISTINCT FROM OLD.customer THEN
                    RETURN NEW;
                END IF;
                SELECT c.id INTO matched_id
                FROM customers c
                WHERE c.is_customer = 1 AND TRIM(c.name) <> ''
                  AND LOWER(c.name) = LOWER(TRIM(NEW.customer))
                ORDER BY c.updated_at DESC
                LIMIT 1;
                NEW.customer_id := matched_id;
                RETURN NEW;
            END;
            $open_erp$ LANGUAGE plpgsql"""
        )
        for suffix, timing in (("insert", "BEFORE INSERT"), ("update", "BEFORE UPDATE OF customer")):
            trigger_name = f"{table}_customer_link_{suffix}"
            exists = connection.execute(
                """SELECT 1 FROM pg_trigger t
                JOIN pg_class c ON c.oid=t.tgrelid
                JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE t.tgname=? AND c.relname=? AND n.nspname=current_schema()
                  AND NOT t.tgisinternal""",
                (trigger_name, table),
            ).fetchone()
            if exists is None:
                connection.execute(
                    f'''CREATE TRIGGER "{trigger_name}" {timing} ON "{table}"
                    FOR EACH ROW EXECUTE FUNCTION open_erp_customer_link_sync()'''
                )
        backfill_customer_links(connection, tables=(table,))
        return
    connection.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS "{table}_customer_link_insert" AFTER INSERT ON "{table}"
        WHEN NEW.customer_id IS NULL
        BEGIN
            UPDATE "{table}" SET customer_id = {_MATCH.format(row='NEW')} WHERE rowid = NEW.rowid;
        END
        """
    )
    connection.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS "{_trigger_name(table)}" AFTER UPDATE OF customer ON "{table}"
        WHEN NEW.customer IS NOT OLD.customer
        BEGIN
            UPDATE "{table}" SET customer_id = {_MATCH.format(row='NEW')} WHERE rowid = NEW.rowid;
        END
        """
    )
    backfill_customer_links(connection, tables=(table,))


def _linked_tables(connection: sqlite3.Connection, tables: tuple[str, ...] = LINKED_TABLES) -> list[str]:
    present = []
    for table in tables:
        if table_exists(connection, table):
            columns = table_columns(connection, table)
            if "customer_id" in columns and "customer" in columns:
                present.append(table)
    return present


def backfill_customer_links(
    connection: sqlite3.Connection, *, tables: tuple[str, ...] = LINKED_TABLES, name: str | None = None
) -> int:
    """Link unlinked records whose name matches a registry customer; returns rows linked.

    Also clears links that point at a customer that no longer exists (e.g. an incomplete restore).
    """
    if not _registry_ready(connection):
        return 0
    linked = 0
    for table in _linked_tables(connection, tables):
        connection.execute(
            f'UPDATE "{table}" SET customer_id = NULL WHERE customer_id IS NOT NULL '
            "AND customer_id NOT IN (SELECT id FROM customers)"
        )
        name_filter = "AND LOWER(customer) = LOWER(?)" if name is not None else ""
        cursor = connection.execute(
            f'UPDATE "{table}" AS t SET customer_id = {_MATCH.format(row="t")} '
            f"WHERE customer_id IS NULL AND TRIM(customer) <> '' {name_filter} "
            f"AND {_MATCH.format(row='t')} IS NOT NULL",
            (name.strip(),) if name is not None else (),
        )
        linked += max(cursor.rowcount, 0)
    return linked


def propagate_customer_rename(connection: sqlite3.Connection, customer_id: str, new_name: str) -> int:
    """Rewrite the customer name on working records linked to ``customer_id``."""
    changed = 0
    for table in _linked_tables(connection):
        if table in SNAPSHOT_TABLES:
            continue
        cursor = connection.execute(
            f'UPDATE "{table}" SET customer = ? WHERE customer_id = ? AND customer IS DISTINCT FROM ?',
            (new_name, customer_id, new_name),
        )
        changed += max(cursor.rowcount, 0)
    return changed


def customer_link_usage(connection: sqlite3.Connection, customer_id: str) -> dict[str, int]:
    """How many records in each table are linked to ``customer_id`` (tables with none omitted)."""
    usage = {}
    for table in _linked_tables(connection):
        count = connection.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE customer_id = ?', (customer_id,)
        ).fetchone()[0]
        if count:
            usage[table] = count
    return usage


def customer_id_for_historical_name(connection: sqlite3.Connection, name: str) -> str | None:
    """The customer most often linked to records stored under ``name`` (e.g. a pre-rename name
    still printed on old invoices and quotes)."""
    name = name.strip()
    if not name or not _registry_ready(connection):
        return None
    counts: dict[str, int] = {}
    for table in _linked_tables(connection):
        for customer_id, count in connection.execute(
            f'SELECT customer_id, COUNT(*) FROM "{table}" WHERE LOWER(customer) = LOWER(?) '
            "AND customer_id IN (SELECT id FROM customers) GROUP BY customer_id",
            (name,),
        ):
            counts[customer_id] = counts.get(customer_id, 0) + count
    if not counts:
        return None
    return max(counts.items(), key=lambda item: item[1])[0]


def customer_name_aliases(connection: sqlite3.Connection, name: str) -> list[str]:
    """``name`` plus every other name stored on records linked to the same customer, so a lookup
    by today's name still finds quotes and invoices printed under an earlier name."""
    name = name.strip()
    if not name:
        return []
    aliases = {name.casefold(): name}
    if not _registry_ready(connection):
        return list(aliases.values())
    ids = {
        row[0]
        for row in connection.execute(
            "SELECT id FROM customers WHERE is_customer = 1 AND LOWER(name) = LOWER(?)", (name,)
        )
    }
    historical = customer_id_for_historical_name(connection, name)
    if historical is not None:
        ids.add(historical)
    if ids:
        placeholders = ", ".join("?" for _ in ids)
        for table in _linked_tables(connection):
            for (stored,) in connection.execute(
                f'SELECT DISTINCT TRIM(customer) FROM "{table}" WHERE customer_id IN ({placeholders})',
                tuple(ids),
            ):
                if stored:
                    aliases.setdefault(stored.casefold(), stored)
    return list(aliases.values())


def current_customer_names(connection: sqlite3.Connection) -> dict[str, str]:
    """Registry id -> current name, for showing renamed customers on screens."""
    if not _registry_ready(connection):
        return {}
    return {row[0]: row[1] for row in connection.execute("SELECT id, name FROM customers")}
