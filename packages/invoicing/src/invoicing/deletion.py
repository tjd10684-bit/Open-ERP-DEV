"""Safely remove an invoice that has not been issued, shipped, paid or posted."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from qms_common.database import (
    Connection,
    DatabaseError,
    begin_write,
    create_recovery_snapshot,
    get_database_target,
    open_connection,
    table_columns,
    table_names,
)
from qms_common.database_targets import PostgreSQLTarget
from qms_common.postgresql_backup import PostgreSQLBackupError, create_postgresql_snapshot
from qms_common.record_folders import JOB

from .persistence import ensure_schema


_INVOICE_REFERENCES = {
    ("invoices", "id"),
    ("invoice_line_items", "invoice_id"),
    ("blanket_closeout_rows", "invoice_id"),
}
_JOB_REFERENCES = {
    ("jobs", "id"),
    ("jobs", "parent_job_id"),
    ("job_purchased_component_requirements", "parent_job_id"),
    ("job_travelers", "job_id"),
    ("record_folders", "record_id"),
}
_SNAPSHOT_TABLES = {
    "invoices",
    "invoice_line_items",
    "blanket_closeout_rows",
    "finance_bank_allocations",
    "gl_journal_entries",
    "gl_journal_lines",
    "gl_accounting_periods",
    "jobs",
    "job_purchased_component_requirements",
    "job_travelers",
    "job_traveler_operation_steps",
    "record_folders",
    "shop_board_assignments",
    "shop_board_cards",
    "shop_board_events",
    "shop_board_steps",
}


class InvoiceDeletionSnapshotError(DatabaseError):
    """A recovery snapshot could not be completed, so the invoice was not deleted."""


def _invoice(connection: Connection, invoice_id: str):
    row = connection.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if row is None:
        raise ValueError("This invoice no longer exists. It may have been deleted on another computer.")
    return row


def _closeout_jobs(connection: Connection, invoice, tables: set[str]) -> list[str]:
    if "jobs" not in tables or "invoice_line_items" not in tables:
        return []
    line_ids = [
        row[0] for row in connection.execute(
            "SELECT purchase_order_line_item_id FROM invoice_line_items WHERE invoice_id=?",
            (invoice["id"],),
        )
    ]
    if not line_ids:
        return []
    marks = ",".join("?" for _ in line_ids)
    roots = [
        row[0] for row in connection.execute(
            f"SELECT id FROM jobs WHERE purchase_order_id=? AND purchase_order_line_item_id IN ({marks})",
            [invoice["purchase_order_id"], *line_ids],
        )
    ]
    if not roots:
        return []
    job_ids = set(roots)
    pending = list(roots)
    if "parent_job_id" in table_columns(connection, "jobs"):
        while pending:
            job_id = pending.pop()
            children = [
                row[0] for row in connection.execute("SELECT id FROM jobs WHERE parent_job_id=?", (job_id,))
            ]
            pending.extend(child for child in children if child not in job_ids)
            job_ids.update(children)
    return sorted(job_ids)


def _external_references(
    connection: Connection,
    tables: set[str],
    value: str,
    allowed: set[tuple[str, str]],
) -> list[str]:
    found = []
    for table in sorted(tables):
        for column in sorted(table_columns(connection, table)):
            if (table, column) in allowed:
                continue
            if column != "id" and not column.endswith("_id"):
                continue
            if connection.execute(
                f'SELECT 1 FROM "{table}" WHERE CAST("{column}" AS TEXT)=? LIMIT 1', (value,),
            ).fetchone():
                found.append(f"{table}.{column}")
    return found


def _blockers(connection: Connection, invoice, tables: set[str]) -> tuple[list[str], bool]:
    invoice_id = invoice["id"]
    closeout = (
        "blanket_closeout_rows" in tables
        and connection.execute(
            "SELECT 1 FROM blanket_closeout_rows WHERE invoice_id=? LIMIT 1", (invoice_id,)
        ).fetchone() is not None
    )
    blockers: list[str] = []
    if (invoice["paid_date"] or "").strip():
        blockers.append("The invoice is marked paid.")
    if (invoice["payment_method"] or "").strip() or (invoice["payment_document"] or "").strip():
        blockers.append("The invoice has recorded payment details.")
    if "finance_bank_allocations" in tables and connection.execute(
        "SELECT 1 FROM finance_bank_allocations WHERE source='Invoice' AND source_id=? LIMIT 1",
        (invoice_id,),
    ).fetchone():
        blockers.append("The invoice is linked to a bank reconciliation.")
    if "gl_journal_entries" in tables and connection.execute(
        "SELECT 1 FROM gl_journal_entries WHERE origin_id=? LIMIT 1", (invoice_id,),
    ).fetchone():
        blockers.append("The invoice is referenced by a General Ledger journal entry.")
    if "gl_journal_lines" in tables and connection.execute(
        "SELECT 1 FROM gl_journal_lines WHERE source_kind='Invoice' AND source_id=? LIMIT 1",
        (invoice_id,),
    ).fetchone():
        blockers.append("The invoice is referenced by General Ledger journal lines.")
    if "gl_accounting_periods" in tables and connection.execute(
        "SELECT 1 FROM gl_accounting_periods WHERE starts<=? AND ends>=? LIMIT 1",
        (invoice["date"], invoice["date"]),
    ).fetchone():
        blockers.append("The invoice date is in a closed accounting period.")

    job_ids = _closeout_jobs(connection, invoice, tables) if closeout else []
    if job_ids:
        marks = ",".join("?" for _ in job_ids)
        if "jobs" in tables:
            for row in connection.execute(
                f"SELECT id,status FROM jobs WHERE id IN ({marks}) AND status<>'Open'", job_ids,
            ):
                blockers.append(f"Closeout job {row['id']} has status {row['status']}.")
        for job_id in job_ids:
            references = _external_references(connection, tables, job_id, _JOB_REFERENCES)
            blockers.extend(f"Closeout job {job_id} is used by {reference}." for reference in references)

    references = _external_references(connection, tables, invoice_id, _INVOICE_REFERENCES)
    blockers.extend(f"The invoice is referenced by {reference}." for reference in references)
    return list(dict.fromkeys(blockers)), closeout


def references(invoice_id: str) -> tuple[list[str], str, bool]:
    """Return blockers, the version token, and whether the invoice is a blanket closeout."""
    with open_connection() as connection:
        ensure_schema(connection)
        invoice = _invoice(connection, invoice_id)
        blockers, closeout = _blockers(connection, invoice, table_names(connection))
        return blockers, invoice["updated_at"], closeout


def delete_invoice(
    invoice_id: str,
    expected_updated_at: str,
    *,
    confirmed_unissued_and_unshipped: bool,
) -> Path:
    """Delete an eligible invoice, snapshotting first and preserving all document files."""
    if not confirmed_unissued_and_unshipped:
        raise ValueError("Confirm that the invoice was not issued and no goods have shipped.")
    target = get_database_target()
    with open_connection(target) as connection:
        ensure_schema(connection)
        connection.commit()
        if isinstance(target, PostgreSQLTarget):
            try:
                connection.execute("SET LOCAL lock_timeout = '5s'")
                begin_write(connection)
                tables = table_names(connection)
                locked = ", ".join(sorted(tables & _SNAPSHOT_TABLES))
                connection.execute(f"LOCK TABLE {locked} IN SHARE ROW EXCLUSIVE MODE")
            except sqlite3.Error as error:
                raise PostgreSQLBackupError(
                    f"Could not lock invoice records for a recovery snapshot: {error}"
                ) from error
        else:
            begin_write(connection)
            tables = table_names(connection)

        invoice = _invoice(connection, invoice_id)
        if invoice["updated_at"] != expected_updated_at:
            raise ValueError("This invoice was changed on another computer. Reopen it and try again.")
        blockers, closeout = _blockers(connection, invoice, tables)
        if blockers:
            raise ValueError("This invoice cannot be deleted:\n\n" + "\n".join(blockers))
        try:
            snapshot = (
                create_postgresql_snapshot(target) if isinstance(target, PostgreSQLTarget)
                else create_recovery_snapshot(target)
            )
        except (DatabaseError, OSError) as error:
            raise InvoiceDeletionSnapshotError(
                f"Could not create a recovery snapshot; the invoice was not deleted: {error}"
            ) from error

        if closeout:
            job_ids = _closeout_jobs(connection, invoice, tables)
            if job_ids:
                marks = ",".join("?" for _ in job_ids)
                if "record_folders" in tables:
                    connection.execute(
                        f"DELETE FROM record_folders WHERE record_type=? AND record_id IN ({marks})",
                        [JOB, *job_ids],
                    )
                connection.execute(f"DELETE FROM jobs WHERE id IN ({marks})", job_ids)
        connection.execute("DELETE FROM invoices WHERE id=?", (invoice_id,))
    return snapshot
