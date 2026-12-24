"""Master Schedule screen: every open PO line, from order through delivery, invoice and payment."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from typing import Protocol

from crystal_ball.persistence import CrystalBallStore
from qms_common.part_stock import StockStore
from invoicing.document_packet import DocumentPart, gather_documents
from invoicing.invoice_model import Invoice
from invoicing.payment_gui import PaymentDialog
from invoicing.persistence import InvoiceStore
from job_traveler.folders import ensure_job_folder_by_id
from job_traveler.job_model import Job, JobTraveler
from job_traveler.persistence import JobStore
from part_builder.folders import ensure_part_build_folder_by_id, ensure_revision_folder
from po_builder.folders import ensure_purchase_order_folder_by_id
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common.column_layout import ColumnLayout
from qms_common.database import DatabaseError, database_signature
from qms_common.document_records import job_summaries
from qms_common.folder_actions import open_record_folder
from qms_common.generated_files import show_generated_files
from qms_common.gui_helpers import center_window
from qms_common.inspection_documents import inspection_ready
from qms_common.pill_switch import PillSwitch
from qms_common.report_widgets import refit_scroll_area
from qms_common.search_field import SearchField, SearchResult, matching_records
from qms_common.theme import add_theme_listener

from .persistence import ScheduleStore
from .blanket_closeout import BlanketCloseoutPlan, build_closeout_plan, save_closeout
from .blanket_traveler import (
    BlanketSnapshot,
    BlanketTravelerPlan,
    load_fresh_blanket,
    plan_blanket_traveler,
    save_to_downloads,
    validate_run_quantity,
)
from .calendar_view import QUOTES, CalendarEntry, QuoteReminder, ScheduleCalendar
from .board_store import BoardStoreActions
from .board_view import ShopBoard
from .capacity import MachineCapacityActions
from .quotes_view import ALL_OPEN, FollowUpQuoteLookup, QuoteFollowUpActions, QuotesView, filter_quotes, needs_follow_up
from .schedule_model import (
    ALL_STATUSES,
    BLANKET,
    BLANKET_EXPIRING_DAYS,
    INTERNAL,
    SCHEDULE_COLOR_ROLES,
    TAG_DONE,
    TAG_LATE,
    TAG_SOON,
    TAG_STOCKED,
    BlanketLine,
    InvoiceRef,
    OrderProgress,
    ScheduleRow,
    apply_stock,
    blanket_lines,
    filter_rows,
    highest_priority_tag,
    manual_status_choices,
    sort_key,
    summarize,
    summarize_blankets,
)

_ANY = "(All)"
_AUTOMATIC = "(Automatic)"
_BILLING_STATUSES = ("NOT INVOICED", "PARTIAL", "INVOICED", "PAID", INTERNAL)
_BY_JOB, _BY_PO = "By Job", "By PO"
_PO_PREFIX = "order:"

# (column id, heading, width, anchor)
_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("due", "Due", 90, tk.CENTER),
    ("customer", "Customer", 130, tk.W),
    ("part", "Part #", 140, tk.W),
    ("rev", "Rev", 45, tk.CENTER),
    ("po", "PO #", 110, tk.W),
    ("assembly", "Assembly / Order Line", 200, tk.W),
    ("order_type", "Order Type", 95, tk.W),
    ("blanket_po", "Parent Blanket", 110, tk.W),
    ("qty", "Qty", 55, tk.E),
    ("invoiced", "Inv'd", 55, tk.E),
    ("status", "Status / Traveler", 210, tk.CENTER),
    ("readiness", "Components (info)", 125, tk.CENTER),
    ("billing", "Billing", 120, tk.CENTER),
    ("days", "Days", 55, tk.E),
    ("unit", "Unit $", 80, tk.E),
    ("total", "Total $", 90, tk.E),
    ("invoice", "Invoice", 110, tk.W),
    ("inv_date", "Inv Date", 90, tk.CENTER),
    ("terms", "Terms", 70, tk.CENTER),
    ("inv_due", "Inv Due", 100, tk.CENTER),
    ("comment", "Comment", 220, tk.W),
)

_JOB_COLUMNS = tuple(name for name, *_ in _COLUMNS)
_PO_FIRST = ("due", "customer", "status", "billing", "invoice", "part", "rev", "qty")
_PO_COLUMNS = (*_PO_FIRST, *(name for name in _JOB_COLUMNS if name not in (*_PO_FIRST, "po")))

# Like the workbook's BLANKETS sheet: one row per blanket PO + part.
_BLANKET_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("customer", "Customer", 150, tk.W),
    ("part", "Part #", 120, tk.W),
    ("rev", "Rev", 50, tk.CENTER),
    ("po", "PO #", 90, tk.W),
    ("qty", "Blanket Qty", 110, tk.E),
    ("released", "Released", 80, tk.E),
    ("delivered", "Invoiced", 85, tk.E),
    ("remaining", "Remaining", 105, tk.E),
    ("stock", "Stock", 70, tk.E),
    ("counted", "Counted", 115, tk.CENTER),
    ("to_make", "To Make", 85, tk.E),
    ("used", "Used", 60, tk.E),
    ("unit", "Unit $", 75, tk.E),
    ("value", "Remaining $", 120, tk.E),
    ("last", "Last Release", 110, tk.CENTER),
    ("end", "Ends", 110, tk.CENTER),
    ("days", "Days Left", 95, tk.E),
)


def _blanket_sort_value(blanket: BlanketLine, column: str, today: date):
    days = blanket.days_left(today)
    values = {
        "customer": blanket.customer.casefold(),
        "part": blanket.part_number.casefold(),
        "rev": blanket.revision.casefold(),
        "po": blanket.display_number.casefold(),
        "qty": blanket.blanket_quantity,
        "released": blanket.released,
        "delivered": blanket.delivered,
        "remaining": blanket.remaining,
        "stock": (blanket.stock is None, blanket.stock or 0),
        "counted": (not blanket.stock_checked, blanket.stock_checked),
        "to_make": blanket.to_make,
        "used": (blanket.blanket_quantity - blanket.remaining) / blanket.blanket_quantity
        if blanket.blanket_quantity else 0.0,
        "unit": blanket.unit_price or 0.0,
        "value": blanket.remaining_value,
        "last": blanket.last_release,
        "end": (not blanket.end_date, blanket.end_date),
        "days": (days is None, days or 0),
    }
    return values[column]


def _money(value: float | None) -> str:
    return "" if value is None else f"{value:,.2f}"


def _sort_value(row: ScheduleRow, column: str, today: date):
    latest = row.latest_invoice
    values = {
        "due": sort_key(row),
        "customer": row.customer.casefold(),
        "part": row.part_number.casefold(),
        "rev": row.revision.casefold(),
        "po": row.display_number.casefold(),
        "assembly": row.assembly_context.casefold(),
        "order_type": row.order_type,
        "blanket_po": row.blanket_po_number.casefold(),
        "qty": row.quantity,
        "invoiced": row.quantity_invoiced,
        "status": ALL_STATUSES.index(row.status),
        "readiness": (row.component_count, row.components_ready),
        "billing": _BILLING_STATUSES.index(row.billing_status),
        "days": (row.days_until_due(today) is None, row.days_until_due(today) or 0),
        "unit": row.unit_price or 0.0,
        "total": row.total_price or 0.0,
        "invoice": latest.invoice_number if latest else "",
        "inv_date": latest.date if latest else "",
        "terms": latest.terms if latest else "",
        "inv_due": (latest.due_date or "") if latest else "",
        "comment": row.comment.casefold(),
    }
    return values[column]


class ScheduleActions(Protocol):
    def set_manual_status(self, line_id: str, manual_status: str, *, expected: str) -> None: ...
    def set_line_closed(self, line_id: str, closed: bool) -> None: ...
    def close_confirmed_lines(self, line_ids: list[str]) -> None: ...


class ScheduleInvoices(Protocol):
    def load(self, entity_id: str) -> Invoice | None: ...
    def record_payment(
        self, invoice_ids: list[str], paid_date: str, payment_method: str = "", payment_document: str = "",
        *, expected_payments: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None: ...


class BlanketActions(Protocol):
    def existing_closeout(self, po_id: str) -> tuple[str, str] | None: ...
    def preview_closeout(self, po_id: str) -> BlanketCloseoutPlan: ...
    def save_closeout(self, plan: BlanketCloseoutPlan) -> str: ...
    def temporary_traveler(self, key: str) -> BlanketTravelerPlan: ...


class MasterScheduleFrame(ttk.Frame):
    # Shared by every schedule screen until Open ERP exits; never saved to settings.
    _skip_close_confirmation = False

    def __init__(
        self,
        parent: tk.Misc,
        on_deliver: Callable[[str, str], None] | None = None,
        on_open_part: Callable[[str, str, str, str], None] | None = None,
        on_open_po: Callable[[str], None] | None = None,
        on_open_invoice: Callable[[str], None] | None = None,
        on_open_job: Callable[[str, str], None] | None = None,
        limited: bool = False,
        on_open_quote: Callable[[str], None] | None = None,
        on_show_crystal_ball: Callable[[list[tuple[str, str, str]], str], None] | None = None,
        schedule_rows_loader: Callable[[], list[ScheduleRow]] | None = None,
        *,
        schedule_comment_saver: Callable[[str, str], None] | None = None,
        schedule_store: ScheduleActions | None = None,
        invoice_store: ScheduleInvoices | None = None,
        api_preview: bool = False,
        server_workspace: bool = False,
        board_store: BoardStoreActions | None = None,
        capacity_store: MachineCapacityActions | None = None,
        quote_store: FollowUpQuoteLookup | None = None,
        quote_follow_up_store: QuoteFollowUpActions | None = None,
        stock_store: StockStore | None = None,
        blanket_actions: BlanketActions | None = None,
        order_loader: Callable[[str], PurchaseOrder | None] | None = None,
        job_loader: Callable[[str], Job | None] | None = None,
    ) -> None:
        if api_preview and (schedule_rows_loader is None or limited):
            raise ValueError("An API schedule preview requires a row loader and the Schedule tab.")
        super().__init__(parent, padding=16)
        # Shop-floor view: only the Calendar and Board tabs, with no prices or billing actions.
        self._limited = limited
        # Called with (purchase_order_id, line_id) to open the line in Invoice Builder. Only the
        # master front end can switch modules; standalone still supports quick delivery.
        self._on_deliver = on_deliver
        # Called with (customer, part_number, revision, part_build_id) to open Part Builder.
        self._on_open_part = on_open_part
        self._on_open_po = on_open_po
        # Called with an invoice id to reopen an existing invoice (e.g. to override its prices).
        self._on_open_invoice = on_open_invoice
        self._on_open_job = on_open_job
        self.on_traveler_saved: Callable[[Job, JobTraveler], tuple[Path | None, str]] | None = None
        # Called with a quote id to open that quote in Quote Builder.
        self._on_open_quote = on_open_quote
        self._on_show_crystal_ball = on_show_crystal_ball
        self._schedule_rows_loader = schedule_rows_loader
        self._schedule_comment_saver = schedule_comment_saver
        self._schedule_store = schedule_store if schedule_store is not None else ScheduleStore
        self._invoice_store = invoice_store if invoice_store is not None else InvoiceStore
        self._api_preview = api_preview
        self._server_workspace = server_workspace
        self._board_store = board_store
        self._capacity_store = capacity_store
        self._quote_store = quote_store
        self._quote_follow_up_store = quote_follow_up_store
        self._stock_store = stock_store if stock_store is not None else CrystalBallStore
        self._blanket_actions = blanket_actions
        self._order_loader = order_loader
        self._job_loader = job_loader
        self._all_rows: list[ScheduleRow] = []
        self._quote_records: list[dict[str, str]] = []
        self._blankets: list[BlanketLine] = []
        self._stock_error = False
        self._sort_column = "due"
        self._sort_reverse = False
        self._po_open: dict[str, bool] = {}
        self._last_po_filter: tuple[str, ...] | None = None
        self._loaded_signature: tuple[object, ...] | None = None
        self._build_ui()
        self.refresh()
        # Refresh whenever the tab is shown again, e.g. after invoicing in Invoice Builder.
        if not self._api_preview:
            self.bind("<Map>", lambda event: self._refresh_if_changed() if event.widget is self else None)

    # ==================================================
    # UI
    # ==================================================

    def _build_ui(self) -> None:
        filters = ttk.Frame(self)
        filters.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(filters, text="Search").pack(side=tk.LEFT)
        self.search_var = tk.StringVar()
        self.search_entry = SearchField(
            filters, textvariable=self.search_var, width=24,
            search=self._search_records, on_pick=self._pick_record,
        )
        self.search_entry.pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(filters, text="Customer").pack(side=tk.LEFT)
        self.customer_var = tk.StringVar(value=_ANY)
        self.customer_combo = ttk.Combobox(filters, textvariable=self.customer_var, width=22, state="readonly")
        self.customer_combo.pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(filters, text="Production").pack(side=tk.LEFT)
        self.status_var = tk.StringVar(value=_ANY)
        ttk.Combobox(
            filters, textvariable=self.status_var, width=12, state="readonly", values=(_ANY, *ALL_STATUSES)
        ).pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(filters, text="Billing").pack(side=tk.LEFT)
        self.billing_var = tk.StringVar(value=_ANY)
        ttk.Combobox(
            filters, textvariable=self.billing_var, width=13, state="readonly",
            values=(_ANY, *_BILLING_STATUSES),
        ).pack(side=tk.LEFT, padx=(6, 16))
        if self._limited:
            for widget in filters.winfo_children()[-2:]:
                widget.pack_forget()
        self.show_closed_var = tk.BooleanVar(value=self._api_preview)
        ttk.Checkbutton(
            filters, text="Show closed", variable=self.show_closed_var, command=self.refresh
        ).pack(side=tk.LEFT)
        ttk.Button(filters, text="Refresh", command=self.refresh).pack(side=tk.RIGHT)
        for variable in (self.search_var, self.customer_var, self.status_var, self.billing_var):
            variable.trace_add("write", lambda *_args: self._populate())

        self.summary_label = ttk.Label(self, text="", justify=tk.LEFT)
        self.summary_label.pack(fill=tk.X, pady=(0, 8))
        # The summary grows with the data; wrap it to the window instead of clipping the end.
        self.summary_label.bind("<Configure>", self._wrap_summary)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        schedule_tab = ttk.Frame(self.notebook, padding=(0, 8, 0, 0))
        self.notebook.add(schedule_tab, text="Schedule")
        if not self._api_preview:
            blankets_tab = ttk.Frame(self.notebook, padding=(0, 8, 0, 0))
            self.notebook.add(blankets_tab, text="Blankets")
            self.notebook.bind("<<NotebookTabChanged>>", self._tab_changed)
            if not self._server_workspace:
                self._build_blankets(blankets_tab)

        views = ttk.Frame(schedule_tab)
        views.pack(fill=tk.X, pady=(0, 6))
        self.schedule_view = tk.StringVar(self, value=_BY_JOB)
        self.view_switch = PillSwitch(views, self.schedule_view, (_BY_JOB, _BY_PO))
        self.view_switch.pack(side=tk.LEFT)
        if not self._api_preview:
            ttk.Button(views, text="Reset Column Order", command=self._reset_column_order).pack(side=tk.RIGHT)
        self.selection_hint = ttk.Label(
            views,
            text="Read-only API preview" if self._api_preview
            else "Ctrl/Shift-click lines to close together. Drag headers to reorder.",
            style="Hint.TLabel",
        )
        self.selection_hint.pack(side=tk.LEFT, padx=10)
        self.group_controls = ttk.Frame(views)
        for label, opened in (("Expand All", True), ("Collapse All", False)):
            button = ttk.Button(self.group_controls, text=label, command=lambda value=opened: self._expand_orders(value))
            button.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Label(self.group_controls,
                  text="Read-only API preview" if self._api_preview
                  else "Whole-order summaries. Drag headers to reorder.",
                  style="Hint.TLabel").pack(side=tk.LEFT, padx=10)

        table = ttk.Frame(schedule_tab)
        table.pack(fill=tk.BOTH, expand=True)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            table, columns=[column[0] for column in _COLUMNS], show="headings", selectmode="extended"
        )
        self.tree.heading("#0", text="PO / Line / Component", command=lambda: self._sort_by("po"))
        self.tree.column("#0", width=210, minwidth=80, stretch=False)
        for column_id, heading, width, anchor in _COLUMNS:
            self.tree.heading(column_id, text=heading, command=lambda c=column_id: self._sort_by(c))
            self.tree.column(column_id, width=width, minwidth=40, anchor=anchor, stretch=column_id == "comment")
        y_scroll = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.tree.yview)
        x_scroll = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        if not self._api_preview:
            self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_buttons())
            self.tree.bind("<Double-1>", self._schedule_double_click)
            self.tree.bind("<Button-3>", self._show_context_menu)
        self.column_layout = None if self._api_preview else ColumnLayout(self.tree)
        if self.column_layout is not None and not self._limited:
            self.column_layout.show("master-schedule-columns-job", _JOB_COLUMNS)
        add_theme_listener(self.tree, self._apply_tree_colors)
        self.schedule_view.trace_add("write", lambda *_: self._switch_schedule_view())
        if self._api_preview:
            actions = ttk.Frame(schedule_tab)
            actions.pack(fill=tk.X, pady=(8, 0))
            self.comment_button = None
            if self._schedule_comment_saver is not None:
                self.comment_button = ttk.Button(
                    actions, text="Edit Comment...", command=self._edit_comment, state=tk.DISABLED,
                )
                self.comment_button.pack(side=tk.LEFT)
            self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_buttons())
            self._update_buttons()
            return

        actions = ttk.Frame(schedule_tab)
        actions.pack(fill=tk.X, pady=(8, 0))
        self.set_status_button = ttk.Button(actions, text="Set Status...", command=self._set_status)
        self.open_button = ttk.Menubutton(actions, text="Open...")
        self.open_menu = tk.Menu(self.open_button, tearoff=False, postcommand=self._populate_open_menu)
        self.open_button.configure(menu=self.open_menu)
        self.comment_button = ttk.Button(actions, text="Edit Comment...", command=self._edit_comment)
        self.payment_button = ttk.Button(actions, text="Record Payment...", command=self._mark_paid)
        self.close_button = ttk.Button(actions, text="Close Line", command=self._close_line)
        self.reopen_button = ttk.Button(actions, text="Reopen Line", command=self._reopen_line)
        buttons = [
            self.open_button,
            self.set_status_button,
            self.comment_button,
            self.payment_button,
            self.close_button,
            self.reopen_button,
        ]
        for index, button in enumerate(buttons):
            button.pack(side=tk.LEFT, padx=(0 if index == 0 else 8, 0))
        if self._server_workspace:
            self.open_button.pack_forget()
            self.payment_button.pack_forget()
        ttk.Label(
            actions,
            text="Red = late or invoice past due   Amber = due within 5 days   Gray = production finished   "
            "Blue = blanket   Green = unpaid invoice due within 5 days",
            style="Hint.TLabel",
        ).pack(side=tk.RIGHT)
        self._update_buttons()
        self.quotes_view = QuotesView(
            self.notebook, self._on_open_quote, self._quotes_due_changed, on_records=self._quotes_refreshed,
            quote_store=self._quote_store, follow_up_store=self._quote_follow_up_store,
        )
        self.notebook.add(self.quotes_view, text="Quotes")
        self.calendar_view = ScheduleCalendar(
            self.notebook, self._show_calendar_context, show_quotes=not self._limited and not self._server_workspace,
        )
        self.notebook.add(self.calendar_view, text="Calendar")
        self.calendar_view.mode_var.trace_add("write", lambda *_: self._update_summary(date.today()))
        self.board_view = ShopBoard(
            self.notebook, self.refresh, self._board_open_job,
            board_store=self._board_store, capacity_store=self._capacity_store,
        )
        self.notebook.add(self.board_view, text="Board")
        if self._server_workspace:
            self.notebook.hide(blankets_tab)
            self.notebook.hide(self.quotes_view)
        if self._limited:
            self.notebook.hide(schedule_tab)
            self.notebook.hide(blankets_tab)
            self.notebook.hide(self.quotes_view)
            self.notebook.select(self.calendar_view)

    def _quotes_due_changed(self, count: int) -> None:
        self.notebook.tab(self.quotes_view, text=f"Quotes ({count} due)" if count else "Quotes")

    def _quotes_refreshed(self, records: list[dict[str, str]]) -> None:
        self._quote_records = [] if self._limited else records
        self._update_customer_choices()
        self.calendar_view.set_quotes(self._visible_quotes())
        self._update_summary(date.today())

    def _update_customer_choices(self) -> None:
        customers = {row.customer for row in self._all_rows if row.customer}
        customers.update(record["customer"] for record in self._visible_quotes(customer="", search="")
                         if record["customer"])
        choices = (_ANY, *sorted(customers, key=str.casefold))
        self.customer_combo.configure(values=choices)
        if self.customer_var.get() not in choices:
            self.customer_var.set(_ANY)

    def _visible_quotes(self, *, customer: str | None = None, search: str | None = None) -> list[dict[str, str]]:
        customer = self.customer_var.get() if customer is None else customer
        return filter_quotes(
            self._quote_records, status=ALL_OPEN, customer="" if customer == _ANY else customer,
            search=self.search_var.get() if search is None else search,
        )

    def _quotes_calendar_active(self) -> bool:
        return (not self._api_preview and not self._limited and self.notebook.select() == str(self.calendar_view)
                and self.calendar_view.mode_var.get() == QUOTES)

    def _board_open_job(self, row: ScheduleRow) -> None:
        if self._on_open_job is None:
            messagebox.showinfo("Job Builder", "Job Builder is not available here.", parent=self)
            return
        try:
            self._on_open_job(row.purchase_order_id, row.line_id)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Job Builder", str(error), parent=self)

    def _tab_changed(self, _event=None) -> None:
        self._update_summary(date.today())
        if hasattr(self, "board_view") and self.notebook.select() == str(self.board_view):
            self.board_view.set_rows(self._visible_rows(), reload=False, source_rows=self._rows)

    def _build_blankets(self, parent: ttk.Frame) -> None:
        options = ttk.Frame(parent)
        options.pack(fill=tk.X, pady=(0, 8))
        self.show_used_blankets_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            options, text="Show used-up blankets", variable=self.show_used_blankets_var, command=self._populate_blankets
        ).pack(side=tk.LEFT)
        ttk.Label(
            options,
            text="Blanket parts are already sold: when the shop has room, run some of the remaining qty.",
            style="Hint.TLabel",
        ).pack(side=tk.LEFT, padx=(16, 0))

        table = ttk.Frame(parent)
        table.pack(fill=tk.BOTH, expand=True)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.blanket_tree = ttk.Treeview(
            table, columns=[column[0] for column in _BLANKET_COLUMNS], show="headings", selectmode="browse"
        )
        for column_id, heading, width, anchor in _BLANKET_COLUMNS:
            self.blanket_tree.heading(column_id, text=heading, command=lambda c=column_id: self._sort_blankets_by(c))
            self.blanket_tree.column(column_id, width=width, minwidth=40, anchor=anchor, stretch=column_id == "customer")
        y_scroll = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.blanket_tree.yview)
        x_scroll = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.blanket_tree.xview)
        self.blanket_tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.blanket_tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        self.blanket_tree.bind("<<TreeviewSelect>>", lambda _event: self._update_blanket_buttons())
        self.blanket_tree.bind("<Double-1>", lambda _event: self._show_blanket_on_schedule())
        add_theme_listener(self.blanket_tree, self._apply_blanket_colors)

        actions = ttk.Frame(parent)
        actions.pack(fill=tk.X, pady=(8, 0))
        self.blanket_schedule_button = ttk.Button(
            actions, text="Show on Schedule", command=self._show_blanket_on_schedule
        )
        self.blanket_schedule_button.pack(side=tk.LEFT)
        self.blanket_traveler_button = ttk.Button(
            actions, text="Temporary Traveler...", command=self._create_blanket_traveler
        )
        self.blanket_traveler_button.pack(side=tk.LEFT, padx=(8, 0))
        # Closeout creates an invoice, so it is only offered where Invoice Builder can open it.
        self.blanket_closeout_button: ttk.Button | None = None
        if self._on_open_invoice is not None:
            self.blanket_closeout_button = ttk.Button(
                actions, text="Close Blanket...", command=self._close_out_blanket
            )
            self.blanket_closeout_button.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(
            actions,
            text=f"Red = past its end date   Green = covered by stock   Amber = ends within {BLANKET_EXPIRING_DAYS} days"
            "   Gray = used up or closed out",
            style="Hint.TLabel",
        ).pack(side=tk.RIGHT)
        self._blanket_sort_column = "end"
        self._blanket_sort_reverse = False
        self._update_blanket_buttons()

    def _apply_blanket_colors(self, colors: dict[str, str]) -> None:
        self.blanket_tree.tag_configure(TAG_LATE, foreground=colors["warning"])
        self.blanket_tree.tag_configure(TAG_SOON, foreground=colors["purchase_stock"])
        self.blanket_tree.tag_configure(TAG_DONE, foreground=colors["note"])
        self.blanket_tree.tag_configure(TAG_STOCKED, foreground=colors["success"])

    def _apply_tree_colors(self, colors: dict[str, str]) -> None:
        self.tree.tag_configure(
            "traveler_out_of_sync", foreground=colors["warning"], background=colors["button"],
            font=("", 9, "bold"),
        )
        for tag, role in SCHEDULE_COLOR_ROLES.items():
            self.tree.tag_configure(tag, foreground=colors[role])

    # ==================================================
    # Data
    # ==================================================

    def _signature(self) -> tuple[object, ...] | None:
        if self._schedule_rows_loader is not None:
            return None  # Local file timestamps cannot tell us when the server's schedule changed.
        signature = database_signature()
        # The date is part of it because overdue colours and days-left change at midnight.
        return None if signature is None else (signature, date.today())

    def _refresh_if_changed(self) -> None:
        signature = self._signature()
        if signature is None or signature != self._loaded_signature:
            self.refresh()

    def refresh(self) -> None:
        # Taken before loading, so a write that lands mid-load still triggers the next refresh.
        if not self._api_preview:
            self._loaded_signature = self._signature()
            self.board_view.invalidate()
        try:
            # Closed rows are always loaded: closed releases still count on the Blankets tab.
            self._all_rows = (
                self._schedule_rows_loader()
                if self._schedule_rows_loader is not None
                else ScheduleStore.load_rows(include_closed=True, include_components=True)
            )
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Master Schedule", f"Could not load the schedule:\n{error}", parent=self)
            self._all_rows = []
            self._loaded_signature = None
        show_closed = self.show_closed_var.get()
        self._rows = [row for row in self._all_rows if show_closed or not row.closed]
        if self._api_preview:
            self._update_customer_choices()
            self._populate()
            return
        if not self._server_workspace:
            self._blankets = blanket_lines(self._all_rows)
            self._stock_error = False
            try:
                apply_stock(self._blankets, self._stock_store.stock_counts())
            except (RuntimeError, OSError, DatabaseError):
                self._stock_error = True
            if not self._limited:
                self.quotes_view.refresh()
            else:
                self._update_customer_choices()
        else:
            self._update_customer_choices()
        self._populate()

    def _visible_rows(self, *, search: str | None = None,
                      source_rows: list[ScheduleRow] | None = None) -> list[ScheduleRow]:
        customer = self.customer_var.get()
        status = self.status_var.get()
        rows = filter_rows(
            self._rows if source_rows is None else source_rows,
            search=self.search_var.get() if search is None else search,
            customer="" if customer == _ANY else customer,
            status="" if status == _ANY else status,
        )
        billing = self.billing_var.get()
        if billing != _ANY:
            rows = [row for row in rows if row.billing_status == billing]
        today = date.today()
        return sorted(rows, key=lambda row: _sort_value(row, self._sort_column, today), reverse=self._sort_reverse)

    def _search_records(self, query: str) -> list[SearchResult]:
        if self._quotes_calendar_active():
            return matching_records(
                query, [dict(record, id=record["quote_id"]) for record in self._visible_quotes(search="")],
                value_key="quote_number", label_keys=("quote_number", "customer", "parts", "salesperson"),
            )
        records = [
            dict(id=row.line_id, po=row.display_number, part=row.part_number, revision=row.revision,
                 customer=row.customer, status=row.status, billing=row.billing_status,
                 location=row.board_location, comment=row.comment,
                 assembly=row.assembly_context,
                 invoice=" ".join(invoice.invoice_number for invoice in row.invoices))
            for row in self._visible_rows(search="")
        ] + ([] if self._api_preview or self._limited else [
            dict(id=row.key, po=row.display_number, part=row.part_number, revision=row.revision,
                 customer=row.customer, status="Blanket")
            for row in self._visible_blankets(search="")
        ])
        return matching_records(
            query, records, value_key="po",
            label_keys=("po", "part", "revision", "customer", "assembly", "status", "billing", "location", "invoice", "comment"),
        )

    def _pick_record(self, result: SearchResult) -> None:
        if self._quotes_calendar_active():
            records = {record["quote_id"]: record for record in self._visible_quotes(search="")}
            if result.id not in records:
                raise ValueError("This quote no longer matches the filters. Refresh and search again.")
            reminder = QuoteReminder(records[result.id])
            if reminder.due is not None:
                self.calendar_view.month = reminder.due.replace(day=1)
            self.search_var.set(result.value)
            return
        if not any(row.id == result.id for row in self._search_records("")):
            raise ValueError("This schedule record no longer matches the filters. Refresh and search again.")
        self.search_var.set(result.value)
        if self._limited:
            # The Schedule and Blankets tabs stay hidden; the search text filters Calendar and Board.
            return
        tree = self.tree if self._api_preview or self.tree.exists(result.id) else self.blanket_tree
        self.notebook.select(0 if tree == self.tree else 1)
        tree.selection_set(result.id)
        tree.focus(result.id)
        tree.see(result.id)

    def _reset_column_order(self) -> None:
        if self.column_layout is not None:
            self.column_layout.reset()

    def _switch_schedule_view(self) -> None:
        if self.schedule_view.get() == _BY_PO:
            self.selection_hint.pack_forget()
            self.group_controls.pack(side=tk.LEFT)
            self.tree.configure(show="tree headings", selectmode="extended" if self._on_show_crystal_ball else "browse")
            if self.column_layout is not None:
                self.column_layout.show("master-schedule-columns-po", _PO_COLUMNS)
            else:
                self.tree.configure(displaycolumns=_PO_COLUMNS)
            self.tree.heading("due", text="Next due / Due")
        else:
            self.group_controls.pack_forget()
            self.selection_hint.pack(side=tk.LEFT, padx=10)
            self.tree.configure(show="headings", selectmode="extended")
            if self.column_layout is not None:
                self.column_layout.show("master-schedule-columns-job", _JOB_COLUMNS)
            else:
                self.tree.configure(displaycolumns=_JOB_COLUMNS)
            self.tree.heading("due", text="Due")
        self._populate_schedule(self._visible_rows(), date.today())
        self._update_buttons()

    def _expand_orders(self, opened: bool) -> None:
        selected = self.tree.selection()
        if not opened and selected:
            parents = []
            for item in selected:
                while self.tree.parent(item):
                    item = self.tree.parent(item)
                if item not in parents:
                    parents.append(item)
            self.tree.selection_set(parents)
            self.tree.focus(parents[0])
        pending = list(self.tree.get_children())
        while pending:
            item = pending.pop()
            children = self.tree.get_children(item)
            if children:
                self.tree.item(item, open=opened)
                self._po_open[item] = opened
                pending.extend(children)
        self._update_buttons()

    def _schedule_double_click(self, event: tk.Event) -> str | None:
        if self.column_layout is not None and self.tree.identify_region(event.x, event.y) == "heading":
            return self.column_layout.press(event)
        item = self.tree.identify_row(event.y)
        if item and not item.startswith(_PO_PREFIX) and self.tree.identify_region(event.x, event.y) == "cell":
            self._edit_comment()
        return None

    def _populate_schedule(self, rows: list[ScheduleRow], today: date) -> None:
        selected = self.tree.selection()
        focus = self.tree.focus()
        roots = self.tree.get_children()
        if any(item.startswith(_PO_PREFIX) for item in roots):
            pending = list(roots)
            while pending:
                item = pending.pop()
                children = self.tree.get_children(item)
                if children:
                    self._po_open[item] = bool(self.tree.item(item, "open"))
                    pending.extend(children)
        self.tree.delete(*roots)
        grouped = self.schedule_view.get() == _BY_PO
        if grouped:
            all_by_id = {row.line_id: row for row in self._all_rows}
            by_job = {row.job_id: row for row in self._all_rows if row.job_id}
            shown = {row.line_id: row for row in rows}

            def parent_line(row: ScheduleRow) -> str:
                parent = by_job.get(row.parent_job_id)
                return parent.line_id if parent else row.root_line_id

            for row in rows:
                visited = {row.line_id}
                while row.is_component_job:
                    parent = all_by_id.get(parent_line(row))
                    if parent is None or parent.line_id in visited:
                        break
                    visited.add(parent.line_id)
                    shown[parent.line_id] = parent
                    row = parent
            rows = sorted(shown.values(), key=lambda row: _sort_value(row, self._sort_column, today),
                          reverse=self._sort_reverse)
            visible: dict[str, list[ScheduleRow]] = {}
            for row in rows:
                visible.setdefault(row.purchase_order_id, []).append(row)
            full: dict[str, list[ScheduleRow]] = {po: [] for po in visible}
            for row in self._all_rows:
                if row.purchase_order_id in full:
                    full[row.purchase_order_id].append(row)
            progress = {po: OrderProgress.from_lines(lines) for po, lines in full.items()}
            orders = list(visible)
            if self._sort_column == "due":
                undated = date.min if self._sort_reverse else date.max
                orders.sort(key=lambda po: progress[po].next_due or undated, reverse=self._sort_reverse)
            filters = (self.search_var.get().strip(), self.customer_var.get(), self.status_var.get(), self.billing_var.get())
            expand_matches = filters != ("", _ANY, _ANY, _ANY) and filters != self._last_po_filter
            self._last_po_filter = filters
            for po in orders:
                row = visible[po][0]
                summary = progress[po]
                item = _PO_PREFIX + po
                tag = highest_priority_tag({line.tag(today) for line in full[po]})
                self.tree.insert("", tk.END, iid=item, text=row.display_number,
                                 tags=(tag,) if tag else (),
                                 open=expand_matches or self._po_open.get(item, False))
                self.tree.set(item, "customer", row.customer)
                self.tree.set(item, "due", summary.next_due.isoformat() if summary.next_due else "")
                self.tree.set(item, "status", f"{summary.complete} of {summary.total} lines complete")
                self.tree.set(item, "billing", summary.billing)
                self.tree.set(item, "invoice", summary.invoice_numbers)
            children_by_parent: dict[str, list[ScheduleRow]] = {}
            for row in rows:
                parent = parent_line(row) if row.is_component_job else ""
                if parent not in shown:
                    parent = _PO_PREFIX + row.purchase_order_id
                children_by_parent.setdefault(parent, []).append(row)

            def insert_children(parent: str) -> None:
                for row in children_by_parent.get(parent, []):
                    tag = row.tag(today)
                    self.tree.insert(
                        parent, tk.END, iid=row.line_id,
                        text=row.part_number if row.is_component_job else f"Line {row.line_number}",
                        values=self._row_values(row, today), tags=(tag,) if tag else (),
                        open=expand_matches or self._po_open.get(row.line_id, False),
                    )
                    insert_children(row.line_id)

            for po in orders:
                insert_children(_PO_PREFIX + po)
        else:
            for row in rows:
                tag = row.tag(today)
                self.tree.insert("", tk.END, iid=row.line_id, values=self._row_values(row, today),
                                 tags=(tag,) if tag else ())
        retained = [item for item in selected if self.tree.exists(item)]
        if retained:
            focus = focus if focus in retained else retained[0]
            self.tree.selection_set([focus] if grouped and self._on_show_crystal_ball is None else retained)
            self.tree.focus(focus)
            self.tree.see(focus)

    def _populate(self) -> None:
        today = date.today()
        rows = self._visible_rows()
        self._populate_schedule(rows, today)
        if self._api_preview:
            closed = sum(row.closed for row in rows)
            held_or_cancelled = sum(bool(row.cancellation_state) for row in rows)
            action_summary = f"   |   {held_or_cancelled:,} on hold or cancelled" if held_or_cancelled else ""
            self.summary_label.configure(
                text=f"{len(rows):,} matching lines   |   {len(rows) - closed - held_or_cancelled:,} open   |   "
                     f"{closed:,} closed{action_summary}"
            )
            self._update_buttons()
            return
        if self._server_workspace:
            invoice_rows = [row for row in rows if row.invoices]
            self.calendar_view.set_rows(rows, invoice_rows=invoice_rows, quote_records=[])
            if self.notebook.select() == str(self.board_view) or (
                self.board_view._display is not None and self.board_view._display.winfo_exists()
            ):
                self.board_view.set_rows(rows, reload=False, source_rows=self._rows)
            self._update_summary(today)
            self._update_buttons()
            return
        self._populate_blankets()
        invoice_rows = list(self._rows)
        visible_ids = {row.line_id for row in invoice_rows}
        invoice_rows.extend(row for row in self._all_rows if row.line_id not in visible_ids
                            and row.closed and row.invoices and not row.unpaid_invoices)
        self.calendar_view.set_rows(rows,
                                    invoice_rows=self._visible_rows(source_rows=invoice_rows),
                                    quote_records=self._visible_quotes())
        if self.notebook.select() == str(self.board_view) or (
            self.board_view._display is not None and self.board_view._display.winfo_exists()
        ):
            self.board_view.set_rows(rows, reload=False, source_rows=self._rows)
        self._update_summary(today)
        self._update_buttons()

    def _visible_blankets(self, *, search: str | None = None) -> list[BlanketLine]:
        customer = self.customer_var.get()
        needle = (self.search_var.get() if search is None else search).strip().casefold()
        result = []
        for blanket in self._blankets:
            if not blanket.is_open and not self.show_used_blankets_var.get():
                continue
            if customer != _ANY and blanket.customer.casefold() != customer.casefold():
                continue
            if needle and not any(
                needle in text.casefold() for text in (blanket.part_number, blanket.display_number, blanket.customer)
            ):
                continue
            result.append(blanket)
        today = date.today()
        return sorted(
            result,
            key=lambda blanket: _blanket_sort_value(blanket, self._blanket_sort_column, today),
            reverse=self._blanket_sort_reverse,
        )

    def _populate_blankets(self) -> None:
        selected = self.blanket_tree.selection()
        self.blanket_tree.delete(*self.blanket_tree.get_children())
        today = date.today()
        for blanket in self._visible_blankets():
            tag = blanket.tag(today)
            days = blanket.days_left(today)
            used = blanket.blanket_quantity - blanket.remaining
            self.blanket_tree.insert(
                "",
                tk.END,
                iid=blanket.key,
                values=(
                    blanket.customer,
                    blanket.part_number,
                    blanket.revision,
                    blanket.display_number,
                    f"{blanket.blanket_quantity:,}",
                    f"{blanket.released:,}",
                    f"{blanket.delivered:,}",
                    f"{blanket.remaining:,}",
                    "" if blanket.stock is None else f"{blanket.stock:,}",
                    blanket.stock_checked,
                    f"{blanket.to_make:,}" if blanket.is_open else "",
                    f"{used * 100 // blanket.blanket_quantity}%" if blanket.blanket_quantity else "",
                    _money(blanket.unit_price),
                    _money(blanket.remaining_value),
                    blanket.last_release,
                    blanket.end_date,
                    "" if days is None or not blanket.is_open else days,
                ),
                tags=(tag,) if tag else (),
            )
        if selected and self.blanket_tree.exists(selected[0]):
            self.blanket_tree.selection_set(selected[0])
        self._update_blanket_buttons()

    def _sort_blankets_by(self, column: str) -> None:
        if self._blanket_sort_column == column:
            self._blanket_sort_reverse = not self._blanket_sort_reverse
        else:
            self._blanket_sort_column = column
            self._blanket_sort_reverse = column in (
                "qty", "released", "delivered", "remaining", "stock", "to_make", "used", "value"
            )
        self._populate_blankets()

    def _selected_blanket(self) -> BlanketLine | None:
        selection = self.blanket_tree.selection()
        if not selection:
            return None
        return next((blanket for blanket in self._blankets if blanket.key == selection[0]), None)

    def _update_blanket_buttons(self) -> None:
        blanket = self._selected_blanket()
        self.blanket_schedule_button.state(["!disabled"] if blanket is not None else ["disabled"])
        self.blanket_traveler_button.state(
            ["!disabled"] if blanket is not None and blanket.is_open else ["disabled"]
        )
        if self.blanket_closeout_button is not None:
            self.blanket_closeout_button.configure(
                text="Open Closeout Invoice" if blanket is not None and blanket.closed_out else "Close Blanket..."
            )
            self.blanket_closeout_button.state(["!disabled"] if blanket is not None else ["disabled"])

    def _close_out_blanket(self) -> None:
        """Finish the selected blanket PO with a closeout invoice, then open it in Invoice Builder."""
        blanket = self._selected_blanket()
        if blanket is None or self._on_open_invoice is None:
            return
        title = "Close Blanket"
        try:
            actions = self._blanket_actions
            existing = (actions.existing_closeout(blanket.purchase_order_id) if actions is not None
                        else InvoiceStore.closeout_invoices().get(blanket.purchase_order_id))
            if existing is not None:
                invoice_id, number = existing
                if messagebox.askyesno(
                    title, f"Blanket PO {blanket.display_number} was already closed out on invoice {number}."
                    "\n\nOpen that invoice?", parent=self,
                ):
                    self._on_open_invoice(invoice_id)
                return
            plan = (actions.preview_closeout(blanket.purchase_order_id) if actions is not None
                    else build_closeout_plan(blanket.purchase_order_id))
        except (ValueError, RuntimeError, OSError, DatabaseError) as error:
            messagebox.showerror(title, str(error), parent=self)
            return
        if not _BlanketCloseoutDialog(self, plan).confirmed:
            return
        try:
            invoice_id = actions.save_closeout(plan) if actions is not None else save_closeout(plan)
        except (ValueError, RuntimeError, OSError, DatabaseError) as error:
            messagebox.showerror(title, f"No closeout invoice was saved:\n{error}", parent=self)
            return
        self.refresh()
        inspection_notes = []
        if self.on_traveler_saved is not None:
            for planned in plan.jobs:
                job, traveler = planned.tree.job, planned.tree.traveler
                try:
                    path, note = self.on_traveler_saved(job, traveler)
                    if not inspection_ready(path, note):
                        inspection_notes.append(f"{job.part_number}: {note}")
                except (DatabaseError, RuntimeError, OSError, ValueError) as error:
                    inspection_notes.append(f"{job.part_number}: {error}")
        if inspection_notes:
            messagebox.showwarning(
                "Closeout Saved - Inspection Setup Needs Attention",
                f"Closeout invoice {plan.invoice.invoice_number} and its jobs were saved.\n\n"
                + "\n\n".join(inspection_notes)
                + "\n\nOpen the closeout job in Job Builder and Update Traveler to retry inspection setup. "
                "Existing inspection measurements are not replaced.",
                parent=self,
            )
        try:
            self._on_open_invoice(invoice_id)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror(
                title, f"Closeout invoice {plan.invoice.invoice_number} was saved, but could not be opened:\n{error}",
                parent=self,
            )

    def _create_blanket_traveler(self) -> None:
        """Print a temporary traveler to Downloads; nothing is saved to the database."""
        blanket = self._selected_blanket()
        if blanket is None:
            return
        title = "Temporary Blanket Traveler"
        try:
            if self._blanket_actions is not None:
                plan = self._blanket_actions.temporary_traveler(blanket.key)
            else:
                fresh, stock_unavailable = load_fresh_blanket(blanket.key, stock_store=self._stock_store)
                plan = plan_blanket_traveler(fresh, stock_unavailable=stock_unavailable)
        except (ValueError, RuntimeError, OSError, DatabaseError) as error:
            messagebox.showerror(title, str(error), parent=self)
            return
        dialog = _BlanketTravelerDialog(self, plan.snapshot)
        if dialog.quantity is None:
            return
        try:
            path = save_to_downloads(plan, dialog.quantity)
        except (RuntimeError, OSError) as error:
            messagebox.showerror(title, f"Could not save the traveler to Downloads:\n{error}", parent=self)
            return
        show_generated_files(
            self, title, path, folder=path.parent,
            erp_message="Temporary blanket traveler; no ERP copy is kept.",
            details="This is not an approved job traveler and has no inspection QR code.",
        )

    def _show_blanket_on_schedule(self) -> None:
        """Switch to the Schedule tab with the blanket's balance line selected (to Deliver, etc.)."""
        blanket = self._selected_blanket()
        if blanket is None:
            return
        line = next((row for row in blanket.balance_lines if not row.closed), blanket.balance_lines[0])
        self.notebook.select(0)
        if not self.tree.exists(line.line_id):
            self.search_var.set("")
            self.status_var.set(_ANY)
            self.billing_var.set(_ANY)
            self.customer_var.set(_ANY)
            if line.closed and not self.show_closed_var.get():
                self.show_closed_var.set(True)
                self.refresh()
        if self.tree.exists(line.line_id):
            self.tree.selection_set(line.line_id)
            self.tree.focus(line.line_id)
            self.tree.see(line.line_id)

    @staticmethod
    def _row_values(row: ScheduleRow, today: date) -> tuple:
        latest = row.latest_invoice
        days = row.days_until_due(today)
        inv_due = ""
        if latest is not None:
            inv_due = latest.due_date or "?"
            if latest.is_past_due(today):
                inv_due = f"! {inv_due}"
        invoice_text = ""
        if latest is not None:
            invoice_text = latest.invoice_number + (f" (+{len(row.invoices) - 1})" if len(row.invoices) > 1 else "")
        return (
            row.due_date,
            row.customer,
            row.part_number,
            row.revision,
            row.display_number,
            row.assembly_context,
            row.order_type,
            row.blanket_po_number,
            row.quantity,
            row.quantity_invoiced or "",
            row.status + (" / OUT OF SYNC" if row.traveler_out_of_sync and not row.cancellation_state else ""),
            row.readiness,
            row.billing_status,
            "" if days is None or row.is_finished else days,
            _money(row.unit_price),
            _money(row.total_price),
            invoice_text,
            latest.date if latest else "",
            latest.terms if latest else "",
            inv_due,
            row.comment,
        )

    def _wrap_summary(self, event) -> None:
        wrap = max(event.width - 8, 200)
        if str(self.summary_label.cget("wraplength")) != str(wrap):
            self.summary_label.configure(wraplength=wrap)
            refit_scroll_area(self.summary_label)

    def _update_summary(self, today: date) -> None:
        self._write_summary(today)
        # A longer or shorter summary changes how many lines it wraps to, and so the screen's height.
        refit_scroll_area(self.summary_label)

    def _write_summary(self, today: date) -> None:
        if self._quotes_calendar_active():
            records = self._visible_quotes()
            due = sum(needs_follow_up(record, today) for record in records)
            self.summary_label.configure(text=f"{len(records)} open quote follow-ups   |   {due} reminders due")
            return
        if hasattr(self, "board_view") and self.notebook.select() == str(self.board_view):
            self.summary_label.configure(
                text="Production follows the board; billing is separate. Invoice-ready cards have a finished, "
                     "reviewed route and full saved invoice coverage. Board moves do not change invoices/payments."
            )
            return
        if self.notebook.index(self.notebook.select()) == 1:
            totals = summarize_blankets(self._blankets)
            stock_text = (
                "Stock unavailable"
                if self._stock_error
                else f"From stock {totals.stock:,}   |   To make {totals.to_make:,}   |   "
                f"Covered by stock {totals.covered_count}"
            )
            self.summary_label.configure(
                text=(
                    f"Open blankets: {totals.open_count} parts on {totals.po_count} POs   |   "
                    f"Total qty {totals.blanket_quantity:,}   |   Released {totals.released:,}   |   "
                    f"Remaining {totals.remaining:,}   |   {stock_text}   |   "
                    f"Remaining value ${totals.remaining_value:,.2f}"
                )
            )
            return
        summary = summarize(self._rows, today)
        components = sum(row.is_component_job and not row.closed for row in self._rows)
        component_text = f"   |   Component jobs {components}" if components else ""
        if self._limited:
            self.summary_label.configure(
                text=f"{summary.line_count} open lines   |   Late {summary.late_count}   |   "
                     f"Due this week {summary.due_this_week}{component_text}"
            )
            return
        self.summary_label.configure(
            text=(
                f"{summary.line_count} open lines (production follows board; billing separate)   |   "
                f"Open value ${summary.open_value:,.2f}   |   "
                f"Late {summary.late_count}   |   Due this week {summary.due_this_week}   |   "
                f"Invoiced, not yet due ${summary.invoiced_not_due:,.2f}   |   "
                f"Past-due invoices {summary.past_due_invoice_count} (${summary.past_due_invoice_amount:,.2f})"
                f"{component_text}"
            )
        )

    def _sort_by(self, column: str) -> None:
        if self._sort_column == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_column = column
            self._sort_reverse = False
        self._populate()

    # ==================================================
    # Actions
    # ==================================================

    def _selected_row(self) -> ScheduleRow | None:
        selection = self.tree.selection()
        if len(selection) != 1:
            return None
        return next((row for row in self._rows if row.line_id == selection[0]), None)

    def _selected_rows(self) -> list[ScheduleRow]:
        selected = set(self.tree.selection())
        return [row for row in self._rows if row.line_id in selected]

    def _update_buttons(self) -> None:
        if self._api_preview:
            if self.comment_button is not None:
                self.comment_button.state(
                    ["!disabled"] if self._selected_row() is not None else ["disabled"]
                )
            return
        row = self._selected_row()
        open_row = row is not None and not row.closed and not row.cancellation_state

        def enable(button: ttk.Button | ttk.Menubutton, enabled: bool) -> None:
            button.state(["!disabled"] if enabled else ["disabled"])

        multiple = len(self.tree.selection()) > 1
        enable(self.open_button, len(self.tree.selection()) == 1)
        enable(self.set_status_button, open_row and bool(self._status_choices(row)))
        enable(self.comment_button, row is not None)
        enable(self.payment_button, row is not None and not row.closed and bool(row.unpaid_invoices))
        bulk_close = multiple and self.schedule_view.get() == _BY_JOB
        self.close_button.configure(text="Close Selected Lines..." if bulk_close else "Close Line")
        enable(self.close_button, any(line.can_close for line in self._selected_rows()) if bulk_close
               else open_row and row.can_close)
        enable(self.reopen_button, row is not None and row.closed and not row.is_component_job)

    def _open_entries(self, invoices: list[InvoiceRef] | None = None) -> list[tuple[str, Callable[[], None], bool] | None]:
        if self._server_workspace:
            return []
        if (order_id := self._selected_order_id()) is not None:
            entries = []
            if self._on_open_po is not None:
                entries.append(("Open in PO Builder...", self._open_in_po_builder, True))
            if self._on_open_invoice is not None:
                refs = [ref for row in self._all_rows if row.purchase_order_id == order_id for ref in row.invoices]
                entries.append(("Review Invoice...", lambda: self._open_invoice_refs(refs), bool(refs)))
            entries.append(("Open PO Folder", self._open_po_folder, True))
            return entries
        row = self._selected_row()
        entries = []
        if self._on_open_part is not None:
            entries.append(("Open in Part Builder...", self._open_in_part_builder, row is not None))
        if self._on_open_po is not None:
            entries.append(("Open in PO Builder...", self._open_in_po_builder, row is not None))
        if self._on_open_job is not None:
            entries.append(("Open in Job Builder...", self._open_in_job_builder,
                            row is not None and (row.order_type != "Blanket" or row.is_closed_out_balance)))
        if self._on_deliver is not None:
            enabled = (row is not None and not row.closed and not row.cancellation_state and row.order_type != "Blanket"
                       and not row.is_component_job and row.quantity_invoiced < row.quantity)
            entries.append(("Open in Invoice Builder...", self._deliver, enabled))
        if self._on_open_invoice is not None:
            if invoices is None:
                entries.append(("Review Invoice...", self._open_invoice, row is not None and bool(row.invoices)))
            else:
                entries.append(("Review Invoice...", lambda: self._open_invoice_refs(invoices), bool(invoices)))
        if entries:
            entries.append(None)
        entries.append(("Open PO Folder", self._open_po_folder, row is not None))
        entries.append(("Open Part Folder", self._open_part_folder, row is not None))
        entries.append(("Open Job Folder", self._open_job_folder, row is not None and row.has_job))
        entries.append(("Gather Documents...", self._gather_documents, row is not None))
        return entries

    def _populate_open_menu(self) -> None:
        self.open_menu.delete(0, tk.END)
        self._add_open_entries(self.open_menu)

    def _add_open_entries(self, menu: tk.Menu) -> None:
        for entry in self._open_entries():
            if entry is None:
                menu.add_separator()
                continue
            label, command, enabled = entry
            menu.add_command(label=label, command=command, state="normal" if enabled else "disabled")

    def _run(self, title: str, action) -> None:
        try:
            action()
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror(title, str(error), parent=self)
            return
        self.refresh()

    def _show_context_menu(self, event: tk.Event) -> None:
        line_id = self.tree.identify_row(event.y)
        if not line_id:
            return
        selected = self.tree.selection()
        if line_id.startswith(_PO_PREFIX):
            self.tree.selection_set(line_id)
            self.tree.focus(line_id)
            self._update_buttons()
            menu = tk.Menu(self, tearoff=False)
            self._add_open_entries(menu)
            order_id = line_id.removeprefix(_PO_PREFIX)
            lines = [row for row in self._all_rows if row.purchase_order_id == order_id]
            if not self._limited:
                menu.add_separator()
                menu.add_command(label="Close Eligible PO Lines...",
                                 command=lambda: self._close_batch(lines, f"PO {lines[0].display_number} (whole order)"),
                                 state="normal" if any(row.can_close for row in lines) else "disabled")
        elif not self._limited and len(selected) > 1 and line_id in selected:
            lines = self._selected_rows()
            menu = tk.Menu(self, tearoff=False)
            if self.schedule_view.get() == _BY_JOB:
                menu.add_command(label="Close Selected Lines...", command=lambda: self._close_batch(lines, "Selection"),
                                 state="normal" if any(row.can_close for row in lines) else "disabled")
        else:
            menu = self._line_context_menu(line_id)
            lines = self._selected_rows()
        if self._on_show_crystal_ball is not None and not self._limited:
            if menu.index(tk.END) is not None:
                menu.add_separator()
            menu.add_command(label="Show in Crystal Ball", command=lambda: self._show_parts_in_crystal_ball(lines))
        self._popup_menu(menu, event)

    def _show_parts_in_crystal_ball(self, rows: list[ScheduleRow]) -> None:
        if self._on_show_crystal_ball is None or not rows:
            return
        orders = {row.purchase_order_id for row in rows}
        source = f"PO {rows[0].display_number}" if len(orders) == 1 else f"{len(orders)} POs"
        try:
            self._on_show_crystal_ball([(row.customer, row.part_number, row.revision) for row in rows], source)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Show in Crystal Ball", str(error), parent=self)

    def _line_context_menu(self, line_id: str, parent: tk.Misc | None = None,
                           invoices: list[InvoiceRef] | None = None) -> tk.Menu:
        if not self.tree.exists(line_id):
            row = next(row for row in self._all_rows if row.line_id == line_id)
            menu = tk.Menu(parent if parent is not None else self, tearoff=False)
            if self._on_open_po is not None:
                menu.add_command(label="Open in PO Builder...",
                                 command=lambda: self._open_po(row.purchase_order_id))
            refs = row.invoices if invoices is None else invoices
            if self._on_open_invoice is not None:
                menu.add_command(label="Review Invoice...", command=lambda: self._open_invoice_refs(refs),
                                 state="normal" if refs else "disabled")

            def show_in_schedule():
                self.show_closed_var.set(True)
                self.refresh()
                if not self.tree.exists(line_id):
                    messagebox.showerror("Show in Schedule",
                                         "This line no longer matches the schedule filters or no longer exists.",
                                         parent=self)
                    return
                self.tree.selection_set(line_id)
                self.tree.focus(line_id)
                self.tree.see(line_id)
                self.notebook.select(0)
                self._update_buttons()

            if not self._limited:
                menu.add_command(label="Show in Schedule...", command=show_in_schedule)
            return menu
        self.tree.selection_set(line_id)
        self.tree.focus(line_id)
        self._update_buttons()

        menu = tk.Menu(parent if parent is not None else self, tearoff=False)

        def selected_action(command):
            def run():
                self.tree.selection_set(line_id)
                self.tree.focus(line_id)
                self._update_buttons()
                command()
            return run

        for entry in self._open_entries(invoices):
            if entry is None:
                menu.add_separator()
            else:
                label, command, enabled = entry
                menu.add_command(label=label, command=selected_action(command),
                                 state="normal" if enabled else "disabled")
        if self._limited:
            return menu
        menu.add_separator()
        entries = [
            ("Set Status...", self.set_status_button, self._set_status),
            ("Edit Comment...", self.comment_button, self._edit_comment),
        ]
        if not self._server_workspace:
            entries.append(("Record Payment...", self.payment_button, self._mark_paid))
        entries.extend([
            None,
            ("Close Line", self.close_button, self._close_line),
            ("Reopen Line", self.reopen_button, self._reopen_line),
        ])
        for entry in entries:
            if entry is None:
                menu.add_separator()
                continue
            label, button, command = entry
            disabled = button is not None and button.instate(["disabled"])
            menu.add_command(label=label, command=selected_action(command), state="disabled" if disabled else "normal")
        return menu

    def _show_calendar_context(self, group: CalendarEntry, event: tk.Event) -> None:
        if isinstance(group, QuoteReminder):
            if self._limited:
                return
            identity = group.record["quote_id"]
            menu = tk.Menu(self, tearoff=False)
            menu.add_command(label="Follow-up...", command=lambda: self.quotes_view.open_follow_up(identity))
            if self._on_open_quote is not None:
                menu.add_command(label="Open in Quote Builder...", command=lambda: self.quotes_view.open_quote(identity))
            self._popup_menu(menu, event)
            return
        invoices = ([item.invoice for item in group.invoice_items if item.invoice is not None]
                    if group.invoice_items else [invoice for row in group.rows for invoice in row.invoices])
        if len(group.rows) == 1:
            menu = self._line_context_menu(group.rows[0].line_id, invoices=invoices)
        else:
            menu = tk.Menu(self, tearoff=False)
            if self._on_open_po is not None:
                menu.add_command(
                    label="Open in PO Builder...",
                    command=lambda: self._open_po(group.purchase_order_id),
                )
            if self._on_open_invoice is not None:
                menu.add_command(
                    label="Review Invoice...",
                    command=lambda: self._open_invoice_refs(invoices),
                    state="normal" if invoices else "disabled",
                )
            if self._on_open_po is not None or self._on_open_invoice is not None:
                menu.add_separator()
            for index, row in enumerate(group.rows, 1):
                label = f"{index}. {row.part_number}"
                if row.revision:
                    label += f" Rev {row.revision}"
                label += f" - Qty {row.quantity:,}"
                menu.add_cascade(label=label, menu=self._line_context_menu(row.line_id, menu))
        self._popup_menu(menu, event)

    def _open_po(self, purchase_order_id: str) -> None:
        if self._on_open_po is not None:
            try:
                self._on_open_po(purchase_order_id)
            except (DatabaseError, RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Open in PO Builder", str(error), parent=self)

    def _popup_menu(self, menu: tk.Menu, event: tk.Event) -> None:
        previous = getattr(self, "_context_menu", None)
        if previous is not None:
            previous.destroy()
        self._context_menu = menu
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _open_in_po_builder(self) -> None:
        po_id = self._po_for_selection()
        if po_id is not None:
            self._open_po(po_id)

    def _selected_order_id(self) -> str | None:
        selection = self.tree.selection()
        if len(selection) == 1 and selection[0].startswith(_PO_PREFIX):
            return selection[0][len(_PO_PREFIX):]
        return None

    def _po_for_selection(self) -> str | None:
        row = self._selected_row()
        return row.purchase_order_id if row is not None else self._selected_order_id()

    def _open_in_part_builder(self) -> None:
        row = self._selected_row()
        if row is None or self._on_open_part is None:
            return
        try:
            part_build_id = self._selected_part_build_id(row)
            self._on_open_part(row.customer, row.part_number, row.revision, part_build_id)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open in Part Builder", str(error), parent=self)

    def _selected_part_build_id(self, row: ScheduleRow) -> str:
        if row.is_component_job:
            job = (self._job_loader or JobStore.load)(row.job_id)
            if job is None or not job.parent_job_id or job.purchase_order_id != row.purchase_order_id:
                raise ValueError("This component job changed or was removed. Refresh the schedule.")
            if not job.part_build_id:
                raise ValueError("This component job has no linked Part Build. Review the assembly in Job Builder.")
            return job.part_build_id
        purchase_order = (self._order_loader or PurchaseOrderStore.load)(row.purchase_order_id)
        if purchase_order is None:
            return ""
        line = next((item for item in purchase_order.line_items if item.entity_id == row.line_id), None)
        return line.part_build_id if line is not None else ""

    def _open_po_folder(self) -> None:
        po_id = self._po_for_selection()
        if po_id is not None:
            open_record_folder(self, "Open PO Folder", lambda root: ensure_purchase_order_folder_by_id(root, po_id))

    def _open_part_folder(self) -> None:
        row = self._selected_row()
        if row is None:
            return

        def resolve(root):
            part_build_id = self._selected_part_build_id(row)
            if part_build_id:
                return ensure_part_build_folder_by_id(root, part_build_id)
            return ensure_revision_folder(root, row.customer, row.part_number, row.revision)

        open_record_folder(self, "Open Part Folder", resolve)

    def _open_job_folder(self) -> None:
        row = self._selected_row()
        if row is None:
            return

        def resolve(root):
            if row.is_component_job:
                self._selected_part_build_id(row)
                return ensure_job_folder_by_id(root, row.job_id)
            job = next((item for item in job_summaries(row.purchase_order_id)
                        if item["purchase_order_line_item_id"] == row.line_id), None)
            if job is None:
                raise ValueError("This line has no job yet. Create one in Job Traveler.")
            return ensure_job_folder_by_id(root, job["id"])

        open_record_folder(self, "Open Job Folder", resolve)

    def _open_in_job_builder(self) -> None:
        row = self._selected_row()
        if (row is not None and self._on_open_job is not None
                and (row.order_type != "Blanket" or row.is_closed_out_balance)):
            try:
                self._on_open_job(row.purchase_order_id, row.line_id)
            except (RuntimeError, OSError, ValueError) as error:
                messagebox.showerror("Job Builder", str(error), parent=self)

    def _gather_documents(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        try:
            part = DocumentPart(
                row.part_number, row.revision, row.line_id, self._selected_part_build_id(row),
            )
            invoices = []
            for invoice_id in dict.fromkeys(reference.invoice_id for reference in row.invoices):
                invoice = self._invoice_store.load(invoice_id)
                if invoice is None:
                    raise ValueError("A linked invoice no longer exists.")
                invoices.append(invoice)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Gather Documents", str(error), parent=self)
            return
        gather_documents(
            self, row.customer, [part], purchase_order_id=row.purchase_order_id,
            invoices=invoices, label=f"{row.part_number} REV {row.revision or 'NONE'}",
        )

    def _deliver(self) -> None:
        row = self._selected_row()
        if (row is None or row.closed or row.cancellation_state or row.is_component_job
                or row.order_type == "Blanket" or self._on_deliver is None):
            return
        if row.quantity_invoiced >= row.quantity:
            messagebox.showinfo("Open in Invoice Builder", "This line has already been invoiced in full.", parent=self)
            return
        self._on_deliver(row.purchase_order_id, row.line_id)

    def _open_invoice(self) -> None:
        row = self._selected_row()
        if row is not None:
            self._open_invoice_refs(row.invoices)

    def _open_invoice_refs(self, invoices: list[InvoiceRef]) -> None:
        invoices = list({ref.invoice_id: ref for ref in invoices}.values())
        if not invoices or self._on_open_invoice is None:
            return
        invoice_id = invoices[0].invoice_id
        if len(invoices) > 1:
            labels = {f"{index}. {ref.invoice_number}  ({ref.date})": ref.invoice_id
                      for index, ref in enumerate(invoices, 1)}
            choice = _ChoiceDialog(self, "Open Invoice", "More than one invoice is linked.\n"
                                   "Which invoice do you want to open?", tuple(labels), next(iter(labels))).result
            if choice not in labels:
                return
            invoice_id = labels[choice]
        try:
            self._on_open_invoice(invoice_id)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open Invoice", str(error), parent=self)

    def _set_status(self) -> None:
        row = self._selected_row()
        if row is None or row.closed or row.order_type == "Blanket":
            return
        choices = self._status_choices(row)
        if not choices:
            messagebox.showinfo("Set Status", "Production status follows the shop board.", parent=self)
            return
        choice = _ChoiceDialog(
            self,
            "Set Status",
            f"{row.customer}\n{row.order_type} PO {row.display_number} | Due {row.due_date}\n"
            f"{row.part_number} (Rev {row.revision or '-'}) | Current status: {row.status}\n\n"
            f"Ordered: {row.quantity} | Invoiced: {row.quantity_invoiced} | "
            f"Remaining: {max(row.quantity - row.quantity_invoiced, 0)}\n"
            f"Billing: {row.billing_status}\n\n"
            "Production status follows reviewed operations and location on the shop board.\n"
            "Invoice creation and payments affect billing, not production.\n"
            f"(Automatic) follows the board; {BLANKET} is only for legacy blanket balance management.",
            choices,
            row.manual_status if row.manual_status in choices else choices[0],
        ).result
        if choice is None or choice not in choices:
            return
        manual_status = "" if choice == _AUTOMATIC else choice
        self._run("Set Status", lambda: self._schedule_store.set_manual_status(
            row.line_id, manual_status, expected=row.manual_status,
        ))

    @staticmethod
    def _status_choices(row: ScheduleRow) -> tuple[str, ...]:
        if row.closed or row.cancellation_state or row.is_component_job:
            return ()
        choices = manual_status_choices(row.order_type, invoiced=bool(row.invoices))
        return tuple(status or _AUTOMATIC for status in choices)

    def _edit_comment(self) -> None:
        row = self._selected_row()
        if row is None or (self._api_preview and self._schedule_comment_saver is None):
            return
        comment = simpledialog.askstring(
            "Edit Comment",
            f"Comment for {row.part_number} on PO {row.display_number}:",
            initialvalue=row.comment,
            parent=self,
        )
        if comment is None:
            return
        saver = self._schedule_comment_saver or ScheduleStore.set_comment
        self._run("Edit Comment", lambda: saver(row.line_id, comment))

    def _mark_paid(self) -> None:
        row = self._selected_row()
        if row is None or not row.unpaid_invoices:
            return
        def apply() -> None:
            invoices = []
            for reference in row.unpaid_invoices:
                invoice = self._invoice_store.load(reference.invoice_id)
                if invoice is None:
                    raise DatabaseError("An invoice no longer exists. Refresh the schedule and try again.")
                if not invoice.paid_date:
                    invoices.append(invoice)
            if not invoices:
                raise ValueError("These invoices are already paid. Refresh the schedule.")
            PaymentDialog(self, invoices, choose_invoices=True, store=self._invoice_store)

        self._run("Mark Paid", apply)

    def _close_line(self) -> None:
        if len(self.tree.selection()) > 1:
            if self.schedule_view.get() == _BY_JOB:
                self._close_batch(self._selected_rows(), "Selection")
            return
        row = self._selected_row()
        if row is None or not row.can_close:
            return
        if not MasterScheduleFrame._skip_close_confirmation:
            dialog = _CloseLineDialog(
                self,
                f"Close {row.part_number} on PO {row.display_number}?\n\n"
                "Closed lines are hidden from the schedule, its totals, and the PO pickers in "
                "Job Builder and Invoice Builder. Use \"Show closed\" to find and reopen it.",
            )
            if not dialog.confirmed:
                return
            if dialog.skip_for_session:
                MasterScheduleFrame._skip_close_confirmation = True
        self._run("Close Line", lambda: self._schedule_store.set_line_closed(row.line_id, True))

    def _close_batch(self, rows: list[ScheduleRow], scope: str) -> None:
        rows = [row for row in rows if not row.is_component_job]
        eligible = [row for row in rows if row.can_close]
        if not eligible or self._limited:
            return
        closed = sum(row.closed for row in rows)
        hidden = sum(not self.tree.exists(row.line_id) for row in rows)
        prompt = (f"{scope}: {len(rows)} lines\n\n"
                  f"Close (delivered and paid): {len(eligible)}\n"
                  f"Stay open (not ready): {len(rows) - len(eligible) - closed}\n"
                  f"Already closed: {closed}")
        if hidden:
            hidden_eligible = sum(not self.tree.exists(row.line_id) for row in eligible)
            prompt += f"\nHidden by filters: {hidden} ({hidden_eligible} will close)"
        if messagebox.askyesno("Close Lines", prompt + "\n\nClose the eligible lines?", parent=self, default="no"):
            self._run("Close Lines", lambda: self._schedule_store.close_confirmed_lines(
                [row.line_id for row in eligible],
            ))

    def _reopen_line(self) -> None:
        row = self._selected_row()
        if row is None or not row.closed or row.is_component_job:
            return
        self._run("Reopen Line", lambda: self._schedule_store.set_line_closed(row.line_id, False))


class _CloseLineDialog:
    """Close Line confirmation that can be skipped until Open ERP exits."""

    def __init__(self, parent: tk.Misc, prompt: str) -> None:
        self.confirmed = False
        self.skip_for_session = False
        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Close Line")
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=prompt, justify=tk.LEFT, wraplength=420).pack(anchor=tk.W)
        self._skip_var = tk.BooleanVar(self._dialog, value=False)
        ttk.Checkbutton(
            frame, text="Don't show this again this session", variable=self._skip_var
        ).pack(anchor=tk.W, pady=(12, 12))
        buttons = ttk.Frame(frame)
        buttons.pack(anchor=tk.E)
        yes = ttk.Button(buttons, text="Yes", command=self._accept)
        yes.pack(side=tk.LEFT)
        ttk.Button(buttons, text="No", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._dialog.bind("<Return>", lambda _event: self._accept())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        yes.focus_set()
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _accept(self) -> None:
        self.confirmed = True
        self.skip_for_session = self._skip_var.get()
        self._dialog.destroy()


class _BlanketTravelerDialog:
    """Preview the blanket numbers and choose how many parts the temporary traveler covers."""

    def __init__(self, parent: tk.Misc, snapshot: BlanketSnapshot) -> None:
        self.quantity: int | None = None
        self._snapshot = snapshot
        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Temporary Blanket Traveler")
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text=f"{snapshot.customer}   Blanket PO {snapshot.po_number}\n"
            f"{snapshot.part_number}   Rev {snapshot.revision or '-'}   Ends {snapshot.end_date or '-'}",
            justify=tk.LEFT,
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 10))
        numbers = (
            ("Blanket total", f"{snapshot.blanket_quantity:,}"),
            ("Released", f"{snapshot.released:,}"),
            ("Invoiced", f"{snapshot.invoiced:,}"),
            ("Open releases", f"{snapshot.open_releases:,}"),
            ("Unreleased remaining", f"{snapshot.remaining:,}"),
            ("Total needed", f"{snapshot.needed:,}"),
            ("Stock on hand", snapshot.stock_text),
            ("Parts to make", f"{snapshot.to_make:,}"),
        )
        row = 1
        for label, value in numbers:
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky=tk.W, pady=1)
            ttk.Label(frame, text=value).grid(row=row, column=1, sticky=tk.W, padx=(12, 0), pady=1)
            row += 1
        ttk.Label(frame, text="Qty to run").grid(row=row, column=0, sticky=tk.W, pady=(10, 2))
        self._quantity_var = tk.StringVar(self._dialog, value=str(snapshot.to_make) if snapshot.to_make else "")
        self.quantity_entry = ttk.Entry(frame, textvariable=self._quantity_var, width=10)
        self.quantity_entry.grid(row=row, column=1, sticky=tk.W, padx=(12, 0), pady=(10, 2))
        row += 1
        self.note_label = ttk.Label(frame, style="Hint.TLabel", justify=tk.LEFT, wraplength=380)
        self.note_label.grid(row=row, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        row += 1
        ttk.Label(
            frame,
            text="Temporary: no job, traveler, board card or stock change is saved. The PDF goes to\n"
            "Downloads\\Open ERP - Blanket Travelers with a space to write the material cert #.",
            style="Hint.TLabel", justify=tk.LEFT,
        ).grid(row=row, column=0, columnspan=2, sticky=tk.W, pady=(8, 12))
        row += 1
        buttons = ttk.Frame(frame)
        buttons.grid(row=row, column=0, columnspan=2, sticky=tk.E)
        ttk.Button(buttons, text="Create PDF", command=self._accept).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._quantity_var.trace_add("write", lambda *_args: self._update_note())
        self._update_note()
        self._dialog.bind("<Return>", lambda _event: self._accept())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        self.quantity_entry.focus_set()
        self.quantity_entry.select_range(0, tk.END)
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _update_note(self) -> None:
        notes = []
        if self._snapshot.stock_unavailable:
            notes.append("Crystal Ball stock could not be read; Parts to make assumes none on the shelf.")
        elif self._snapshot.stock is None:
            notes.append("Stock has not been counted in Crystal Ball; Parts to make assumes none on the shelf.")
        elif not self._snapshot.to_make:
            notes.append("Stock already covers everything the blanket still needs.")
        try:
            overrun = self._snapshot.overrun(validate_run_quantity(self._quantity_var.get()))
        except ValueError:
            overrun = 0
        if overrun:
            notes.append(f"{overrun:,} more than the blanket still needs (extra parts go to stock).")
        self.note_label.configure(text="\n".join(notes))

    def _accept(self) -> None:
        try:
            self.quantity = validate_run_quantity(self._quantity_var.get())
        except ValueError as error:
            messagebox.showerror("Temporary Blanket Traveler", str(error), parent=self._dialog)
            return
        self._dialog.destroy()


class _BlanketCloseoutDialog:
    """Preview what the blanket closeout invoice will bill before it is saved."""

    def __init__(self, parent: tk.Misc, plan: BlanketCloseoutPlan) -> None:
        self.confirmed = False
        invoice = plan.invoice
        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Close Blanket")
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text=f"{invoice.customer}   Blanket PO {plan.display_number}\n"
            "The closeout covers every part on this blanket PO and bills what was never released.",
            justify=tk.LEFT,
        ).grid(row=0, column=0, columnspan=7, sticky=tk.W, pady=(0, 10))
        headings = ("Part #", "Rev", "Blanket Qty", "Released", "Bill Now", "Price Each", "Amount")
        for column, heading in enumerate(headings):
            ttk.Label(frame, text=heading, font=("", 9, "bold")).grid(
                row=1, column=column, sticky=tk.W if column < 2 else tk.E, padx=(0 if column == 0 else 12, 0),
            )
        row = 2
        for part in plan.parts:
            values = (
                part.part_number, part.revision or "-", f"{part.blanket_quantity:,}", f"{part.released:,}",
                f"{part.billed:,}", "-" if part.price_each is None else f"${part.price_each:,.2f}",
                f"${part.amount:,.2f}",
            )
            for column, value in enumerate(values):
                ttk.Label(frame, text=value).grid(
                    row=row, column=column, sticky=tk.W if column < 2 else tk.E,
                    padx=(0 if column == 0 else 12, 0), pady=1,
                )
            row += 1
        ttk.Label(frame, text=f"Total  ${plan.total:,.2f}", font=("", 10, "bold")).grid(
            row=row, column=0, columnspan=7, sticky=tk.E, pady=(6, 0)
        )
        row += 1
        notes = [f"Invoice date {invoice.date}, terms {invoice.terms}. The remaining qty is billed as shipped "
                 "at the blanket PO price."]
        open_releases = [f"{part.part_number} {label}" for part in plan.parts for label in part.open_releases]
        if open_releases:
            notes.append("Still open, invoiced separately as usual: " + ", ".join(open_releases) + ".")
        if not plan.total:
            notes.append("Nothing is left to bill, so this is a $0 closeout that is saved as paid.")
        if plan.jobs:
            notes.append(
                f"Creates {len(plan.jobs)} closeout job(s) with travelers for Bill Now, plus any assembly components. "
                "Use Open Closeout Job... in Invoice Builder to print travelers and prepare inspection. "
                "Attach material certificates and save inspection reports in Quality Builder, then use "
                "Gather Documents... on this invoice."
            )
        notes.append("A blanket PO is closed out once. Its lines can't be changed afterwards; "
                     "the invoice opens in Invoice Builder to print.")
        ttk.Label(frame, text="\n".join(notes), style="Hint.TLabel", justify=tk.LEFT, wraplength=520).grid(
            row=row, column=0, columnspan=7, sticky=tk.W, pady=(10, 12)
        )
        row += 1
        buttons = ttk.Frame(frame)
        buttons.grid(row=row, column=0, columnspan=7, sticky=tk.E)
        create = ttk.Button(buttons, text="Create Closeout Invoice", command=self._accept)
        create.pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        create.focus_set()
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _accept(self) -> None:
        self.confirmed = True
        self._dialog.destroy()


class _ChoiceDialog:
    def __init__(self, parent: tk.Misc, title: str, prompt: str, choices: tuple[str, ...], initial: str) -> None:
        self.result: str | None = None
        self._dialog = tk.Toplevel(parent)
        self._dialog.title(title)
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=prompt, justify=tk.LEFT).pack(anchor=tk.W)
        self._var = tk.StringVar(value=initial)
        ttk.Combobox(frame, textvariable=self._var, values=choices, state="readonly", width=24).pack(
            anchor=tk.W, pady=(8, 12)
        )
        buttons = ttk.Frame(frame)
        buttons.pack(anchor=tk.E)
        ttk.Button(buttons, text="OK", command=self._accept).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._dialog.bind("<Return>", lambda _event: self._accept())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _accept(self) -> None:
        self.result = self._var.get()
        self._dialog.destroy()
