"""SQLite persistence for PO Builder in the shared Open ERP database."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

from part_builder.persistence import ensure_schema as ensure_part_schema
from qms_common.customer_links import ensure_customer_link
from qms_common.database import (
    Connection,
    DatabaseError,
    StaleRecordError,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    begin_write,
    stamp_after,
    table_columns,
    table_exists,
    table_names,
)
from qms_common.database_adapter import HybridRow

from .po_model import PurchaseOrder, PurchaseOrderLineItem, optional_unit_price, order_display_number

SCHEMA_VERSION = 10
# PostgreSQL INTEGER columns stop here.
MAX_LINE_QUANTITY = 2_147_483_647


@dataclass(frozen=True)
class OrderAction:
    employee_id: str
    employee_name: str
    reason: str
    confirmation: str

    def validate(self, word: str) -> None:
        if not self.employee_id.strip():
            raise ValueError("Sign in as an employee before continuing.")
        if not self.reason.strip() or len(self.reason) > 1000:
            raise ValueError("Enter a reason of 1 to 1000 characters.")
        if self.confirmation != word:
            raise ValueError(f"Type {word} to confirm.")


@dataclass(frozen=True)
class OrderActionEntry:
    action: str
    purchase_order_id: str
    line_id: str
    po_number: str
    customer: str
    employee_id: str
    employee_name: str
    reason: str
    changed_at: str
    cancelled_quantity: int
    documents: list[str]
    review_reasons: list[str]


@dataclass(frozen=True)
class DueDateChange:
    old_date: str
    new_date: str
    employee_id: str
    employee_name: str
    documents: list[str]

    def validate(self) -> None:
        if not self.employee_id.strip():
            raise ValueError("Sign in as an employee before changing a due date.")
        try:
            parsed = date.fromisoformat(self.new_date)
        except ValueError as error:
            raise ValueError("Enter a valid new due date (YYYY-MM-DD).") from error
        if parsed.isoformat() != self.new_date:
            raise ValueError("Enter a valid new due date (YYYY-MM-DD).")
        if self.new_date == self.old_date:
            raise ValueError("The new due date must differ from the current date.")


@dataclass(frozen=True)
class DueDateHistoryEntry(DueDateChange):
    changed_at: str


@dataclass(frozen=True)
class QuantityChange:
    old_quantity: int
    new_quantity: int
    employee_id: str
    employee_name: str
    documents: list[str]

    def validate(self) -> None:
        if not self.employee_id.strip():
            raise ValueError("Sign in as an employee before changing a quantity.")
        if (isinstance(self.new_quantity, bool) or not isinstance(self.new_quantity, int)
                or not 0 < self.new_quantity <= MAX_LINE_QUANTITY):
            raise ValueError("Enter a whole-number quantity greater than zero.")
        if self.new_quantity == self.old_quantity:
            raise ValueError("The new quantity must differ from the current quantity.")


@dataclass(frozen=True)
class QuantityHistoryEntry(QuantityChange):
    changed_at: str


class PurchaseOrderLineSummary(TypedDict):
    order_id: str
    line_id: str
    display_number: str
    customer: str
    part_number: str
    revision: str
    quantity: int
    position: int
    closed: bool


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_part_schema(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS purchase_orders (
            id TEXT PRIMARY KEY,
            po_number TEXT NOT NULL DEFAULT '',
            customer TEXT NOT NULL DEFAULT '',
            date_received TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS purchase_orders_lookup_idx
            ON purchase_orders (po_number, customer, updated_at);

        CREATE TABLE IF NOT EXISTS purchase_order_line_items (
            id TEXT PRIMARY KEY,
            purchase_order_id TEXT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            due_date TEXT NOT NULL DEFAULT '',
            part_build_id TEXT REFERENCES part_builds(id) ON DELETE RESTRICT,
            UNIQUE (purchase_order_id, position)
        );
        CREATE INDEX IF NOT EXISTS purchase_order_line_items_parent_idx
            ON purchase_order_line_items (purchase_order_id, position);

        -- A closed line (delivered and paid, closed from Master Schedule) is hidden from every
        -- working view. Kept in its own table, keyed by line id with no REFERENCES, because each
        -- PO save rewrites purchase_order_line_items - a closed flag stored on those rows could
        -- be silently wiped by a stale open copy of the PO being saved.
        CREATE TABLE IF NOT EXISTS purchase_order_line_closures (
            purchase_order_line_item_id TEXT PRIMARY KEY,
            closed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS purchase_order_date_changes (
            id TEXT PRIMARY KEY,
            purchase_order_id TEXT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
            purchase_order_line_item_id TEXT NOT NULL,
            old_date TEXT NOT NULL,
            new_date TEXT NOT NULL,
            employee_id TEXT NOT NULL,
            employee_name TEXT NOT NULL,
            documents TEXT NOT NULL,
            changed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS purchase_order_date_changes_idx
            ON purchase_order_date_changes (purchase_order_id, purchase_order_line_item_id, changed_at);
        CREATE TABLE IF NOT EXISTS purchase_order_quantity_changes (
            id TEXT PRIMARY KEY,
            purchase_order_id TEXT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
            purchase_order_line_item_id TEXT NOT NULL,
            old_quantity INTEGER NOT NULL,
            new_quantity INTEGER NOT NULL CHECK (new_quantity > 0),
            employee_id TEXT NOT NULL,
            employee_name TEXT NOT NULL,
            documents TEXT NOT NULL,
            changed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS purchase_order_quantity_changes_idx
            ON purchase_order_quantity_changes (purchase_order_id, purchase_order_line_item_id, changed_at);
        -- No FK: deletion audit entries must outlive their PO.
        CREATE TABLE IF NOT EXISTS purchase_order_actions (
            id TEXT PRIMARY KEY,
            purchase_order_id TEXT NOT NULL,
            line_id TEXT NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('deleted', 'cancellation_pending', 'cancelled')),
            po_number TEXT NOT NULL,
            customer TEXT NOT NULL,
            employee_id TEXT NOT NULL,
            employee_name TEXT NOT NULL,
            reason TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            cancelled_quantity INTEGER NOT NULL,
            documents TEXT NOT NULL,
            review_reasons TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS purchase_order_actions_order_idx
            ON purchase_order_actions (purchase_order_id, changed_at);
        CREATE INDEX IF NOT EXISTS purchase_order_actions_line_idx ON purchase_order_actions (line_id);
        -- Separate from rewritten line rows so ordinary PO saves retain import provenance.
        CREATE TABLE IF NOT EXISTS historical_order_line_prices (
            line_id TEXT PRIMARY KEY,
            purchase_order_id TEXT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
            unit_price TEXT NOT NULL,
            source_total TEXT,
            batch_id TEXT NOT NULL,
            source_reference TEXT NOT NULL
        );
        """
    )
    line_columns = table_columns(connection, "purchase_order_line_items")
    if "unit_price" not in line_columns:
        connection.execute(
            "ALTER TABLE purchase_order_line_items ADD COLUMN unit_price REAL "
            "CHECK (unit_price IS NULL OR unit_price >= 0)"
        )
    price_columns = table_columns(connection, "historical_order_line_prices")
    if "reporting_year" not in price_columns:
        connection.execute(
            "ALTER TABLE historical_order_line_prices ADD COLUMN reporting_year INTEGER "
            "CHECK (reporting_year IS NULL OR reporting_year BETWEEN 1900 AND 2999)"
        )
    columns = table_columns(connection, "purchase_orders")
    if "order_type" not in columns:
        connection.execute("ALTER TABLE purchase_orders ADD COLUMN order_type TEXT NOT NULL DEFAULT 'Standard'")
    if "blanket_order_id" not in columns:
        connection.execute(
            "ALTER TABLE purchase_orders ADD COLUMN blanket_order_id TEXT REFERENCES purchase_orders(id) "
            "ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED"
        )
    migrate_release_numbers(connection)
    ensure_customer_link(connection, "purchase_orders")
    record_schema_version(connection, "po_builder", SCHEMA_VERSION)


def migrate_release_numbers(connection: sqlite3.Connection) -> None:
    """Number legacy releases by earliest due date; caller owns the transaction."""
    columns = table_columns(connection, "purchase_orders")
    if "release_number" not in columns:
        connection.execute("ALTER TABLE purchase_orders ADD COLUMN release_number INTEGER NOT NULL DEFAULT 0 CHECK (release_number >= 0)")
        connection.execute("ALTER TABLE purchase_orders ADD COLUMN release_counter INTEGER NOT NULL DEFAULT 0 CHECK (release_counter >= 0)")
    releases = connection.execute(
        """SELECT p.id, p.blanket_order_id FROM purchase_orders p
        LEFT JOIN purchase_order_line_items l ON l.purchase_order_id=p.id
        WHERE p.order_type='Release' AND p.release_number=0
        GROUP BY p.id
        ORDER BY p.blanket_order_id,
                 COALESCE(MIN(NULLIF(TRIM(l.due_date), '')), '9999-12-31'),
                 p.date_received, p.created_at, p.id"""
    ).fetchall()
    for release in releases:
        parent = connection.execute(
            "SELECT release_counter FROM purchase_orders WHERE id=? AND order_type='Blanket'",
            (release["blanket_order_id"],),
        ).fetchone()
        if parent is None:
            raise DatabaseError("Cannot number an existing Release without a valid parent Blanket.")
        number = max(parent["release_counter"], connection.execute(
            "SELECT COALESCE(MAX(release_number),0) FROM purchase_orders WHERE blanket_order_id=?",
            (release["blanket_order_id"],),
        ).fetchone()[0]) + 1
        connection.execute("UPDATE purchase_orders SET release_counter=? WHERE id=?",
                           (number, release["blanket_order_id"]))
        connection.execute("UPDATE purchase_orders SET release_number=? WHERE id=?", (number, release["id"]))
    connection.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS purchase_order_release_number_idx
        ON purchase_orders(blanket_order_id, release_number)
        WHERE order_type='Release' AND release_number > 0"""
    )


# True for an order with no lines yet or at least one line not closed on the Master Schedule.
_HAS_OPEN_LINE = """
    (NOT EXISTS (
        SELECT 1 FROM purchase_order_line_items li
        WHERE li.purchase_order_id = purchase_orders.id
    ) OR EXISTS (
        SELECT 1 FROM purchase_order_line_items li
        WHERE li.purchase_order_id = purchase_orders.id
          AND li.id NOT IN (
              SELECT purchase_order_line_item_id FROM purchase_order_line_closures
          )
    ))
"""


class PurchaseOrderStore:
    @staticmethod
    def action_history(order_id: str) -> list[OrderActionEntry]:
        with open_connection() as connection:
            ensure_schema(connection)
            return [_action_entry(row) for row in connection.execute(
                """SELECT * FROM purchase_order_actions WHERE purchase_order_id=?
                   ORDER BY changed_at DESC, id DESC""", (order_id,),
            )]

    @staticmethod
    def cancel_line(
        order_id: str, line_id: str, expected_updated_at: str, action: OrderAction,
        *, finalize: bool = False, documents: list[str] | None = None,
    ) -> OrderActionEntry:
        action.validate("CANCEL")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            order = connection.execute("SELECT * FROM purchase_orders WHERE id=?", (order_id,)).fetchone()
            line = connection.execute(
                "SELECT quantity FROM purchase_order_line_items WHERE purchase_order_id=? AND id=?",
                (order_id, line_id),
            ).fetchone()
            if order is None or line is None or order["updated_at"] != expected_updated_at:
                raise ValueError("The PO changed or was removed. Reopen it before cancelling.")
            if order["order_type"] == "Blanket":
                raise ValueError("Cancel individual release lines, not the blanket commitment.")
            if connection.execute(
                "SELECT 1 FROM purchase_order_line_closures WHERE purchase_order_line_item_id=?", (line_id,),
            ).fetchone():
                raise ValueError("A closed PO line cannot be cancelled.")
            status = cancellation_states(connection, line_id).get(line_id)
            if (finalize and status != "cancellation_pending") or (not finalize and status):
                raise ValueError("This line is no longer in the expected cancellation state. Reopen the PO.")
            reasons, committed = _cancellation_review(connection, line_id)
            remaining = line["quantity"] - committed
            if remaining <= 0:
                raise ValueError("There is no unshipped, unbilled quantity left to cancel.")
            kind = "cancellation_pending" if reasons and not finalize else "cancelled"
            entry = record_order_action(
                connection, order, action, kind, line_id=line_id,
                cancelled_quantity=remaining if kind == "cancelled" else 0,
                documents=documents, review_reasons=reasons,
            )
            connection.execute("UPDATE purchase_orders SET updated_at=? WHERE id=?", (entry.changed_at, order_id))
            return entry

    @staticmethod
    def list_line_summaries(database_path: Path | None = None) -> list[PurchaseOrderLineSummary]:
        """Return production lines, including billed closeout quantities, and closure status."""
        with open_connection(database_path) as connection:
            ensure_schema(connection)
            closeouts = closeout_line_quantities(connection)
            rows = connection.execute(
                """
                SELECT p.id AS order_id, l.id AS line_id, p.po_number, p.customer,
                       p.order_type, p.release_number, parent.po_number AS parent_number,
                       l.part_number, l.revision, l.quantity,
                       ROW_NUMBER() OVER (PARTITION BY p.id ORDER BY l.position) AS line_number,
                       c.purchase_order_line_item_id IS NOT NULL AS closed
                FROM purchase_orders p
                JOIN purchase_order_line_items l ON l.purchase_order_id = p.id
                LEFT JOIN purchase_orders parent ON parent.id = p.blanket_order_id
                LEFT JOIN purchase_order_line_closures c ON c.purchase_order_line_item_id = l.id
                ORDER BY LOWER(p.po_number), LOWER(p.customer), p.updated_at DESC, l.position
                """
            ).fetchall()
        return [
            {
                "order_id": row["order_id"], "line_id": row["line_id"],
                "display_number": order_display_number(
                    (row["parent_number"] or row["po_number"]) if row["order_type"] == "Release"
                    else row["po_number"], row["order_type"], row["release_number"],
                ),
                "customer": row["customer"], "part_number": row["part_number"],
                "revision": row["revision"], "quantity": closeouts.get(row["line_id"], row["quantity"]),
                "position": row["line_number"], "closed": bool(row["closed"]),
            }
            for row in rows if row["order_type"] != "Blanket" or row["line_id"] in closeouts
        ]

    @staticmethod
    def list_summaries(
        exclude_fully_closed: bool = False, exclude_blankets: bool = False
    ) -> list[dict[str, str]]:
        """Every purchase order, or - with ``exclude_fully_closed`` - only those with at least
        one line still open (used by downstream pickers so closed work stays out of the way)."""
        conditions = []
        if exclude_fully_closed:
            conditions.append(_HAS_OPEN_LINE)
        if exclude_blankets:
            conditions.append("order_type != 'Blanket'")
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                f"""
                SELECT id, po_number, customer, date_received, updated_at, order_type, blanket_order_id,
                       CAST(release_number AS TEXT) AS release_number,
                       COALESCE((SELECT po_number FROM purchase_orders parent
                           WHERE parent.id=purchase_orders.blanket_order_id), '') AS blanket_po_number
                FROM purchase_orders
                {where}
                ORDER BY LOWER(po_number), LOWER(customer), updated_at DESC
                """
            ).fetchall()
        summaries = [dict(row) for row in rows]
        for summary in summaries:
            summary["display_number"] = order_display_number(
                summary["blanket_po_number"] or summary["po_number"] if summary["order_type"] == "Release"
                else summary["po_number"], summary["order_type"], int(summary["release_number"]),
            )
        return summaries

    @staticmethod
    def newest_id(
        exclude_prefix: str = "", exclude_blankets: bool = False, exclude_fully_closed: bool = False
    ) -> str | None:
        """Id of the most recently created purchase order, optionally skipping PO numbers that
        start with ``exclude_prefix`` (case-insensitive), blankets, and orders whose lines are
        all closed."""
        closed_filter = f"AND {_HAS_OPEN_LINE}" if exclude_fully_closed else ""
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(
                f"""
                SELECT id FROM purchase_orders
                WHERE (? = '' OR LOWER(po_number) NOT LIKE LOWER(?) || '%')
                  AND (? = 0 OR order_type != 'Blanket')
                  {closed_filter}
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (exclude_prefix, exclude_prefix, int(exclude_blankets)),
            ).fetchone()
        return row["id"] if row else None

    @staticmethod
    def closed_line_ids() -> set[str]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT purchase_order_line_item_id FROM purchase_order_line_closures"
            ).fetchall()
        return {row["purchase_order_line_item_id"] for row in rows}

    @staticmethod
    def set_line_closed(purchase_order_line_item_id: str, closed: bool) -> None:
        """Close (hide from working views) or reopen one purchase order line."""
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                if closed:
                    PurchaseOrderStore.close_lines(connection, [purchase_order_line_item_id])
                else:
                    PurchaseOrderStore.reopen_line(connection, purchase_order_line_item_id)
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not update line status: {error}") from error

    @staticmethod
    def reopen_line(connection: sqlite3.Connection, line_id: str) -> bool:
        """Remove a closure inside the caller's transaction, reporting whether it existed."""
        return connection.execute(
            "DELETE FROM purchase_order_line_closures WHERE purchase_order_line_item_id = ?", (line_id,),
        ).rowcount == 1

    @staticmethod
    def close_lines(connection: sqlite3.Connection, line_ids: list[str]) -> None:
        """Record closures inside the caller's transaction."""
        for line_id in line_ids:
            require_active_line(connection, line_id)
        now = datetime.now(timezone.utc).isoformat()
        connection.executemany(
            """INSERT INTO purchase_order_line_closures (purchase_order_line_item_id, closed_at)
               VALUES (?, ?) ON CONFLICT(purchase_order_line_item_id) DO NOTHING""",
            [(line_id, now) for line_id in line_ids],
        )

    @staticmethod
    def load(entity_id: str) -> PurchaseOrder | None:
        with open_connection() as connection:
            ensure_schema(connection)
            record = connection.execute(
                "SELECT * FROM purchase_orders WHERE id = ?", (entity_id,)
            ).fetchone()
            return PurchaseOrderStore._from_row(connection, record) if record is not None else None

    @staticmethod
    def _from_row(connection: Connection, record: sqlite3.Row | HybridRow) -> PurchaseOrder:
        line_item_rows = connection.execute(
            """
            SELECT id, part_number, revision, quantity, due_date, part_build_id, unit_price
            FROM purchase_order_line_items WHERE purchase_order_id = ? ORDER BY position
            """,
            (record["id"],),
        ).fetchall()
        parent = connection.execute("SELECT po_number FROM purchase_orders WHERE id=?",
                                    (record["blanket_order_id"],)).fetchone()
        return PurchaseOrder(
            entity_id=record["id"],
            po_number=record["po_number"],
            customer=record["customer"],
            date_received=record["date_received"],
            order_type=record["order_type"],
            blanket_order_id=record["blanket_order_id"] or "",
            release_number=record["release_number"],
            blanket_po_number=parent["po_number"] if parent else "",
            line_items=[
                PurchaseOrderLineItem(
                    entity_id=row["id"],
                    part_number=row["part_number"],
                    revision=row["revision"],
                    quantity=row["quantity"],
                    due_date=row["due_date"],
                    part_build_id=row["part_build_id"] or "",
                    unit_price=row["unit_price"],
                )
                for row in line_item_rows
            ],
        )

    @staticmethod
    def line_usage(line_ids) -> dict[str, str]:
        with open_connection() as connection:
            ensure_schema(connection)
            return line_usage(connection, line_ids)

    @staticmethod
    def date_history(order_id: str, line_id: str) -> list[DueDateHistoryEntry]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """SELECT * FROM purchase_order_date_changes
                WHERE purchase_order_id=? AND purchase_order_line_item_id=? ORDER BY changed_at DESC, id DESC""",
                (order_id, line_id),
            )
            return [
                DueDateHistoryEntry(row["old_date"], row["new_date"], row["employee_id"],
                                    row["employee_name"], json.loads(row["documents"]), row["changed_at"])
                for row in rows
            ]

    @staticmethod
    def change_due_date(order_id: str, line_id: str, change: DueDateChange) -> None:
        PurchaseOrderStore.change_due_dates(order_id, [(line_id, change)])

    @staticmethod
    def change_due_dates(order_id: str, changes: list[tuple[str, DueDateChange]]) -> list[str]:
        """Reschedule several lines of one PO together; all of them change or none do.

        Lines that are cancelled or on cancellation hold are skipped and their IDs returned.
        """
        if not changes:
            raise ValueError("Select at least one PO line.")
        if len({line_id for line_id, _ in changes}) != len(changes):
            raise ValueError("Each PO line can only be listed once.")
        for _, change in changes:
            change.validate()
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            skipped = [line_id for line_id, _ in changes if cancellation_states(connection, line_id)]
            if len(skipped) == len(changes):
                raise ValueError("This PO line is on cancellation hold or has been cancelled." if len(changes) == 1
                                 else "Every selected PO line is on cancellation hold or has been cancelled.")
            now = datetime.now(timezone.utc).isoformat()
            for line_id, change in changes:
                if line_id in skipped:
                    continue
                updated = connection.execute(
                    """UPDATE purchase_order_line_items SET due_date=?
                    WHERE purchase_order_id=? AND id=? AND due_date=?""",
                    (change.new_date, order_id, line_id, change.old_date),
                )
                if updated.rowcount != 1:
                    raise ValueError("The PO line changed or was removed. Reopen the PO before changing its date.")
                connection.execute(
                    """INSERT INTO purchase_order_date_changes
                    (id, purchase_order_id, purchase_order_line_item_id, old_date, new_date,
                     employee_id, employee_name, documents, changed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid4()), order_id, line_id, change.old_date, change.new_date,
                     change.employee_id, change.employee_name, json.dumps(change.documents), now),
                )
            connection.execute("UPDATE purchase_orders SET updated_at=? WHERE id=?", (now, order_id))
        return skipped

    @staticmethod
    def quantity_history(order_id: str, line_id: str) -> list[QuantityHistoryEntry]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """SELECT * FROM purchase_order_quantity_changes
                WHERE purchase_order_id=? AND purchase_order_line_item_id=? ORDER BY changed_at DESC, id DESC""",
                (order_id, line_id),
            )
            return [
                QuantityHistoryEntry(row["old_quantity"], row["new_quantity"], row["employee_id"],
                                     row["employee_name"], json.loads(row["documents"]), row["changed_at"])
                for row in rows
            ]

    @staticmethod
    def change_quantities(order_id: str, changes: list[tuple[str, QuantityChange]]) -> None:
        """Change the ordered quantity of several lines of one PO together; all of them change or none do.

        The price stays as it is. A line can't drop below what has shipped or been invoiced, and
        blanket/release limits apply as on Save. Jobs and travelers keep their quantities for review.
        """
        if not changes:
            raise ValueError("Select at least one PO line.")
        if len({line_id for line_id, _ in changes}) != len(changes):
            raise ValueError("Each PO line can only be listed once.")
        for _, change in changes:
            change.validate()
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            record = connection.execute("SELECT * FROM purchase_orders WHERE id=?", (order_id,)).fetchone()
            if record is None:
                raise ValueError("This PO no longer exists. It may have been deleted on another computer.")
            order = PurchaseOrderStore._from_row(connection, record)
            lines = {line.entity_id: line for line in order.line_items}
            for line_id, change in changes:
                line = lines.get(line_id)
                if line is None or line.quantity != change.old_quantity:
                    raise ValueError("The PO line changed or was removed. Reopen the PO before changing its quantity.")
                label = f"{line.part_number} Rev {line.revision}"
                if connection.execute(
                    "SELECT 1 FROM purchase_order_line_closures WHERE purchase_order_line_item_id=?", (line_id,),
                ).fetchone():
                    raise ValueError(f"{label} is closed, so its quantity can't be changed.")
                if cancellation_states(connection, line_id):
                    raise ValueError(f"{label} is on cancellation hold or has been cancelled.")
                committed = _committed_quantity(connection, line_id)
                if change.new_quantity < committed:
                    raise ValueError(f"{label} has {committed} already shipped or invoiced, "
                                     f"so its quantity can't go below {committed}.")
                line.quantity = change.new_quantity
            _validate_blanket_relationship(connection, order, order_id)
            now = datetime.now(timezone.utc).isoformat()
            for line_id, change in changes:
                connection.execute(
                    "UPDATE purchase_order_line_items SET quantity=? WHERE purchase_order_id=? AND id=?",
                    (change.new_quantity, order_id, line_id),
                )
                connection.execute(
                    """INSERT INTO purchase_order_quantity_changes
                    (id, purchase_order_id, purchase_order_line_item_id, old_quantity, new_quantity,
                     employee_id, employee_name, documents, changed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid4()), order_id, line_id, change.old_quantity, change.new_quantity,
                     change.employee_id, change.employee_name, json.dumps(change.documents), now),
                )
            connection.execute("UPDATE purchase_orders SET updated_at=? WHERE id=?", (now, order_id))

    @staticmethod
    def save(
        purchase_order: PurchaseOrder, as_new: bool = False, *, baseline: PurchaseOrder | None = None,
    ) -> str:
        if baseline is not None and (as_new or baseline.entity_id != purchase_order.entity_id):
            raise ValueError("The original purchase order ID does not match.")
        prices = [optional_unit_price(line.unit_price) for line in purchase_order.line_items]
        entity_id = str(uuid4()) if as_new else purchase_order.entity_id
        line_item_ids = [
            str(uuid4()) if as_new else line_item.entity_id
            for line_item in purchase_order.line_items
        ]
        clock = datetime.now(timezone.utc)
        now = clock.isoformat()
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                previous = connection.execute(
                    "SELECT * FROM purchase_orders WHERE id = ?", (entity_id,)
                ).fetchone()
                if baseline is not None and (
                    previous is None or PurchaseOrderStore._from_row(connection, previous) != baseline
                ):
                    raise StaleRecordError("This PO has changed or was deleted. Reopen it before saving.")
                _validate_blanket_relationship(connection, purchase_order, entity_id)
                if previous:
                    protected = connection.execute(
                        """SELECT l.* FROM purchase_order_line_items l WHERE l.purchase_order_id=?
                           AND EXISTS (SELECT 1 FROM purchase_order_actions a WHERE a.line_id=l.id)""",
                        (entity_id,),
                    ).fetchall()
                    incoming = {line.entity_id: (line, price) for line, price in zip(purchase_order.line_items, prices)}
                    for row in protected:
                        if row["id"] not in incoming:
                            raise ValueError("A line with cancellation history cannot be removed.")
                        line, price = incoming[row["id"]]
                        if (line.part_number, line.revision, line.quantity, line.due_date,
                                line.part_build_id or None, price) != (
                                row["part_number"], row["revision"], row["quantity"], row["due_date"],
                                row["part_build_id"], optional_unit_price(row["unit_price"])):
                            raise ValueError("A line on cancellation hold or already cancelled cannot be edited.")
                    # A stale editor must not undo a recorded reschedule when saving other fields.
                    recorded = connection.execute(
                        """SELECT l.id, l.due_date FROM purchase_order_line_items l
                        WHERE l.purchase_order_id=? AND EXISTS (
                            SELECT 1 FROM purchase_order_date_changes c
                            WHERE c.purchase_order_id=l.purchase_order_id AND c.purchase_order_line_item_id=l.id
                        )""", (entity_id,),
                    )
                    dates = {line.entity_id: line.due_date for line in purchase_order.line_items}
                    if any(row["id"] in dates and dates[row["id"]] != row["due_date"] for row in recorded):
                        raise ValueError("A rescheduled line cannot be overwritten. "
                                         "Reopen the PO and use Change Due Date.")
                    recorded = connection.execute(
                        """SELECT l.id, l.quantity FROM purchase_order_line_items l
                        WHERE l.purchase_order_id=? AND EXISTS (
                            SELECT 1 FROM purchase_order_quantity_changes c
                            WHERE c.purchase_order_id=l.purchase_order_id AND c.purchase_order_line_item_id=l.id
                        )""", (entity_id,),
                    )
                    quantities = {line.entity_id: line.quantity for line in purchase_order.line_items}
                    if any(row["id"] in quantities and quantities[row["id"]] != row["quantity"] for row in recorded):
                        raise ValueError("A line with a recorded quantity change cannot be overwritten. "
                                         "Reopen the PO and use Change Quantity.")
                if previous and previous["release_number"]:
                    if (purchase_order.order_type != "Release"
                            or purchase_order.blanket_order_id != previous["blanket_order_id"]):
                        raise ValueError("A numbered Release cannot change its parent Blanket or order type.")
                release_number = 0
                blanket_po_number = ""
                if purchase_order.order_type == "Release":
                    parent = connection.execute("SELECT * FROM purchase_orders WHERE id=?",
                                                (purchase_order.blanket_order_id,)).fetchone()
                    blanket_po_number = parent["po_number"]
                    release_number = previous["release_number"] if previous else 0
                    if not release_number:
                        release_number = max(
                            parent["release_counter"],
                            connection.execute(
                                "SELECT COALESCE(MAX(release_number),0) FROM purchase_orders WHERE blanket_order_id=?",
                                (purchase_order.blanket_order_id,),
                            ).fetchone()[0],
                        ) + 1
                        connection.execute("UPDATE purchase_orders SET release_counter=? WHERE id=?",
                                           (release_number, purchase_order.blanket_order_id))
                if previous:
                    created_at = previous["created_at"]
                else:
                    # newest_id() sorts by created_at, so a new PO must follow every earlier one.
                    latest = connection.execute("SELECT MAX(created_at) FROM purchase_orders").fetchone()[0]
                    created_at = now = stamp_after(latest, clock)
                connection.execute(
                    """
                    INSERT INTO purchase_orders (
                        id, po_number, customer, date_received, created_at, updated_at, order_type, blanket_order_id,
                        release_number
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        po_number = excluded.po_number,
                        customer = excluded.customer,
                        date_received = excluded.date_received,
                        order_type = excluded.order_type,
                        blanket_order_id = excluded.blanket_order_id,
                        release_number = excluded.release_number,
                        updated_at = excluded.updated_at
                    """,
                    (
                        entity_id,
                        purchase_order.po_number.strip(),
                        purchase_order.customer.strip(),
                        purchase_order.date_received.strip(),
                        created_at,
                        now,
                        purchase_order.order_type,
                        purchase_order.blanket_order_id or None,
                        release_number,
                    ),
                )
                _refuse_dropping_used_lines(connection, entity_id, line_item_ids)
                connection.execute(
                    "DELETE FROM purchase_order_line_items WHERE purchase_order_id = ?", (entity_id,)
                )
                connection.executemany(
                    """
                    INSERT INTO purchase_order_line_items
                        (id, purchase_order_id, position, part_number, revision, quantity,
                         due_date, part_build_id, unit_price)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            line_item_ids[position],
                            entity_id,
                            position,
                            line_item.part_number,
                            line_item.revision,
                            line_item.quantity,
                            line_item.due_date,
                            line_item.part_build_id or None,
                            prices[position],
                        )
                        for position, line_item in enumerate(purchase_order.line_items)
                    ],
                )
                connection.execute(
                    """DELETE FROM historical_order_line_prices
                    WHERE purchase_order_id=? AND line_id NOT IN (
                        SELECT id FROM purchase_order_line_items WHERE purchase_order_id=?
                    )""",
                    (entity_id, entity_id),
                )
        except DatabaseError as error:
            raise DatabaseError(f"Could not save purchase order: {error}") from error
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save purchase order: {error}") from error
        purchase_order.entity_id = entity_id
        purchase_order.release_number = release_number
        purchase_order.blanket_po_number = blanket_po_number
        if as_new:
            for line_item, line_item_id in zip(purchase_order.line_items, line_item_ids):
                line_item.entity_id = line_item_id
        return entity_id


_LINE_USERS = (("jobs", "a Job"), ("invoice_line_items", "an Invoice"),
               ("purchase_order_date_changes", "due date history"),
               ("purchase_order_quantity_changes", "quantity history"))


def cancellation_states(connection: sqlite3.Connection, line_id: str | None = None) -> dict[str, str]:
    if not table_exists(connection, "purchase_order_actions"):
        return {}
    where, params = (" AND line_id=?", (line_id,)) if line_id is not None else ("", ())
    return {row["line_id"]: row["action"] for row in connection.execute(
        "SELECT line_id, CASE WHEN SUM(CASE WHEN action='cancelled' THEN 1 ELSE 0 END)>0 "
        "THEN 'cancelled' ELSE 'cancellation_pending' END AS action FROM purchase_order_actions "
        "WHERE action IN ('cancellation_pending', 'cancelled')" + where + " GROUP BY line_id",
        params,
    )}


def require_active_line(connection: sqlite3.Connection, line_id: str) -> None:
    if line_id in cancellation_states(connection, line_id):
        raise ValueError("This PO line is on cancellation hold or has been cancelled.")


def _action_entry(row) -> OrderActionEntry:
    return OrderActionEntry(
        row["action"], row["purchase_order_id"], row["line_id"], row["po_number"], row["customer"],
        row["employee_id"], row["employee_name"], row["reason"], row["changed_at"], row["cancelled_quantity"],
        json.loads(row["documents"]), json.loads(row["review_reasons"]),
    )


def record_order_action(
    connection: sqlite3.Connection, order, action: OrderAction, kind: str, *, line_id: str = "",
    cancelled_quantity: int = 0, documents: list[str] | None = None, review_reasons: list[str] | None = None,
) -> OrderActionEntry:
    entry = OrderActionEntry(
        kind, order["id"], line_id, order_display_number(order["po_number"], order["order_type"],
                                                        order["release_number"]),
        order["customer"], action.employee_id.strip(), action.employee_name.strip(), action.reason.strip(),
        datetime.now(timezone.utc).isoformat(), cancelled_quantity, documents or [], review_reasons or [],
    )
    connection.execute(
        """INSERT INTO purchase_order_actions
           (id, purchase_order_id, line_id, action, po_number, customer, employee_id, employee_name, reason,
            changed_at, cancelled_quantity, documents, review_reasons)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(uuid4()), entry.purchase_order_id, line_id, kind, entry.po_number, entry.customer, entry.employee_id,
         entry.employee_name, entry.reason, entry.changed_at, cancelled_quantity, json.dumps(entry.documents),
         json.dumps(entry.review_reasons)),
    )
    return entry


def _cancellation_review(connection: sqlite3.Connection, line_id: str) -> tuple[list[str], int]:
    reasons = []
    tables = table_names(connection)
    for table, field, reason in (
        ("jobs", "purchase_order_line_item_id", "Linked job or traveler"),
        ("shop_board_cards", "line_id", "Shop board activity"),
        ("material_plan_lines", "source_line_id", "Linked material plan"),
    ):
        if table in tables and connection.execute(
            f"SELECT 1 FROM {table} WHERE {field}=? LIMIT 1", (line_id,),
        ).fetchone():
            reasons.append(reason)
    committed = _committed_quantity(connection, line_id)
    if committed:
        reasons.append("Existing billing or shipments")
    return reasons, committed


def _committed_quantity(connection: sqlite3.Connection, line_id: str) -> int:
    """The larger of the quantity invoiced and the quantity shipped on this line."""
    if not table_exists(connection, "invoice_line_items"):
        return 0
    totals = connection.execute(
        """SELECT COALESCE(SUM(quantity_invoiced), 0), COALESCE(SUM(quantity_shipped), 0)
           FROM invoice_line_items WHERE purchase_order_line_item_id=?""", (line_id,),
    ).fetchone()
    return max(totals[0], totals[1])


def line_usage(connection: sqlite3.Connection, line_ids) -> dict[str, str]:
    """PO line id -> what still points at it."""
    line_ids = [line_id for line_id in line_ids if line_id]
    if not line_ids:
        return {}
    tables = table_names(connection)
    usage: dict[str, str] = {}
    placeholders = ",".join("?" for _ in line_ids)
    for table, label in _LINE_USERS:
        if table not in tables:
            continue
        for row in connection.execute(
            f"SELECT DISTINCT purchase_order_line_item_id FROM {table} "
            f"WHERE purchase_order_line_item_id IN ({placeholders})",
            line_ids,
        ):
            usage.setdefault(row[0], label)
    return usage


def _refuse_dropping_used_lines(connection: sqlite3.Connection, po_id: str, kept_ids) -> None:
    """Line ids are what Jobs and Invoices point at, so a saved line they use must survive."""
    kept = set(kept_ids)
    dropped = connection.execute(
        "SELECT id, part_number, revision FROM purchase_order_line_items WHERE purchase_order_id=?", (po_id,)
    ).fetchall()
    dropped = [row for row in dropped if row["id"] not in kept]
    usage = line_usage(connection, [row["id"] for row in dropped])
    blocked = [f"{row['part_number']} Rev {row['revision']} (used by {usage[row['id']]})"
               for row in dropped if row["id"] in usage]
    if blocked:
        raise ValueError(
            "These PO lines cannot be removed because other records use them:\n  "
            + "\n  ".join(blocked)
            + "\nReload the PO to restore them."
        )


def historical_unit_prices(connection: sqlite3.Connection) -> dict[str, Decimal]:
    """Validated imported prices; never invoice/payment evidence or current quote prices."""
    prices = {}
    for row in connection.execute(
        """SELECT h.line_id,h.unit_price FROM historical_order_line_prices h
        JOIN purchase_order_line_items l ON l.id=h.line_id AND l.purchase_order_id=h.purchase_order_id"""
    ):
        try:
            price = Decimal(row["unit_price"])
        except (InvalidOperation, TypeError, ValueError) as error:
            raise DatabaseError(f"Invalid historical unit price for line {row['line_id']}.") from error
        if not price.is_finite() or price < 0:
            raise DatabaseError(f"Invalid historical unit price for line {row['line_id']}.")
        prices[row["line_id"]] = price
    return prices


def _line_quantities(lines) -> dict[tuple[str, str], int]:
    quantities: dict[tuple[str, str], int] = {}
    for line in lines:
        key = (line[0].strip().casefold(), line[1].strip().casefold())
        quantities[key] = quantities.get(key, 0) + line[2]
    return quantities


def _closeout_invoice(connection: sqlite3.Connection, purchase_order_id: str) -> str | None:
    """Invoice # of the blanket closeout that finished ``purchase_order_id``, if it was closed out."""
    if not purchase_order_id or not table_exists(connection, "blanket_closeout_rows"):
        return None
    row = connection.execute(
        """SELECT i.invoice_number FROM invoices i WHERE i.purchase_order_id=?
           AND EXISTS (SELECT 1 FROM blanket_closeout_rows r WHERE r.invoice_id=i.id) LIMIT 1""",
        (purchase_order_id,),
    ).fetchone()
    return None if row is None else row[0]


def closeout_line_quantities(
    connection: sqlite3.Connection, purchase_order_id: str | None = None,
) -> dict[str, int]:
    """Frozen closeout quantities, keyed by the original blanket balance line."""
    if not table_exists(connection, "blanket_closeout_rows"):
        return {}
    return {
        row["purchase_order_line_item_id"]: row["quantity"]
        for row in connection.execute(
            """SELECT l.purchase_order_line_item_id, SUM(l.quantity_invoiced) AS quantity
               FROM invoice_line_items l JOIN invoices i ON i.id=l.invoice_id
               WHERE (CAST(? AS TEXT) IS NULL OR i.purchase_order_id=?)
                 AND EXISTS (SELECT 1 FROM blanket_closeout_rows r WHERE r.invoice_id=i.id)
               GROUP BY l.purchase_order_line_item_id""",
            (purchase_order_id, purchase_order_id),
        )
    }


def _validate_blanket_relationship(connection: sqlite3.Connection, po: PurchaseOrder, entity_id: str) -> None:
    from .po_model import ORDER_TYPES
    if po.order_type not in ORDER_TYPES:
        raise ValueError("Choose Standard, Blanket or Release order type.")
    closed_out = _closeout_invoice(connection, entity_id)
    if closed_out is not None:
        raise ValueError(f"This blanket PO was closed out on invoice {closed_out}, so it can't be changed.")
    if po.order_type != "Release" and po.blanket_order_id:
        raise ValueError("Only a Release can reference a parent Blanket.")
    children = connection.execute(
        "SELECT id,customer FROM purchase_orders WHERE blanket_order_id=?", (entity_id,)
    ).fetchall()
    own = _line_quantities((line.part_number, line.revision, line.quantity) for line in po.line_items)
    if children:
        if po.order_type != "Blanket":
            raise ValueError("A blanket with linked releases cannot change order type.")
        if any(child["customer"].strip().casefold() != po.customer.strip().casefold() for child in children):
            raise ValueError("Blanket customer must match all linked releases.")
        released = _line_quantities(connection.execute(
            """SELECT l.part_number,l.revision,l.quantity FROM purchase_order_line_items l
            JOIN purchase_orders p ON p.id=l.purchase_order_id WHERE p.blanket_order_id=?""", (entity_id,)
        ))
        if any(quantity > own.get(key, 0) for key, quantity in released.items()):
            raise ValueError("Blanket quantities cannot fall below linked releases; retain their part/revisions.")
    if po.order_type == "Blanket":
        for table in ("invoices", "jobs"):
            exists = table_exists(connection, table)
            if exists and connection.execute(
                f"SELECT 1 FROM {table} WHERE purchase_order_id=?", (entity_id,)
            ).fetchone():
                raise ValueError("A PO with invoices/jobs cannot become a Blanket; link separate release POs instead.")
    if po.order_type in ("Blanket", "Release"):
        has_notes = table_exists(connection, "master_schedule_line_notes")
        if has_notes and connection.execute(
            """SELECT 1 FROM master_schedule_line_notes n
            JOIN purchase_order_line_items l ON l.id=n.purchase_order_line_item_id
            WHERE l.purchase_order_id=? AND n.manual_status='BLANKET'""", (entity_id,)
        ).fetchone():
            raise ValueError("This PO contains legacy blanket balances. Create a new Blanket with total committed "
                             "quantities and link separate Releases; do not reinterpret remaining balances as totals.")
    if po.order_type != "Release":
        return
    if not po.blanket_order_id or po.blanket_order_id == entity_id:
        raise ValueError("A Release must select a different parent Blanket.")
    parent = connection.execute("SELECT * FROM purchase_orders WHERE id=?", (po.blanket_order_id,)).fetchone()
    if parent is None or parent["order_type"] != "Blanket":
        raise ValueError("The selected parent is not a saved Blanket order.")
    if parent["customer"].strip().casefold() != po.customer.strip().casefold():
        raise ValueError("Release customer must match its parent Blanket.")
    parent_closed_out = _closeout_invoice(connection, po.blanket_order_id)
    if parent_closed_out is not None:
        # The closeout already billed everything that was not released when it was made.
        before = _line_quantities(connection.execute(
            "SELECT part_number,revision,quantity FROM purchase_order_line_items WHERE purchase_order_id=?",
            (entity_id,),
        ))
        saved = connection.execute("SELECT 1 FROM purchase_orders WHERE id=?", (entity_id,)).fetchone()
        if saved is None or any(quantity > before.get(key, 0) for key, quantity in own.items()):
            raise ValueError(
                f"The parent blanket was closed out on invoice {parent_closed_out}, so nothing more can be "
                "released from it." + ("" if saved is None else " This release's quantities can't be increased.")
            )
    capacity = _line_quantities(connection.execute(
        "SELECT part_number,revision,quantity FROM purchase_order_line_items WHERE purchase_order_id=?",
        (po.blanket_order_id,),
    ))
    used = _line_quantities(connection.execute(
        """SELECT l.part_number,l.revision,l.quantity FROM purchase_order_line_items l
        JOIN purchase_orders p ON p.id=l.purchase_order_id
        WHERE p.blanket_order_id=? AND p.id<>?""", (po.blanket_order_id, entity_id)
    ))
    for key, quantity in own.items():
        if key not in capacity:
            raise ValueError(f"Release part/revision {key[0]} / {key[1]} is not on the parent Blanket.")
        if used.get(key, 0) + quantity > capacity[key]:
            raise ValueError(f"Release exceeds the remaining Blanket quantity for {key[0]} / {key[1]}.")
