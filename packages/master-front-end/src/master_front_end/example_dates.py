"""Roll the fictional database's business timeline forward, never an unmarked database."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3

from qms_common.database import DatabaseError, begin_write, open_connection, table_exists

logger = logging.getLogger(__name__)

EXAMPLE_MARKER = "example_timeline"
EXAMPLE_ANCHOR = "example_date_anchor"
TIMELINE_VERSION = "1"

# Audit timestamps and the bundled reference catalog are historical evidence, not demo dates.
_DATE_COLUMNS = {
    "purchase_orders": ("date_received",),
    "purchase_order_line_items": ("due_date",),
    "jobs": ("due_date",),
    "job_travelers": ("due_date",),
    "quotes": ("date_requested",),
    "quote_follow_ups": ("sent_date", "follow_up_date"),
    "invoices": ("date", "paid_date"),
    "expense_purchases": ("expense_date",),
    "expense_credit_allocations": ("applied_date",),
    "finance_bank_periods": ("starts", "ends"),
    "finance_bank_transactions": ("date",),
    "finance_budget_items": ("starts", "ends"),
    "employees": ("hire_date", "end_date"),
    "work_sessions": ("start", "end"),
    "inspection_tools": ("last_calibrated_on", "next_calibration_due_on"),
    "calibration_events": ("performed_on", "next_due_on"),
    "crystal_ball_parts": ("stock_checked",),
}


def _shift(value: str | None, days: int) -> str | None:
    if not value:
        return value
    return (date.fromisoformat(value[:10]) + timedelta(days=days)).isoformat() + value[10:]


def _shift_rows(
    connection: sqlite3.Connection, table: str, columns: tuple[str, ...], days: int,
    *, where: str = "",
) -> None:
    # Moving latest first (earliest when moving back) preserves session overlap and unique
    # period constraints throughout the transaction, not just at its end.
    direction = "DESC" if days > 0 else "ASC"
    fields = ", ".join(f'"{column}"' for column in columns)
    rows = connection.execute(
        f'SELECT rowid AS example_rowid, {fields} FROM "{table}" {where} '
        f'ORDER BY "{columns[0]}" {direction}'
    ).fetchall()
    assignments = ", ".join(f'"{column}"=?' for column in columns)
    for row in rows:
        values = tuple(_shift(row[column], days) for column in columns)
        if values != tuple(row[column] for column in columns):
            connection.execute(
                f'UPDATE "{table}" SET {assignments} WHERE rowid=?',
                (*values, row["example_rowid"]),
            )


def _shift_import_dates(connection: sqlite3.Connection, days: int) -> None:
    for row in connection.execute(
        "SELECT id,pending_json,evidence_json FROM finance_bank_imports"
    ).fetchall():
        pending = json.loads(row["pending_json"])
        for item in pending:
            for key in ("Transaction Date", "Date"):
                value = item.get(key, "")
                if value.startswith("PENDING - "):
                    shifted = datetime.strptime(value[10:], "%m/%d/%Y").date() + timedelta(days=days)
                    item[key] = f"PENDING - {shifted:%m/%d/%Y}"
        evidence = row["evidence_json"]
        if evidence:
            data = json.loads(evidence)
            for key in ("starts", "ends"):
                data[key] = _shift(data[key], days)
            evidence = json.dumps(data)
        connection.execute(
            "UPDATE finance_bank_imports SET pending_json=?,evidence_json=? WHERE id=?",
            (json.dumps(pending), evidence, row["id"]),
        )


def refresh_example_dates(path: str | Path, *, today: date | None = None) -> bool:
    """Shift a marked example once per date, preserving IDs, edits and review/progress state.

    Old unmarked examples require an explicit reset. A filename or company name never opts
    a database into automatic edits. External documents and saved drafts are not rewritten.
    """
    from finance.reconciliation import period_report, source_record
    from master_schedule.board_store import _source

    today = today or date.today()
    try:
        with open_connection(path) as connection:
            if not table_exists(connection, "suite_metadata"):
                return False
            metadata = dict(connection.execute(
                "SELECT key,value FROM suite_metadata WHERE key IN (?,?)",
                (EXAMPLE_MARKER, EXAMPLE_ANCHOR),
            ))
            if EXAMPLE_MARKER not in metadata:
                return False
            if metadata[EXAMPLE_MARKER] != TIMELINE_VERSION:
                raise DatabaseError("This example timeline needs a newer Open ERP version or an explicit reset.")
            begin_write(connection)
            # Re-read after acquiring the write lock so two openings cannot shift twice.
            anchor = connection.execute(
                "SELECT value FROM suite_metadata WHERE key=?", (EXAMPLE_ANCHOR,),
            ).fetchone()
            if anchor is None:
                raise DatabaseError("The example database has no timeline anchor. Reset the example.")
            previous = date.fromisoformat(anchor[0])
            days = (today - previous).days
            if not days:
                return False

            current_routes = [
                row["line_id"] for row in connection.execute("SELECT line_id,source FROM shop_board_cards")
                if row["source"] == _source(connection, row["line_id"])[0]
            ]
            current_matches = []
            for row in connection.execute("SELECT * FROM finance_bank_allocations").fetchall():
                table = "invoices" if row["source"] == "Invoice" else "expense_purchases"
                if connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (row["source_id"],)).fetchone():
                    if row["source_hash"] == source_record(connection, row["source"], row["source_id"])[1]:
                        current_matches.append(row)
            reviewed = [
                row["id"] for row in connection.execute(
                    "SELECT id FROM finance_bank_periods WHERE reviewed_hash!='' ORDER BY starts"
                )
                if not period_report(connection, row["id"])["changed"]
            ]

            for table, columns in _DATE_COLUMNS.items():
                _shift_rows(connection, table, columns, days)
            _shift_rows(
                connection, "tooling_item_suppliers", ("price_date",), days,
                where="WHERE item_id IN (SELECT id FROM tooling_items WHERE manufacturer_part LIKE 'EX-T-%')",
            )
            _shift_import_dates(connection, days)

            years = today.year - previous.year
            if years:
                direction = "DESC" if years > 0 else "ASC"
                for row in connection.execute(
                    f"SELECT id,year FROM crystal_ball_history ORDER BY year {direction}"
                ).fetchall():
                    connection.execute(
                        "UPDATE crystal_ball_history SET year=? WHERE id=?", (row["year"] + years, row["id"]),
                    )
            months = years * 12 + today.month - previous.month
            for row in connection.execute("SELECT id,year,start_month FROM finance_scenarios").fetchall():
                year, month = divmod(row["year"] * 12 + row["start_month"] - 1 + months, 12)
                connection.execute(
                    "UPDATE finance_scenarios SET year=?,start_month=? WHERE id=?", (year, month + 1, row["id"]),
                )
            for row in connection.execute("SELECT id,month FROM finance_adjustments").fetchall():
                connection.execute(
                    "UPDATE finance_adjustments SET month=? WHERE id=?", ((row["month"] - 1 + months) % 12 + 1, row["id"]),
                )

            # Only repair fingerprints that were current before the shift. Genuine stale
            # routes, changed sources and changed reviews must stay visibly changed.
            for line_id in current_routes:
                connection.execute(
                    "UPDATE shop_board_cards SET source=?,version=version+1 WHERE line_id=?",
                    (_source(connection, line_id)[0], line_id),
                )
            for row in current_matches:
                connection.execute(
                    "UPDATE finance_bank_allocations SET source_hash=? "
                    "WHERE transaction_id=? AND source=? AND source_id=?",
                    (source_record(connection, row["source"], row["source_id"])[1],
                     row["transaction_id"], row["source"], row["source_id"]),
                )
            for period_id in reviewed:
                connection.execute(
                    "UPDATE finance_bank_periods SET reviewed_hash=? WHERE id=?",
                    (period_report(connection, period_id)["hash"], period_id),
                )
            connection.execute(
                "UPDATE suite_metadata SET value=? WHERE key=?", (today.isoformat(), EXAMPLE_ANCHOR),
            )
    except (ValueError, sqlite3.Error) as error:
        raise DatabaseError(f"Could not refresh the example timeline; no dates were changed: {error}") from error
    logger.info("Refreshed example timeline from %s to %s", previous, today)
    return True
