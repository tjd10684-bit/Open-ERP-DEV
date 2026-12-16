"""Shop-wide reminder preferences shared by the desktop and the API host."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .database import begin_write, open_connection

PO, INVOICE, QUOTE = "po", "invoice", "quote"
SECTION_TITLES = {PO: "Purchase Orders", INVOICE: "Invoices", QUOTE: "Quotes"}
DEFAULT_DAYS = {PO: 14, INVOICE: 5, QUOTE: 5}
MIN_DAYS, MAX_DAYS = 0, 90
_DAY_KEYS = {PO: "todo_po_days", INVOICE: "todo_invoice_days", QUOTE: "todo_quote_days"}
_MESSAGES_KEY = "todo_messages"
DEFAULT_MESSAGES = (
    "Nothing needs attention. Nice work!",
    "All clear. Everything is on track.",
    "Nothing due soon. Go make something great.",
    "Inbox zero, shop edition. Well done!",
    "No reminders today. Enjoy the quiet.",
    "Everything is caught up. Good job, team!",
    "Clean slate. Nothing is waiting on you.",
    "No fires today. Keep up the good work.",
)


@dataclass(frozen=True)
class TodoSettings:
    po_days: int = DEFAULT_DAYS[PO]
    invoice_days: int = DEFAULT_DAYS[INVOICE]
    quote_days: int = DEFAULT_DAYS[QUOTE]
    messages: tuple[str, ...] = DEFAULT_MESSAGES

    def days(self, section: str) -> int:
        return {PO: self.po_days, INVOICE: self.invoice_days, QUOTE: self.quote_days}[section]

    def validate(self) -> None:
        for section in (PO, INVOICE, QUOTE):
            if not MIN_DAYS <= self.days(section) <= MAX_DAYS:
                raise ValueError(
                    f"{SECTION_TITLES[section]} days must be between {MIN_DAYS} and {MAX_DAYS}."
                )


def load_settings(database_path: Path | str | None = None, *, strict: bool = False) -> TodoSettings:
    try:
        with open_connection(database_path) as connection:
            stored = dict(connection.execute(
                "SELECT key, value FROM suite_metadata WHERE key IN (?, ?, ?, ?)",
                (*_DAY_KEYS.values(), _MESSAGES_KEY),
            ).fetchall())
    except (RuntimeError, OSError, sqlite3.Error):
        if strict:
            raise
        return TodoSettings()

    def days(section: str) -> int:
        try:
            value = int(stored[_DAY_KEYS[section]])
        except (KeyError, TypeError, ValueError):
            return DEFAULT_DAYS[section]
        return value if MIN_DAYS <= value <= MAX_DAYS else DEFAULT_DAYS[section]

    messages = DEFAULT_MESSAGES
    if _MESSAGES_KEY in stored:
        messages = tuple(line.strip() for line in stored[_MESSAGES_KEY].splitlines() if line.strip())
    return TodoSettings(days(PO), days(INVOICE), days(QUOTE), messages)


def save_settings(settings: TodoSettings, database_path: Path | str | None = None) -> None:
    settings.validate()
    values = {key: str(settings.days(section)) for section, key in _DAY_KEYS.items()}
    values[_MESSAGES_KEY] = "\n".join(settings.messages)
    with open_connection(database_path) as connection:
        begin_write(connection)
        connection.executemany(
            "INSERT INTO suite_metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", list(values.items()),
        )
