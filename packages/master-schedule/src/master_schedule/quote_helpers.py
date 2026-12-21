"""Toolkit-neutral quote follow-up filtering and display helpers."""

from collections.abc import Sequence
from datetime import date

from quote_builder.followup import CLOSED_STATUSES, OPEN

NEEDS_FOLLOW_UP = "Needs follow-up"
ALL_OPEN = "All open"
ALL = "All"
STATUS_FILTERS = (NEEDS_FOLLOW_UP, ALL_OPEN, *CLOSED_STATUSES, ALL)
ANY_SALESPERSON = "(All salespeople)"
NO_SALESPERSON = "(No salesperson)"
ANY_CUSTOMER = "(All customers)"
SOON_DAYS = 3

TAG_LATE, TAG_SOON, TAG_CLOSED = "late", "soon", "closed"
QUOTE_COLOR_ROLES = {TAG_LATE: "warning", TAG_SOON: "purchase_stock", TAG_CLOSED: "note"}


def days_until(due: str, today: date) -> int | None:
    try:
        return (date.fromisoformat(due) - today).days
    except ValueError:
        return None


def when_text(record: dict[str, str], today: date) -> str:
    if record["status"] != OPEN:
        return ""
    days = days_until(record["follow_up_date"], today)
    if days is None:
        return ""
    if days < 0:
        return f"{-days} day{'s' if days != -1 else ''} late"
    return "Today" if days == 0 else f"in {days} day{'s' if days != 1 else ''}"


def needs_follow_up(record: dict[str, str], today: date) -> bool:
    return record["status"] == OPEN and bool(record["follow_up_date"]) and record["follow_up_date"] <= today.isoformat()


def quote_tag(record: dict[str, str], today: date) -> str:
    days = days_until(record["follow_up_date"], today)
    return (TAG_CLOSED if record["status"] != OPEN else TAG_LATE if days is not None and days < 0
            else TAG_SOON if days is not None and days <= SOON_DAYS else "")


def visible_to(records: Sequence[dict[str, str]], *, only_salesperson: str | None) -> list[dict[str, str]]:
    """Everything for administrators (and when sign-in is off); only their own quotes for a
    signed-in employee who is not an administrator."""
    if only_salesperson is None:
        return list(records)
    return [record for record in records if record["salesperson_id"] == only_salesperson]


def filter_quotes(
    records: Sequence[dict[str, str]], *, status: str = ALL, salesperson_id: str = "", customer: str = "",
    search: str = "", today: date | None = None,
) -> list[dict[str, str]]:
    today = today or date.today()
    words = search.casefold().split()
    result = []
    for record in records:
        if status == NEEDS_FOLLOW_UP and not needs_follow_up(record, today):
            continue
        if status == ALL_OPEN and record["status"] != OPEN:
            continue
        if status in CLOSED_STATUSES and record["status"] != status:
            continue
        if salesperson_id == NO_SALESPERSON and record["salesperson_id"]:
            continue
        if salesperson_id not in ("", NO_SALESPERSON) and record["salesperson_id"] != salesperson_id:
            continue
        if customer and record["customer"].strip().casefold() != customer.casefold():
            continue
        haystack = " ".join((record["quote_number"], record["customer"], record["parts"],
                             record["salesperson"], record["status"])).casefold()
        if all(word in haystack for word in words):
            result.append(record)
    return result
