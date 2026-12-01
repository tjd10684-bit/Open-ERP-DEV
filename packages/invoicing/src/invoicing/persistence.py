"""SQLite persistence for Invoicing in the shared Open ERP database."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, timezone
from uuid import uuid4

from po_builder.persistence import ensure_schema as ensure_po_schema
from po_builder.po_model import order_display_number
from qms_common.customer_links import current_customer_names, ensure_customer_link
from qms_common.database import (
    DatabaseError,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    begin_write,
    table_columns,
)

from .invoice_model import Invoice, InvoiceLineItem


OWNER_ACCOUNT = "Owner personal account"
PAYMENT_METHODS = ("", "Cash", "Check", "Bank transfer", "Card", "Other", OWNER_ACCOUNT)


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_po_schema(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS invoices (
            id TEXT PRIMARY KEY,
            invoice_number TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL DEFAULT '',
            purchase_order_id TEXT REFERENCES purchase_orders(id) ON DELETE SET NULL,
            customer TEXT NOT NULL DEFAULT '',
            customer_po_number TEXT NOT NULL DEFAULT '',
            terms TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS invoices_lookup_idx
            ON invoices (invoice_number, customer, updated_at);
        CREATE INDEX IF NOT EXISTS invoices_po_idx ON invoices (purchase_order_id);

        CREATE TABLE IF NOT EXISTS invoice_line_items (
            id TEXT PRIMARY KEY,
            invoice_id TEXT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            -- Not a REFERENCES column on purpose - PO Builder rewrites every line row of a
            -- purchase order on each save (see po_model module docstring), so a hard FK here
            -- would corrupt or block ordinary PO saves once an Invoice line exists.
            purchase_order_line_item_id TEXT NOT NULL DEFAULT '',
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            quantity_invoiced INTEGER NOT NULL CHECK (quantity_invoiced > 0),
            quantity_shipped INTEGER NOT NULL CHECK (quantity_shipped > 0),
            price_each REAL NOT NULL DEFAULT 0,
            extended_price REAL NOT NULL DEFAULT 0,
            UNIQUE (invoice_id, position)
        );
        CREATE INDEX IF NOT EXISTS invoice_line_items_parent_idx
            ON invoice_line_items (invoice_id, position);
        CREATE INDEX IF NOT EXISTS invoice_line_items_po_line_idx
            ON invoice_line_items (purchase_order_line_item_id);
        """
    )
    existing_invoice_columns = table_columns(connection, "invoices")
    if "paid_date" not in existing_invoice_columns:
        connection.execute("ALTER TABLE invoices ADD COLUMN paid_date TEXT NOT NULL DEFAULT ''")
    if "attn" not in existing_invoice_columns:
        connection.execute("ALTER TABLE invoices ADD COLUMN attn TEXT NOT NULL DEFAULT ''")
    for column in ("payment_method", "payment_document"):
        if column not in existing_invoice_columns:
            connection.execute(f"ALTER TABLE invoices ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    _ensure_unique_invoice_number_index(connection)
    ensure_customer_link(connection, "invoices")
    record_schema_version(connection, "invoicing", 5)


def _ensure_unique_invoice_number_index(connection: sqlite3.Connection) -> None:
    indexes = connection.execute("PRAGMA index_list(invoices)").fetchall()
    if any(row["name"] == "invoices_invoice_number_unique_idx" for row in indexes):
        return
    duplicate = connection.execute(
        """
        SELECT 1 FROM invoices
        WHERE TRIM(invoice_number) != ''
        GROUP BY invoice_number COLLATE NOCASE
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    if duplicate is not None:
        return
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS invoices_invoice_number_unique_idx
        ON invoices (invoice_number COLLATE NOCASE)
        WHERE TRIM(invoice_number) != ''
        """
    )


def _validate_invoice(invoice: Invoice) -> None:
    duplicate = next(
        (line for line in invoice.line_items if line.quantity_shipped <= 0),
        None,
    )
    if duplicate is not None:
        raise ValueError("Quantity shipped must be greater than zero for every invoice line.")


class OverInvoicedError(ValueError):
    """Saving would invoice a PO line beyond its ordered quantity."""


def _check_po_line_quantities(connection: sqlite3.Connection, invoice: Invoice, invoice_id: str) -> None:
    wanted: dict[str, int] = {}
    for line in invoice.line_items:
        if line.purchase_order_line_item_id:
            wanted[line.purchase_order_line_item_id] = (
                wanted.get(line.purchase_order_line_item_id, 0) + line.quantity_invoiced
            )
    for line_id, quantity in wanted.items():
        ordered = connection.execute(
            "SELECT part_number, revision, quantity FROM purchase_order_line_items WHERE id = ?", (line_id,)
        ).fetchone()
        if ordered is None:
            continue  # Unlinked/legacy line; the builder screens report these.
        billed = connection.execute(
            "SELECT COALESCE(SUM(quantity_invoiced), 0) FROM invoice_line_items"
            " WHERE purchase_order_line_item_id = ? AND invoice_id != ?",
            (line_id, invoice_id),
        ).fetchone()[0]
        if quantity + billed > ordered["quantity"]:
            raise OverInvoicedError(
                f"{ordered['part_number']} Rev {ordered['revision']}: {quantity} on this invoice plus {billed} "
                f"already invoiced is more than the {ordered['quantity']} ordered. "
                "Open the existing invoice or reduce the quantity; no invoice was saved."
            )


class StalePaymentError(ValueError):
    """The invoice's payment changed after the user opened it."""


class PaidInvoiceError(ValueError):
    """Saving would change an invoice that is marked paid; retry with ``allow_paid=True`` once
    the user has confirmed the correction."""

    def __init__(self, invoice_number: str, paid_date: str) -> None:
        self.invoice_number = invoice_number
        self.paid_date = paid_date
        super().__init__(f"Invoice {invoice_number} was marked paid on {paid_date}.")


class InvoiceStore:
    @staticmethod
    def list_summaries() -> list[dict[str, str]]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT i.id, i.invoice_number, i.date, i.customer, i.customer_id, i.customer_po_number, i.updated_at,
                       p.order_type, p.release_number, parent.po_number AS blanket_po_number
                FROM invoices i
                LEFT JOIN purchase_orders p ON p.id=i.purchase_order_id
                LEFT JOIN purchase_orders parent ON parent.id=p.blanket_order_id
                ORDER BY i.invoice_number COLLATE NOCASE, i.updated_at DESC
                """
            ).fetchall()
            names = current_customer_names(connection)
        summaries = []
        for row in rows:
            summary = {key: row[key] for key in ("id", "invoice_number", "date", "customer", "customer_po_number", "updated_at")}
            summary["customer"] = names.get(row["customer_id"] or "", summary["customer"])
            summary["display_po_number"] = order_display_number(
                row["blanket_po_number"] or row["customer_po_number"],
                row["order_type"] or "Standard", row["release_number"] or 0,
            )
            summaries.append(summary)
        return summaries

    @staticmethod
    def load(entity_id: str) -> Invoice | None:
        with open_connection() as connection:
            ensure_schema(connection)
            record = connection.execute(
                "SELECT * FROM invoices WHERE id = ?", (entity_id,)
            ).fetchone()
            if record is None:
                return None
            line_item_rows = connection.execute(
                """
                SELECT id, purchase_order_line_item_id, part_number, revision,
                       quantity_invoiced, quantity_shipped, price_each, extended_price
                FROM invoice_line_items WHERE invoice_id = ? ORDER BY position
                """,
                (entity_id,),
            ).fetchall()
        return Invoice(
            entity_id=record["id"],
            invoice_number=record["invoice_number"],
            date=record["date"],
            purchase_order_id=record["purchase_order_id"] or "",
            customer=record["customer"],
            customer_po_number=record["customer_po_number"],
            terms=record["terms"],
            attn=record["attn"] or "",
            paid_date=record["paid_date"] or "",
            payment_method=record["payment_method"] or "",
            payment_document=record["payment_document"] or "",
            line_items=[
                InvoiceLineItem(
                    entity_id=row["id"],
                    purchase_order_line_item_id=row["purchase_order_line_item_id"],
                    part_number=row["part_number"],
                    revision=row["revision"],
                    quantity_invoiced=row["quantity_invoiced"],
                    quantity_shipped=row["quantity_shipped"],
                    price_each=row["price_each"],
                    extended_price=row["extended_price"],
                )
                for row in line_item_rows
            ],
        )

    @staticmethod
    def save(invoice: Invoice, as_new: bool = False, *, allow_paid: bool = False) -> str:
        """Insert or update ``invoice``. A paid invoice is only changed with ``allow_paid=True``
        (an explicit, confirmed correction); its paid date and payment record are kept."""
        entity_id = str(uuid4()) if as_new else invoice.entity_id
        line_item_ids = [
            str(uuid4()) if as_new else line_item.entity_id for line_item in invoice.line_items
        ]
        now = datetime.now(timezone.utc).isoformat()
        invoice_number = invoice.invoice_number.strip()
        _validate_invoice(invoice)
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                # Hold the write lock from the quantity check to the write, so two PCs can't both
                # pass the check and over-invoice a line between them.
                begin_write(connection)
                parent = connection.execute(
                    "SELECT order_type FROM purchase_orders WHERE id=?", (invoice.purchase_order_id,)
                ).fetchone()
                if parent is not None and parent["order_type"] == "Blanket":
                    raise ValueError("Invoice a linked Release, not the Blanket commitment.")
                _check_po_line_quantities(connection, invoice, entity_id)
                if invoice_number:
                    duplicate = connection.execute(
                        """
                        SELECT id FROM invoices
                        WHERE invoice_number = ? COLLATE NOCASE AND id != ?
                        LIMIT 1
                        """,
                        (invoice_number, entity_id),
                    ).fetchone()
                    if duplicate is not None:
                        raise ValueError(f"Invoice # {invoice_number} is already in use.")
                previous = connection.execute(
                    "SELECT created_at, paid_date, invoice_number FROM invoices WHERE id = ?", (entity_id,)
                ).fetchone()
                if previous is not None and (previous["paid_date"] or "").strip() and not allow_paid:
                    raise PaidInvoiceError(previous["invoice_number"], previous["paid_date"].strip())
                created_at = previous["created_at"] if previous else now
                connection.execute(
                    """
                    INSERT INTO invoices (
                        id, invoice_number, date, purchase_order_id, customer,
                        customer_po_number, terms, attn, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        invoice_number = excluded.invoice_number,
                        date = excluded.date,
                        purchase_order_id = excluded.purchase_order_id,
                        customer = excluded.customer,
                        customer_po_number = excluded.customer_po_number,
                        terms = excluded.terms,
                        attn = excluded.attn,
                        updated_at = excluded.updated_at
                    """,
                    (
                        entity_id,
                        invoice.invoice_number.strip(),
                        invoice.date.strip(),
                        invoice.purchase_order_id or None,
                        invoice.customer.strip(),
                        invoice.customer_po_number.strip(),
                        invoice.terms.strip(),
                        invoice.attn.strip(),
                        created_at,
                        now,
                    ),
                )
                connection.execute(
                    "DELETE FROM invoice_line_items WHERE invoice_id = ?", (entity_id,)
                )
                connection.executemany(
                    """
                    INSERT INTO invoice_line_items
                        (id, invoice_id, position, purchase_order_line_item_id, part_number,
                         revision, quantity_invoiced, quantity_shipped, price_each, extended_price)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            line_item_ids[position],
                            entity_id,
                            position,
                            line_item.purchase_order_line_item_id,
                            line_item.part_number,
                            line_item.revision,
                            line_item.quantity_invoiced,
                            line_item.quantity_shipped,
                            line_item.price_each,
                            line_item.extended_price,
                        )
                        for position, line_item in enumerate(invoice.line_items)
                    ],
                )
        except ValueError:
            raise
        except sqlite3.IntegrityError as error:
            if "invoices_invoice_number_unique_idx" in str(error) or "UNIQUE constraint" in str(error):
                raise ValueError(f"Invoice # {invoice_number} is already in use.") from error
            raise DatabaseError(f"Could not save invoice: {error}") from error
        except DatabaseError as error:
            raise DatabaseError(f"Could not save invoice: {error}") from error
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save invoice: {error}") from error
        invoice.entity_id = entity_id
        if as_new:
            invoice.paid_date = ""
            invoice.payment_method = ""
            invoice.payment_document = ""
            for line_item, line_item_id in zip(invoice.line_items, line_item_ids):
                line_item.entity_id = line_item_id
        return entity_id

    @staticmethod
    def set_paid_date(
        invoice_id: str, paid_date: str, *, expected: tuple[str, str, str] | None = None
    ) -> None:
        """Record (``YYYY-MM-DD``) or clear (``""``) when ``invoice_id`` was paid.

        Deliberately separate from :meth:`save`, which never writes ``paid_date``, so Mark Paid
        from Master Schedule and from Invoicing can't overwrite each other's edits. Pass
        ``expected`` = the displayed ``(paid_date, payment_method, payment_document)`` to refuse
        the change (:class:`StalePaymentError`) if another PC changed the payment meanwhile.
        """
        paid_date = paid_date.strip()
        if paid_date:
            try:
                date.fromisoformat(paid_date)
            except ValueError as error:
                raise ValueError("Paid date must use YYYY-MM-DD format.") from error
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                if expected is not None:
                    current = connection.execute(
                        "SELECT invoice_number, paid_date, payment_method, payment_document"
                        " FROM invoices WHERE id = ?",
                        (invoice_id,),
                    ).fetchone()
                    if current is not None and tuple(
                        (current[key] or "").strip() for key in ("paid_date", "payment_method", "payment_document")
                    ) != tuple((value or "").strip() for value in expected):
                        raise StalePaymentError(
                            f"Invoice {current['invoice_number']}'s payment was changed on another PC "
                            "since it was displayed. Nothing was changed; reopen the invoice to see it."
                        )
                cursor = connection.execute(
                    """UPDATE invoices SET paid_date = ?,
                       payment_method = CASE WHEN ? = '' THEN '' ELSE payment_method END,
                       payment_document = CASE WHEN ? = '' THEN '' ELSE payment_document END,
                       updated_at = ? WHERE id = ?""",
                    (paid_date, paid_date, paid_date, datetime.now(timezone.utc).isoformat(), invoice_id),
                )
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not update paid date: {error}") from error
        if cursor.rowcount == 0:
            raise DatabaseError("Save this invoice before marking it paid.")

    @staticmethod
    def record_payment(
        invoice_ids: list[str], paid_date: str, payment_method: str = "", payment_document: str = "",
        *, expected_payments: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None:
        """Write all selected invoices atomically, rejecting changed dialog snapshots."""
        paid_date = paid_date.strip()
        try:
            date.fromisoformat(paid_date)
        except ValueError as error:
            raise ValueError("Paid date must use YYYY-MM-DD format.") from error
        if payment_method not in PAYMENT_METHODS:
            raise ValueError("Select a supported payment method.")
        if not invoice_ids:
            raise ValueError("Select at least one invoice.")
        if expected_payments is not None and any(
            invoice_id not in expected_payments for invoice_id in invoice_ids
        ):
            raise ValueError("A payment snapshot is required for every selected invoice.")
        now = datetime.now(timezone.utc).isoformat()
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                for invoice_id in dict.fromkeys(invoice_ids):
                    query = """UPDATE invoices SET paid_date = ?, payment_method = ?,
                               payment_document = ?, updated_at = ? WHERE id = ?"""
                    params: tuple[str, ...] = (
                        paid_date, payment_method, payment_document.strip(), now, invoice_id,
                    )
                    if expected_payments is not None:
                        query += " AND paid_date = ? AND payment_method = ? AND payment_document = ?"
                        params += expected_payments[invoice_id]
                    cursor = connection.execute(
                        query, params,
                    )
                    if cursor.rowcount == 0:
                        raise DatabaseError(
                            "An invoice was deleted or its payment changed while this dialog was open. "
                            "No payments were updated. Close and reopen the payment dialog to review "
                            "the current record."
                        )
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not record payment: {error}") from error

    @staticmethod
    def quantity_invoiced_for_line(purchase_order_line_item_id: str, exclude_invoice_id: str = "") -> int:
        """Total quantity already invoiced against one PO line, across every saved invoice.

        Pass ``exclude_invoice_id`` (the invoice currently being edited, if any) so an invoice's
        own not-yet-resaved lines aren't counted against themselves when recomputing how much of
        a PO line is still unshipped.
        """
        query = (
            "SELECT COALESCE(SUM(l.quantity_invoiced), 0) AS total "
            "FROM invoice_line_items l JOIN invoices i ON i.id = l.invoice_id "
            "WHERE l.purchase_order_line_item_id = ?"
        )
        params: list[str] = [purchase_order_line_item_id]
        if exclude_invoice_id:
            query += " AND i.id != ?"
            params.append(exclude_invoice_id)
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(query, params).fetchone()
        return int(row["total"]) if row else 0

    @staticmethod
    def next_invoice_number(customer_code: str, today: date | None = None) -> str:
        """Return the next free ``<CustomerCode><YYMMDD>`` invoice number for ``today``, adding
        a ``-2``/``-3``... suffix if that customer already has one or more invoices today."""
        customer_code = customer_code.strip() or "INV"
        stamp = (today or date.today()).strftime("%y%m%d")
        base = f"{customer_code}{stamp}"
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT invoice_number FROM invoices WHERE invoice_number = ? OR invoice_number LIKE ?",
                (base, f"{base}-%"),
            ).fetchall()
        existing = {row["invoice_number"] for row in rows}
        if base not in existing:
            return base
        suffix = 2
        while f"{base}-{suffix}" in existing:
            suffix += 1
        return f"{base}-{suffix}"
