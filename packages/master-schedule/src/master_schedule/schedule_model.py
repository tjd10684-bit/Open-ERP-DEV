"""Pure (Tk- and database-free) Master Schedule logic: PO lines and internal component jobs, with
status, money, and urgency derived from what the other modules already recorded.

Nothing here is typed in twice. PO Builder supplies the line (customer, part, qty, due date),
The shop board supplies production progress; Invoice Builder supplies separate billing/payment
status. PO Builder or Quote Builder supplies a price for lines not yet invoiced.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from invoicing.invoice_model import invoice_due_date
from po_builder.po_model import order_display_number

NEW = "NEW"
BLANKET = "BLANKET"
MAT_ORDER = "MAT ORDER"
IN_PROCESS = "IN PROCESS"
OUTSOURCE = "OUTSOURCE"
COMPLETE = "COMPLETE"
PARTIAL = "PARTIAL"
DELIVERED = "DELIVERED"
PAID = "PAID"
CLOSED = "CLOSED"
CANCELLATION_HOLD = "CANCELLATION HOLD"
CANCELLED = "CANCELLED"
INTERNAL = "INTERNAL"

# Production status follows the board. Only the legacy blanket-balance marker is manual.
# BLANKET marks a blanket order's open balance line (see ``blanket_lines``): parts the customer
# has committed to but not yet released, so its due date is the blanket's end, not a ship date.
MANUAL_STATUSES: tuple[str, ...] = (BLANKET,)
ALL_STATUSES: tuple[str, ...] = (
    NEW, BLANKET, IN_PROCESS, COMPLETE, DELIVERED, CLOSED, CANCELLATION_HOLD, CANCELLED,
)
_FINISHED = (DELIVERED, CLOSED)

DUE_SOON_DAYS = 5
# A line left this many days in the board's Paid view is closed automatically.
PAID_AUTO_CLOSE_DAYS = 60

TAG_LATE = "late"
TAG_SOON = "soon"
TAG_DONE = "done"
TAG_CLOSED = "closed"
TAG_BLANKET = "blanket"
TAG_STOCKED = "stocked"
TAG_INVOICE_SOON = "invoice_soon"

SCHEDULE_COLOR_ROLES = {
    "traveler_out_of_sync": "warning",
    TAG_LATE: "warning",
    TAG_INVOICE_SOON: "invoice_soon",
    TAG_SOON: "purchase_stock",
    TAG_DONE: "note",
    TAG_CLOSED: "disabled_fg",
    TAG_BLANKET: "charge",
}
SCHEDULE_TAG_PRIORITY = (
    "traveler_out_of_sync", TAG_LATE, TAG_INVOICE_SOON, TAG_SOON, TAG_BLANKET, "", TAG_DONE, TAG_CLOSED,
)

# Blankets ending within this many days are amber on the Blankets tab.
BLANKET_EXPIRING_DAYS = 30


def manual_status_choices(order_type: str, *, invoiced: bool) -> tuple[str, ...]:
    """Allowed overrides on an open PO line; an empty status restores board control."""
    if order_type == "Blanket":
        return ()
    if order_type == "Standard" and not invoiced:
        return ("", *MANUAL_STATUSES)
    return ("",)


def highest_priority_tag(tags: set[str]) -> str:
    return next((tag for tag in SCHEDULE_TAG_PRIORITY if tag in tags), "")


def _parse_date(text: str) -> date | None:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def _safe_invoice_due_date(invoice_date: str, terms: str) -> str | None:
    try:
        return invoice_due_date(invoice_date, terms)
    except OverflowError:
        return None
    except ValueError:
        start = _parse_date(invoice_date)
        if start is None:
            return None
        match = re.search(r"net\s*(\d+)", (terms or "").strip().casefold())
        if match is None:
            return None
        try:
            return (start + timedelta(days=int(match.group(1)))).isoformat()
        except (ValueError, OverflowError):
            return None


@dataclass
class InvoiceRef:
    """One invoice line billed against a schedule row (a PO line may be invoiced in parts)."""

    invoice_id: str
    invoice_number: str
    date: str
    terms: str
    paid_date: str
    quantity: int
    price_each: float

    @property
    def due_date(self) -> str | None:
        return _safe_invoice_due_date(self.date, self.terms)

    @property
    def amount(self) -> float:
        return self.quantity * self.price_each

    @property
    def is_paid(self) -> bool:
        return bool(self.paid_date)

    def is_past_due(self, today: date) -> bool:
        due = _parse_date(self.due_date or "")
        return not self.is_paid and due is not None and due < today

    def is_due_soon(self, today: date) -> bool:
        due = _parse_date(self.due_date or "")
        return not self.is_paid and due is not None and 0 <= (due - today).days <= DUE_SOON_DAYS


@dataclass
class ScheduleRow:
    line_id: str
    purchase_order_id: str
    po_number: str
    customer: str
    part_number: str
    revision: str
    quantity: int
    due_date: str
    has_job: bool = False
    manual_status: str = ""
    comment: str = ""
    closed: bool = False
    cancellation_state: str = ""
    quoted_price: float | None = None
    invoices: list[InvoiceRef] = field(default_factory=list)
    order_type: str = "Standard"
    blanket_order_id: str = ""
    blanket_po_number: str = ""
    released_quantity: int = 0
    traveler_out_of_sync: bool = False
    release_number: int = 0
    terms: str = ""
    po_unit_price: float | None = None
    board_location: str = ""
    board_has_steps: bool = False
    board_unfinished: bool = True
    line_number: int = 1
    is_component_job: bool = False
    job_id: str = ""
    parent_job_id: str = ""
    root_line_id: str = ""
    assembly_part_number: str = ""
    parent_part_number: str = ""
    part_build_id: str = ""
    job_status: str = ""
    component_count: int = 0
    components_ready: int = 0
    job_count: int = 0
    invoiced_quantity: int | None = None
    # The blanket PO this balance line belongs to has a blanket closeout invoice.
    blanket_closed_out: bool = False

    @property
    def readiness(self) -> str:
        return f"{self.components_ready} of {self.component_count} ready" if self.component_count else ""

    @property
    def assembly_context(self) -> str:
        if not self.is_component_job:
            return ""
        context = f"Line {self.line_number}: {self.assembly_part_number}"
        if self.parent_part_number and self.parent_part_number != self.assembly_part_number:
            context += f" / {self.parent_part_number}"
        return context

    @property
    def display_number(self) -> str:
        number = (self.blanket_po_number or self.po_number) if self.order_type == "Release" else self.po_number
        return order_display_number(number, self.order_type, self.release_number)

    @property
    def quantity_invoiced(self) -> int:
        return self.invoiced_quantity if self.invoiced_quantity is not None else sum(
            invoice.quantity for invoice in self.invoices
        )

    @property
    def latest_invoice(self) -> InvoiceRef | None:
        if not self.invoices:
            return None
        return max(self.invoices, key=lambda invoice: (invoice.date, invoice.invoice_number))

    @property
    def unpaid_invoices(self) -> list[InvoiceRef]:
        return [invoice for invoice in self.invoices if not invoice.is_paid]

    @property
    def status(self) -> str:
        if self.cancellation_state:
            return CANCELLED if self.cancellation_state == "cancelled" else CANCELLATION_HOLD
        if self.closed:
            return CLOSED
        if self.is_component_job and self.job_status.casefold() == "complete":
            return COMPLETE
        if self.is_blanket_balance:
            return BLANKET
        if self.board_location == "Delivered":
            return DELIVERED
        if self.board_has_steps and not self.board_unfinished:
            return COMPLETE
        return IN_PROCESS if self.board_location and self.board_location != "New" else NEW

    @property
    def delivery_ready(self) -> bool:
        """Invoice coverage for the entire ordered lot, independently of production."""
        return not self.is_component_job and self.quantity > 0 and bool(self.invoices) and self.quantity_invoiced >= self.quantity

    @property
    def billing_status(self) -> str:
        if self.is_component_job:
            return INTERNAL
        if self.is_closed_out_balance:
            return PAID if not self.unpaid_invoices else "INVOICED"
        if self.delivery_ready:
            return PAID if not self.unpaid_invoices else "INVOICED"
        return PARTIAL if self.invoices else "NOT INVOICED"

    @property
    def is_blanket_balance(self) -> bool:
        return not self.is_component_job and (self.order_type == "Blanket" or (
            self.order_type == "Standard" and self.manual_status == BLANKET
        ))

    @property
    def is_closed_out_balance(self) -> bool:
        """A blanket balance finished by a closeout invoice: nothing more will be released or billed."""
        return self.blanket_closed_out and self.is_blanket_balance

    @property
    def unit_price(self) -> float | None:
        if self.is_component_job:
            return None
        latest = self.latest_invoice
        if latest is not None:
            return latest.price_each
        return self.po_unit_price if self.po_unit_price is not None else self.quoted_price

    @property
    def total_price(self) -> float | None:
        unit_price = self.unit_price
        return None if unit_price is None else unit_price * self.quantity

    @property
    def open_value(self) -> float:
        """Value of the not-yet-invoiced quantity (0 if no price is known)."""
        if self.is_closed_out_balance or self.cancellation_state:
            return 0.0
        unit_price = self.unit_price or 0.0
        released = self.released_quantity if self.order_type == "Blanket" else 0
        return max(self.quantity - self.quantity_invoiced - released, 0) * unit_price

    @property
    def in_paid_view(self) -> bool:
        """Delivered with full invoice coverage, all paid: the board shows it under Paid."""
        return not self.is_component_job and self.status == DELIVERED and self.billing_status == PAID

    @property
    def can_close(self) -> bool:
        if self.is_closed_out_balance:
            return not self.closed and not self.unpaid_invoices
        return self.in_paid_view

    @property
    def is_finished(self) -> bool:
        return bool(self.cancellation_state) or self.status in _FINISHED or self.is_component_job and self.status == COMPLETE

    def days_until_due(self, today: date) -> int | None:
        due = _parse_date(self.due_date)
        return None if due is None else (due - today).days

    def is_late(self, today: date) -> bool:
        days = self.days_until_due(today)
        return not self.is_finished and not self.is_blanket_balance and days is not None and days < 0

    def has_past_due_invoice(self, today: date) -> bool:
        return any(invoice.is_past_due(today) for invoice in self.invoices)

    def tag(self, today: date, *, include_invoice_soon: bool = True) -> str:
        """Urgency color, with red warnings ahead of green invoice and amber work reminders."""
        if self.cancellation_state:
            return TAG_CLOSED if self.cancellation_state == "cancelled" else TAG_LATE
        if self.traveler_out_of_sync:
            return "traveler_out_of_sync"
        if self.closed:
            return TAG_CLOSED
        if self.is_late(today) or self.has_past_due_invoice(today):
            return TAG_LATE
        if include_invoice_soon and any(invoice.is_due_soon(today) for invoice in self.invoices):
            return TAG_INVOICE_SOON
        if self.is_finished:
            return TAG_DONE
        if self.is_blanket_balance:
            return TAG_BLANKET
        days = self.days_until_due(today)
        if days is not None and days <= DUE_SOON_DAYS:
            return TAG_SOON
        return ""


def local_day(timestamp: str) -> date | None:
    """The local calendar day of a stored ISO timestamp, or None if it can't be read."""
    try:
        return datetime.fromisoformat((timestamp or "").strip()).astimezone().date()
    except (ValueError, OverflowError, OSError):
        return None


def paid_view_start(row: ScheduleRow, delivered_at: str, reopened_at: Sequence[str] = ()) -> date | None:
    """The day ``row`` entered the board's Paid view: the latest of its final payment date, its
    move to Delivered (``delivered_at``) and any reopening (``reopened_at`` timestamps).

    None when the row is not in Paid or any of those dates can't be read, so it never auto-closes
    on a guess.
    """
    if not row.in_paid_view:
        return None
    days = [_parse_date(invoice.paid_date) for invoice in row.invoices]
    days.extend(local_day(timestamp) for timestamp in (delivered_at, *reopened_at))
    return None if None in days else max(days)


def due_to_auto_close(row: ScheduleRow, delivered_at: str, reopened_at: Sequence[str], today: date) -> bool:
    start = paid_view_start(row, delivered_at, reopened_at)
    return start is not None and (today - start).days >= PAID_AUTO_CLOSE_DAYS


@dataclass(frozen=True)
class ScheduleSummary:
    line_count: int
    open_value: float
    late_count: int
    due_this_week: int
    invoiced_not_due: float
    past_due_invoice_count: int
    past_due_invoice_amount: float


def summarize(rows: list[ScheduleRow], today: date) -> ScheduleSummary:
    """Totals for the summary bar. Closed rows never count toward anything."""
    active = [row for row in rows if not row.closed and not row.is_component_job]
    week_end = today + timedelta(days=7)
    due_this_week = 0
    for row in active:
        due = _parse_date(row.due_date)
        if not row.is_finished and not row.is_blanket_balance and due is not None and today <= due <= week_end:
            due_this_week += 1
    invoiced_not_due = 0.0
    past_due_amount = 0.0
    past_due_invoices: set[str] = set()
    for row in active:
        for invoice in row.unpaid_invoices:
            if invoice.is_past_due(today):
                past_due_amount += invoice.amount
                past_due_invoices.add(invoice.invoice_id)
            else:
                invoiced_not_due += invoice.amount
    return ScheduleSummary(
        line_count=len(active),
        open_value=sum(row.open_value for row in active),
        late_count=sum(1 for row in active if row.is_late(today)),
        due_this_week=due_this_week,
        invoiced_not_due=invoiced_not_due,
        past_due_invoice_count=len(past_due_invoices),
        past_due_invoice_amount=past_due_amount,
    )


def filter_rows(
    rows: list[ScheduleRow], search: str = "", customer: str = "", status: str = ""
) -> list[ScheduleRow]:
    """Rows matching a free-text ``search`` (part #, PO #, invoice #, customer, comment), an exact
    ``customer`` and an exact ``status`` (blank = any)."""
    needle = search.strip().casefold()
    result = []
    for row in rows:
        if customer and row.customer.casefold() != customer.casefold():
            continue
        if status and row.status != status:
            continue
        if needle and not any(
            needle in text.casefold() for text in (
                row.part_number, row.display_number, row.po_number, row.customer, row.comment,
                row.status, row.billing_status, *(invoice.invoice_number for invoice in row.invoices),
                row.assembly_context, row.readiness,
            )
        ):
            continue
        result.append(row)
    return result


def sort_key(row: ScheduleRow) -> tuple:
    """Default order: soonest due first, undated lines last."""
    due = _parse_date(row.due_date)
    return (due is None, due or date.max, row.customer.casefold(), row.display_number.casefold())


@dataclass(frozen=True)
class OrderProgress:
    next_due: date | None
    complete: int
    total: int
    billing: str
    invoice_numbers: str

    @classmethod
    def from_lines(cls, lines: list[ScheduleRow]) -> OrderProgress:
        lines = [row for row in lines if not row.is_component_job]
        dates = (_parse_date(row.due_date) for row in lines if not row.is_finished and not row.is_blanket_balance)
        statuses = {row.billing_status for row in lines}
        if statuses == {PAID}:
            billing = PAID
        elif statuses and statuses <= {"INVOICED", PAID}:
            billing = "INVOICED"
        elif not statuses or statuses == {"NOT INVOICED"}:
            billing = "NOT INVOICED"
        else:
            billing = PARTIAL
        invoices = {ref.invoice_id: ref for line in lines for ref in line.invoices}
        latest_first = sorted(invoices.values(), key=lambda ref: (ref.date, ref.invoice_number), reverse=True)
        return cls(min((due for due in dates if due is not None), default=None),
                   sum(row.status in (COMPLETE, DELIVERED, CLOSED) for row in lines), len(lines),
                   billing, ", ".join(ref.invoice_number for ref in latest_first))


@dataclass
class BlanketLine:
    """One part on a blanket order: its open balance line(s) plus the releases already cut from it.

    Blankets are stored as ordinary PO lines on the blanket PO: a line per release, and a
    BLANKET-status line holding the not-yet-released balance. Grouping a PO's lines by part
    gives the BLANKETS-sheet view (blanket qty, released, remaining) with nothing typed twice.
    """

    customer: str
    po_number: str
    purchase_order_id: str
    part_number: str
    revision: str
    balance_lines: list[ScheduleRow] = field(default_factory=list)
    release_lines: list[ScheduleRow] = field(default_factory=list)
    # Crystal Ball stock set aside for this blanket (see ``apply_stock``); None = never counted.
    stock: int | None = None
    stock_checked: str = ""

    @property
    def display_number(self) -> str:
        return order_display_number(self.po_number, "Blanket" if self.explicit else "Standard")

    @property
    def key(self) -> str:
        return "\x1f".join((self.purchase_order_id, self.part_number.casefold(), self.revision.casefold()))

    @property
    def released(self) -> int:
        return sum(row.quantity for row in self.release_lines)

    @property
    def remaining(self) -> int:
        """Balance not yet released (anything invoiced straight off a balance line counts as used).

        A closed-out blanket has nothing remaining, even if a release is later reduced."""
        if self.closed_out:
            return 0
        available = sum(max(row.quantity - row.quantity_invoiced, 0) for row in self.balance_lines if not row.closed)
        return max(available - self.released, 0) if self.explicit else available

    @property
    def closed_out(self) -> bool:
        """The blanket PO was finished with a blanket closeout invoice."""
        return any(row.blanket_closed_out for row in self.balance_lines)

    @property
    def explicit(self) -> bool:
        return any(row.order_type == "Blanket" for row in self.balance_lines)

    @property
    def blanket_quantity(self) -> int:
        total = sum(row.quantity for row in self.balance_lines)
        return total if self.explicit else self.released + total

    @property
    def delivered(self) -> int:
        return sum(row.quantity_invoiced for row in (*self.release_lines, *self.balance_lines))

    @property
    def unit_price(self) -> float | None:
        for row in (*self.balance_lines, *self.release_lines):
            if row.unit_price is not None:
                return row.unit_price
        return None

    @property
    def remaining_value(self) -> float:
        return self.remaining * (self.unit_price or 0.0)

    @property
    def end_date(self) -> str:
        dates = [row.due_date for row in self.balance_lines if row.due_date]
        return max(dates) if dates else ""

    @property
    def last_release(self) -> str:
        dates = [row.due_date for row in self.release_lines if row.due_date]
        return max(dates) if dates else ""

    @property
    def is_open(self) -> bool:
        return self.remaining > 0

    @property
    def open_releases(self) -> int:
        """Released but not yet delivered (open release lines)."""
        return sum(max(row.quantity - row.quantity_invoiced, 0) for row in self.release_lines
                   if not row.closed and not row.cancellation_state)

    @property
    def needed(self) -> int:
        """Parts still to hand over to finish the blanket: open releases + remaining balance."""
        return self.open_releases + self.remaining

    @property
    def to_make(self) -> int:
        return max(self.needed - (self.stock or 0), 0)

    @property
    def covered_by_stock(self) -> bool:
        """Physically complete: open, and stock on the shelf covers everything still needed."""
        return self.is_open and self.stock is not None and self.to_make == 0

    def days_left(self, today: date) -> int | None:
        end = _parse_date(self.end_date)
        return None if end is None else (end - today).days

    def tag(self, today: date) -> str:
        """Gray used up, red past its end date, green covered by stock, amber within ``BLANKET_EXPIRING_DAYS``."""
        if not self.is_open:
            return TAG_DONE
        days = self.days_left(today)
        if days is not None and days < 0:
            return TAG_LATE
        if self.covered_by_stock:
            return TAG_STOCKED
        if days is not None and days <= BLANKET_EXPIRING_DAYS:
            return TAG_SOON
        return ""


StockCounts = dict[tuple[str, str, str], tuple[int, str]]


def stock_key(customer: str, part_number: str, revision: str) -> tuple[str, str, str]:
    """Same matching as Crystal Ball: customer + part # + rev, trimmed and case-insensitive."""
    return (customer.strip().casefold(), part_number.strip().casefold(), revision.strip().casefold())


def apply_stock(blankets: list[BlanketLine], counts: StockCounts) -> None:
    """Set each open blanket's ``stock`` from Crystal Ball shelf counts (customer + part + rev).

    ``stock`` is what is on the shelf for that blanket. When one part is on several open
    blankets, they take from the count in end-date order (soonest first), so the next blanket
    only sees what is left and the same parts are never counted twice.
    """
    available = {key: stock for key, (stock, _checked) in counts.items()}
    for blanket in sorted(blankets, key=lambda item: item.end_date or "9999"):
        key = stock_key(blanket.customer, blanket.part_number, blanket.revision)
        if key not in counts or not blanket.is_open:
            blanket.stock, blanket.stock_checked = None, ""
            continue
        blanket.stock, blanket.stock_checked = available[key], counts[key][1]
        available[key] -= min(available[key], blanket.needed)


def _blanket_key(row: ScheduleRow) -> tuple[str, str, str]:
    return (row.purchase_order_id, row.part_number.strip().casefold(), row.revision.strip().casefold())


def blanket_lines(rows: list[ScheduleRow]) -> list[BlanketLine]:
    """Group PO lines into blankets: every PO + part + rev that has a BLANKET balance line.

    Pass closed rows too, so closed (paid) releases still count as released.
    """
    rows = [row for row in rows if not row.is_component_job]
    groups: dict[tuple[str, str, str], BlanketLine] = {}
    for row in rows:
        if row.is_blanket_balance:
            groups.setdefault(
                _blanket_key(row),
                BlanketLine(
                    row.customer, row.po_number, row.purchase_order_id, row.part_number.strip(), row.revision.strip()
                ),
            ).balance_lines.append(row)
    for row in rows:
        key = ((row.blanket_order_id, row.part_number.strip().casefold(), row.revision.strip().casefold())
               if row.order_type == "Release" else _blanket_key(row))
        blanket = groups.get(key)
        if blanket is not None and not row.is_blanket_balance:
            blanket.release_lines.append(row)
    return sorted(
        groups.values(),
        key=lambda blanket: (
            blanket.end_date or "9999", blanket.customer.casefold(), blanket.po_number, blanket.part_number.casefold()
        ),
    )


@dataclass(frozen=True)
class BlanketSummary:
    open_count: int
    po_count: int
    blanket_quantity: int
    released: int
    remaining: int
    remaining_value: float
    stock: int = 0  # shelf parts that go toward open blankets (extra stock not counted)
    to_make: int = 0
    covered_count: int = 0


def summarize_blankets(blankets: list[BlanketLine]) -> BlanketSummary:
    """Totals for the Blankets tab header, over open blankets only."""
    open_blankets = [blanket for blanket in blankets if blanket.is_open]
    return BlanketSummary(
        open_count=len(open_blankets),
        po_count=len({blanket.purchase_order_id for blanket in open_blankets}),
        blanket_quantity=sum(blanket.blanket_quantity for blanket in open_blankets),
        released=sum(blanket.released for blanket in open_blankets),
        remaining=sum(blanket.remaining for blanket in open_blankets),
        remaining_value=sum(blanket.remaining_value for blanket in open_blankets),
        stock=sum(min(blanket.stock or 0, blanket.needed) for blanket in open_blankets),
        to_make=sum(blanket.to_make for blanket in open_blankets),
        covered_count=sum(1 for blanket in open_blankets if blanket.covered_by_stock),
    )
