"""Text formatting and typed-number parsing shared by the Qt pages."""

import math


def money(value: float | None) -> str:
    """Two decimals with thousands separators, or blank when there is no amount."""
    return "" if value is None else f"{value:,.2f}"


def plain(value: float) -> str:
    """A number as short editable text (no trailing zeros or float noise)."""
    return format(value, ".12g")


def parse_number(text: str, label: str, *, blank: float | None = 0.0, negative: bool = False) -> float | None:
    """A typed decimal. Blank gives `blank`; NaN and infinity are refused, and so are negatives unless allowed."""
    text = text.strip()
    if not text:
        return blank
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{label} must be a number.") from None
    if not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number.")
    if value < 0 and not negative:
        raise ValueError(f"{label} cannot be negative.")
    return value
