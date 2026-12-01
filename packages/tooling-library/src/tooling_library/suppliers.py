"""Contact Registry supplier names and conservative matching for Fusion vendors."""

from __future__ import annotations

import re
import sqlite3
from difflib import SequenceMatcher

from customer_registry.persistence import CustomerStore


def registry_supplier_names(connection: sqlite3.Connection, *, active_only: bool = True) -> list[str]:
    return list(dict.fromkeys(row["name"] for row in CustomerStore.list_summaries(
        suppliers_only=True, active_only=active_only, connection=connection,
    ) if row["name"].strip()))


def _name_key(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", name.casefold())
    suffixes = {"tool", "tools", "tooling", "company", "co", "corp", "corporation", "inc", "incorporated",
                "llc", "ltd", "limited"}
    while words and words[-1] in suffixes:
        words.pop()
    return "".join(words)


def match_supplier_name(vendor: str, names: list[str]) -> str:
    """Keep unmatched/ambiguous names; ignore company suffixes and small spelling differences."""
    vendor = vendor.strip()
    exact = [name for name in names if name.casefold() == vendor.casefold()]
    if len(exact) == 1:
        return exact[0]
    key = _name_key(vendor)
    if not key:
        return vendor
    normalized = [name for name in names if _name_key(name) == key]
    if normalized:
        return normalized[0] if len(normalized) == 1 else vendor
    ranked = sorted(
        ((SequenceMatcher(None, key, _name_key(name)).ratio(), name) for name in names
         if min(len(key), len(_name_key(name))) >= 5),
        reverse=True,
    )
    if ranked and ranked[0][0] >= 0.9 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 0.08):
        return ranked[0][1]
    return vendor
