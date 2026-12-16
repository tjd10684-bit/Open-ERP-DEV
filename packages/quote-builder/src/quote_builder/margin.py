"""Selling-margin rule shared by Quote Builder's Quantity & Pricing table and Crystal Ball's Pricing tab.

The colors are fixed. Where they change is one shop-wide setting in ``suite_metadata`` that
administrators edit under Database > Margin Colors (see ``margin_settings``).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import logging
from pathlib import Path
import sqlite3

from qms_common import desktop_api
from qms_common.database import begin_write, open_connection

RED_LIMIT = Decimal("0.25")
GREEN_LIMIT = Decimal("0.50")
MARGIN_FILLS = {"Red": "#fecaca", "Yellow": "#fef08a", "Green": "#bbf7d0", "Unavailable": "#e5e7eb"}
_LIMIT_KEYS = ("margin_red_below", "margin_green_above")
_LOGGER = logging.getLogger(__name__)


def limit_percent(value: Decimal) -> str:
    """A limit fraction as percent text without trailing zeros: 0.225 -> "22.5"."""
    return format((value * 100).normalize(), "f")


@dataclass(frozen=True)
class MarginLimits:
    """Red below ``red_below``, Green above ``green_above`` and Yellow from one to the other (fractions)."""

    red_below: Decimal = RED_LIMIT
    green_above: Decimal = GREEN_LIMIT

    @property
    def key(self) -> tuple[tuple[str, str], ...]:
        red, green = limit_percent(self.red_below), limit_percent(self.green_above)
        return ("Red", f"< {red}%"), ("Yellow", f"{red}-{green}%"), ("Green", f"> {green}%")

    def validate(self) -> None:
        limits = (self.red_below, self.green_above)
        if not all(isinstance(value, Decimal) and value.is_finite() for value in limits):
            raise ValueError("Margin limits must be numbers.")
        if self.red_below < 0:
            raise ValueError("Red below can't be less than 0%.")
        if self.green_above > 1:
            raise ValueError("Green above can't be more than 100%.")
        if self.green_above <= self.red_below:
            raise ValueError("Green above must be higher than Red below.")
        if any((value * 100).normalize().as_tuple().exponent < -2 for value in limits):
            raise ValueError("Use at most two decimal places, for example 22.5%.")


DEFAULT_LIMITS = MarginLimits()


def margin(price: Decimal | None, cost: Decimal | None) -> Decimal | None:
    return (price - cost) / price if price is not None and price > 0 and cost is not None else None


def margin_band(value: Decimal | None, limits: MarginLimits = DEFAULT_LIMITS) -> str:
    if value is None:
        return "Unavailable"
    if value < limits.red_below:
        return "Red"
    return "Yellow" if value <= limits.green_above else "Green"


def margin_text(value: Decimal | None) -> str:
    return "Unavailable" if value is None else f"{value * 100:.2f}%"


def load_margin_limits(database_path: Path | str | None = None) -> MarginLimits:
    """The shop's limits; when they are missing, unreadable or invalid, both defaults (25% and 50%)."""
    client = desktop_api.current()
    if client is not None and database_path is None:
        return client.crystal_ball_margin_limits()
    try:
        with open_connection(database_path) as connection:
            stored = dict(connection.execute(
                "SELECT key, value FROM suite_metadata WHERE key IN (?, ?)", _LIMIT_KEYS,
            ).fetchall())
    except (RuntimeError, OSError, sqlite3.Error):
        _LOGGER.warning("Could not read margin limits; using defaults (25%/50%).", exc_info=True)
        return DEFAULT_LIMITS
    if not stored:
        return DEFAULT_LIMITS
    try:
        limits = MarginLimits(*(Decimal(stored[key]) for key in _LIMIT_KEYS))
        limits.validate()
    except (KeyError, TypeError, ArithmeticError, ValueError):  # decimal.InvalidOperation is an ArithmeticError
        _LOGGER.warning("Invalid or incomplete margin limits; using defaults (25%/50%).", exc_info=True)
        return DEFAULT_LIMITS
    return limits


def save_margin_limits(limits: MarginLimits, database_path: Path | str | None = None) -> None:
    limits.validate()
    client = desktop_api.current()
    if client is not None and database_path is None:
        client.save_margin_limits(limits)
        return
    with open_connection(database_path) as connection:
        begin_write(connection)
        for key, value in zip(_LIMIT_KEYS, (limits.red_below, limits.green_above)):
            connection.execute(
                "INSERT INTO suite_metadata (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, format(value.normalize(), "f")),
            )
