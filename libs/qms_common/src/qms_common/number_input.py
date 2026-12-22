"""Parsing typed numbers the same way in every module (no Tk, no database)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


def whole_number(text: str, label: str) -> int:
    """A typed quantity as an int.

    "3" and "3.0" are accepted; "2.5" is refused rather than silently cut to 2, so a typed
    quantity is never changed without the user seeing it.
    """
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation as error:
        raise ValueError(f"{label} must be a whole number.") from error
    if not value.is_finite() or value != value.to_integral_value():
        raise ValueError(f"{label} must be a whole number.")
    return int(value)


def positive_whole_number(text: str, label: str) -> int:
    """A typed quantity as an int above zero."""
    number = whole_number(text, label)
    if number <= 0:
        raise ValueError(f"{label} must be greater than zero.")
    return number
