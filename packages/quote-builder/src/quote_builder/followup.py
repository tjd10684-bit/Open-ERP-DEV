"""Quote follow-up reminders: when a quote was sent, when to follow up, and how it ended.

Kept in its own table keyed by quote so reminders never touch a quote's lines, prices or the
PDFs already issued. The free-text notepad lives in a text file, see ``followup_notes``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from qms_common.database import begin_write, open_connection

from .persistence import ensure_schema

OPEN = "Open"
WON = "Won"
LOST = "Lost"
NO_RESPONSE = "No response"
STATUSES = (OPEN, WON, LOST, NO_RESPONSE)
CLOSED_STATUSES = (WON, LOST, NO_RESPONSE)
# Calendar days from the day a quote is sent to the first reminder.
DEFAULT_FOLLOW_UP_DAYS = 14


@dataclass(frozen=True)
class FollowUp:
    quote_id: str
    sent_date: str = ""
    follow_up_date: str = ""
    status: str = OPEN

    @property
    def is_open(self) -> bool:
        return self.status == OPEN

    def needs_follow_up(self, today: date | None = None) -> bool:
        """Open and its reminder date has arrived."""
        today = today or date.today()
        return bool(self.sent_date) and self.is_open and bool(self.follow_up_date) \
            and self.follow_up_date <= today.isoformat()


def default_follow_up_date(sent: date | str, days: int = DEFAULT_FOLLOW_UP_DAYS) -> str:
    start = sent if isinstance(sent, date) else date.fromisoformat(sent)
    return (start + timedelta(days=days)).isoformat()


def _clean_date(value: str, label: str, *, required: bool = False) -> str:
    text = (value or "").strip()
    if not text:
        if required:
            raise ValueError(f"{label} is required.")
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as error:
        raise ValueError(f"{label} must use YYYY-MM-DD format.") from error


def _from_row(row: sqlite3.Row) -> FollowUp:
    return FollowUp(row["quote_id"], row["sent_date"], row["follow_up_date"], row["status"])


class FollowUpStore:
    @staticmethod
    def get(quote_id: str) -> FollowUp | None:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM quote_follow_ups WHERE quote_id = ?", (quote_id,)).fetchone()
        return _from_row(row) if row else None

    @staticmethod
    def save(quote_id: str, *, sent_date: str, follow_up_date: str, status: str) -> FollowUp:
        """Replace a quote's follow-up. A closed quote has no reminder date; an open, sent quote
        always has one (14 days from today when none is given)."""
        if status not in STATUSES:
            raise ValueError("Status must be Open, Won, Lost or No response.")
        sent = _clean_date(sent_date, "Sent date")
        due = _clean_date(follow_up_date, "Next reminder")
        if not sent:
            raise ValueError("Set the sent date first; a quote that was not sent has no reminders.")
        if status != OPEN:
            due = ""
        elif not due:
            due = default_follow_up_date(date.today())
        now = datetime.now(timezone.utc).isoformat()
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            if connection.execute("SELECT 1 FROM quotes WHERE id = ?", (quote_id,)).fetchone() is None:
                raise ValueError("Save the quote before setting a follow-up.")
            connection.execute(
                """
                INSERT INTO quote_follow_ups (quote_id, sent_date, follow_up_date, status, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(quote_id) DO UPDATE SET sent_date = excluded.sent_date,
                    follow_up_date = excluded.follow_up_date, status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (quote_id, sent, due, status, now),
            )
        return FollowUp(quote_id, sent, due, status)

    @staticmethod
    def mark_sent(quote_id: str, sent: date | None = None, days: int = DEFAULT_FOLLOW_UP_DAYS) -> FollowUp:
        """Start the reminder clock when a quote is generated. Only the first generation counts:
        a quote that already has a sent date keeps it (and its reminder) unchanged."""
        sent = sent or date.today()
        existing = FollowUpStore.get(quote_id)
        if existing is not None and existing.sent_date:
            return existing
        status = existing.status if existing else OPEN
        due = existing.follow_up_date if existing and existing.follow_up_date else default_follow_up_date(sent, days)
        return FollowUpStore.save(
            quote_id, sent_date=sent.isoformat(), follow_up_date=due, status=status,
        )

    @staticmethod
    def clear(quote_id: str) -> None:
        """Mark a quote as not sent: remove its reminder entirely."""
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute("DELETE FROM quote_follow_ups WHERE quote_id = ?", (quote_id,))

    @staticmethod
    def list_sent() -> list[dict[str, str]]:
        """Every sent quote with what the Quotes list shows, oldest reminder first."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT f.quote_id, q.quote_number, q.customer, COALESCE(q.salesperson_id, '') AS salesperson_id,
                       COALESCE(e.name, '') AS salesperson, f.sent_date, f.follow_up_date, f.status,
                       li.part_number
                FROM quote_follow_ups f
                JOIN quotes q ON q.id = f.quote_id
                LEFT JOIN employees e ON e.id = q.salesperson_id
                LEFT JOIN quote_line_items li ON li.quote_id = q.id AND li.part_number <> ''
                WHERE f.sent_date <> ''
                ORDER BY f.quote_id, li.position
                """
            ).fetchall()
        by_quote: dict[str, dict[str, str]] = {}
        parts: dict[str, dict[str, None]] = {}
        for row in rows:
            identity = row["quote_id"]
            if identity not in by_quote:
                record = dict(row)
                del record["part_number"]
                by_quote[identity] = record
                parts[identity] = {}
            if row["part_number"] is not None:
                parts[identity][row["part_number"]] = None
        records = [{**record, "parts": ", ".join(parts[identity])} for identity, record in by_quote.items()]
        records.sort(key=lambda r: (r["status"] != OPEN, r["follow_up_date"] or "9999", r["quote_number"]))
        return records
