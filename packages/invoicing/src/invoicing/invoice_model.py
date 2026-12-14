"""Data model for an Invoice: one record printed as three views - Invoice, Packing Slip, and
Signature Page - over the same line items (see ADR 0003 and this module's README).

An Invoice always traces back to one Purchase Order (``purchase_order_id``), but a PO's lines can
be split across more than one Invoice for partial shipments - each line here remembers which PO
line it came from (``purchase_order_line_item_id``) and how much of that line's quantity this
invoice covers, so :func:`invoicing.persistence.InvoiceStore.quantity_invoiced_for_line` can add
up prior invoices and tell the UI how much of a PO line is still unshipped.

Initial pricing is a snapshot of the PO line's optional unit price, else an existing Quote line's ``price_each``,
or, for a quantity that was never quoted, a price computed from a Quote/Part Build cost basis and
a markup % (see the ``pricing`` module docstring), frozen the same "numbers only" way PO Builder/Quote
Builder/Job Traveler already freeze their own lines.
An explicit invoice-line override can replace that snapshot without changing its source.

A **blanket closeout invoice** finishes a blanket order without a made-up release. Its invoice
lines bill whatever is still unreleased on the blanket, and a frozen list of
:class:`CloseoutRow` records the blanket's history for the printout: one ``part`` row per blanket part
(the blanket quantity) followed by that part's ``release`` rows.
"""

from __future__ import annotations

import re
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from uuid import uuid4

DEFAULT_TERMS = "NET30"

_SAME_DAY_TERMS = ("due on receipt", "upon receipt", "on receipt", "receipt", "cod", "c.o.d.", "cash", "prepaid")


def default_invoice_date(today: date | None = None) -> str:
    """Return today's date (or ``today`` if given) as an ISO ``YYYY-MM-DD`` string."""
    return (today or date.today()).isoformat()


def fallback_customer_code(customer_name: str) -> str:
    """A short code derived from a customer name, used for invoice numbering when no Customer
    Registry record (and therefore no ``customer_code``) exists for this customer yet."""
    letters = re.sub(r"[^A-Za-z]", "", customer_name).upper()
    return letters[:3] if letters else "INV"


def invoice_due_date(invoice_date: str, terms: str) -> str | None:
    """Invoice due date as ``YYYY-MM-DD``: ``invoice_date`` plus the day count in ``terms``.

    ``"NET30"``/``"Net 30"``/``"net30"`` add 30 days; "Due on Receipt"/"COD"-style terms are due
    the same day. Returns ``None`` if the date is invalid or the terms carry no day count.
    """
    try:
        start = date.fromisoformat(invoice_date.strip())
    except (AttributeError, ValueError):
        return None
    normalized = (terms or "").strip().casefold()
    match = re.search(r"net\s*(\d+)", normalized)
    if match is None:
        match = re.fullmatch(r"\d+", normalized)
    if match:
        return (start + timedelta(days=int(match.group(1) if match.lastindex else match.group()))).isoformat()
    if normalized in _SAME_DAY_TERMS:
        return start.isoformat()
    return None


def aging_bucket(due_date: str | None, as_of: date) -> str:
    """Receivables aging bucket for an unpaid invoice due on ``due_date``, as of ``as_of``."""
    if due_date is None:
        return "Due Date Unknown"
    days = (as_of - date.fromisoformat(due_date)).days
    if days <= 0:
        return "Not Due"
    if days <= 30:
        return "1-30 Days"
    if days <= 60:
        return "31-60 Days"
    if days <= 90:
        return "61-90 Days"
    return "90+ Days"


@dataclass
class InvoiceLineItem:
    """One frozen row: a specific PO line's part, shipped at some quantity and price."""

    purchase_order_line_item_id: str = ""
    part_number: str = ""
    revision: str = ""
    quantity_invoiced: int = 1
    quantity_shipped: int = 0
    price_each: float = 0.0
    extended_price: float = 0.0
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        if self.quantity_shipped <= 0:
            self.quantity_shipped = self.quantity_invoiced

    def set_price_each(self, price_each: float) -> None:
        """Override this invoice's price only and recalculate its extended amount."""
        if not math.isfinite(price_each) or price_each <= 0:
            raise ValueError("Price Each must be a finite number greater than zero.")
        extended_price = round(self.quantity_invoiced * price_each, 2)
        if not math.isfinite(extended_price):
            raise ValueError("The extended price is too large.")
        self.price_each = price_each
        self.extended_price = extended_price


CLOSEOUT_PART = "part"
CLOSEOUT_RELEASE = "release"


@dataclass(frozen=True)
class CloseoutRow:
    """One printed history row on a blanket closeout invoice (never billed by itself).

    ``part`` rows carry the blanket quantity and the blanket's unit price; ``release`` rows carry
    a release label such as ``R01`` and its quantity, with ``still_open`` for a release that has
    not been invoiced in full yet (it is invoiced on its own, not on the closeout).
    """

    kind: str
    part_number: str
    revision: str
    quantity: int
    label: str = ""
    still_open: bool = False
    price_each: float | None = None

    def __post_init__(self) -> None:
        if self.kind not in (CLOSEOUT_PART, CLOSEOUT_RELEASE):
            raise ValueError(f"Unknown closeout row kind: {self.kind!r}.")
        if self.quantity < 0:
            raise ValueError("A closeout row quantity can't be negative.")


@dataclass
class Invoice:
    invoice_number: str = ""
    date: str = field(default_factory=default_invoice_date)
    purchase_order_id: str = ""
    customer: str = ""
    customer_po_number: str = ""
    terms: str = DEFAULT_TERMS
    # "Name, Title" printed as "Attn:" under Bill To; copied from the customer's contacts when
    # the PO is picked, then kept with the invoice so later contact changes don't rewrite it.
    attn: str = ""
    # Set only via the payment APIs (Mark Paid), never by an ordinary save, so a
    # stale open copy of this invoice can't wipe out a payment recorded elsewhere.
    paid_date: str = ""
    payment_method: str = ""
    payment_document: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    line_items: list[InvoiceLineItem] = field(default_factory=list)

    @property
    def total(self) -> float:
        return sum(line.extended_price for line in self.line_items)

    @property
    def due_date(self) -> str | None:
        return invoice_due_date(self.date, self.terms)

    def add_line_item(
        self,
        purchase_order_line_item_id: str,
        part_number: str,
        revision: str,
        quantity_invoiced: int,
        price_each: float,
        quantity_shipped: int | None = None,
    ) -> InvoiceLineItem:
        """Freeze an :class:`InvoiceLineItem` and append it to :attr:`line_items`."""
        line_item = InvoiceLineItem(
            purchase_order_line_item_id=purchase_order_line_item_id,
            part_number=part_number,
            revision=revision,
            quantity_invoiced=quantity_invoiced,
            quantity_shipped=quantity_shipped if quantity_shipped is not None else quantity_invoiced,
            price_each=price_each,
            extended_price=round(quantity_invoiced * price_each, 2),
        )
        self.line_items.append(line_item)
        return line_item
