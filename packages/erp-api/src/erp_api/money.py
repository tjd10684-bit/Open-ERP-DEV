"""Shared conversions for money on the API wire."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any


def decimal_text(value: float) -> str:
    return format(Decimal(str(value)), "f")


_QUOTE_AMOUNT_FIELDS = {
    "part_cost_snapshot", "value_add_cost_snapshot", "non_value_add_cost_snapshot",
    "price_each", "extended_price", "calculated_price_each", "min_charge", "min_cost",
    "value_add_cost", "other_cost", "total_cost", "rounding_increment",
}


def quote_amounts(value: Any, convert: Callable[[Any], str | float]) -> Any:
    if isinstance(value, dict):
        return {
            key: convert(item) if key in _QUOTE_AMOUNT_FIELDS and item is not None
            else quote_amounts(item, convert)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [quote_amounts(item, convert) for item in value]
    return value
