"""Embeddable content for Master Schedule (see ``invoicing.app`` for the pattern)."""

from __future__ import annotations

from collections.abc import Callable
from tkinter import Menu, Widget

from job_traveler.job_model import Job
from po_builder.po_model import PurchaseOrder
from qms_common.part_stock import StockStore

from .board_store import BoardStoreActions
from .capacity import MachineCapacityActions
from .gui import BlanketActions, MasterScheduleFrame, ScheduleActions, ScheduleInvoices
from .quotes_view import FollowUpQuoteLookup, QuoteFollowUpActions
from .schedule_model import ScheduleRow


def build_content(
    parent: Widget,
    on_deliver: Callable[[str, str], None] | None = None,
    on_open_part: Callable[[str, str, str, str], None] | None = None,
    on_open_po: Callable[[str], None] | None = None,
    on_open_invoice: Callable[[str], None] | None = None,
    on_open_job: Callable[[str, str], None] | None = None,
    limited: bool = False,
    on_open_quote: Callable[[str], None] | None = None,
    on_show_crystal_ball: Callable[[list[tuple[str, str, str]], str], None] | None = None,
    schedule_rows_loader: Callable[[], list[ScheduleRow]] | None = None,
    schedule_comment_saver: Callable[[str, str], None] | None = None,
    schedule_store: ScheduleActions | None = None,
    invoice_store: ScheduleInvoices | None = None,
    board_store: BoardStoreActions | None = None,
    capacity_store: MachineCapacityActions | None = None,
    quote_store: FollowUpQuoteLookup | None = None,
    quote_follow_up_store: QuoteFollowUpActions | None = None,
    stock_store: StockStore | None = None,
    blanket_actions: BlanketActions | None = None,
    order_loader: Callable[[str], PurchaseOrder | None] | None = None,
    job_loader: Callable[[str], Job | None] | None = None,
    server_workspace: bool = False,
) -> MasterScheduleFrame:
    """Build this module's screen inside ``parent``; callers pack/grid the returned frame.

    ``on_deliver(purchase_order_id, line_id)`` lets the host open a line in Invoice Builder, and
    ``on_open_part(customer, part_number, revision, part_build_id)`` in Part Builder.
    ``on_open_po(purchase_order_id)`` opens the exact saved order in PO Builder, even when
    multiple releases share the same customer PO number.
    ``on_open_invoice(invoice_id)`` reopens a line's existing invoice in Invoice Builder.
    ``limited=True`` shows only the Calendar and Board tabs, without prices or billing actions.
    ``on_open_quote(quote_id)`` opens a quote from the Quotes tab in Quote Builder.
    ``on_show_crystal_ball(parts, source)`` opens Projections for exact customer/part/revision triples.
    ``schedule_comment_saver(line_id, comment)`` routes schedule comment saves through an API client.
    ``schedule_store`` handles status changes and line closures; ``invoice_store`` loads invoices
    and records payments. Both default to the local stores.
    """
    return MasterScheduleFrame(parent, on_deliver=on_deliver, on_open_part=on_open_part,
                               on_open_po=on_open_po, on_open_invoice=on_open_invoice,
                               on_open_job=on_open_job, limited=limited, on_open_quote=on_open_quote,
                               on_show_crystal_ball=on_show_crystal_ball,
                               schedule_rows_loader=schedule_rows_loader,
                               schedule_comment_saver=schedule_comment_saver,
                               schedule_store=schedule_store, invoice_store=invoice_store,
                               board_store=board_store, capacity_store=capacity_store,
                               quote_store=quote_store, quote_follow_up_store=quote_follow_up_store,
                               stock_store=stock_store, blanket_actions=blanket_actions,
                               order_loader=order_loader, job_loader=job_loader,
                               server_workspace=server_workspace)


def add_menu(menu_bar: Menu, dialog_parent: Widget) -> None:
    schedule_menu = Menu(menu_bar, tearoff=False)
    schedule_menu.add_command(label="(No additional settings yet)", state="disabled")
    menu_bar.add_cascade(label="Master Schedule", menu=schedule_menu)
