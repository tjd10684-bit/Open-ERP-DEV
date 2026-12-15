"""Invoice payment status: whether each invoice is paid, and how overdue the unpaid ones are.

Plain rules with no screens, so the desktop app, the Open ERP API and Edgar all get the same
answer. Amounts are ``Decimal`` sums of the saved line extensions.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from po_builder.po_model import order_display_number
from qms_common.customer_links import current_customer_names
from qms_common.database import open_connection
from qms_common.database_adapter import PostgreSQLConnection

from .invoice_model import aging_bucket, invoice_due_date
from .persistence import ensure_schema

CENT = Decimal("0.01")


@dataclass(frozen=True)
class InvoiceStatus:
    entity_id: str
    invoice_number: str
    customer: str
    po_number: str
    invoice_date: str
    terms: str
    due_date: str | None
    total: Decimal
    paid_date: str
    as_of: str

    @property
    def paid(self) -> bool:
        return bool(self.paid_date) and self.paid_date <= self.as_of

    @property
    def outstanding(self) -> bool:
        """Issued by ``as_of`` and not paid by then (the Finance receivables rule)."""
        return self.invoice_date <= self.as_of and not self.paid

    @property
    def aging(self) -> str:
        return "Paid" if self.paid else aging_bucket(self.due_date, date.fromisoformat(self.as_of))

    @property
    def days_overdue(self) -> int:
        if self.paid or self.due_date is None:
            return 0
        return max(0, (date.fromisoformat(self.as_of) - date.fromisoformat(self.due_date)).days)


def invoice_statuses(
    as_of: date | None = None, *, number: str = "", open_only: bool = False,
    connection: sqlite3.Connection | None = None,
) -> list[InvoiceStatus]:
    """Every saved invoice's status as of ``as_of`` (default today), oldest first.

    ``number`` limits the result to that invoice number (ignoring case and surrounding spaces);
    ``open_only`` keeps only invoices still outstanding on ``as_of``.
    """
    as_of_text = (as_of or date.today()).isoformat()
    if connection is None:
        with open_connection() as owned:
            return invoice_statuses(as_of, number=number, open_only=open_only, connection=owned)
    ensure_schema(connection)
    extensions = (
        "string_agg(CAST(l.extended_price AS TEXT), '|')" if isinstance(connection, PostgreSQLConnection)
        else "GROUP_CONCAT(l.extended_price, '|')"
    )
    query = f"""
        SELECT i.id, i.invoice_number, i.customer, i.customer_id, i.customer_po_number, i.date,
               i.terms, i.paid_date, p.order_type, p.release_number,
               parent.po_number AS blanket_po_number,
               (SELECT {extensions} FROM invoice_line_items l
                WHERE l.invoice_id = i.id) AS extensions
        FROM invoices i
        LEFT JOIN purchase_orders p ON p.id = i.purchase_order_id
        LEFT JOIN purchase_orders parent ON parent.id = p.blanket_order_id
    """
    params: tuple[str, ...] = ()
    if number.strip():
        query += " WHERE LOWER(i.invoice_number) = LOWER(?)"
        params = (number.strip(),)
    rows = connection.execute(query + " ORDER BY i.date, LOWER(i.invoice_number)", params).fetchall()
    names = current_customer_names(connection)
    statuses = []
    for row in rows:
        extensions = (row["extensions"] or "").split("|") if row["extensions"] else []
        status = InvoiceStatus(
            entity_id=row["id"],
            invoice_number=row["invoice_number"],
            customer=names.get(row["customer_id"] or "", row["customer"]),
            po_number=order_display_number(
                row["blanket_po_number"] or row["customer_po_number"],
                row["order_type"] or "Standard", row["release_number"] or 0,
            ),
            invoice_date=row["date"],
            terms=row["terms"],
            due_date=invoice_due_date(row["date"], row["terms"]),
            total=sum((Decimal(value).quantize(CENT) for value in extensions), Decimal("0.00")),
            paid_date=row["paid_date"] or "",
            as_of=as_of_text,
        )
        if not open_only or status.outstanding:
            statuses.append(status)
    return statuses
