"""Toolkit-neutral schedule and quote calendar data."""

from dataclasses import dataclass, field
from datetime import date

from invoicing.invoice_model import invoice_due_date

from .quote_helpers import ALL_OPEN, QUOTE_COLOR_ROLES, filter_quotes, quote_tag, when_text
from .schedule_model import (
    DUE_SOON_DAYS, SCHEDULE_COLOR_ROLES, TAG_CLOSED, TAG_DONE, TAG_INVOICE_SOON, TAG_LATE,
    InvoiceRef, ScheduleRow, highest_priority_tag,
)

PO_DUE = "PO Due"
INVOICE_DUE = "Invoice Due"
QUOTES = "Quotes"

_SCHEDULE_HINT = (
    "PO lines and component jobs grouped by due date. Hover for details; right-click for actions. "
    "Scroll within a busy day to see every PO. Invoice Due: dark green = paid and closed; "
    "bright green = paid; bright red = overdue / out of sync; orange = due today through 5 days. "
    "Beyond 5 days retains existing colors. Closed paid entries included automatically. "
    "Projections use customer terms, then NET30."
)
_QUOTES_HINT = (
    "Open, sent quotes on their next follow-up date. Hover for customer, parts and salesperson; "
    "right-click for Follow-up or Quote Builder. Red = reminder late; amber = due within 3 days. "
    "Search and Customer apply; Production, Billing and Show closed do not. "
    "Won, Lost, No response and unsent quotes are not shown."
)


@dataclass
class InvoiceDueItem:
    row: ScheduleRow
    due: date | None
    quantity: int
    invoice: InvoiceRef | None = None
    fallback_terms: bool = False

    def tag(self, today: date) -> str:
        if self.row.traveler_out_of_sync:
            return "traveler_out_of_sync"
        if self.row.closed:
            return TAG_CLOSED
        if self.invoice is None:
            return self.row.tag(today, include_invoice_soon=False)
        if self.invoice.is_past_due(today):
            return TAG_LATE
        if self.invoice.is_due_soon(today):
            return TAG_INVOICE_SOON
        return TAG_DONE


def invoice_due_items(rows: list[ScheduleRow]) -> list[InvoiceDueItem]:
    items = []
    for row in rows:
        if row.is_component_job:
            continue
        for invoice in row.invoices:
            items.append(InvoiceDueItem(row, _due_date(invoice.due_date or ""), invoice.quantity, invoice))
        remaining = max(0, row.quantity - row.quantity_invoiced)
        if remaining and not row.closed and not row.cancellation_state and not row.is_blanket_balance:
            try:
                projected = invoice_due_date(row.due_date, row.terms)
            except (ValueError, OverflowError):
                projected = None
            fallback = projected is None
            if fallback:
                try:
                    projected = invoice_due_date(row.due_date, "NET30")
                except OverflowError:
                    projected = None
            items.append(InvoiceDueItem(row, _due_date(projected or ""), remaining, fallback_terms=fallback))
    return items


def _due_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


@dataclass
class DueGroup:
    purchase_order_id: str
    due: date | None
    rows: list[ScheduleRow]
    invoice_items: list[InvoiceDueItem] = field(default_factory=list)

    @property
    def label(self) -> str:
        return self.rows[0].display_number or "(No PO number)"

    @property
    def details(self) -> str:
        lines = [
            self.label,
            f"Customer: {self.rows[0].customer}",
            f"Due: {self.due.isoformat() if self.due else 'Missing or invalid due date'}",
        ]
        for row in ([] if self.invoice_items else self.rows):
            revision = f" Rev {row.revision}" if row.revision else ""
            lines.append(f"{row.part_number}{revision} | Qty {row.quantity:,} | {row.status}"
                         f" | Billing: {row.billing_status}"
                         + (f" | Component of {row.assembly_context}" if row.is_component_job else "")
                         + (f" | {row.readiness} (informational)" if row.readiness else "")
                         + (" | OUT OF SYNC" if row.traveler_out_of_sync else ""))
        for item in self.invoice_items:
            row = item.row
            revision = f" Rev {row.revision}" if row.revision else ""
            lines.append(f"{row.part_number}{revision} | Qty {item.quantity:,} | {row.status}"
                         f" | Billing: {row.billing_status}")
            due = item.due.isoformat() if item.due else "Unknown"
            if item.invoice is not None:
                invoice = item.invoice
                lines.append(f"Invoice {invoice.invoice_number} | Invoice due date: {due}"
                             + (" | Paid" if invoice.is_paid else " | Unpaid"))
            else:
                terms = "NET30 fallback" if item.fallback_terms else row.terms
                lines.append(f"Projected invoice due date: {due}")
                lines.append(f"PO due date: {row.due_date or 'Unknown'} + {terms}; not yet invoiced.")
                if not item.fallback_terms:
                    lines.append("Terms from Contact Registry.")
            if row.traveler_out_of_sync:
                lines.append("OUT OF SYNC")
        lines.append("Right-click for PO and individual line actions.")
        return "\n".join(lines)

    def color(self, colors: dict[str, str]) -> str:
        if self.invoice_items:
            today = date.today()
            if any(item.row.traveler_out_of_sync for item in self.invoice_items):
                return colors["calendar_overdue"]
            unpaid = [item for item in self.invoice_items if item.invoice is None or not item.invoice.is_paid]
            if not unpaid:
                return colors["calendar_paid_closed" if all(row.closed for row in self.rows)
                              else "calendar_paid"]
            if any(item.due and item.due < today for item in unpaid):
                return colors["calendar_overdue"]
            if any(item.due and 0 <= (item.due - today).days <= DUE_SOON_DAYS for item in unpaid):
                return colors["calendar_due_soon"]
            # Paid siblings cannot turn a still-unpaid group green.
            tags = {item.tag(today) for item in unpaid}
        else:
            tags = {row.tag(date.today()) for row in self.rows}
        return colors[SCHEDULE_COLOR_ROLES.get(highest_priority_tag(tags), "fg")]


def group_due_rows(rows: list[ScheduleRow], mode: str = PO_DUE) -> list[DueGroup]:
    groups: dict[tuple[str, date | None], DueGroup] = {}
    entries = ([(item.row, item.due, item) for item in invoice_due_items(rows)] if mode == INVOICE_DUE
               else [(row, _due_date(row.due_date), None) for row in rows])
    for row, due, item in entries:
        key = row.purchase_order_id, due
        if key not in groups:
            groups[key] = DueGroup(row.purchase_order_id, due, [])
        if not any(existing.line_id == row.line_id for existing in groups[key].rows):
            groups[key].rows.append(row)
        if item is not None:
            groups[key].invoice_items.append(item)
    return sorted(groups.values(), key=lambda group: (
        group.due or date.max, group.label.casefold(), group.purchase_order_id,
    ))


@dataclass
class QuoteReminder:
    record: dict[str, str]

    @property
    def due(self) -> date | None:
        return _due_date(self.record["follow_up_date"])

    @property
    def label(self) -> str:
        return self.record["quote_number"] or "(No quote number)"

    @property
    def details(self) -> str:
        record = self.record
        return "\n".join((
            self.label,
            f"Customer: {record['customer']}",
            f"Part(s): {record['parts']}",
            f"Salesperson: {record['salesperson'] or '(No salesperson)'}",
            f"Sent: {record['sent_date']}",
            f"Next reminder: {record['follow_up_date'] if self.due else 'Missing or invalid reminder date'}",
            f"Status: {record['status']}",
            when_text(record, date.today()),
            "Right-click for follow-up and quote actions.",
        ))

    def color(self, colors: dict[str, str]) -> str:
        return colors[QUOTE_COLOR_ROLES.get(quote_tag(self.record, date.today()), "fg")]


def quote_reminders(records: list[dict[str, str]]) -> list[QuoteReminder]:
    return sorted(
        (QuoteReminder(record) for record in filter_quotes(records, status=ALL_OPEN) if record["sent_date"]),
        key=lambda item: (item.due or date.max, item.label.casefold(), item.record["quote_id"]),
    )


CalendarEntry = DueGroup | QuoteReminder
