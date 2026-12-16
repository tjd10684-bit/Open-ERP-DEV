"""SQLite access for Crystal Ball.

Reads PO Builder lines (every line, including ones closed in Master Schedule - closing a paid
line must not erase it from sales history), Invoice Builder prices and Quote Builder prices.
Owns ``crystal_ball_parts`` (treatment, stock count, notes) and ``crystal_ball_history``
(yearly totals for years before PO Builder records, e.g. imported from the old workbook).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from uuid import uuid4

from invoicing.persistence import ensure_schema as ensure_invoice_schema
from po_builder.persistence import ensure_schema as ensure_po_schema
from po_builder.persistence import historical_unit_prices
from po_builder.po_model import order_display_number
from qms_common import part_stock
from qms_common.customer_links import current_customer_names
from qms_common.database import (
    create_recovery_snapshot,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
)
from qms_common.part_stock import ensure_part as _ensure_part
from qms_common.part_stock import ensure_part_stock_schema
from quote_builder.persistence import ensure_schema as ensure_quote_schema

from .projection_model import HistoryEntry, OrderRecord, PartRecord, part_key


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_quote_schema(connection)
    ensure_po_schema(connection)
    ensure_invoice_schema(connection)
    # crystal_ball_parts (treatment, stock count, notes) is created by the shared stock module.
    ensure_part_stock_schema(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS crystal_ball_history (
            id TEXT PRIMARY KEY,
            part_id TEXT NOT NULL REFERENCES crystal_ball_parts(id) ON DELETE CASCADE,
            year INTEGER NOT NULL CHECK (year BETWEEN 1900 AND 2999),
            quantity INTEGER NOT NULL CHECK (quantity >= 0),
            revenue REAL,
            updated_at TEXT NOT NULL,
            UNIQUE (part_id, year)
        );
        """
    )
    record_schema_version(connection, "crystal_ball", 1)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CrystalBallStore:
    @staticmethod
    def load_parts() -> list[PartRecord]:
        with open_connection() as connection:
            ensure_schema(connection)
            parts: dict[tuple[str, str, str], PartRecord] = {}

            for row in connection.execute("SELECT * FROM crystal_ball_parts"):
                part = PartRecord(
                    customer=row["customer"],
                    part_number=row["part_number"],
                    revision=row["revision"],
                    treatment=row["treatment"],
                    stock=row["stock"],
                    stock_checked=row["stock_checked"],
                    notes=row["notes"],
                )
                parts[part.key] = part

            for row in connection.execute(
                """
                SELECT p.customer, p.part_number, p.revision, h.year, h.quantity, h.revenue
                FROM crystal_ball_history h JOIN crystal_ball_parts p ON p.id = h.part_id
                """
            ):
                key = part_key(row["customer"], row["part_number"], row["revision"])
                parts[key].history[row["year"]] = HistoryEntry(row["year"], row["quantity"], row["revenue"])

            invoices_by_line: dict[str, list[tuple[str, str, float, int]]] = {}
            for row in connection.execute(
                """
                SELECT il.purchase_order_line_item_id, i.date, i.invoice_number,
                       il.price_each, il.quantity_invoiced
                FROM invoice_line_items il JOIN invoices i ON i.id = il.invoice_id
                WHERE il.purchase_order_line_item_id != ''
                """
            ):
                invoices_by_line.setdefault(row[0], []).append(
                    (row["date"], row["invoice_number"], row["price_each"], row["quantity_invoiced"])
                )

            historical_prices = historical_unit_prices(connection)
            quoted: dict[tuple[str, str, str, int], float] = {}
            names = current_customer_names(connection)
            for row in connection.execute(
                """
                SELECT COALESCE(q.customer_id, '') AS customer_id, q.customer, li.part_number, li.revision, li.quantity, li.price_each
                FROM quote_line_items li JOIN quotes q ON q.id = li.quote_id
                WHERE li.price_each > 0
                ORDER BY q.updated_at
                """
            ):
                customer = names.get(row["customer_id"], row["customer"])
                quoted[(*part_key(customer, row["part_number"], row["revision"]), row["quantity"])] = row["price_each"]

            for row in connection.execute(
                """
                SELECT li.id, li.part_number, li.revision, li.quantity, po.po_number, po.customer,
                       po.date_received, po.created_at, li.due_date, li.unit_price, po.order_type, po.release_number,
                       parent.po_number AS blanket_po_number
                FROM purchase_order_line_items li
                JOIN purchase_orders po ON po.id = li.purchase_order_id
                LEFT JOIN purchase_orders parent ON parent.id=po.blanket_order_id
                WHERE po.order_type <> 'Blanket'
                """
            ):
                key = part_key(row["customer"], row["part_number"], row["revision"])
                part = parts.get(key)
                if part is None:
                    part = PartRecord(
                        customer=row["customer"].strip(),
                        part_number=row["part_number"].strip(),
                        revision=row["revision"].strip(),
                    )
                    parts[key] = part
                invoices = sorted(invoices_by_line.get(row["id"], []))
                invoice_quantity = sum(invoice[3] for invoice in invoices)
                if invoice_quantity:
                    unit_price = sum(invoice[2] * invoice[3] for invoice in invoices) / invoice_quantity
                elif row["id"] in historical_prices:
                    unit_price = float(historical_prices[row["id"]])
                elif row["unit_price"] is not None:
                    unit_price = row["unit_price"]
                else:
                    unit_price = invoices[-1][2] if invoices else quoted.get((*key, row["quantity"]))
                part.orders.append(
                    OrderRecord(
                        line_id=row["id"],
                        po_number=row["po_number"],
                        order_reference=order_display_number(
                            row["blanket_po_number"] or row["po_number"], row["order_type"], row["release_number"],
                        ),
                        order_date=(row["date_received"] or row["created_at"] or "")[:10],
                        quantity=int(row["quantity"]),
                        unit_price=unit_price,
                        invoice_numbers=[invoice[1] for invoice in invoices],
                        due_date=row["due_date"] or "",
                    )
                )
        return list(parts.values())

    @staticmethod
    def save_part_info(
        customer: str, part_number: str, revision: str, treatment: str = "", notes: str = ""
    ) -> None:
        """Create the part's Crystal Ball record if needed and set its treatment/notes."""
        with _writing() as connection:
            part_id = _ensure_part(connection, customer, part_number, revision)
            connection.execute(
                "UPDATE crystal_ball_parts SET treatment = ?, notes = ?, updated_at = ? WHERE id = ?",
                (treatment.strip(), notes.strip(), _now(), part_id),
            )

    @staticmethod
    def stock_counts() -> dict[tuple[str, str, str], tuple[int, str]]:
        """Hand counts keyed by ``part_key``: (stock, date checked). Parts never counted are left out."""
        return part_stock.stock_counts()

    @staticmethod
    def set_stock(customer: str, part_number: str, revision: str, stock: int | None, checked: date | None = None) -> None:
        """Record a hand count (``None`` clears it); the check date defaults to today."""
        part_stock.set_stock(customer, part_number, revision, stock, checked)

    @staticmethod
    def set_history(
        customer: str, part_number: str, revision: str, year: int, quantity: int, revenue: float | None
    ) -> None:
        if quantity < 0:
            raise ValueError("Quantity can't be negative.")
        if not 1900 <= year <= 2999:
            raise ValueError("Enter a four-digit year.")
        with _writing() as connection:
            part_id = _ensure_part(connection, customer, part_number, revision)
            connection.execute(
                """
                INSERT INTO crystal_ball_history (id, part_id, year, quantity, revenue, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(part_id, year) DO UPDATE SET
                    quantity = excluded.quantity, revenue = excluded.revenue, updated_at = excluded.updated_at
                """,
                (str(uuid4()), part_id, year, quantity, revenue, _now()),
            )

    @staticmethod
    def import_parts(parts) -> None:
        """Write parts loaded from an outside source in one transaction (all or nothing).

        Treatment, stock and each listed year's history are overwritten; notes and years not
        listed are left alone, so re-running an import is safe.
        """
        with _writing() as connection:
            now = _now()
            for part in parts:
                part_id = _ensure_part(connection, part.customer, part.part_number, part.revision)
                connection.execute(
                    "UPDATE crystal_ball_parts SET treatment = ?, stock = ?, stock_checked = ?, updated_at = ?"
                    " WHERE id = ?",
                    (part.treatment, part.stock, part.stock_checked if part.stock is not None else "", now, part_id),
                )
                for year, entry in part.history.items():
                    if not 1900 <= year <= 2999 or entry.quantity < 0:
                        raise ValueError(f"{part.part_number}: bad history {year} / {entry.quantity}")
                    connection.execute(
                        """
                        INSERT INTO crystal_ball_history (id, part_id, year, quantity, revenue, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(part_id, year) DO UPDATE SET
                            quantity = excluded.quantity, revenue = excluded.revenue,
                            updated_at = excluded.updated_at
                        """,
                        (str(uuid4()), part_id, year, entry.quantity, entry.revenue, now),
                    )

    @staticmethod
    def delete_history(customer: str, part_number: str, revision: str, year: int) -> None:
        with _writing() as connection:
            connection.execute(
                """
                DELETE FROM crystal_ball_history
                WHERE year = ? AND part_id = (
                    SELECT id FROM crystal_ball_parts
                    WHERE customer = ? AND part_number = ? AND revision = ?
                )
                """,
                (year, customer.strip(), part_number.strip(), revision.strip()),
            )

    @staticmethod
    def revision_usage(customer: str, part_number: str):
        from .revisions import revision_usage

        return revision_usage(customer, part_number)

    @staticmethod
    def combine_revisions(customer: str, part_number: str, revisions: list[str], new_revision: str) -> dict[str, int]:
        from .revisions import combine_revisions

        create_recovery_snapshot()
        return combine_revisions(customer, part_number, revisions, new_revision)

    @staticmethod
    def load_analysis(customer: str, part_number: str, revision: str, year: int):
        from .pricing import load_analysis

        return load_analysis(customer, part_number, revision, year)

    @staticmethod
    def load_margin_limits():
        from quote_builder.margin import load_margin_limits

        return load_margin_limits()

    @staticmethod
    def load_stock_label_settings():
        from qms_common.company_profile import load_company_profile

        return load_company_profile()

    @staticmethod
    def prepare_pricing_folder(build_id: str):
        from part_builder.folders import ensure_part_build_folder
        from part_builder.persistence import PartBuildStore
        from qms_common.document_store import current_document_root

        build = PartBuildStore.load(build_id)
        if build is None:
            raise ValueError("The Part Builder record for this pricing analysis no longer exists.")
        return ensure_part_build_folder(current_document_root(), build)


@contextmanager
def _writing() -> Iterator[sqlite3.Connection]:
    """An ensured-schema connection (``open_connection`` commits, and wraps sqlite errors)."""
    with open_connection() as connection:
        ensure_schema(connection)
        yield connection
