"""Pure (Tk- and database-free) Crystal Ball logic: per-part yearly quantities, a 3-year
average, this year's pace, how many to build, ordering cadence, and rankings.

A part is identified by customer + part number + revision (case-insensitive). Its quantity for a
year is any stored history for that year (imported from the old workbook, or typed in) plus every
PO Builder line due that year. Original received dates remain the basis for ordering cadence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median

AVERAGE_YEARS = 3
CADENCE_ORDERS = 6

QUANTITY = "quantity"
REVENUE = "revenue"


def part_key(customer: str, part_number: str, revision: str) -> tuple[str, str, str]:
    return (customer.strip().casefold(), part_number.strip().casefold(), revision.strip().casefold())


def year_fraction_elapsed(today: date) -> float:
    """Share of ``today``'s year that has gone by, counting today (Jan 1 -> 1/365, Dec 31 -> 1.0)."""
    start = date(today.year, 1, 1)
    days_in_year = (date(today.year + 1, 1, 1) - start).days
    return ((today - start).days + 1) / days_in_year


@dataclass
class HistoryEntry:
    """A stored yearly total for years with no PO Builder records (the old spreadsheet's numbers)."""

    year: int
    quantity: int
    revenue: float | None = None


@dataclass
class OrderRecord:
    """One PO Builder line for the part."""

    line_id: str
    po_number: str
    order_date: str
    quantity: int
    unit_price: float | None = None
    invoice_numbers: list[str] = field(default_factory=list)
    order_reference: str = ""
    due_date: str = ""

    @property
    def display_number(self) -> str:
        return self.order_reference or self.po_number

    @property
    def year(self) -> int | None:
        if not self.due_date:
            return None
        try:
            return date.fromisoformat(self.due_date).year
        except ValueError as error:
            raise ValueError(f"PO {self.display_number} has an invalid due date: {self.due_date}") from error

    @property
    def extended_price(self) -> float | None:
        return None if self.unit_price is None else self.unit_price * self.quantity


@dataclass
class PartRecord:
    customer: str
    part_number: str
    revision: str
    treatment: str = ""
    stock: int | None = None
    stock_checked: str = ""
    notes: str = ""
    history: dict[int, HistoryEntry] = field(default_factory=dict)
    orders: list[OrderRecord] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str, str]:
        return part_key(self.customer, self.part_number, self.revision)

    def orders_in(self, year: int) -> list[OrderRecord]:
        return [order for order in self.orders if order.year == year]

    def quantity(self, year: int) -> int:
        entry = self.history.get(year)
        return (entry.quantity if entry else 0) + sum(order.quantity for order in self.orders_in(year))

    def revenue(self, year: int) -> float:
        """Known revenue for ``year``; orders with no invoice or quote price add nothing."""
        entry = self.history.get(year)
        total = (entry.revenue or 0.0) if entry else 0.0
        return total + sum(order.extended_price or 0.0 for order in self.orders_in(year))

    def average(self, year: int) -> float:
        """Average quantity of the ``AVERAGE_YEARS`` full years before ``year`` (missing years = 0)."""
        return sum(self.quantity(year - offset) for offset in range(1, AVERAGE_YEARS + 1)) / AVERAGE_YEARS

    def pace(self, year: int, today: date) -> float:
        """Quantity projected to a full year when ``year`` is the current year, else the actual."""
        quantity = self.quantity(year)
        if year != today.year:
            return float(quantity)
        return quantity / year_fraction_elapsed(today)

    def delta(self, year: int, today: date) -> float:
        return self.pace(year, today) - self.average(year)

    def short(self, year: int) -> int:
        """How many more to build: the average less this year's due quantity and stock."""
        remaining = self.average(year) - self.quantity(year)
        return max(round(remaining - (self.stock or 0)), 0)

    def is_active(self, year: int) -> bool:
        """Anything due or stored in history in ``year`` or the ``AVERAGE_YEARS`` before it."""
        return any(self.quantity(year - offset) for offset in range(0, AVERAGE_YEARS + 1))

    def data_years(self) -> set[int]:
        years = {year for year, entry in self.history.items() if entry.quantity}
        years.update(order.year for order in self.orders if order.year is not None)
        return years

    # ---------- ordering cadence (from PO Builder orders only) ----------

    def _recent_orders(self) -> list[OrderRecord]:
        dated = [order for order in self.orders if order.order_date]
        return sorted(dated, key=lambda order: order.order_date)[-CADENCE_ORDERS:]

    @property
    def last_order_date(self) -> str:
        recent = self._recent_orders()
        return recent[-1].order_date[:10] if recent else ""

    @property
    def typical_order_quantity(self) -> int | None:
        recent = self._recent_orders()
        return round(median(order.quantity for order in recent)) if recent else None

    @property
    def typical_interval_days(self) -> int | None:
        """Median days between recent distinct order dates; ``None`` with fewer than 2 dates."""
        dates = sorted({date.fromisoformat(order.order_date[:10]) for order in self._recent_orders()})
        if len(dates) < 2:
            return None
        return round(median((later - earlier).days for earlier, later in zip(dates, dates[1:])))

    @property
    def next_expected_date(self) -> str:
        interval = self.typical_interval_days
        if interval is None:
            return ""
        return (date.fromisoformat(self.last_order_date) + timedelta(days=interval)).isoformat()


@dataclass(frozen=True)
class ProjectionSummary:
    part_count: int
    quantity: int
    pace: float
    average: float
    revenue: float
    short_count: int


def summarize(parts: list[PartRecord], year: int, today: date) -> ProjectionSummary:
    return ProjectionSummary(
        part_count=len(parts),
        quantity=sum(part.quantity(year) for part in parts),
        pace=sum(part.pace(year, today) for part in parts),
        average=sum(part.average(year) for part in parts),
        revenue=sum(part.revenue(year) for part in parts),
        short_count=sum(1 for part in parts if part.short(year) > 0),
    )


def filter_parts(
    parts: list[PartRecord],
    year: int,
    customer: str = "",
    search: str = "",
    include_inactive: bool = False,
    only_short: bool = False,
) -> list[PartRecord]:
    needle = search.strip().casefold()
    result = []
    for part in parts:
        if customer and part.customer.strip().casefold() != customer.strip().casefold():
            continue
        if needle and not any(
            needle in text.casefold() for text in (part.part_number, part.customer, part.treatment, part.notes)
        ):
            continue
        if not include_inactive and not part.is_active(year):
            continue
        if only_short and part.short(year) <= 0:
            continue
        result.append(part)
    return result


@dataclass(frozen=True)
class RankedPart:
    rank: int
    previous_rank: int | None
    part: PartRecord
    value: float

    @property
    def movement(self) -> str:
        if self.previous_rank is None:
            return "new"
        change = self.previous_rank - self.rank
        if change > 0:
            return f"↑{change}"
        if change < 0:
            return f"↓{-change}"
        return "="


def _ranks(parts: list[PartRecord], year: int, by: str) -> dict[tuple[str, str, str], tuple[int, float]]:
    """Competition ranking (ties share a rank, like Excel's RANK.EQ) of parts with a value > 0."""
    def value(part: PartRecord) -> float:
        return part.quantity(year) if by == QUANTITY else part.revenue(year)

    scored = sorted(((value(part), part) for part in parts), key=lambda item: -item[0])
    ranks: dict[tuple[str, str, str], tuple[int, float]] = {}
    previous_value = None
    rank = 0
    for position, (score, part) in enumerate(scored, start=1):
        if score <= 0:
            break
        if score != previous_value:
            rank = position
            previous_value = score
        ranks[part.key] = (rank, score)
    return ranks


def rank_parts(parts: list[PartRecord], year: int, by: str = QUANTITY, top_n: int = 20) -> list[RankedPart]:
    """Top ``top_n`` parts for ``year`` by quantity or revenue, with last year's rank for movement."""
    current = _ranks(parts, year, by)
    previous = _ranks(parts, year - 1, by)
    by_key = {part.key: part for part in parts}
    ranked = sorted(current.items(), key=lambda item: (item[1][0], by_key[item[0]].part_number.casefold()))
    return [
        RankedPart(
            rank=rank,
            previous_rank=previous.get(key, (None,))[0],
            part=by_key[key],
            value=value,
        )
        for key, (rank, value) in ranked
        if rank <= top_n
    ]
