"""Data model for a customer purchase order: the customer/PO header and a list of
part/quantity/due-date lines built on top of a Part Builder :class:`~part_builder.part_model.PartBuild`.

PO Builder is the front door for new work entering the shop - it records that a PO came in and
captures what was ordered, with an optional quoted or estimated unit price.

Each line is frozen (numbers-only) once added, the same way Quote Builder's quote lines are: a
single part can appear on a PO more than once at different quantities and due dates (e.g. the
same part ordered at Qty 4 due next week and Qty 8 due a month later), and a line's Part #/
Revision/Quantity/Due Date never change afterward just because the source part build changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import math
import re
from uuid import uuid4

ORDER_TYPES = ("Standard", "Blanket", "Release")


def optional_unit_price(value: str | float | None) -> float | None:
    """Keep an omitted price distinct from a finite, nonnegative selling price."""
    if value is None or isinstance(value, str) and not value.strip():
        return None
    try:
        price = float(value)
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError("Unit Price must be a finite number zero or greater, or left blank.") from error
    if not math.isfinite(price) or price < 0:
        raise ValueError("Unit Price must be a finite number zero or greater, or left blank.")
    return price


def default_date_received(today: date | None = None) -> str:
    """Return today's date (or ``today`` if given) as an ISO ``YYYY-MM-DD`` string."""
    return (today or date.today()).isoformat()


@dataclass
class PurchaseOrderLineItem:
    """One frozen row on a PO: a specific part/quantity/due-date combination."""

    part_number: str = ""
    revision: str = ""
    quantity: int = 1
    due_date: str = ""
    part_build_id: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    unit_price: float | None = None


@dataclass
class PurchaseOrder:
    po_number: str = ""
    customer: str = ""
    date_received: str = field(default_factory=default_date_received)
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    line_items: list[PurchaseOrderLineItem] = field(default_factory=list)
    order_type: str = "Standard"
    blanket_order_id: str = ""
    release_number: int = 0
    blanket_po_number: str = ""

    @property
    def display_number(self) -> str:
        number = (self.blanket_po_number or self.po_number) if self.order_type == "Release" else self.po_number
        return order_display_number(number, self.order_type, self.release_number)

    def add_line_item(
        self,
        part_number: str,
        revision: str,
        quantity: int,
        due_date: str,
        part_build_id: str = "",
        unit_price: float | None = None,
    ) -> PurchaseOrderLineItem:
        """Freeze a :class:`PurchaseOrderLineItem` and append it to :attr:`line_items`."""
        line_item = PurchaseOrderLineItem(
            part_number=part_number,
            revision=revision,
            quantity=quantity,
            due_date=due_date,
            part_build_id=part_build_id,
            unit_price=optional_unit_price(unit_price),
        )
        self.line_items.append(line_item)
        return line_item


def release_reference(po_number: str, release_number: int) -> str:
    """``PO-Rnn`` for a numbered release, without doubling a suffix that was typed into the PO
    number (``78051-R04`` stays ``78051-R04``, not ``78051-R04-R04``). Spacing, case and
    unpadded variants (``78051 - r4``) are tidied to the standard ``-R04`` form."""
    suffix = re.compile(rf"\s*-\s*R0*{release_number}\s*$", re.IGNORECASE)
    return f"{suffix.sub('', po_number.strip())}-R{release_number:02d}"


_TYPED_RELEASE_SUFFIX = re.compile(r"^(?P<base>.*?\S)\s*-\s*R\d+\s*$", re.IGNORECASE)


def without_typed_release_suffix(po_number: str) -> str | None:
    """The PO number minus a trailing ``-Rnn`` someone typed in (``78051-R04`` -> ``78051``),
    or None when it has none. Open ERP adds release references itself, so PO Builder uses this
    to offer the plain customer PO number when a release is saved."""
    match = _TYPED_RELEASE_SUFFIX.match(po_number.strip())
    return match["base"] if match else None


def order_display_number(po_number: str, order_type: str = "Standard", release_number: int = 0) -> str:
    if order_type == "Blanket":
        return f"{po_number} - Blanket"
    if order_type == "Release":
        return release_reference(po_number, release_number) if release_number else f"{po_number} - Release (unsaved)"
    return po_number
