"""Combine or rename a part's revisions everywhere it's recorded (Crystal Ball menu tool).

A revision is copied as text onto every record of a part: Part Builder builds, Quote Builder
quotes and their lines, PO Builder lines, Job Builder jobs and travelers, Invoice Builder lines
and Crystal Ball's own part rows. When onboarding spelled one real revision two ways (the
imported master schedule left many blank), Crystal Ball shows the part twice. This rewrites the
chosen revisions to one value across all of those tables in a single transaction.

Deliberately limited: it's for cleaning up new parts, so it refuses any revision that already
has history from a previous year (stored Crystal Ball history or a PO received before this year).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from uuid import uuid4

from qms_common.customer_links import customer_name_aliases
from qms_common.database import begin_write, open_connection, table_exists

from .persistence import ensure_schema

PAID_INVOICE_LINES_KEPT = "Paid invoice lines (left as billed)"


@dataclass(frozen=True)
class _Source:
    label: str
    table: str
    # SQL selecting (row id, revision) for a customer + part #, given as two parameters.
    select: str


# Customer matching is per table: invoice/PO lines take it from their header.
_SOURCES: tuple[_Source, ...] = (
    _Source(
        "Part builds", "part_builds",
        "SELECT id, revision FROM part_builds WHERE LOWER(TRIM(customer)) = LOWER(?)"
        " AND LOWER(TRIM(part_number)) = LOWER(?)",
    ),
    _Source(
        "Quotes", "quotes",
        "SELECT id, revision FROM quotes WHERE LOWER(TRIM(customer)) = LOWER(?)"
        " AND LOWER(TRIM(part_number)) = LOWER(?)",
    ),
    _Source(
        "Quote lines", "quote_line_items",
        "SELECT li.id, li.revision FROM quote_line_items li JOIN quotes q ON q.id = li.quote_id"
        " WHERE LOWER(TRIM(q.customer)) = LOWER(?) AND LOWER(TRIM(li.part_number)) = LOWER(?)",
    ),
    _Source(
        "PO lines", "purchase_order_line_items",
        "SELECT li.id, li.revision FROM purchase_order_line_items li"
        " JOIN purchase_orders po ON po.id = li.purchase_order_id"
        " WHERE LOWER(TRIM(po.customer)) = LOWER(?) AND LOWER(TRIM(li.part_number)) = LOWER(?)",
    ),
    _Source(
        "Jobs", "jobs",
        "SELECT id, revision FROM jobs WHERE LOWER(TRIM(customer)) = LOWER(?)"
        " AND LOWER(TRIM(part_number)) = LOWER(?)",
    ),
    _Source(
        "Travelers", "job_travelers",
        "SELECT id, revision FROM job_travelers WHERE LOWER(TRIM(customer)) = LOWER(?)"
        " AND LOWER(TRIM(part_number)) = LOWER(?)",
    ),
    _Source(
        "Invoice lines", "invoice_line_items",
        "SELECT li.id, li.revision FROM invoice_line_items li JOIN invoices i ON i.id = li.invoice_id"
        " LEFT JOIN purchase_orders po ON po.id = i.purchase_order_id"
        " WHERE LOWER(TRIM(COALESCE(NULLIF(TRIM(i.customer), ''), po.customer, ''))) = LOWER(?)"
        " AND LOWER(TRIM(li.part_number)) = LOWER(?)",
    ),
    _Source(
        "Crystal Ball", "crystal_ball_parts",
        "SELECT id, revision FROM crystal_ball_parts WHERE LOWER(TRIM(customer)) = LOWER(?)"
        " AND LOWER(TRIM(part_number)) = LOWER(?)",
    ),
)


@dataclass
class RevisionUsage:
    """Where one revision of a part is recorded, and which earlier years it has history in."""

    revision: str
    counts: dict[str, int] = field(default_factory=dict)
    prior_years: list[int] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.revision or "(blank)"

    @property
    def locked(self) -> bool:
        return bool(self.prior_years)

    def summary(self) -> str:
        return " · ".join(f"{label} {count}" for label, count in self.counts.items() if count) or "no records"


def _norm(revision: str | None) -> str:
    return (revision or "").strip().casefold()


def _source_rows(connection: sqlite3.Connection, customer: str, part_number: str):
    """Yield (source, row id, revision) for every record of the part."""
    seen: set[tuple[str, str]] = set()
    # Quotes and invoices keep the name they were printed with, so also search earlier names.
    for name in customer_name_aliases(connection, customer) or [customer.strip()]:
        for source in _SOURCES:
            if not table_exists(connection, source.table):
                continue
            for row in connection.execute(source.select, (name, part_number.strip())):
                if (source.table, row[0]) not in seen:
                    seen.add((source.table, row[0]))
                    yield source, row[0], row[1] or ""


def _prior_years(
    connection: sqlite3.Connection, customer: str, part_number: str, current_year: int
) -> dict[str, set[int]]:
    """Earlier years with orders or stored history, keyed by normalized revision."""
    years: dict[str, set[int]] = {}
    params = (customer.strip(), part_number.strip(), current_year)
    for row in connection.execute(
        """
        SELECT p.revision, h.year FROM crystal_ball_history h
        JOIN crystal_ball_parts p ON p.id = h.part_id
        WHERE LOWER(TRIM(p.customer)) = LOWER(?) AND LOWER(TRIM(p.part_number)) = LOWER(?)
          AND h.year < ? AND (h.quantity > 0 OR COALESCE(h.revenue, 0) > 0)
        """,
        params,
    ):
        years.setdefault(_norm(row[0]), set()).add(int(row[1]))
    for row in connection.execute(
        """
        SELECT li.revision, CAST(SUBSTR(COALESCE(NULLIF(po.date_received, ''), po.created_at), 1, 4) AS INTEGER)
        FROM purchase_order_line_items li JOIN purchase_orders po ON po.id = li.purchase_order_id
        WHERE LOWER(TRIM(po.customer)) = LOWER(?) AND LOWER(TRIM(li.part_number)) = LOWER(?)
          AND CAST(SUBSTR(COALESCE(NULLIF(po.date_received, ''), po.created_at), 1, 4) AS INTEGER) < ?
        """,
        params,
    ):
        years.setdefault(_norm(row[0]), set()).add(int(row[1]))
    return years


def revision_usage(customer: str, part_number: str, today: date | None = None) -> list[RevisionUsage]:
    """Every revision recorded for ``customer`` + ``part_number``, blank first, then A-Z."""
    current_year = (today or date.today()).year
    usages: dict[str, RevisionUsage] = {}
    with open_connection() as connection:
        ensure_schema(connection)
        for source, _row_id, revision in _source_rows(connection, customer, part_number):
            usage = usages.setdefault(_norm(revision), RevisionUsage(revision.strip()))
            usage.counts[source.label] = usage.counts.get(source.label, 0) + 1
        for key, years in _prior_years(connection, customer, part_number, current_year).items():
            usage = usages.get(key)
            if usage is not None:
                usage.prior_years = sorted(years)
    for usage in usages.values():
        usage.counts = {source.label: usage.counts[source.label] for source in _SOURCES if source.label in usage.counts}
    return sorted(usages.values(), key=lambda usage: (usage.revision != "", usage.revision.casefold()))


def combine_revisions(
    customer: str, part_number: str, revisions: list[str], new_revision: str, today: date | None = None
) -> dict[str, int]:
    """Set every record of ``revisions`` to ``new_revision``; returns rows changed per table label.

    Crystal Ball rows that end up on the same revision are merged: yearly history is added
    together, stock summed (newest count date kept), and treatment/notes kept or joined.
    Lines on paid invoices are frozen paperwork, so they keep the revision they were billed
    under; how many were left is returned under ``PAID_INVOICE_LINES_KEPT``.
    Raises ``ValueError`` (writing nothing) if any revision involved, including an existing
    ``new_revision``, has history from a previous year.
    """
    customer, part_number, new_revision = customer.strip(), part_number.strip(), new_revision.strip()
    sources = {_norm(revision) for revision in revisions}
    if not customer or not part_number:
        raise ValueError("Customer and part number are required.")
    if not sources:
        raise ValueError("Check at least one revision to change.")
    if sources == {_norm(new_revision)} and all(revision.strip() == new_revision for revision in revisions):
        raise ValueError("Nothing to change: that is already the revision.")
    current_year = (today or date.today()).year

    changed: dict[str, int] = {}
    with open_connection() as connection:
        ensure_schema(connection)
        begin_write(connection)
        prior = _prior_years(connection, customer, part_number, current_year)
        for key in sources | {_norm(new_revision)}:
            if prior.get(key):
                label = next((revision.strip() for revision in revisions if _norm(revision) == key), new_revision)
                years = ", ".join(str(year) for year in sorted(prior[key]))
                raise ValueError(
                    f"Rev {label or '(blank)'} has history from previous years ({years}), so its "
                    "revisions can't be combined here. This tool is only for parts new this year."
                )

        _merge_crystal_ball_rows(connection, customer, part_number, sources | {_norm(new_revision)})

        paid_lines = _paid_invoice_line_ids(connection)
        targets: list[tuple[_Source, str]] = [
            (source, row_id)
            for source, row_id, revision in _source_rows(connection, customer, part_number)
            if _norm(revision) in sources and revision != new_revision
        ]
        for source, row_id in targets:
            if source.table == "invoice_line_items" and row_id in paid_lines:
                changed[PAID_INVOICE_LINES_KEPT] = changed.get(PAID_INVOICE_LINES_KEPT, 0) + 1
                continue
            connection.execute(f"UPDATE {source.table} SET revision = ? WHERE id = ?", (new_revision, row_id))
            changed[source.label] = changed.get(source.label, 0) + 1
    return changed


def _paid_invoice_line_ids(connection: sqlite3.Connection) -> set[str]:
    if not table_exists(connection, "invoice_line_items"):
        return set()
    return {
        row[0]
        for row in connection.execute(
            "SELECT li.id FROM invoice_line_items li JOIN invoices i ON i.id = li.invoice_id"
            " WHERE TRIM(COALESCE(i.paid_date, '')) <> ''"
        )
    }


def _merge_crystal_ball_rows(
    connection: sqlite3.Connection, customer: str, part_number: str, keys: set[str]
) -> None:
    """Fold the part's Crystal Ball rows for ``keys`` into one row, so the revision update that
    follows can't collide with the table's unique (customer, part, revision)."""
    rows = [
        row
        for row in connection.execute(
            "SELECT * FROM crystal_ball_parts WHERE LOWER(TRIM(customer)) = LOWER(?)"
            " AND LOWER(TRIM(part_number)) = LOWER(?) ORDER BY updated_at DESC",
            (customer, part_number),
        )
        if _norm(row["revision"]) in keys
    ]
    if len(rows) < 2:
        return
    keeper, others = rows[0], rows[1:]
    stocks = [row["stock"] for row in rows if row["stock"] is not None]
    stock = sum(stocks) if stocks else None
    checked = max((row["stock_checked"] for row in rows if row["stock_checked"]), default="")

    def joined(column: str, separator: str) -> str:
        values: list[str] = []
        for row in rows:
            text = (row[column] or "").strip()
            if text and text.casefold() not in (value.casefold() for value in values):
                values.append(text)
        return separator.join(values)

    now = datetime.now(timezone.utc).isoformat()
    for other in others:
        for history in connection.execute(
            "SELECT year, quantity, revenue FROM crystal_ball_history WHERE part_id = ?", (other["id"],)
        ).fetchall():
            existing = connection.execute(
                "SELECT quantity, revenue FROM crystal_ball_history WHERE part_id = ? AND year = ?",
                (keeper["id"], history["year"]),
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO crystal_ball_history (id, part_id, year, quantity, revenue, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (str(uuid4()), keeper["id"], history["year"], history["quantity"], history["revenue"], now),
                )
            else:
                revenues = [value for value in (existing["revenue"], history["revenue"]) if value is not None]
                connection.execute(
                    "UPDATE crystal_ball_history SET quantity = ?, revenue = ?, updated_at = ?"
                    " WHERE part_id = ? AND year = ?",
                    (
                        existing["quantity"] + history["quantity"],
                        sum(revenues) if revenues else None,
                        now,
                        keeper["id"],
                        history["year"],
                    ),
                )
        connection.execute("DELETE FROM crystal_ball_history WHERE part_id = ?", (other["id"],))
        connection.execute("DELETE FROM crystal_ball_parts WHERE id = ?", (other["id"],))
    connection.execute(
        "UPDATE crystal_ball_parts SET stock = ?, stock_checked = ?, treatment = ?, notes = ?, updated_at = ?"
        " WHERE id = ?",
        (stock, checked if stock is not None else "", joined("treatment", " / "), joined("notes", "; "), now, keeper["id"]),
    )
