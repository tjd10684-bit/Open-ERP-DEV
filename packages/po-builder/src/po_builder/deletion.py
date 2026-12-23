"""Permanently deleting a mistaken PO (e.g. a typo'd PO # entered twice).

Only orders nothing else depends on can be deleted: invoices and blanket releases block it
(material plans keep a text snapshot of their source, so they never block). What exists only because of the PO goes with it: its lines, line closures and
schedule notes, the jobs/travelers made from its lines, their shop-board cards and the folder
links. A recovery snapshot is taken first and document files are never deleted.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from qms_common.database import (
    Connection, begin_write, create_recovery_snapshot, get_database_target, open_connection, table_names,
)
from qms_common.database_targets import PostgreSQLTarget
from qms_common.postgresql_backup import PostgreSQLBackupError, create_postgresql_snapshot
from qms_common.record_folders import JOB, PURCHASE_ORDER

from .persistence import OrderAction, ensure_schema, record_order_action
from .po_model import order_display_number


_LINE_DEPENDENTS = (
    ("shop_board_events", "line_id"), ("shop_board_assignments", "line_id"),
    ("shop_board_steps", "line_id"), ("shop_board_cards", "line_id"),
    ("master_schedule_line_notes", "purchase_order_line_item_id"),
    ("purchase_order_line_closures", "purchase_order_line_item_id"),
)
_SNAPSHOT_TABLES = {
    "purchase_order_date_changes", "purchase_order_quantity_changes",
    "purchase_orders", "purchase_order_line_items", "historical_order_line_prices", "record_folders",
    "invoices", "invoice_line_items", "jobs", "job_purchased_component_requirements",
    "job_travelers", "job_traveler_operation_steps",
} | {table for table, _ in _LINE_DEPENDENTS}


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _order(connection: Connection, entity_id: str):
    row = connection.execute("SELECT * FROM purchase_orders WHERE id=?", (entity_id,)).fetchone()
    if row is None:
        raise ValueError("This PO no longer exists. It may have been deleted on another computer.")
    return row


def _line_ids(connection: Connection, entity_id: str) -> list[str]:
    return [row[0] for row in connection.execute(
        "SELECT id FROM purchase_order_line_items WHERE purchase_order_id=?", (entity_id,))]


def _blockers(connection: Connection, entity_id: str, tables: set[str]) -> list[str]:
    lines = _line_ids(connection, entity_id)
    found = []
    if connection.execute(
        "SELECT 1 FROM purchase_order_actions WHERE purchase_order_id=? AND line_id<>'' LIMIT 1", (entity_id,),
    ).fetchone():
        found.append("Recorded customer cancellation")
    if "invoices" in tables:
        query = "SELECT DISTINCT i.invoice_number FROM invoices i WHERE i.purchase_order_id=?"
        values = [entity_id]
        if lines and "invoice_line_items" in tables:
            query += (" OR i.id IN (SELECT invoice_id FROM invoice_line_items"
                      f" WHERE purchase_order_line_item_id IN ({_marks(lines)}))")
            values += lines
        for row in connection.execute(query + " ORDER BY 1", values):
            number = row[0]
            found.append(f"Invoice {number or '(unnumbered)'}")
    for row in connection.execute(
        "SELECT po_number, release_number FROM purchase_orders WHERE blanket_order_id=? ORDER BY release_number",
        (entity_id,),
    ):
        found.append(f"Release {order_display_number(row['po_number'], 'Release', row['release_number'])}")
    return found


def references(entity_id: str) -> tuple[list[str], str]:
    """Records that must be removed or changed first (empty = deletable), and the PO's save time."""
    with open_connection() as connection:
        ensure_schema(connection)
        row = _order(connection, entity_id)
        return _blockers(connection, entity_id, table_names(connection)), row["updated_at"]


def delete_order(entity_id: str, expected_updated_at: str, action: OrderAction) -> tuple[Path, str | None]:
    """Delete the PO and its dependent job records; return the snapshot and the kept folder link.

    ``expected_updated_at`` is the save time of the copy the user confirmed; if the PO was saved
    again elsewhere since, nothing is deleted.
    """
    action.validate("DELETE")
    target = get_database_target()
    with open_connection(target) as connection:
        ensure_schema(connection)
        connection.commit()
        if isinstance(target, PostgreSQLTarget):
            try:
                connection.execute("SET LOCAL lock_timeout = '5s'")
                begin_write(connection)
                tables = table_names(connection)
                # Prevent concurrent changes to the records being backed up and deleted.
                # SHARE ROW EXCLUSIVE still lets pg_dump and ordinary reads take ACCESS SHARE.
                locked = ", ".join(sorted(tables & _SNAPSHOT_TABLES))
                connection.execute(f"LOCK TABLE {locked} IN SHARE ROW EXCLUSIVE MODE")
            except sqlite3.Error as error:
                raise PostgreSQLBackupError(f"Could not lock PO records for a recovery snapshot: {error}") from error
        else:
            begin_write(connection)
            tables = table_names(connection)
        row = _order(connection, entity_id)
        if row["updated_at"] != expected_updated_at:
            raise ValueError("This PO was changed on another computer. Reopen it and try again.")
        blockers = _blockers(connection, entity_id, tables)
        if blockers:
            raise ValueError("This PO is in use and cannot be deleted:\n\n" + "\n".join(blockers))
        snapshot = (
            create_postgresql_snapshot(target) if isinstance(target, PostgreSQLTarget)
            else create_recovery_snapshot(target)
        )
        lines = _line_ids(connection, entity_id)

        def delete(table: str, where: str, values) -> None:
            if table in tables and values:
                connection.execute(f"DELETE FROM {table} WHERE {where}", values)

        jobs = []
        if "jobs" in tables:
            query = "SELECT id FROM jobs WHERE purchase_order_id=?"
            if lines:
                query += f" OR purchase_order_line_item_id IN ({_marks(lines)})"
            jobs = [row[0] for row in connection.execute(query, [entity_id, *lines])]
        if jobs and "job_travelers" in tables:
            travelers = [row[0] for row in connection.execute(
                f"SELECT id FROM job_travelers WHERE job_id IN ({_marks(jobs)})", jobs)]
            delete("job_traveler_operation_steps", f"traveler_id IN ({_marks(travelers)})", travelers)
            delete("job_travelers", f"id IN ({_marks(travelers)})", travelers)
        delete("record_folders", f"record_type=? AND record_id IN ({_marks(jobs)})", [JOB, *jobs] if jobs else [])
        delete("jobs", f"id IN ({_marks(jobs)})", jobs)
        for table, column in _LINE_DEPENDENTS:
            identities = lines if table == "purchase_order_line_closures" else [*lines, *jobs]
            delete(table, f"{column} IN ({_marks(identities)})", identities)
        folder = connection.execute(
            "SELECT folder_path FROM record_folders WHERE record_type=? AND record_id=?",
            (PURCHASE_ORDER, entity_id),
        ).fetchone() if "record_folders" in tables else None
        delete("record_folders", "record_type=? AND record_id=?", [PURCHASE_ORDER, entity_id])
        delete("purchase_order_date_changes", "purchase_order_id=?", [entity_id])
        delete("purchase_order_quantity_changes", "purchase_order_id=?", [entity_id])
        delete("historical_order_line_prices", "purchase_order_id=?", [entity_id])
        delete("purchase_order_line_items", "purchase_order_id=?", [entity_id])
        delete("purchase_orders", "id=?", [entity_id])
        record_order_action(connection, row, action, "deleted")
    return snapshot, folder[0] if folder else None
