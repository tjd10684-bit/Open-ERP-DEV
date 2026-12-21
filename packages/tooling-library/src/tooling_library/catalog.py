"""Catalog search, ordering and entry formats shared by the desktop clients."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from fractions import Fraction

from .model import ToolAssembly, ToolItem, format_money

SIZE_SEARCH_TOLERANCE_IN = 0.005


def natural_key(text: str) -> tuple:
    """Order embedded numbers by value (#2 before #10, ER11 before ER16)."""
    return tuple(
        (0, float(part), "") if part[:1].isdigit() else (1, 0.0, part)
        for part in re.split(r"(\d+(?:\.\d+)?)", text.strip().casefold())
        if part
    )


def parse_length(text: str, label: str) -> float | None:
    """Inches from ``0.25``, ``1/4``, ``1-1/2``, ``.375"``, ``0.5 in`` or ``6mm``."""
    value = text.strip().lower()
    if not value:
        return None
    scale = 1.0
    if value.endswith("mm"):
        value, scale = value[:-2], 1 / 25.4
    value = re.sub(r'(in|inch|inches|")$', "", value).strip()
    if value.startswith("-"):
        raise ValueError(f"{label} can't be negative.")
    try:
        value = re.sub(r"\s*/\s*", "/", value)
        whole, _sep, fraction = value.replace(" ", "-").rpartition("-") if "/" in value else ("", "", value)
        number = float(Fraction(whole or 0) + Fraction(fraction))
    except (ValueError, ZeroDivisionError, OverflowError):
        raise ValueError(f"{label} must be a length, e.g. 0.25, 1/4, 6mm.") from None
    if number < 0:
        raise ValueError(f"{label} can't be negative.")
    return round(number * scale, 5)


def optional_int(text: str, label: str, *, tool_number: bool = False) -> int | None:
    if not text.strip():
        return None
    try:
        value = int(text.strip().upper().removeprefix("T") if tool_number else text)
    except ValueError:
        raise ValueError(f"{label} must be a whole number.") from None
    if value < 0:
        raise ValueError(f"{label} can't be negative.")
    return value


def parse_price(text: str) -> float | None:
    value = text.strip().replace("$", "").replace(",", "")
    if not value:
        return None
    try:
        price = float(value)
    except ValueError:
        raise ValueError("Price must be a dollar amount.") from None
    if not math.isfinite(price):
        raise ValueError("Price must be a finite dollar amount.")
    if price < 0:
        raise ValueError("Price can't be negative.")
    return price


def search_size(text: str) -> float | None:
    """A bare whole number is a text search; only a size enables diameter matching."""
    text = text.casefold()
    if not re.fullmatch(r'\s*((\d+\.\d*|\.\d+|\d+\s*/\s*\d+|\d+[- ]\d+\s*/\s*\d+)\s*(mm|in|")?'
                        r'|\d+\s*(mm|in|"))\s*', text):
        return None
    try:
        return parse_length(text, "Size") or None
    except ValueError:
        return None


def catalog_items(
    items: Iterable[ToolItem], search: str, *, item_type: str | None = None, series: str | None = None,
    needs_info: bool = False, show_discontinued: bool = False,
) -> list[ToolItem]:
    text = search.strip().casefold()
    words = text.split()
    size = search_size(text)
    matches = []
    for item in items:
        if not item.is_active and not show_discontinued:
            continue
        if item_type is not None and item.item_type != item_type:
            continue
        if series is not None and item.series != series:
            continue
        if needs_info and not item.problems():
            continue
        if words:
            if size is not None:
                # Clamping ranges in notes would otherwise drown out a diameter search.
                if item.diameter_in is not None and abs(item.diameter_in - size) <= SIZE_SEARCH_TOLERANCE_IN + 1e-12:
                    matches.append(item)
                    continue
                haystack = " ".join((item.description, *(s.supplier_part for s in item.suppliers)))
            else:
                haystack = " ".join((item.item_type, item.series, item.description, item.notes, item.size_text(),
                                     *(f"{s.supplier} {s.supplier_part}" for s in item.suppliers)))
            haystack = haystack.casefold()
            if not all(word in haystack for word in words):
                continue
        matches.append(item)
    return matches


def series_names(
    items: Iterable[ToolItem], item_type: str | None, stored: dict[str, list[str]] | None = None,
) -> list[str]:
    names = {item.series for item in items if item.series and (item_type is None or item.item_type == item_type)}
    for stored_type, series in (stored or {}).items():
        if item_type is None or stored_type.casefold() == item_type.casefold():
            names.update(series)
    return sorted(names, key=natural_key)


def catalog_row(item: ToolItem, usage: dict[str, int]) -> tuple:
    supplier = item.preferred_supplier()
    price = format_money(supplier.price) if supplier else ""
    pack = item.line_pack_qty(supplier) if supplier else item.pack_qty
    if price and pack > 1:
        price += f" / {pack}"
    check = "; ".join(item.problems()) or "OK"
    if not item.is_active:
        check = "DISCONTINUED; " + check
    return (item.size_text(), supplier.supplier if supplier else "", supplier.supplier_part if supplier else "",
            price, usage.get(item.entity_id, 0), check)


def sort_catalog_items(items: list[ToolItem], column: str, descending: bool = False,
                       usage: dict[str, int] | None = None) -> list[ToolItem]:
    """Sort by a catalog column (default size = diameter); blanks always last, ties by description."""
    usage = usage or {}

    def value(item: ToolItem):
        supplier = item.preferred_supplier()
        if column == "size":
            return item.diameter_in
        if column == "price":
            return item.unit_price()
        if column == "used":
            return usage.get(item.entity_id, 0)
        text = {
            "#0": item.label(), "supplier": supplier.supplier if supplier else "",
            "part": supplier.supplier_part if supplier else "", "check": "; ".join(item.problems()),
        }.get(column, item.label())
        return natural_key(text) if text.strip() else None

    keyed = [(value(item), natural_key(item.label()), item) for item in items]
    filled = sorted((entry for entry in keyed if entry[0] is not None), key=lambda entry: entry[1])
    filled.sort(key=lambda entry: entry[0], reverse=descending)
    blank = sorted((entry for entry in keyed if entry[0] is None), key=lambda entry: entry[1])
    return [entry[2] for entry in filled + blank]


def matches_assembly(assembly: ToolAssembly, items: dict[str, ToolItem], search: str) -> bool:
    if not search.strip():
        return True
    parts = [items[c.item_id] for c in assembly.components if c.item_id in items]
    haystack = " ".join((assembly.label(), assembly.machine, assembly.notes, *(item.label() for item in parts),
                         *(f"{s.supplier} {s.supplier_part}" for item in parts for s in item.suppliers))).casefold()
    return all(word in haystack for word in search.casefold().split())
