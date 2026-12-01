"""Whether the shelf stock covers a PO line (counts are Crystal Ball's hand counts)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from qms_common.part_stock import StockCounts, part_key, set_stock, stock_counts

STALE_DAYS = 30

COVERS = "covers"
PARTIAL = "partial"
NONE = "none"


@dataclass(frozen=True)
class StockStatus:
    stock: int | None
    checked: str
    quantity: int
    age_days: int | None

    @property
    def level(self) -> str:
        if not self.stock:
            return NONE
        return COVERS if self.stock >= self.quantity else PARTIAL

    @property
    def stale(self) -> bool:
        """An old (or undated) count; the number may no longer match the shelf."""
        return self.stock is not None and (self.age_days is None or self.age_days > STALE_DAYS)

    @property
    def column_text(self) -> str:
        """Short text for the PO lines list."""
        if self.stock is None:
            return "No count"
        text = f"{self.stock:,}" if self.level == NONE else (
            f"{self.stock:,} - covers" if self.level == COVERS else f"{self.stock:,} - part"
        )
        return text + (" (old)" if self.stale else "")

    @property
    def message(self) -> str:
        if self.stock is None:
            return "Stock: no count recorded for this part and revision."
        counted = f" (counted {self.checked})" if self.checked else ""
        if self.level == NONE:
            text = f"Stock: none on the shelf{counted}."
        elif self.level == COVERS:
            text = f"Stock: {self.stock:,} on the shelf{counted} - covers all {self.quantity:,}."
        else:
            text = f"Stock: {self.stock:,} on the shelf{counted} - covers {self.stock:,} of {self.quantity:,}."
        if self.stale:
            text += (
                " The count is undated." if self.age_days is None
                else f" The count is {self.age_days} days old; recount before relying on it."
            )
        return text


def stock_status(
    counts: StockCounts, customer: str, part_number: str, revision: str, quantity: int, today: date | None = None,
) -> StockStatus:
    entry = counts.get(part_key(customer, part_number, revision))
    if entry is None:
        return StockStatus(None, "", quantity, None)
    stock, checked = entry
    try:
        age = ((today or date.today()) - date.fromisoformat(checked)).days
    except ValueError:
        age = None
    return StockStatus(stock, checked, quantity, age)


def load_counts() -> StockCounts:
    return stock_counts()


def save_count(customer: str, part_number: str, revision: str, stock: int | None) -> None:
    """Record a hand count dated today (``None`` clears it); the same save Crystal Ball uses."""
    set_stock(customer, part_number, revision, stock)
