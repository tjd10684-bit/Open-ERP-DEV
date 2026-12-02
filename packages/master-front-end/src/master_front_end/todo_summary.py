"""The To Do summary: purchase orders, invoices and quotes that need attention soon.

Nothing here draws a window. ``load_summary`` reads the same schedule rows and quote follow-ups the
Master Schedule shows, ``TodoSettings`` holds the shop-wide look-ahead days and messages (in the
shared database), and the "don't show again today" flag lives in this PC's preferences folder.
"""

from __future__ import annotations

import json
import random
import sqlite3
import tkinter as tk
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from master_schedule.persistence import ScheduleStore
from master_schedule.quotes_view import visible_to
from master_schedule.schedule_model import ScheduleRow
from qms_common.administrator import restricted_to_self, signed_in_employee
from qms_common.company_profile import markup
from qms_common.database import get_config_dir, open_connection
from quote_builder.followup import OPEN, FollowUpStore

PO, INVOICE, QUOTE = "po", "invoice", "quote"
SECTION_TITLES = {PO: "Purchase Orders", INVOICE: "Invoices", QUOTE: "Quotes"}
SECTION_HINTS = {
    PO: "lines due within {days} days", INVOICE: "payments due within {days} days",
    QUOTE: "reminders due within {days} days",
}
# (heading, width, anchor, field) for the window; the PDF reuses the headings and fields.
COLUMNS = {
    PO: (("PO #", 140, "w", "reference"), ("Customer", 180, "w", "customer"), ("Part", 200, "w", "detail"),
         ("Qty", 55, "center", "extra"), ("Due", 110, "center", "due"), ("", 125, "center", "when")),
    INVOICE: (("Invoice #", 140, "w", "reference"), ("Customer", 180, "w", "customer"),
              ("PO #", 200, "w", "detail"), ("Payment due", 120, "center", "due"), ("", 125, "center", "when")),
    QUOTE: (("Quote #", 140, "w", "reference"), ("Customer", 180, "w", "customer"),
            ("Part(s)", 200, "w", "detail"), ("Salesperson", 125, "w", "extra"),
            ("Reminder", 110, "center", "due"), ("", 125, "center", "when")),
}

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
SOON_DAYS = 3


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


def _clean_messages(text: str) -> tuple[str, ...]:
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def load_settings(database_path: Path | str | None = None) -> TodoSettings:
    """The shop-wide settings from ``suite_metadata``; anything missing or invalid uses the default."""
    try:
        with open_connection(database_path) as connection:
            stored = dict(connection.execute(
                "SELECT key, value FROM suite_metadata WHERE key IN (?, ?, ?, ?)",
                (*_DAY_KEYS.values(), _MESSAGES_KEY),
            ).fetchall())
    except (RuntimeError, OSError, sqlite3.Error):
        return TodoSettings()

    def days(section: str) -> int:
        try:
            value = int(stored[_DAY_KEYS[section]])
        except (KeyError, TypeError, ValueError):
            return DEFAULT_DAYS[section]
        return value if MIN_DAYS <= value <= MAX_DAYS else DEFAULT_DAYS[section]

    # An empty saved list means the shop turned the messages off, not "use the built-in ones".
    messages = _clean_messages(stored[_MESSAGES_KEY]) if _MESSAGES_KEY in stored else DEFAULT_MESSAGES
    return TodoSettings(days(PO), days(INVOICE), days(QUOTE), messages)


def save_settings(settings: TodoSettings, database_path: Path | str | None = None) -> None:
    settings.validate()
    values = {
        _DAY_KEYS[PO]: str(settings.po_days), _DAY_KEYS[INVOICE]: str(settings.invoice_days),
        _DAY_KEYS[QUOTE]: str(settings.quote_days), _MESSAGES_KEY: "\n".join(settings.messages),
    }
    with open_connection(database_path) as connection:
        for key, value in values.items():
            connection.execute(
                "INSERT INTO suite_metadata (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value),
            )


def pick_message(settings: TodoSettings, chooser=random.choice) -> str:
    return chooser(settings.messages) if settings.messages else "Nothing needs attention."


# -- "don't show again today", kept per PC ---------------------------------------------------

def _skip_path() -> Path:
    return get_config_dir() / "todo-summary.json"


def skipped_today(today: date | None = None, path: Path | None = None) -> bool:
    try:
        data = json.loads((path or _skip_path()).read_text(encoding="utf-8"))
        return data.get("skip_date") == (today or date.today()).isoformat()
    except (OSError, ValueError, AttributeError):
        return False


def set_skipped_today(skip: bool, today: date | None = None, path: Path | None = None) -> None:
    text = json.dumps({"skip_date": (today or date.today()).isoformat() if skip else ""})
    (path or _skip_path()).write_text(text + "\n", encoding="utf-8")


# -- the summary -----------------------------------------------------------------------------

@dataclass(frozen=True)
class TodoItem:
    record_id: str
    reference: str
    customer: str
    detail: str
    extra: str
    due: date
    item_id: str = ""  # Separate display identity when several items open the same record.

    def days_left(self, today: date) -> int:
        return (self.due - today).days

    def when(self, today: date) -> str:
        days = self.days_left(today)
        if days < 0:
            return f"{-days} day{'' if days == -1 else 's'} late"
        return "Today" if days == 0 else f"in {days} day{'' if days == 1 else 's'}"

    def field(self, name: str, today: date) -> str:
        return {"due": self.due.isoformat(), "when": self.when(today)}.get(name) or getattr(self, name, "")

    def values(self, section: str, today: date) -> tuple[str, ...]:
        return tuple(self.field(column[3], today) for column in COLUMNS[section])


@dataclass(frozen=True)
class TodoSection:
    key: str
    days: int
    items: tuple[TodoItem, ...]

    @property
    def title(self) -> str:
        return SECTION_TITLES[self.key]

    @property
    def heading(self) -> str:
        return f"{self.title} ({len(self.items)})"

    @property
    def hint(self) -> str:
        return SECTION_HINTS[self.key].format(days=self.days) + ", plus anything overdue"


@dataclass(frozen=True)
class TodoSummary:
    today: date
    sections: tuple[TodoSection, ...]

    @property
    def is_empty(self) -> bool:
        return not any(section.items for section in self.sections)

    def section(self, key: str) -> TodoSection | None:
        return next((section for section in self.sections if section.key == key), None)


def _parse(text: str) -> date | None:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def _sorted(items: list[TodoItem]) -> tuple[TodoItem, ...]:
    return tuple(sorted(items, key=lambda item: (item.due, item.reference.casefold(), item.record_id)))


def po_items(rows: list[ScheduleRow], today: date, days: int) -> tuple[TodoItem, ...]:
    limit = today + timedelta(days=days)
    items = []
    for row in rows:
        if row.closed or row.is_finished or row.is_blanket_balance:
            continue
        due = _parse(row.due_date)
        if due is None or due > limit:
            continue
        part = f"{row.part_number} Rev {row.revision}" if row.revision.strip() else row.part_number
        items.append(TodoItem(
            row.purchase_order_id, row.display_number, row.customer, part, str(row.quantity), due, item_id=row.line_id,
        ))
    return _sorted(items)


def invoice_items(rows: list[ScheduleRow], today: date, days: int) -> tuple[TodoItem, ...]:
    """One entry per unpaid invoice, however many PO lines it covers."""
    limit = today + timedelta(days=days)
    found: dict[str, tuple[date, str, str, list[str]]] = {}
    for row in rows:
        if row.closed:
            continue
        for invoice in row.unpaid_invoices:
            due = _parse(invoice.due_date or "")
            if due is None or due > limit:
                continue
            _due, _number, _customer, numbers = found.setdefault(
                invoice.invoice_id, (due, invoice.invoice_number, row.customer, [])
            )
            if row.display_number not in numbers:
                numbers.append(row.display_number)
    return _sorted([
        TodoItem(invoice_id, number, customer, ", ".join(numbers), "", due)
        for invoice_id, (due, number, customer, numbers) in found.items()
    ])


def quote_items(
    records: list[dict[str, str]], today: date, days: int, *, only_salesperson: str | None = None,
) -> tuple[TodoItem, ...]:
    limit = today + timedelta(days=days)
    items = []
    for record in visible_to(records, only_salesperson=only_salesperson):
        due = _parse(record["follow_up_date"])
        if record["status"] != OPEN or due is None or due > limit:
            continue
        items.append(TodoItem(
            record["quote_id"], record["quote_number"], record["customer"], record["parts"],
            record["salesperson"], due,
        ))
    return _sorted(items)


def build_summary(
    rows: list[ScheduleRow], quotes: list[dict[str, str]], settings: TodoSettings, today: date, *,
    include_billing: bool = True, only_salesperson: str | None = None,
) -> TodoSummary:
    sections = [TodoSection(PO, settings.po_days, po_items(rows, today, settings.po_days))]
    if include_billing:
        sections.append(TodoSection(
            INVOICE, settings.invoice_days, invoice_items(rows, today, settings.invoice_days)))
        sections.append(TodoSection(
            QUOTE, settings.quote_days,
            quote_items(quotes, today, settings.quote_days, only_salesperson=only_salesperson)))
    return TodoSummary(today, tuple(sections))


def load_summary(
    widget: tk.Misc, *, include_billing: bool, today: date | None = None, settings: TodoSettings | None = None,
) -> TodoSummary:
    """Read the database and build the summary. ``include_billing`` is False for the Shop Floor view."""
    settings = settings or load_settings()
    rows = ScheduleStore.load_rows()
    quotes = FollowUpStore.list_sent() if include_billing else []
    only = signed_in_employee(widget).employee_id if restricted_to_self(widget) else None
    return build_summary(rows, quotes, settings, today or date.today(), include_billing=include_billing,
                         only_salesperson=only)


# -- printing --------------------------------------------------------------------------------

def write_pdf(summary: TodoSummary, path: Path, company_name: str = "", message: str = "") -> Path:
    """A plain one-or-two-page list of the same three sections."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    cell = ParagraphStyle("TodoCell", parent=styles["BodyText"], fontSize=8.5, leading=10.5)
    heading = ParagraphStyle("TodoHeading", parent=styles["Heading2"], spaceBefore=10, spaceAfter=4)
    title = f"To Do - {summary.today.strftime('%A, %B')} {summary.today.day}, {summary.today.year}"
    story = [Paragraph(markup(title), styles["Title"])]
    if company_name.strip():
        story.append(Paragraph(markup(company_name.strip()), styles["Normal"]))
    if summary.is_empty and message:
        story += [Spacer(1, 0.2 * inch), Paragraph(markup(message), styles["Heading2"])]
    widths = {PO: (1.2, 1.5, 2.1, 0.5, 0.95, 1.25), INVOICE: (1.2, 1.7, 2.5, 1.0, 1.1),
              QUOTE: (1.1, 1.45, 1.9, 1.1, 0.9, 1.05)}
    for section in summary.sections:
        story.append(Paragraph(markup(f"{section.heading} - {section.hint}"), heading))
        if not section.items:
            story.append(Paragraph("Nothing to do here.", styles["Italic"]))
            continue
        columns = COLUMNS[section.key]
        titles = [column[0] or "Status" for column in columns]
        data = [[Paragraph(f"<b>{markup(name)}</b>", cell) for name in titles]]
        for item in section.items:
            late = item.days_left(summary.today) < 0
            data.append([
                Paragraph(f'<font color="#aa3333"><b>{markup(value)}</b></font>' if late else markup(value), cell)
                for value in item.values(section.key, summary.today)
            ])
        table = Table(data, colWidths=[width * inch for width in widths[section.key]], repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e6e6e6")),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#999999")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        story.append(table)
    document = SimpleDocTemplate(
        str(path), pagesize=letter, leftMargin=0.5 * inch, rightMargin=0.5 * inch,
        topMargin=0.6 * inch, bottomMargin=0.6 * inch, title=title, author=company_name.strip() or "Open ERP",
    )
    document.build(story)
    return path
