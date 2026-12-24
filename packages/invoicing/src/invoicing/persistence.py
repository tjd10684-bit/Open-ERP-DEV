"""SQLite persistence for Invoicing in the shared Open ERP database."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from job_traveler.persistence import ensure_schema as ensure_job_schema
from job_traveler.po_review import CloseoutJobPlan, save_closeout_jobs, validate_closeout_jobs
from po_builder.persistence import cancellation_states, ensure_schema as ensure_po_schema
from po_builder.po_model import order_display_number
from qms_common.customer_links import current_customer_names, ensure_customer_link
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
    table_columns,
)
from qms_common.database_adapter import HybridRow, PostgreSQLConnection

from .invoice_model import CLOSEOUT_PART, CloseoutRow, Invoice, InvoiceLineItem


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

        -- Printed history on a blanket closeout invoice (see invoice_model.CloseoutRow). The
        -- billed quantity lives in invoice_line_items; these rows are never billed.
        CREATE TABLE IF NOT EXISTS blanket_closeout_rows (
            invoice_id TEXT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            kind TEXT NOT NULL CHECK (kind IN ('part', 'release')),
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            label TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL CHECK (quantity >= 0),
            still_open INTEGER NOT NULL DEFAULT 0 CHECK (still_open IN (0, 1)),
            price_each REAL,
            PRIMARY KEY (invoice_id, position)
        );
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
    record_schema_version(connection, "invoicing", 6)


def _ensure_unique_invoice_number_index(connection: sqlite3.Connection) -> None:
    if isinstance(connection, PostgreSQLConnection):
        indexes = connection.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=current_schema() AND tablename='invoices'"
        ).fetchall()
        has_index = any(row[0] == "invoices_invoice_number_unique_idx" for row in indexes)
    else:
        indexes = connection.execute("PRAGMA index_list(invoices)").fetchall()
        has_index = any(row["name"] == "invoices_invoice_number_unique_idx" for row in indexes)
    if has_index:
        return
    duplicate = connection.execute(
        """
        SELECT 1 FROM invoices
        WHERE TRIM(invoice_number) != ''
        GROUP BY LOWER(invoice_number)
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    if duplicate is not None:
        return
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS invoices_invoice_number_unique_idx
        ON invoices (LOWER(invoice_number))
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
    shipped: dict[str, int] = {}
    for line in invoice.line_items:
        if line.purchase_order_line_item_id:
            wanted[line.purchase_order_line_item_id] = (
                wanted.get(line.purchase_order_line_item_id, 0) + line.quantity_invoiced
            )
            shipped[line.purchase_order_line_item_id] = (
                shipped.get(line.purchase_order_line_item_id, 0) + line.quantity_shipped
            )
    previous = {row[0]: (row[1], row[2]) for row in connection.execute(
        """SELECT purchase_order_line_item_id, SUM(quantity_invoiced), SUM(quantity_shipped)
           FROM invoice_line_items WHERE invoice_id=? GROUP BY purchase_order_line_item_id""", (invoice_id,),
    )}
    for line_id in (wanted.keys() | previous.keys()) & cancellation_states(connection).keys():
        if (wanted.get(line_id, 0), shipped.get(line_id, 0)) != previous.get(line_id, (0, 0)):
            raise ValueError("Cannot change shipped or billed quantities on a line on cancellation hold or cancelled.")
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


def _check_unique_number(connection: sqlite3.Connection, invoice_number: str, invoice_id: str) -> None:
    if not invoice_number:
        return
    duplicate = connection.execute(
        """
        SELECT id FROM invoices
        WHERE LOWER(invoice_number) = LOWER(?) AND id != ?
        LIMIT 1
        """,
        (invoice_number, invoice_id),
    ).fetchone()
    if duplicate is not None:
        raise ValueError(f"Invoice # {invoice_number} is already in use.")


def _write_invoice_rows(
    connection: sqlite3.Connection, entity_id: str, invoice: Invoice, line_item_ids: list[str],
    created_at: str, now: str,
) -> None:
    """Upsert the invoice header and replace its lines (``paid_date`` is never written here)."""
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


@contextmanager
def _saving_invoice(invoice_number: str) -> Iterator[None]:
    """Turn database failures during an invoice save into the errors the screens show."""
    try:
        yield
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


def _is_closeout(connection: sqlite3.Connection, invoice_id: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM blanket_closeout_rows WHERE invoice_id = ? LIMIT 1", (invoice_id,)
    ).fetchone() is not None


def _closeout_number(connection: sqlite3.Connection, purchase_order_id: str) -> str | None:
    row = connection.execute(
        """SELECT i.invoice_number FROM invoices i
           WHERE i.purchase_order_id = ?
             AND EXISTS (SELECT 1 FROM blanket_closeout_rows r WHERE r.invoice_id = i.id)
           LIMIT 1""",
        (purchase_order_id,),
    ).fetchone()
    return None if row is None else row["invoice_number"]


def _line_signature(lines) -> list[tuple]:
    return sorted(
        (line[0] or "", line[1].strip().casefold(), line[2].strip().casefold(), int(line[3]), int(line[4]),
         round(float(line[5]), 6), round(float(line[6]), 2))
        for line in lines
    )


def _require_unchanged_closeout(connection: sqlite3.Connection, invoice: Invoice, invoice_id: str) -> None:
    """A closeout's billed lines and blanket PO are fixed; only header details may change."""
    stored = connection.execute(
        "SELECT purchase_order_id FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    stored_lines = connection.execute(
        """SELECT purchase_order_line_item_id, part_number, revision, quantity_invoiced,
                  quantity_shipped, price_each, extended_price
           FROM invoice_line_items WHERE invoice_id = ?""",
        (invoice_id,),
    ).fetchall()
    wanted = [
        (line.purchase_order_line_item_id, line.part_number, line.revision, line.quantity_invoiced,
         line.quantity_shipped, line.price_each, line.extended_price)
        for line in invoice.line_items
    ]
    if (stored is not None and (stored["purchase_order_id"] or "") != invoice.purchase_order_id) or (
        _line_signature(stored_lines) != _line_signature(wanted)
    ):
        raise ValueError(
            "A blanket closeout invoice's lines and PO can't be changed. Only the invoice details "
            "(date, terms, attn) can be edited; no invoice was saved."
        )


class StalePaymentError(ValueError):
    """The invoice's payment changed after the user opened it."""


class MissingInvoiceError(DatabaseError):
    """The invoice to mark paid is not saved in this database."""


class PaymentConflictError(DatabaseError):
    """A selected invoice was deleted or its payment changed while the payment dialog was open."""


class PaidInvoiceError(ValueError):
    """Saving would change an invoice that is marked paid; retry with ``allow_paid=True`` once
    the user has confirmed the correction."""

    def __init__(self, invoice_number: str, paid_date: str) -> None:
        self.invoice_number = invoice_number
        self.paid_date = paid_date
        super().__init__(f"Invoice {invoice_number} was marked paid on {paid_date}.")


class InvoiceStore:
    @staticmethod
    def deletion_references(invoice_id: str) -> tuple[list[str], str, bool]:
        from .deletion import references

        return references(invoice_id)

    @staticmethod
    def delete_invoice(
        invoice_id: str,
        expected_updated_at: str,
        *,
        confirmed_unissued_and_unshipped: bool,
    ) -> Path:
        from .deletion import delete_invoice

        return delete_invoice(
            invoice_id,
            expected_updated_at,
            confirmed_unissued_and_unshipped=confirmed_unissued_and_unshipped,
        )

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
                ORDER BY LOWER(i.invoice_number), i.updated_at DESC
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
            return InvoiceStore._from_row(connection, record) if record is not None else None

    @staticmethod
    def _from_row(connection: Connection, record: sqlite3.Row | HybridRow) -> Invoice:
        line_item_rows = connection.execute(
            """
            SELECT id, purchase_order_line_item_id, part_number, revision,
                   quantity_invoiced, quantity_shipped, price_each, extended_price
            FROM invoice_line_items WHERE invoice_id = ? ORDER BY position
            """,
            (record["id"],),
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
    def save(
        invoice: Invoice, as_new: bool = False, *, allow_paid: bool = False, baseline: Invoice | None = None,
    ) -> str:
        """Insert or update ``invoice``. A paid invoice is only changed with ``allow_paid=True``
        (an explicit, confirmed correction); its paid date and payment record are kept.

        A saved blanket closeout (see :meth:`save_blanket_closeout`) can be saved again with new
        header details, but its lines and PO are fixed."""
        if baseline is not None and (as_new or baseline.entity_id != invoice.entity_id):
            raise ValueError("The original invoice ID does not match.")
        entity_id = str(uuid4()) if as_new else invoice.entity_id
        line_item_ids = [
            str(uuid4()) if as_new else line_item.entity_id for line_item in invoice.line_items
        ]
        now = datetime.now(timezone.utc).isoformat()
        invoice_number = invoice.invoice_number.strip()
        _validate_invoice(invoice)
        with _saving_invoice(invoice_number), open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            # Hold the write lock from the quantity check to the write, so two PCs can't both
            # pass the check and over-invoice a line between them.
            begin_write(connection)
            previous = connection.execute("SELECT * FROM invoices WHERE id = ?", (entity_id,)).fetchone()
            if baseline is not None and (previous is None or InvoiceStore._from_row(connection, previous) != baseline):
                raise StaleRecordError("This invoice changed or was deleted. Reopen it before saving.")
            closeout = _is_closeout(connection, entity_id)
            parent = connection.execute(
                "SELECT order_type FROM purchase_orders WHERE id=?", (invoice.purchase_order_id,)
            ).fetchone()
            if closeout:
                _require_unchanged_closeout(connection, invoice, entity_id)
            elif parent is not None and parent["order_type"] == "Blanket":
                raise ValueError("Invoice a linked Release, not the Blanket commitment.")
            _check_po_line_quantities(connection, invoice, entity_id)
            _check_unique_number(connection, invoice_number, entity_id)
            if previous is not None and (previous["paid_date"] or "").strip() and not allow_paid:
                raise PaidInvoiceError(previous["invoice_number"], previous["paid_date"].strip())
            created_at = previous["created_at"] if previous else now
            _write_invoice_rows(connection, entity_id, invoice, line_item_ids, created_at, now)
        invoice.entity_id = entity_id
        if as_new:
            invoice.paid_date = ""
            invoice.payment_method = ""
            invoice.payment_document = ""
            for line_item, line_item_id in zip(invoice.line_items, line_item_ids):
                line_item.entity_id = line_item_id
        return entity_id

    @staticmethod
    def save_blanket_closeout(
        invoice: Invoice, rows: Sequence[CloseoutRow], *, jobs: list[CloseoutJobPlan] | None = None,
        validate_source: Callable[[Connection], None] | None = None,
    ) -> str:
        """Save a closeout invoice, its printed history and reviewed job trees atomically.

        ``invoice.purchase_order_id`` is the blanket PO, and its lines bill what is still unreleased
        on that PO's balance lines. A blanket PO can be closed out only once. A closeout with
        nothing left to bill has no lines and is recorded as paid on its invoice date, because
        nothing is owed. Inspection files are prepared by the host after the transaction commits.
        """
        if not any(row.kind == CLOSEOUT_PART for row in rows):
            raise ValueError("A blanket closeout needs at least one blanket part.")
        _validate_invoice(invoice)
        invoice_date = invoice.date.strip()
        try:
            date.fromisoformat(invoice_date)
        except ValueError as error:
            raise ValueError("Invoice date must use YYYY-MM-DD format.") from error
        entity_id = str(uuid4())
        line_item_ids = [str(uuid4()) for _line in invoice.line_items]
        now = datetime.now(timezone.utc).isoformat()
        invoice_number = invoice.invoice_number.strip()
        paid_date = "" if invoice.line_items else invoice_date
        with _saving_invoice(invoice_number), open_connection() as connection:
            ensure_schema(connection)
            if jobs:
                ensure_job_schema(connection)
            connection.commit()
            begin_write(connection)
            if validate_source is not None:
                validate_source(connection)
            parent = connection.execute(
                "SELECT order_type FROM purchase_orders WHERE id=?", (invoice.purchase_order_id,)
            ).fetchone()
            if parent is None:
                raise ValueError("The blanket PO no longer exists. Refresh the Blankets tab.")
            if parent["order_type"] == "Release":
                raise ValueError("Close the blanket PO, not one of its releases.")
            existing = _closeout_number(connection, invoice.purchase_order_id)
            if existing is not None:
                raise ValueError(f"This blanket PO was already closed out on invoice {existing}.")
            if jobs is not None:
                expected: dict[str, int] = {}
                for line in invoice.line_items:
                    key = line.purchase_order_line_item_id
                    expected[key] = expected.get(key, 0) + line.quantity_invoiced
                planned = {
                    plan.tree.job.purchase_order_line_item_id: plan.tree.job.quantity for plan in jobs
                    if plan.tree.job.purchase_order_id == invoice.purchase_order_id
                }
                if planned != expected or len(planned) != len(jobs):
                    raise ValueError("Closeout jobs must match the invoice's blanket lines and quantities.")
                validate_closeout_jobs(connection, jobs)
            po_line_ids = {
                row["id"] for row in connection.execute(
                    "SELECT id FROM purchase_order_line_items WHERE purchase_order_id = ?",
                    (invoice.purchase_order_id,),
                )
            }
            if any(line.purchase_order_line_item_id not in po_line_ids for line in invoice.line_items):
                raise ValueError("The blanket PO's lines changed. Refresh the Blankets tab and try again.")
            _check_po_line_quantities(connection, invoice, entity_id)
            _check_unique_number(connection, invoice_number, entity_id)
            _write_invoice_rows(connection, entity_id, invoice, line_item_ids, now, now)
            if paid_date:
                connection.execute("UPDATE invoices SET paid_date = ? WHERE id = ?", (paid_date, entity_id))
            connection.executemany(
                """INSERT INTO blanket_closeout_rows
                   (invoice_id, position, kind, part_number, revision, label, quantity, still_open, price_each)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (entity_id, position, row.kind, row.part_number, row.revision, row.label,
                     row.quantity, int(row.still_open), row.price_each)
                    for position, row in enumerate(rows)
                ],
            )
            if jobs:
                save_closeout_jobs(connection, jobs)
        invoice.entity_id = entity_id
        invoice.paid_date = paid_date
        invoice.payment_method = ""
        invoice.payment_document = ""
        for line_item, line_item_id in zip(invoice.line_items, line_item_ids):
            line_item.entity_id = line_item_id
        return entity_id

    @staticmethod
    def closeout_rows(invoice_id: str) -> list[CloseoutRow]:
        """The printed blanket history of a closeout invoice; empty for an ordinary invoice."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """SELECT kind, part_number, revision, label, quantity, still_open, price_each
                   FROM blanket_closeout_rows WHERE invoice_id = ? ORDER BY position""",
                (invoice_id,),
            ).fetchall()
        return [
            CloseoutRow(
                kind=row["kind"], part_number=row["part_number"], revision=row["revision"],
                quantity=int(row["quantity"]), label=row["label"], still_open=bool(row["still_open"]),
                price_each=None if row["price_each"] is None else float(row["price_each"]),
            )
            for row in rows
        ]

    @staticmethod
    def closeout_invoices() -> dict[str, tuple[str, str]]:
        """``{blanket PO id: (invoice id, invoice #)}`` for every blanket that was closed out."""
        with open_connection() as connection:
            ensure_schema(connection)
            return {
                row["purchase_order_id"]: (row["id"], row["invoice_number"])
                for row in connection.execute(
                    """SELECT DISTINCT i.id, i.invoice_number, i.purchase_order_id
                       FROM invoices i JOIN blanket_closeout_rows r ON r.invoice_id = i.id
                       WHERE i.purchase_order_id IS NOT NULL"""
                )
            }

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
            raise MissingInvoiceError("Save this invoice before marking it paid.")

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
                connection.commit()
                begin_write(connection)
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
                        raise PaymentConflictError(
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
        return InvoiceStore.quantities_invoiced_for_lines(
            [purchase_order_line_item_id], exclude_invoice_id,
        )[purchase_order_line_item_id]

    @staticmethod
    def quantities_invoiced_for_lines(line_ids: list[str], exclude_invoice_id: str = "") -> dict[str, int]:
        totals = dict.fromkeys(line_ids, 0)
        keys = list(totals)
        with open_connection() as connection:
            ensure_schema(connection)
            for offset in range(0, len(keys), 900):
                chunk = keys[offset:offset + 900]
                placeholders = ",".join("?" for _ in chunk)
                query = (
                    "SELECT l.purchase_order_line_item_id, SUM(l.quantity_invoiced) AS total "
                    "FROM invoice_line_items l JOIN invoices i ON i.id = l.invoice_id "
                    f"WHERE l.purchase_order_line_item_id IN ({placeholders})"
                )
                if exclude_invoice_id:
                    query += " AND i.id != ?"
                    chunk.append(exclude_invoice_id)
                for row in connection.execute(query + " GROUP BY l.purchase_order_line_item_id", chunk):
                    totals[row["purchase_order_line_item_id"]] = int(row["total"])
        return totals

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
