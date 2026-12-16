"""Blanket closeout: finish a blanket PO with one closeout invoice instead of a made-up release.

The closeout bills whatever is still unreleased on the blanket, at the blanket PO line price, as
shipped. It also freezes the blanket's history for the printout: each part's blanket quantity and
every release cut from it, with releases that are still open marked as invoiced separately.
Open releases are not billed here; they are invoiced on their own as usual.

A blanket PO is closed out once, as a whole: one invoice with a group per blanket part. When
nothing is left to bill, the closeout is a $0 invoice that is already paid, so the blanket's
balance lines can still be closed. Billed balance lines also get normal job/traveler trees in
the invoice transaction; their inspection files and attached documents use the same PO-line IDs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from invoicing.invoice_model import (
    CLOSEOUT_PART,
    CLOSEOUT_RELEASE,
    DEFAULT_TERMS,
    CloseoutRow,
    Invoice,
    fallback_customer_code,
)
from invoicing.persistence import InvoiceStore
from job_traveler.po_review import CloseoutJobPlan, prepare_closeout_jobs
from qms_common.database import Connection, StaleRecordError, open_connection

from .persistence import ScheduleStore, ensure_schema
from .schedule_model import BlanketLine, ScheduleRow, blanket_lines


@dataclass(frozen=True)
class CloseoutPart:
    """One blanket part as it will appear on the closeout (for the preview)."""

    part_number: str
    revision: str
    blanket_quantity: int
    released: int
    billed: int
    price_each: float | None
    open_releases: tuple[str, ...] = ()

    @property
    def amount(self) -> float:
        return round(self.billed * (self.price_each or 0.0), 2)


@dataclass
class BlanketCloseoutPlan:
    """An unsaved closeout invoice plus its printed blanket history."""

    purchase_order_id: str
    display_number: str
    invoice: Invoice
    rows: list[CloseoutRow]
    parts: list[CloseoutPart] = field(default_factory=list)
    customer_code: str = ""
    jobs: list[CloseoutJobPlan] = field(default_factory=list)
    reviewed_version: str = ""

    @property
    def total(self) -> float:
        return round(self.invoice.total, 2)

    @property
    def open_release_count(self) -> int:
        return sum(len(part.open_releases) for part in self.parts)


def release_label(row: ScheduleRow) -> str:
    """``R04`` for a numbered release; a legacy blanket's release is another line on its PO."""
    return f"R{row.release_number:02d}" if row.release_number else f"Line {row.line_number}"


def load_blanket_po(purchase_order_id: str, *, connection: Connection | None = None) -> list[BlanketLine]:
    """Every blanket part on one PO, reloaded so the closeout never uses stale numbers."""
    blankets = [
        blanket for blanket in blanket_lines(ScheduleStore.load_rows(include_closed=True, connection=connection))
        if blanket.purchase_order_id == purchase_order_id
    ]
    if not blankets:
        raise ValueError("This blanket no longer exists. Refresh the Blankets tab.")
    return blankets


def _price_for(blanket: BlanketLine) -> float | None:
    """The fixed blanket PO line price (never a quote or a later invoice override)."""
    for row in sorted(blanket.balance_lines, key=lambda line: (line.closed, line.line_number)):
        if row.po_unit_price is not None and row.po_unit_price > 0:
            return float(row.po_unit_price)
    return None


def plan_closeout(
    blankets: list[BlanketLine], customer: Customer | None = None, *, today: date | None = None,
) -> BlanketCloseoutPlan:
    """Build the closeout invoice for one blanket PO from its blanket parts."""
    if not blankets:
        raise ValueError("Select a blanket to close.")
    if len({blanket.purchase_order_id for blanket in blankets}) != 1:
        raise ValueError("A closeout covers one blanket PO.")
    if any(blanket.closed_out for blanket in blankets):
        raise ValueError("This blanket PO was already closed out.")
    first = blankets[0]
    today = today or date.today()
    invoice = Invoice(
        date=today.isoformat(),
        purchase_order_id=first.purchase_order_id,
        customer=first.customer,
        customer_po_number=first.po_number,
        terms=(customer.default_terms if customer and customer.default_terms else DEFAULT_TERMS),
        attn=customer.attn_text() if customer else "",
    )
    rows: list[CloseoutRow] = []
    parts: list[CloseoutPart] = []
    ordered = sorted(blankets, key=lambda item: (item.part_number.casefold(), item.revision.casefold()))
    for blanket in ordered:
        remaining = blanket.remaining
        price = _price_for(blanket)
        if remaining and price is None:
            raise ValueError(
                f"{blanket.part_number} Rev {blanket.revision or '-'} has no price on blanket PO "
                f"{blanket.display_number}. Set the price on the blanket PO in PO Builder first."
            )
        left = remaining
        for row in sorted(blanket.balance_lines, key=lambda line: line.line_number):
            if not left:
                break
            if row.closed:
                continue
            take = min(max(row.quantity - row.quantity_invoiced, 0), left)
            if take:
                line_price = float(row.po_unit_price) if row.po_unit_price and row.po_unit_price > 0 else price
                invoice.add_line_item(row.line_id, blanket.part_number, blanket.revision, take, line_price)
                left -= take
        if left:
            raise ValueError(
                f"{blanket.part_number} Rev {blanket.revision or '-'}: the blanket's open balance lines can't "
                "cover the remaining quantity. Refresh the Blankets tab and check the blanket PO."
            )
        rows.append(CloseoutRow(
            CLOSEOUT_PART, blanket.part_number, blanket.revision, blanket.blanket_quantity, price_each=price,
        ))
        open_labels = []
        for release in sorted(blanket.release_lines, key=lambda line: (line.release_number, line.line_number)):
            still_open = not release.closed and release.quantity_invoiced < release.quantity
            label = release_label(release)
            rows.append(CloseoutRow(
                CLOSEOUT_RELEASE, blanket.part_number, blanket.revision, release.quantity,
                label=label, still_open=still_open,
            ))
            if still_open:
                open_labels.append(label)
        parts.append(CloseoutPart(
            blanket.part_number, blanket.revision, blanket.blanket_quantity, blanket.released, remaining, price,
            tuple(open_labels),
        ))
    customer_code = (
        customer.customer_code if customer and customer.customer_code else fallback_customer_code(first.customer)
    )
    return BlanketCloseoutPlan(first.purchase_order_id, first.display_number, invoice, rows, parts, customer_code)


def _blanket_version(connection: Connection, po_id: str) -> str:
    """Cover every balance and release, including those that generate no closeout job."""
    rows = connection.execute(
        """SELECT p.id, p.updated_at, p.order_type, p.blanket_order_id, p.release_number, p.customer,
                  p.customer_id, p.po_number, p.date_received, l.id, l.position, l.part_number, l.revision,
                  l.quantity, l.unit_price, l.part_build_id, l.due_date, n.manual_status, c.closed_at, a.action,
                  i.id, i.updated_at, il.id, il.quantity_invoiced, il.price_each
           FROM purchase_orders p
           LEFT JOIN purchase_order_line_items l ON l.purchase_order_id=p.id
           LEFT JOIN master_schedule_line_notes n ON n.purchase_order_line_item_id=l.id
           LEFT JOIN purchase_order_line_closures c ON c.purchase_order_line_item_id=l.id
           LEFT JOIN purchase_order_actions a ON a.line_id=l.id AND a.purchase_order_id=p.id
           LEFT JOIN invoice_line_items il ON il.purchase_order_line_item_id=l.id
           LEFT JOIN invoices i ON i.id=il.invoice_id
           WHERE p.id=? OR p.blanket_order_id=?
           ORDER BY p.id, l.id, il.id, a.id""", (po_id, po_id),
    )
    return sha256(repr(tuple(tuple(row) for row in rows)).encode()).hexdigest()


def build_closeout_plan(purchase_order_id: str, *, today: date | None = None) -> BlanketCloseoutPlan:
    """Reload the blanket PO and its customer, then plan its closeout."""
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        connection.execute("BEGIN")
        version = _blanket_version(connection, purchase_order_id)
        blankets = load_blanket_po(purchase_order_id, connection=connection)
    try:
        customer = CustomerStore.for_record("purchase_orders", purchase_order_id, blankets[0].customer)
    except (RuntimeError, OSError):
        customer = None
    plan = plan_closeout(blankets, customer, today=today)
    plan.reviewed_version = version
    quantities: dict[str, int] = {}
    for line in plan.invoice.line_items:
        key = line.purchase_order_line_item_id
        quantities[key] = quantities.get(key, 0) + line.quantity_invoiced
    plan.jobs = prepare_closeout_jobs(purchase_order_id, quantities)
    return plan


def save_closeout(plan: BlanketCloseoutPlan) -> str:
    """Number and save the closeout invoice and its jobs; returns the invoice id."""
    def validate_source(connection: Connection) -> None:
        if _blanket_version(connection, plan.purchase_order_id) != plan.reviewed_version:
            raise StaleRecordError("The blanket, releases or invoices changed since preview. Refresh and close out again.")

    invoice_date = date.fromisoformat(plan.invoice.date)
    attempt = 0
    while True:
        plan.invoice.invoice_number = InvoiceStore.next_invoice_number(plan.customer_code, invoice_date)
        try:
            return InvoiceStore.save_blanket_closeout(
                plan.invoice, plan.rows, jobs=plan.jobs, validate_source=validate_source,
            )
        except ValueError as error:
            attempt += 1
            # Another PC took the same number between numbering and saving.
            if attempt < 2 and "already in use" in str(error):
                continue
            raise
