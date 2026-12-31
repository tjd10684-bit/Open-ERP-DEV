"""Master Schedule and Shop Board share one API snapshot and the same move and Undo actions."""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QInputDialog, QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QScrollArea, QTabWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

import qtawesome  # after PySide6, so QtAwesome's qtpy layer binds to the same Qt

from erp_api.client import ApiClient, RemoteCrystalBallStore, RemoteQuoteFollowUpStore
from erp_api.blankets import RemoteBlanketActions
from master_schedule.blanket_traveler import save_to_downloads
from master_schedule.board_model import STAGES, BoardCard
from master_schedule.calendar_model import (
    _QUOTES_HINT, _SCHEDULE_HINT, INVOICE_DUE, PO_DUE, QUOTES, group_due_rows, quote_reminders,
)
from master_schedule.quote_helpers import (
    ALL_OPEN, ANY_CUSTOMER, ANY_SALESPERSON, NEEDS_FOLLOW_UP, NO_SALESPERSON, QUOTE_COLOR_ROLES,
    STATUS_FILTERS, filter_quotes, needs_follow_up, quote_tag, visible_to, when_text,
)
from master_schedule.schedule_model import (
    ALL_STATUSES, BLANKET, BLANKET_EXPIRING_DAYS, CANCELLATION_HOLD, CANCELLED, CLOSED, COMPLETE, INTERNAL,
    PAID_AUTO_CLOSE_DAYS, SCHEDULE_COLOR_ROLES, TAG_DONE, TAG_LATE, TAG_SOON, TAG_STOCKED, BlanketLine,
    OrderProgress, ScheduleRow, apply_stock, blanket_lines, filter_rows, highest_priority_tag,
    manual_status_choices, sort_key, summarize, summarize_blankets,
)
from qms_common.part_stock import StockCounts
from quote_builder.followup import CLOSED_STATUSES, OPEN

from .flow_layout import flow_row, labelled
from .blanket_dialogs import BlanketCloseoutDialog, BlanketTravelerDialog
from .formatting import money
from .generated_files import GeneratedFilesDialog
from .kanban_board import Board, KanbanBoard, UndoBar, drop_choices, needs_invoice, read_board
from .part_search import PART_LINK_ROLE, OpenPart, bind_part_menu
from .toggle_switch import ToggleSwitch
from .widgets import PageLayout, SortItem, bold, colors_for, hint, restyle, segmented, set_notice, tree, tree_items

ANY = "(All)"
BILLING_STATUSES = ("NOT INVOICED", "PARTIAL", "INVOICED", "PAID", INTERNAL)
UNAVAILABLE_TIP = "Not yet migrated to the Qt client. Use the Tk client for this action."
CONNECTED_NOTICE = "Select a line to see available actions. Board and schedule changes save through the API."
# Lines the board no longer moves say so in Status instead of naming a column.
OVERRIDE_STATUSES = (BLANKET, CLOSED, CANCELLATION_HOLD, CANCELLED)
AUTOMATIC = "(Automatic)"
OUT_OF_SYNC_TIP = (
    "Traveler out of sync: the saved job/traveler no longer matches its PO line, part build or BOM. "
    "Update it in Job Builder. This is a review warning; the board column is unchanged."
)
SET_STATUS_TIP = "Move the selected job to another board column, or set its blanket-balance status."

# (column id, heading, width)
SCHEDULE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("tree", "PO / Line / Component", 190),
    ("due", "Due", 90), ("customer", "Customer", 130), ("part", "Part #", 130), ("rev", "Rev", 45),
    ("po", "PO #", 110), ("assembly", "Assembly / Order Line", 180), ("order_type", "Order Type", 95),
    ("blanket_po", "Parent Blanket", 110), ("qty", "Qty", 55), ("invoiced", "Inv'd", 55),
    ("status", "Status", 130), ("readiness", "Components (info)", 125), ("billing", "Billing", 110),
    ("days", "Days", 55), ("unit", "Unit $", 80), ("total", "Total $", 90), ("invoice", "Invoice", 110),
    ("inv_date", "Inv Date", 90), ("terms", "Terms", 70), ("inv_due", "Inv Due", 100),
    ("comment", "Comment", 220),
)
SCHEDULE_IDS = tuple(column for column, *_ in SCHEDULE_COLUMNS)
JOB_ORDER = SCHEDULE_IDS[1:]
PO_FIRST = ("due", "customer", "status", "billing", "invoice", "part", "rev", "qty")
PO_ORDER = ("tree", *PO_FIRST, *(column for column in JOB_ORDER if column not in (*PO_FIRST, "po")))

BLANKET_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("customer", "Customer", 150), ("part", "Part #", 120), ("rev", "Rev", 50), ("po", "PO #", 90),
    ("qty", "Blanket Qty", 100), ("released", "Released", 80), ("delivered", "Invoiced", 80),
    ("remaining", "Remaining", 90), ("stock", "Stock", 70), ("counted", "Counted", 110),
    ("to_make", "To Make", 80), ("used", "Used", 60), ("unit", "Unit $", 75), ("value", "Remaining $", 110),
    ("last", "Last Release", 105), ("end", "Ends", 105), ("days", "Days Left", 85),
)
BLANKET_COLOR_ROLES = {TAG_LATE: "warning", TAG_SOON: "purchase_stock", TAG_DONE: "note", TAG_STOCKED: "success"}

QUOTE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("quote", "Quote #", 100), ("customer", "Customer", 170), ("parts", "Part(s)", 190),
    ("salesperson", "Salesperson", 130), ("sent", "Sent", 105), ("due", "Next reminder", 115),
    ("when", "", 105), ("status", "Status", 105),
)

SCHEDULE_ACTIONS = ("Open...", "Set Status...", "Edit Comment...", "Record Payment...", "Close Line", "Reopen Line")
BLANKET_ACTIONS = ("Show on Schedule", "Temporary Traveler...", "Close Blanket...")
QUOTE_ACTIONS = ("Follow-up...", "Clear Follow-ups...", "Open in Quote Builder...")


@dataclass
class ScheduleSnapshot:
    """Shared production data, plus optional Master Schedule reports."""

    rows: list[ScheduleRow]
    stock: StockCounts | None = None
    stock_error: bool = False
    quotes: list[dict[str, str]] = field(default_factory=list)
    quote_error: str = ""
    board: Board | None = None
    board_error: str = ""
    auto_closed: list[str] = field(default_factory=list)
    auto_close_error: str = ""


def read_schedule(
    client: ApiClient, *, blankets_and_quotes: bool = True, only_salesperson: str | None = None,
    auto_close: bool = False,
) -> ScheduleSnapshot:
    # Lines that sat in Paid long enough close first, so the rows below already show them closed.
    auto_closed, auto_close_error = [], ""
    if auto_close:
        try:
            auto_closed = client.auto_close_paid_lines()
        except (RuntimeError, OSError, ValueError) as error:
            auto_close_error = str(error)
    # Closed rows are always loaded: closed releases still count on the Blankets tab.
    try:
        rows, board = read_board(client)
        snapshot = ScheduleSnapshot(rows, board=board)
    except (RuntimeError, OSError, ValueError) as error:
        snapshot = ScheduleSnapshot(client.master_schedule_rows(), board_error=str(error))
    snapshot.auto_closed, snapshot.auto_close_error = auto_closed, auto_close_error
    if blankets_and_quotes:
        try:
            snapshot.stock = RemoteCrystalBallStore(client).stock_counts()
        except (RuntimeError, OSError, ValueError):
            snapshot.stock_error = True
        try:
            snapshot.quotes = visible_to(
                RemoteQuoteFollowUpStore(client).list_sent(), only_salesperson=only_salesperson,
            )
        except (RuntimeError, OSError, ValueError) as error:
            snapshot.quote_error = str(error)
    return snapshot


def status_text(row: ScheduleRow) -> str:
    """The board column the line sits in, or the override that took it off the board."""
    if row.status in OVERRIDE_STATUSES:
        return row.status.title()
    return row.board_location or ("Complete" if row.status == COMPLETE else "New")


def status_sort(row: ScheduleRow, stages: Sequence[str]) -> tuple[int, int]:
    """Board columns in board order, then the off-board overrides."""
    if row.status in OVERRIDE_STATUSES:
        return 1, OVERRIDE_STATUSES.index(row.status)
    text = status_text(row)
    return 0, stages.index(text) if text in stages else len(stages)


def status_tip(row: ScheduleRow) -> str:
    tip = f"Production: {row.status}"
    if row.traveler_out_of_sync and not row.cancellation_state:
        tip += f"\n{OUT_OF_SYNC_TIP}"
    return tip


def schedule_values(row: ScheduleRow, today: date) -> dict[str, str]:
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
    return {
        "due": row.due_date, "customer": row.customer, "part": row.part_number, "rev": row.revision,
        "po": row.display_number, "assembly": row.assembly_context, "order_type": row.order_type,
        "blanket_po": row.blanket_po_number, "qty": str(row.quantity),
        "invoiced": str(row.quantity_invoiced or ""),
        "status": status_text(row),
        "readiness": row.readiness, "billing": row.billing_status,
        "days": "" if days is None or row.is_finished else str(days),
        "unit": money(row.unit_price), "total": money(row.total_price), "invoice": invoice_text,
        "inv_date": latest.date if latest else "", "terms": latest.terms if latest else "",
        "inv_due": inv_due, "comment": row.comment,
    }


def schedule_sort_values(row: ScheduleRow, today: date, stages: Sequence[str] = STAGES) -> dict[str, object]:
    latest = row.latest_invoice
    days = row.days_until_due(today)
    return {
        "tree": (row.line_number, row.part_number.casefold()),
        "due": sort_key(row), "customer": row.customer.casefold(), "part": row.part_number.casefold(),
        "rev": row.revision.casefold(), "po": row.display_number.casefold(),
        "assembly": row.assembly_context.casefold(), "order_type": row.order_type,
        "blanket_po": row.blanket_po_number.casefold(), "qty": row.quantity, "invoiced": row.quantity_invoiced,
        "status": status_sort(row, stages),
        "readiness": (row.component_count, row.components_ready),
        "billing": BILLING_STATUSES.index(row.billing_status) if row.billing_status in BILLING_STATUSES else 0,
        "days": (days is None, days or 0), "unit": row.unit_price or 0.0, "total": row.total_price or 0.0,
        "invoice": latest.invoice_number if latest else "", "inv_date": latest.date if latest else "",
        "terms": latest.terms if latest else "", "inv_due": (latest.due_date or "") if latest else "",
        "comment": row.comment.casefold(),
    }


def blanket_values(blanket: BlanketLine, today: date) -> tuple[dict[str, str], dict[str, object]]:
    days = blanket.days_left(today)
    used = blanket.blanket_quantity - blanket.remaining
    values = {
        "customer": blanket.customer, "part": blanket.part_number, "rev": blanket.revision,
        "po": blanket.display_number, "qty": f"{blanket.blanket_quantity:,}", "released": f"{blanket.released:,}",
        "delivered": f"{blanket.delivered:,}", "remaining": f"{blanket.remaining:,}",
        "stock": "" if blanket.stock is None else f"{blanket.stock:,}", "counted": blanket.stock_checked,
        "to_make": f"{blanket.to_make:,}" if blanket.is_open else "",
        "used": f"{used * 100 // blanket.blanket_quantity}%" if blanket.blanket_quantity else "",
        "unit": money(blanket.unit_price), "value": money(blanket.remaining_value),
        "last": blanket.last_release, "end": blanket.end_date,
        "days": "" if days is None or not blanket.is_open else str(days),
    }
    sort_values = {
        "customer": blanket.customer.casefold(), "part": blanket.part_number.casefold(),
        "rev": blanket.revision.casefold(), "po": blanket.display_number.casefold(),
        "qty": blanket.blanket_quantity, "released": blanket.released, "delivered": blanket.delivered,
        "remaining": blanket.remaining, "stock": (blanket.stock is None, blanket.stock or 0),
        "counted": (not blanket.stock_checked, blanket.stock_checked), "to_make": blanket.to_make,
        "used": used / blanket.blanket_quantity if blanket.blanket_quantity else 0.0,
        "unit": blanket.unit_price or 0.0, "value": blanket.remaining_value, "last": blanket.last_release,
        "end": (not blanket.end_date, blanket.end_date), "days": (days is None, days or 0),
    }
    return values, sort_values


def read_only_details(details: str) -> str:
    lines = details.splitlines()
    return "\n".join(lines[:-1] if lines and lines[-1].startswith("Right-click") else lines)


class ScheduleWorkspace(QObject):
    """Both pages use the board's request queue so a refresh cannot overtake a move."""

    loading = Signal()
    loaded = Signal()
    failed = Signal(str)
    boardChanged = Signal()

    def __init__(self, parent: QWidget, client: ApiClient | None, *, limited: bool,
                 only_salesperson: str | None) -> None:
        super().__init__(parent)
        self.client = client
        self.limited = limited
        self.only_salesperson = only_salesperson
        self.blankets_and_quotes = False
        self.snapshot: ScheduleSnapshot | None = None
        self.board = KanbanBoard(client, parent)
        self.board.hide()
        self.board.dataChanged.connect(self._board_data)
        self.board.reloadRequested.connect(self.reload_board)

    def refresh(self) -> None:
        if self.client is None:
            return
        self.loading.emit()
        client, both, only = self.client, self.blankets_and_quotes, self.only_salesperson
        auto_close = not self.limited
        self.board.launch(
            lambda: read_schedule(
                client, blankets_and_quotes=both, only_salesperson=only, auto_close=auto_close,
            ),
            self._loaded, lambda error: self.failed.emit(str(error)), queue=True,
        )

    def _loaded(self, snapshot: ScheduleSnapshot) -> None:
        self.snapshot = snapshot
        self.loaded.emit()

    def _board_data(self, data: tuple[list[ScheduleRow], Board]) -> None:
        if self.snapshot is not None:
            self.snapshot.rows, self.snapshot.board = data
            self.snapshot.board_error = ""
            self.boardChanged.emit()

    def reload_board(self) -> None:
        if self.client is None or self.snapshot is None:
            self.refresh()
            return
        client = self.client
        self.board.launch(
            lambda: read_board(client), self._board_data,
            lambda error: self.board.notify(f"The board could not be reloaded: {error}", error=True),
            queue=True,
        )


class _PlanningPage(QScrollArea):
    title: str
    connected_notice: str
    is_schedule: bool

    def __init__(
        self, client: ApiClient | None = None, *, limited: bool = False,
        only_salesperson: str | None = None, open_invoice=None, open_job=None, open_quote=None,
        open_part: OpenPart | None = None, workspace: ScheduleWorkspace | None = None,
        inspection_open=None, open_board_tool=None,
    ) -> None:
        super().__init__()
        self.workspace = workspace or ScheduleWorkspace(
            self, client, limited=limited, only_salesperson=only_salesperson,
        )
        self.board = self.workspace.board
        self.client = client
        self.limited = limited
        self.blankets_and_quotes = self.is_schedule and not limited
        self.open_invoice = open_invoice if not limited else None
        self.open_job = open_job if not limited else None
        self.open_quote = open_quote if not limited else None
        self.open_part = open_part if not limited else None
        self.inspection_open = inspection_open
        self.open_board_tool = open_board_tool
        self.board.open_invoice = self.open_invoice
        self.board.open_job = self.open_job
        self.rows: list[ScheduleRow] = []
        self._pending_render = False
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)

        body = QWidget()
        layout = PageLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)

        self.search = QLineEdit()
        self.search.setAccessibleName("Search")
        self.search.setPlaceholderText("Part, PO, invoice, customer or comment")
        self.search.setMinimumWidth(240)
        self.customer = self._combo("Customer", (ANY,))
        self.production = self._combo("Production", (ANY, *ALL_STATUSES))
        self.billing = self._combo("Billing", (ANY, *BILLING_STATUSES))
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.refresh_button.setEnabled(client is not None)
        self.billing_label = QLabel("Billing")
        billing_pair = labelled(self.billing_label, self.billing)
        filters = [
            labelled(QLabel("Search"), self.search), labelled(QLabel("Customer"), self.customer),
            labelled(QLabel("Production"), self.production), billing_pair,
        ]
        if self.is_schedule:
            self.show_closed = ToggleSwitch("Show closed")
            self.show_closed.toggled.connect(self.populate)
            filters.append(self.show_closed)
        if limited:
            billing_pair.hide()
            self.billing_label.hide()
            self.billing.hide()
        layout.addWidget(flow_row(*filters, self.refresh_button))
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self.populate)
        self.search.textChanged.connect(self._search_changed)
        for combo in (self.customer, self.production, self.billing):
            combo.currentTextChanged.connect(self.populate)

        self.notice = hint(
            self.connected_notice if client is not None else f"No workspace connected. {self.title} layout only."
        )
        layout.addWidget(self.notice)
        self._build_content(layout)
        self.setWidget(body)
        self.workspace.loading.connect(self._loading)
        self.workspace.loaded.connect(self._loaded)
        self.workspace.failed.connect(self._failed)
        self.workspace.boardChanged.connect(self._board_changed)
        if self.is_schedule:
            self.workspace.blankets_and_quotes = self.blankets_and_quotes
        if self.snapshot is not None:
            self._loaded()
        if self.is_schedule or (self.snapshot is None and not self.busy):
            self.refresh()
        elif self.snapshot is None:
            self._loading()

    def _build_content(self, layout: PageLayout) -> None:
        raise NotImplementedError

    def _search_changed(self, text: str) -> None:
        if not text or not self.search.isModified():
            self.populate()
            return
        # Keep typing responsive without allowing actions on the previous search's rows.
        self._results().setEnabled(False)
        self._search_timer.start()

    def _results(self) -> QWidget:
        return self.tabs if self.is_schedule else self.board

    def showEvent(self, event) -> None:
        if self._pending_render:
            self.populate()
        super().showEvent(event)

    def populate(self) -> None:
        self._search_timer.stop()
        self._results().setEnabled(True)
        if self.snapshot is None:
            return
        # Only defer inactive pages in a running shell, not standalone or pre-show initialization.
        self._pending_render = self.window().isVisible() and not self.isVisible()
        self._update_customer_choices()
        self._populate_content()

    def _populate_content(self) -> None:
        raise NotImplementedError

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange) and self.snapshot is not None:
            self.populate()

    @property
    def snapshot(self) -> ScheduleSnapshot | None:
        return self.workspace.snapshot

    @property
    def busy(self) -> bool:
        return self.board.busy

    def refresh(self) -> None:
        self.workspace.refresh()

    def _loading(self) -> None:
        self.refresh_button.setEnabled(False)
        set_notice(self.notice, f"Loading {self.title}...")

    def _failed(self, error: str) -> None:
        self.refresh_button.setEnabled(True)
        set_notice(self.notice, f"Could not load {self.title}: {error}", warning=True)

    def _loaded(self) -> None:
        self.refresh_button.setEnabled(True)
        snapshot = self.snapshot
        problems = [text for text in (
            snapshot.auto_close_error and f"Paid lines could not be closed automatically: {snapshot.auto_close_error}",
            snapshot.board_error and f"The board could not be loaded: {snapshot.board_error}",
        ) if text]
        if self.blankets_and_quotes and snapshot.quote_error:
            problems.append(f"Quotes could not be loaded: {snapshot.quote_error}")
        closed = len(snapshot.auto_closed)
        messages = []
        if closed:
            messages.append(
                f"Closed {closed} {'line' if closed == 1 else 'lines'} after {PAID_AUTO_CLOSE_DAYS} days in Paid. "
                "Use Show closed in Master Schedule to see them."
            )
        set_notice(self.notice, " ".join(messages + problems) or self.connected_notice, warning=bool(problems))
        self._board_changed()

    def _board_changed(self) -> None:
        self.populate()

    def visible_rows(self) -> list[ScheduleRow]:
        source = self.snapshot.rows if self.snapshot is not None else []
        show_closed = self.is_schedule and self.show_closed.isChecked()
        self.rows = [row for row in source if show_closed or not row.closed]
        return self.filtered(self.rows)

    def filtered(self, source: list[ScheduleRow]) -> list[ScheduleRow]:
        rows = filter_rows(
            source, search=self.search.text(), customer=self._choice(self.customer),
            status=self._choice(self.production),
        )
        billing = self._choice(self.billing)
        return [row for row in rows if not billing or row.billing_status == billing]

    @staticmethod
    def _choice(combo: QComboBox) -> str:
        return "" if combo.currentText() == ANY else combo.currentText()

    @staticmethod
    def _combo(name: str, values: Sequence[str]) -> QComboBox:
        combo = QComboBox()
        combo.setAccessibleName(name)
        combo.addItems(list(values))
        combo.setMinimumContentsLength(10)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        return combo

    def _update_customer_choices(self) -> None:
        customers = {row.customer for row in self.snapshot.rows if row.customer}
        if self.blankets_and_quotes:
            customers.update(record["customer"] for record in filter_quotes(self.snapshot.quotes, status=ALL_OPEN)
                             if record["customer"])
        choices = [ANY, *sorted(customers, key=str.casefold)]
        current = self.customer.currentText()
        if choices != [self.customer.itemText(index) for index in range(self.customer.count())]:
            self.customer.blockSignals(True)
            self.customer.clear()
            self.customer.addItems(choices)
            self.customer.setCurrentText(current if current in choices else ANY)
            self.customer.blockSignals(False)


class MasterSchedulePage(_PlanningPage):
    title = "Master Schedule"
    connected_notice = CONNECTED_NOTICE
    is_schedule = True

    def _build_content(self, layout: PageLayout) -> None:
        self.blankets: list[BlanketLine] = []
        self.actions: dict[str, QPushButton] = {}
        self.salesperson_names: dict[str, str] = {}
        self.schedule_view = "By Job"
        self.calendar_mode = PO_DUE
        self.month = date.today().replace(day=1)
        self._populating = False
        self._dirty_tabs: set[int] = set()
        self._expanded: set[str] = set()
        self._alert_icon: tuple[str, QIcon] | None = None
        layout.parentWidget().setMinimumHeight(560)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setAccessibleName("Schedule summary")
        layout.addWidget(self.summary)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._build_schedule(), "Schedule")
        self.tabs.addTab(self._build_blankets(), "Blankets")
        self.tabs.addTab(self._build_quotes(), "Quotes")
        self.tabs.addTab(self._build_calendar(), "Calendar")
        if not self.blankets_and_quotes:
            self.tabs.setTabVisible(1, False)
            self.tabs.setTabVisible(2, False)
        if self.limited:
            self.tabs.setTabVisible(0, False)
            self.tabs.setCurrentIndex(3)
        self.tabs.currentChanged.connect(self._show_tab)
        layout.addWidget(self.tabs, 1)
        self.board.messageShown.connect(self._board_message)
        self.render_calendar()

    # -- layout -------------------------------------------------------------------------

    def _unavailable(self, name: str) -> QPushButton:
        button = QPushButton(name.replace("&", "&&"))
        button.setEnabled(False)
        button.setToolTip(UNAVAILABLE_TIP)
        self.actions[name] = button
        return button

    def _action_row(self, names: Sequence[str], legend: str) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(flow_row(*(self._unavailable(name) for name in names)))
        layout.addWidget(hint(legend))
        return box

    def _build_schedule(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        views = QHBoxLayout()
        switch, self.view_group = segmented(("By Job", "By PO"), self.switch_schedule_view)
        views.addWidget(switch)
        self.expand_button = QPushButton("Expand All")
        self.collapse_button = QPushButton("Collapse All")
        self.expand_button.clicked.connect(lambda: self._expand_orders(True))
        self.collapse_button.clicked.connect(lambda: self._expand_orders(False))
        views.addWidget(self.expand_button)
        views.addWidget(self.collapse_button)
        self.view_hint = hint("Drag headers to reorder. Click a heading to sort.")
        views.addWidget(self.view_hint, 1)
        layout.addLayout(views)
        self.schedule_tree = tree(SCHEDULE_COLUMNS, flat=False)
        bind_part_menu(self.schedule_tree, self.open_part)
        self.schedule_tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.schedule_tree.sortByColumn(SCHEDULE_IDS.index("due"), Qt.SortOrder.AscendingOrder)
        self.schedule_tree.itemExpanded.connect(lambda item: self._remember(item, True))
        self.schedule_tree.itemCollapsed.connect(lambda item: self._remember(item, False))
        layout.addWidget(self.schedule_tree, 1)
        self._apply_schedule_view()
        layout.addWidget(self._action_row(
            SCHEDULE_ACTIONS,
            "Red = late or invoice past due   Amber = due within 5 days   Gray = production finished   "
            "Blue = blanket   Green = unpaid invoice due within 5 days",
        ))
        set_status = self.actions["Set Status..."]
        set_status.setToolTip(SET_STATUS_TIP)
        set_status.clicked.connect(self.set_status_menu)
        if self.open_invoice or self.open_job:
            self.actions["Open..."].setToolTip("Open the selected job or invoice.")
            self.actions["Open..."].clicked.connect(self.open_menu)
        if self.open_invoice:
            self.actions["Record Payment..."].setToolTip("Open the invoice to record payment.")
            self.actions["Record Payment..."].clicked.connect(lambda: self.open_menu(payment=True))
        for name in ("Edit Comment...", "Close Line", "Reopen Line"):
            self.actions[name].setToolTip("")
            self.actions[name].clicked.connect(lambda checked=False, choice=name: self.edit_line(choice))
        self.schedule_tree.itemSelectionChanged.connect(self._update_schedule_actions)
        # Set Status uses the same move and Undo as the Shop Board.
        self.schedule_message = UndoBar(page, self.schedule_tree)
        return page

    def _build_blankets(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        options = QHBoxLayout()
        self.show_used_blankets = ToggleSwitch("Show used-up blankets")
        self.show_used_blankets.toggled.connect(self._populate_blankets)
        options.addWidget(self.show_used_blankets)
        options.addWidget(hint(
            "Blanket parts are already sold: when the shop has room, run some of the remaining qty."
        ), 1)
        layout.addLayout(options)
        self.blanket_tree = tree(BLANKET_COLUMNS)
        bind_part_menu(self.blanket_tree, self.open_part)
        self.blanket_tree.sortByColumn(
            [column for column, *_ in BLANKET_COLUMNS].index("end"), Qt.SortOrder.AscendingOrder,
        )
        layout.addWidget(self.blanket_tree, 1)
        layout.addWidget(self._action_row(
            BLANKET_ACTIONS,
            f"Red = past its end date   Green = covered by stock   Amber = ends within {BLANKET_EXPIRING_DAYS} days"
            "   Gray = used up or closed out",
        ))
        for name, action in (
            ("Show on Schedule", self.show_blanket_on_schedule),
            ("Temporary Traveler...", self.create_blanket_traveler),
            ("Close Blanket...", self.close_blanket),
        ):
            self.actions[name].setToolTip("")
            self.actions[name].clicked.connect(action)
        self.blanket_tree.itemSelectionChanged.connect(self._update_blanket_actions)
        self.blanket_tree.itemDoubleClicked.connect(lambda _item, _column: self.show_blanket_on_schedule())
        return page

    def _build_quotes(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        filters = QGridLayout()
        self.quote_search = QLineEdit()
        self.quote_search.setAccessibleName("Quote search")
        self.quote_search.setPlaceholderText("Search quotes")
        self.quote_status = self._combo("Show", STATUS_FILTERS)
        self.quote_status.setCurrentText(NEEDS_FOLLOW_UP)
        self.salesperson_label = QLabel("Salesperson")
        self.salesperson = self._combo("Salesperson", (ANY_SALESPERSON,))
        self.quote_customer = self._combo("Quote customer", (ANY_CUSTOMER,))
        for index, (label, widget) in enumerate((
            ("Search", self.quote_search), ("Show", self.quote_status),
            (self.salesperson_label, self.salesperson), ("Customer", self.quote_customer),
        )):
            filters.addWidget(label if isinstance(label, QLabel) else QLabel(label), index // 2, index % 2 * 2)
            filters.addWidget(widget, index // 2, index % 2 * 2 + 1)
        filters.setColumnStretch(1, 1)
        filters.setColumnStretch(3, 1)
        if self.workspace.only_salesperson is not None:
            self.salesperson_label.hide()
            self.salesperson.hide()
        layout.addLayout(filters)
        self.quote_search.textChanged.connect(self._populate_quotes)
        for combo in (self.quote_status, self.salesperson, self.quote_customer):
            combo.currentTextChanged.connect(self._populate_quotes)
        self.quote_tree = tree(QUOTE_COLUMNS)
        self.quote_tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.quote_tree.sortByColumn(
            [column for column, *_ in QUOTE_COLUMNS].index("due"), Qt.SortOrder.AscendingOrder,
        )
        layout.addWidget(self.quote_tree, 1)
        self.quote_summary = hint("")
        layout.addWidget(self.quote_summary)
        layout.addWidget(self._action_row(
            QUOTE_ACTIONS, "Red = reminder is late   Amber = due within 3 days   Gray = closed",
        ))
        clear = self.actions["Clear Follow-ups..."]
        clear.setToolTip("Select open quotes with Ctrl or Shift, then choose Won, Lost or No response.")
        clear.clicked.connect(self.clear_follow_ups)
        self.quote_tree.itemSelectionChanged.connect(lambda: clear.setEnabled(bool(self._selected_open_quotes())))
        if self.open_quote:
            for name in ("Follow-up...", "Open in Quote Builder..."):
                control = self.actions[name]
                control.setToolTip("")
                self.quote_tree.itemSelectionChanged.connect(
                    lambda b=control: b.setEnabled(len(self.quote_tree.selectedItems()) == 1)
                )
                control.clicked.connect(lambda checked=False, action=name: self.open_quote(
                    self.quote_tree.selectedItems()[0].data(0, Qt.ItemDataRole.UserRole), action == "Follow-up...",
                ))
        return page

    def _build_calendar(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        nav = QHBoxLayout()
        for text, step in (("<", -1), (">", 1)):
            button = QPushButton(text)
            button.setAccessibleName("Previous month" if step < 0 else "Next month")
            button.setFixedWidth(40)
            button.clicked.connect(lambda _checked=False, delta=step: self.move_month(delta))
            nav.addWidget(button)
            if step < 0:
                self.month_label = bold(QLabel(""), 14)
                self.month_label.setObjectName("calendarMonth")
                self.month_label.setMinimumWidth(170)
                self.month_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                nav.addWidget(self.month_label)
        today = QPushButton("Today")
        today.clicked.connect(self.show_today)
        nav.addWidget(today)
        modes = (PO_DUE, INVOICE_DUE, QUOTES) if self.blankets_and_quotes else (PO_DUE, INVOICE_DUE)
        switch, self.calendar_group = segmented(modes, self.set_calendar_mode)
        nav.addSpacing(12)
        nav.addWidget(switch)
        nav.addStretch()
        layout.addLayout(nav)
        self.calendar_hint = hint(_SCHEDULE_HINT)
        layout.addWidget(self.calendar_hint)
        grid = QGridLayout()
        grid.setSpacing(2)
        for column, name in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")):
            heading = QLabel(name)
            heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(heading, 0, column)
            grid.setColumnStretch(column, 1)
        self.day_cells: list[tuple[QFrame, QLabel, QListWidget]] = []
        for index in range(42):
            cell = QFrame()
            cell.setObjectName("calendarDay")
            cell.setMinimumHeight(64)
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(3, 2, 3, 3)
            cell_layout.setSpacing(1)
            label = QLabel("")
            listing = QListWidget()
            listing.setObjectName("calendarList")
            listing.setFrameShape(QFrame.Shape.NoFrame)
            listing.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            cell_layout.addWidget(label)
            cell_layout.addWidget(listing, 1)
            grid.addWidget(cell, 1 + index // 7, index % 7)
            self.day_cells.append((cell, label, listing))
        layout.addLayout(grid, 1)
        self.undated_group = QGroupBox("Undated / invalid due dates")
        undated_layout = QVBoxLayout(self.undated_group)
        undated_layout.setContentsMargins(8, 16, 8, 8)
        self.undated_list = QListWidget()
        self.undated_list.setMaximumHeight(70)
        undated_layout.addWidget(self.undated_list)
        self.undated_group.hide()
        layout.addWidget(self.undated_group)
        return page

    def _board_message(self, text: str, error: bool, timeout: int, has_undo: bool) -> None:
        if self.isVisible() and self.tabs.currentIndex() == 0:
            self.schedule_message.show_message(
                text, error=error, timeout=timeout, undo=self.board.undo_last if has_undo else None,
            )
        else:
            self.schedule_message.dismiss()

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Master Schedule", self)
        capacity = menu.addAction("Machine Capacity...")
        display = menu.addAction("Shop-floor Display...")
        capacity.triggered.connect(lambda: self.open_board_tool("capacity"))
        display.triggered.connect(lambda: self.open_board_tool("display"))

        def update():
            available = self.open_board_tool is not None and self.snapshot is not None and self.snapshot.board is not None
            display.setEnabled(available)
            capacity.setEnabled(available and not self.board.read_only.isChecked() and not self.busy)

        menu.aboutToShow.connect(update)
        update()
        return menu

    # -- data ---------------------------------------------------------------------------

    def _loaded(self) -> None:
        self._update_quote_choices()
        super()._loaded()

    def _board_changed(self) -> None:
        self.blankets = blanket_lines(self.snapshot.rows) if self.blankets_and_quotes else []
        if self.snapshot.stock is not None:
            apply_stock(self.blankets, self.snapshot.stock)
        self.populate()

    def visible_quotes(self, *, status: str = ALL_OPEN) -> list[dict[str, str]]:
        records = self.snapshot.quotes if self.snapshot is not None else []
        return filter_quotes(records, status=status, customer=self._choice(self.customer), search=self.search.text())

    def _populate_content(self) -> None:
        self._dirty_tabs = set(range(self.tabs.count()))
        if not self._pending_render:
            self._show_tab(self.tabs.currentIndex())

    def _show_tab(self, index: int) -> None:
        if self.snapshot is None or self._populating or self._pending_render:
            return
        self._populating = True
        try:
            if index in self._dirty_tabs:
                self._dirty_tabs.remove(index)
                if index == 0:
                    self._populate_schedule(self.visible_rows())
                elif index == 1:
                    self._populate_blankets()
                elif index == 2:
                    self.visible_rows()
                    self._populate_quotes()
                elif index == 3:
                    self.render_calendar()
            self._write_summary()
        finally:
            self._populating = False

    # -- Schedule -----------------------------------------------------------------------

    def switch_schedule_view(self, view: str) -> None:
        self.schedule_view = view
        self._apply_schedule_view()
        if self.snapshot is not None:
            self._populate_schedule(self.visible_rows())

    def _apply_schedule_view(self) -> None:
        grouped = self.schedule_view == "By PO"
        header = self.schedule_tree.header()
        order = PO_ORDER if grouped else JOB_ORDER
        for column in SCHEDULE_IDS:
            header.setSectionHidden(SCHEDULE_IDS.index(column), column not in order)
        for target, column in enumerate(order):
            header.moveSection(header.visualIndex(SCHEDULE_IDS.index(column)), target)
        self.schedule_tree.headerItem().setText(SCHEDULE_IDS.index("due"), "Next due / Due" if grouped else "Due")
        self.schedule_tree.setRootIsDecorated(grouped)
        self.expand_button.setVisible(grouped)
        self.collapse_button.setVisible(grouped)
        self.view_hint.setText(
            "Whole-order summaries. Drag headers to reorder." if grouped
            else "Drag headers to reorder. Click a heading to sort."
        )

    def _remember(self, item: QTreeWidgetItem, opened: bool) -> None:
        key = item.data(0, Qt.ItemDataRole.UserRole)
        if key and not self._populating:
            (self._expanded.add if opened else self._expanded.discard)(key)

    def _expand_orders(self, opened: bool) -> None:
        if opened:
            self.schedule_tree.expandAll()
        else:
            self.schedule_tree.collapseAll()

    def _color(self, item: QTreeWidgetItem, role: str | None, columns: int, *, bold: bool = False) -> None:
        if not role:
            return
        color = QColor(colors_for(self)[role])
        for column in range(columns):
            item.setForeground(column, color)
            if bold:
                font = item.font(column)
                font.setBold(True)
                item.setFont(column, font)

    def board_stages(self) -> tuple[str, ...]:
        return self.snapshot.board[0] if self.snapshot is not None and self.snapshot.board else STAGES

    def _schedule_card(self, line_id: str) -> BoardCard | None:
        if self.snapshot is None or self.snapshot.board is None:
            return None
        return next((card for card in self.snapshot.board[1] if card.row.line_id == line_id), None)

    def _warning_icon(self) -> QIcon:
        color = colors_for(self)["warning"]
        if self._alert_icon is None or self._alert_icon[0] != color:
            self._alert_icon = (color, qtawesome.icon("mdi6.alert", color=color))
        return self._alert_icon[1]

    def _schedule_item(self, parent, row: ScheduleRow, today: date, text: str = "") -> SortItem:
        values = schedule_values(row, today)
        values["tree"] = text
        item = SortItem(parent, SCHEDULE_IDS, values, schedule_sort_values(row, today, self.board_stages()))
        item.setData(0, Qt.ItemDataRole.UserRole, row.line_id)
        item.setData(0, PART_LINK_ROLE, (row.customer, row.part_number, row.revision, row.part_build_id))
        status = SCHEDULE_IDS.index("status")
        item.setToolTip(status, status_tip(row))
        if row.traveler_out_of_sync and not row.cancellation_state:
            item.setIcon(status, self._warning_icon())
            item.setData(status, Qt.ItemDataRole.AccessibleTextRole, f"{values['status']}, traveler out of sync")
        tag = row.tag(today)
        self._color(item, SCHEDULE_COLOR_ROLES.get(tag), len(SCHEDULE_IDS), bold=tag == "traveler_out_of_sync")
        return item

    def _populate_schedule(self, rows: list[ScheduleRow]) -> None:
        today = date.today()
        view = self.schedule_tree
        selected = {item.data(0, Qt.ItemDataRole.UserRole) for item in view.selectedItems()}
        view.setSortingEnabled(False)
        view.clear()
        if self.schedule_view == "By PO":
            self._populate_orders(rows, today)
        else:
            for row in rows:
                self._schedule_item(view, row, today)
        view.setSortingEnabled(True)
        # Keep the selection across reloads, so a Set Status result stays in view.
        if selected:
            for item in tree_items(view):
                if item.data(0, Qt.ItemDataRole.UserRole) in selected:
                    item.setSelected(True)
        self._update_schedule_actions()

    def selected_schedule_row(self) -> ScheduleRow | None:
        items = self.schedule_tree.selectedItems()
        if len(items) != 1 or self.snapshot is None:
            return None
        line_id = items[0].data(0, Qt.ItemDataRole.UserRole)
        return next((row for row in self.snapshot.rows if row.line_id == line_id), None)

    @staticmethod
    def status_choices(row: ScheduleRow) -> tuple[str, ...]:
        """Manual overrides offered for ``row`` ("" = Automatic); empty when the board alone decides."""
        if row.closed or row.cancellation_state or row.is_component_job:
            return ()
        choices = manual_status_choices(row.order_type, invoiced=bool(row.invoices))
        return choices if len(choices) > 1 or row.manual_status else ()

    def _update_schedule_actions(self) -> None:
        row = self.selected_schedule_row()
        editable = bool(self.client and not self.limited and row and not row.is_component_job)
        self.actions["Edit Comment..."].setEnabled(editable and not row.closed)
        self.actions["Close Line"].setEnabled(editable and not row.closed and row.can_close)
        self.actions["Reopen Line"].setEnabled(editable and row.closed)
        if self.open_invoice or self.open_job:
            self.actions["Open..."].setEnabled(bool(row and not row.is_component_job))
        if self.open_invoice:
            self.actions["Record Payment..."].setEnabled(bool(row and row.unpaid_invoices and not row.is_component_job))
        self.actions["Set Status..."].setEnabled(self.client is not None and row is not None and (
            self._schedule_card(row.line_id) is not None or bool(self.status_choices(row))
        ))

    def edit_line(self, action: str) -> None:
        row = self.selected_schedule_row()
        if not row or self.limited or row.is_component_job:
            return
        if reason := self.board.write_block():
            self.notice.setText(reason)
            return
        if action == "Edit Comment...":
            text, ok = QInputDialog.getText(self, "Edit Comment", row.part_number, text=row.comment or "")
            if not ok:
                return
            def write():
                self.client.set_master_schedule_comment(row.line_id, text.strip())
        else:
            if QMessageBox.question(
                self, action, f"{action} for {row.display_number}, {row.part_number} Rev {row.revision}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            def write():
                if action == "Close Line":
                    self.client.close_master_schedule_lines([row.line_id])
                else:
                    self.client.reopen_master_schedule_line(row.line_id)
        if not self.board.launch(
            write, lambda _: self.refresh(), lambda error: QMessageBox.critical(self, action, str(error)),
        ):
            self.notice.setText("The schedule is still loading. Try again in a moment.")

    def open_menu(self, *, payment: bool = False) -> None:
        row = self.selected_schedule_row()
        if not row:
            return
        menu = QMenu(self)
        if self.open_job and not payment:
            job = menu.addAction("Open in Job Builder...")
            job.triggered.connect(lambda: self.open_job(row.purchase_order_id, row.line_id))
        if self.open_invoice and not payment:
            start = menu.addAction("Open in Invoice Builder...")
            start.setEnabled(not row.closed and row.order_type != "Blanket" and not row.cancellation_state)
            start.triggered.connect(lambda: self.open_invoice(row.purchase_order_id, row.line_id))
        seen = set()
        invoices = row.unpaid_invoices if payment else row.invoices
        for ref in invoices if self.open_invoice else ():
            if ref.invoice_id not in seen:
                seen.add(ref.invoice_id)
                action = menu.addAction(f"{'Record Payment' if payment else 'Open Invoice'} {ref.invoice_number}...")
                action.triggered.connect(lambda checked=False, key=ref.invoice_id: self.open_invoice("", "", key, payment))
        control = self.actions["Record Payment..." if payment else "Open..."]
        menu.exec(control.mapToGlobal(control.rect().bottomLeft()))

    def set_status_menu(self) -> None:
        row = self.selected_schedule_row()
        if row is None:
            return
        button = self.actions["Set Status..."]
        self.status_menu(row).exec(button.mapToGlobal(button.rect().bottomLeft()))

    def status_menu(self, row: ScheduleRow) -> QMenu:
        """Board columns move the card exactly like a drop on the board; Blanket/Automatic is the manual override."""
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        blocked = self.board.write_block()
        card = self._schedule_card(row.line_id)
        if card is not None:
            blocked = self.board.move_block(card)
            menu.addSection("Move on the board")
            for stage in self.board_stages():
                action = menu.addAction(stage)
                action.setCheckable(True)
                action.setChecked(stage == card.location)
                if stage == card.location:
                    action.setEnabled(False)
                    action.setToolTip("The card is here now.")
                    continue
                moves, reason = drop_choices(card, stage)
                if moves:
                    tip = moves[0].label if len(moves) == 1 else "Choose how far to finish the route."
                elif needs_invoice(card, stage):
                    tip = "Needs saved invoices covering the full ordered quantity first."
                else:
                    tip = reason
                action.setEnabled(not blocked and (bool(moves) or needs_invoice(card, stage)))
                action.setToolTip(blocked or tip)
                action.triggered.connect(
                    lambda _checked=False, target=stage: self.board.move_card_to(card, target)
                )
        choices = self.status_choices(row)
        if choices:
            write_blocked = self.board.write_block()
            menu.addSection("Blanket balance")
            for value in choices:
                action = menu.addAction(value or AUTOMATIC)
                action.setCheckable(True)
                action.setChecked(value == row.manual_status)
                action.setEnabled(not write_blocked and value != row.manual_status)
                action.setToolTip(write_blocked or (
                    "Production follows the board." if not value
                    else "Legacy blanket-balance management: the line leaves the board."
                ))
                action.triggered.connect(
                    lambda _checked=False, chosen=value: self.board.save_manual_status(row, chosen)
                )
        if blocked:
            menu.addSeparator()
            menu.addAction(blocked).setEnabled(False)
        return menu

    def _populate_orders(self, rows: list[ScheduleRow], today: date) -> None:
        all_rows = self.snapshot.rows
        all_by_id = {row.line_id: row for row in all_rows}
        by_job = {row.job_id: row for row in all_rows if row.job_id}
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
        visible: dict[str, list[ScheduleRow]] = {}
        for row in shown.values():
            visible.setdefault(row.purchase_order_id, []).append(row)
        full: dict[str, list[ScheduleRow]] = {order: [] for order in visible}
        for row in all_rows:
            if row.purchase_order_id in full:
                full[row.purchase_order_id].append(row)
        filtered = (self.search.text().strip(), self.customer.currentText(), self.production.currentText(),
                    self.billing.currentText()) != ("", ANY, ANY, ANY)
        items: dict[str, QTreeWidgetItem] = {}
        for order, lines in visible.items():
            first = lines[0]
            progress = OrderProgress.from_lines(full[order])
            values = {
                "tree": first.display_number, "customer": first.customer,
                "due": progress.next_due.isoformat() if progress.next_due else "",
                "status": f"{progress.complete} of {progress.total} lines complete",
                "billing": progress.billing, "invoice": progress.invoice_numbers,
            }
            item = SortItem(self.schedule_tree, SCHEDULE_IDS, values, {
                "tree": first.display_number.casefold(), "customer": first.customer.casefold(),
                "due": (progress.next_due is None, progress.next_due or date.max),
            })
            key = "order:" + order
            item.setData(0, Qt.ItemDataRole.UserRole, key)
            tag = highest_priority_tag({line.tag(today) for line in full[order]})
            self._color(item, SCHEDULE_COLOR_ROLES.get(tag), len(SCHEDULE_IDS))
            items[key] = item
        pending = sorted(shown.values(), key=lambda row: row.is_component_job)
        while pending:
            waiting = []
            for row in pending:
                parent_key = parent_line(row) if row.is_component_job else ""
                if parent_key not in shown:
                    parent_key = "order:" + row.purchase_order_id
                if parent_key not in items:
                    waiting.append(row)
                    continue
                items[row.line_id] = self._schedule_item(
                    items[parent_key], row, today,
                    row.part_number if row.is_component_job else f"Line {row.line_number}",
                )
            if len(waiting) == len(pending):
                break
            pending = waiting
        for key, item in items.items():
            item.setExpanded(filtered or key in self._expanded)

    # -- Blankets -----------------------------------------------------------------------

    def visible_blankets(self) -> list[BlanketLine]:
        customer = self._choice(self.customer).casefold()
        needle = self.search.text().strip().casefold()
        return [
            blanket for blanket in self.blankets
            if (blanket.is_open or self.show_used_blankets.isChecked())
            and (not customer or blanket.customer.casefold() == customer)
            and (not needle or any(needle in text.casefold() for text in (
                blanket.part_number, blanket.display_number, blanket.customer)))
        ]

    def _populate_blankets(self) -> None:
        today = date.today()
        view = self.blanket_tree
        selected = self.selected_blanket()
        selected_key = selected.key if selected else None
        columns = [column for column, *_ in BLANKET_COLUMNS]
        view.setSortingEnabled(False)
        view.clear()
        for blanket in self.visible_blankets():
            values, sort_values = blanket_values(blanket, today)
            item = SortItem(view, columns, values, sort_values)
            item.setData(0, Qt.ItemDataRole.UserRole, blanket.key)
            build_id = next((line.part_build_id for line in blanket.balance_lines if line.part_build_id), "")
            item.setData(0, PART_LINK_ROLE, (blanket.customer, blanket.part_number, blanket.revision, build_id))
            self._color(item, BLANKET_COLOR_ROLES.get(blanket.tag(today)), len(columns))
            if blanket.key == selected_key:
                view.setCurrentItem(item)
        view.setSortingEnabled(True)
        self._update_blanket_actions()
        if self.tabs.currentIndex() == 1 and not self._populating:
            self._write_summary()

    def selected_blanket(self) -> BlanketLine | None:
        items = self.blanket_tree.selectedItems()
        if len(items) != 1:
            return None
        key = items[0].data(0, Qt.ItemDataRole.UserRole)
        return next((blanket for blanket in self.blankets if blanket.key == key), None)

    def _update_blanket_actions(self) -> None:
        blanket = self.selected_blanket()
        self.actions["Show on Schedule"].setEnabled(blanket is not None)
        self.actions["Temporary Traveler..."].setEnabled(bool(blanket and blanket.is_open and self.client))
        close = self.actions["Close Blanket..."]
        close.setText("Open Closeout Invoice" if blanket and blanket.closed_out else "Close Blanket...")
        close.setEnabled(bool(blanket and self.open_invoice and self.client))

    def show_blanket_on_schedule(self) -> None:
        blanket = self.selected_blanket()
        if blanket is None or not blanket.balance_lines:
            return
        line = next((row for row in blanket.balance_lines if not row.closed), blanket.balance_lines[0])
        self.tabs.setCurrentIndex(0)
        target = next((item for item in tree_items(self.schedule_tree)
                       if item.data(0, Qt.ItemDataRole.UserRole) == line.line_id), None)
        if target is None:
            self.search.clear()
            for combo in (self.customer, self.production, self.billing):
                combo.setCurrentText(ANY)
            if line.closed:
                self.show_closed.setChecked(True)
            self.populate()
            target = next((item for item in tree_items(self.schedule_tree)
                           if item.data(0, Qt.ItemDataRole.UserRole) == line.line_id), None)
        if target is not None:
            parent = target.parent()
            while parent is not None:
                parent.setExpanded(True)
                parent = parent.parent()
            self.schedule_tree.setCurrentItem(target)
            self.schedule_tree.scrollToItem(target)

    def create_blanket_traveler(self) -> None:
        blanket = self.selected_blanket()
        if blanket is None or not blanket.is_open or self.client is None or self.busy:
            return
        client = self.client
        actions = RemoteBlanketActions(client)
        title = "Temporary Blanket Traveler"

        def ready(plan):
            dialog = BlanketTravelerDialog(self, plan.snapshot)
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.quantity is None:
                return
            quantity = dialog.quantity

            def generate():
                return save_to_downloads(plan, quantity, company=client.company_profile())

            def saved(path):
                GeneratedFilesDialog(
                    self, title, path, folder=path.parent,
                    erp_message="Temporary blanket traveler; no ERP copy is kept.",
                    details="This is not an approved job traveler and has no inspection QR code.",
                ).show()

            self.board.launch(generate, saved, lambda error: QMessageBox.critical(
                self, title, f"Could not save the traveler to Downloads:\n{error}",
            ))

        self.board.launch(lambda: actions.temporary_traveler(blanket.key), ready,
                          lambda error: QMessageBox.critical(self, title, str(error)))

    def close_blanket(self) -> None:
        blanket = self.selected_blanket()
        if blanket is None or self.open_invoice is None or self.client is None or self.busy:
            return
        actions, title = RemoteBlanketActions(self.client), "Close Blanket"
        po_id, display = blanket.purchase_order_id, blanket.display_number

        def preview():
            existing = actions.existing_closeout(po_id)
            return existing, None if existing else actions.preview_closeout(po_id)

        def ready(result):
            existing, plan = result
            if existing is not None:
                invoice_id, number = existing
                if QMessageBox.question(
                    self, title, f"Blanket PO {display} was already closed out on invoice {number}.\n\n"
                    "Open that invoice?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                ) == QMessageBox.StandardButton.Yes:
                    self.open_invoice(po_id, "", invoice_id)
                return
            dialog = BlanketCloseoutDialog(self, plan)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            self.board.launch(lambda: actions.save_closeout(plan),
                              lambda invoice_id: self._closeout_saved(plan, invoice_id),
                              lambda error: QMessageBox.critical(
                                  self, title, f"Could not confirm the closeout was saved:\n{error}\n\n"
                                  "Refresh and check for an existing closeout invoice before retrying.",
                              ))

        self.board.launch(preview, ready, lambda error: QMessageBox.critical(self, title, str(error)))

    def _closeout_saved(self, plan, invoice_id: str) -> None:
        po_id = plan.purchase_order_id
        window = self.window()
        was_enabled = window.isEnabled()

        def finish(notes):
            window.setEnabled(was_enabled)
            self.refresh()
            if notes:
                QMessageBox.warning(
                    self, "Closeout Saved - Inspection Setup Needs Attention",
                    f"Closeout invoice {plan.invoice.invoice_number} and its jobs were saved.\n\n"
                    + "\n\n".join(notes)
                    + "\n\nOpen the closeout job in Job Builder and Update Traveler to retry inspection setup.",
                )
            self.open_invoice(po_id, "", invoice_id)

        if not plan.jobs:
            finish([])
            return
        if self.inspection_open is not None and self.inspection_open():
            finish(["Close Quality Builder before retrying inspection setup for the closeout jobs."])
            return
        client = self.client
        set_notice(self.notice, "Closeout saved. Setting up inspections...")
        window.setEnabled(False)

        def sync_inspections():
            notes = []
            for planned in plan.jobs:
                job = planned.tree.job
                try:
                    synced = client.sync_inspection_jobs(job.entity_id)
                    if not synced.ready:
                        notes.append(f"{job.part_number}: {synced.note}")
                except (RuntimeError, OSError, ValueError) as error:
                    notes.append(f"{job.part_number}: {error}")
            return notes

        self.board.launch(sync_inspections, finish, lambda error: finish([str(error)]))

    # -- Quotes -------------------------------------------------------------------------

    def _update_quote_choices(self) -> None:
        records = self.snapshot.quotes if self.snapshot is not None else []
        self.salesperson_names = {record["salesperson_id"]: record["salesperson"] for record in records
                                  if record["salesperson_id"]}
        people = sorted(self.salesperson_names.values(), key=str.casefold)
        unassigned = any(not record["salesperson_id"] for record in records)
        customers = sorted({r["customer"].strip() for r in records if r["customer"].strip()}, key=str.casefold)
        for combo, choices in (
            (self.salesperson, [ANY_SALESPERSON, *people, *([NO_SALESPERSON] if unassigned else [])]),
            (self.quote_customer, [ANY_CUSTOMER, *customers]),
        ):
            current = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(choices)
            combo.setCurrentText(current if current in choices else choices[0])
            combo.blockSignals(False)
        today = date.today()
        due = sum(needs_follow_up(record, today) for record in records)
        self.tabs.setTabText(2, f"Quotes ({due} due)" if due else "Quotes")

    def visible_quote_records(self) -> list[dict[str, str]]:
        records = self.snapshot.quotes if self.snapshot is not None else []
        chosen = self.salesperson.currentText()
        salesperson = ("" if chosen == ANY_SALESPERSON else NO_SALESPERSON if chosen == NO_SALESPERSON else next(
            (identity for identity, name in self.salesperson_names.items() if name == chosen), ""
        ))
        customer = self.quote_customer.currentText()
        return filter_quotes(
            records, status=self.quote_status.currentText(), salesperson_id=salesperson,
            customer="" if customer == ANY_CUSTOMER else customer, search=self.quote_search.text(),
        )

    def _populate_quotes(self) -> None:
        today = date.today()
        view = self.quote_tree
        selected = {item.data(0, Qt.ItemDataRole.UserRole) for item in view.selectedItems()}
        columns = [column for column, *_ in QUOTE_COLUMNS]
        view.setSortingEnabled(False)
        view.clear()
        shown = self.visible_quote_records()
        for record in shown:
            values = {
                "quote": record["quote_number"], "customer": record["customer"], "parts": record["parts"],
                "salesperson": record["salesperson"], "sent": record["sent_date"],
                "due": record["follow_up_date"], "when": when_text(record, today), "status": record["status"],
            }
            sort_values = {key: (value == "", value.casefold()) for key, value in values.items()}
            sort_values["when"] = sort_values["due"]
            item = SortItem(view, columns, values, sort_values)
            item.setData(0, Qt.ItemDataRole.UserRole, record["quote_id"])
            if record["quote_id"] in selected:
                item.setSelected(True)
            self._color(item, QUOTE_COLOR_ROLES.get(quote_tag(record, today)), len(columns))
        view.setSortingEnabled(True)
        total = len(self.snapshot.quotes) if self.snapshot is not None else 0
        self.quote_summary.setText(f"{len(shown)} of {total} quotes")

    def _selected_open_quotes(self) -> list[dict[str, str]]:
        if self.client is None or self.limited or self.snapshot is None:
            return []
        selected = {item.data(0, Qt.ItemDataRole.UserRole) for item in self.quote_tree.selectedItems()}
        records = [record for record in self.snapshot.quotes if record["quote_id"] in selected]
        return records if all(record["status"] == OPEN for record in records) else []

    def clear_follow_ups(self) -> None:
        records = self._selected_open_quotes()
        if not records:
            return
        if reason := self.board.write_block():
            self.notice.setText(reason)
            return
        title = "Clear Follow-ups"
        target = (f"{records[0]['quote_number']} ({records[0]['customer']})" if len(records) == 1
                  else f"all {len(records)} selected quotes")
        status, ok = QInputDialog.getItem(
            self, title, f"Stop reminders for {target} and keep the sent dates.\nOutcome:",
            CLOSED_STATUSES, 0, False,
        )
        if not ok:
            return
        client = self.client

        def save():
            # The API saves one quote at a time. Check the whole selection before the first write.
            current = {row["quote_id"]: row for row in client.sent_quote_follow_ups()}
            for record in records:
                if current.get(record["quote_id"]) != record:
                    raise ValueError(f"Quote {record['quote_number']} changed. No follow-ups were cleared.")
            for saved, record in enumerate(records):
                try:
                    client.save_quote_follow_up(
                        record["quote_id"], sent_date=record["sent_date"], follow_up_date="", status=status,
                    )
                except (RuntimeError, OSError, ValueError) as error:
                    raise RuntimeError(
                        f"Stopped at quote {record['quote_number']}: {error}\n\n"
                        f"{saved} of {len(records)} changes confirmed. Check the refreshed list before retrying."
                    ) from error

        def failed(error: Exception) -> None:
            self.refresh()
            QMessageBox.critical(self, title, str(error))

        if self.board.launch(save, lambda _: self.refresh(), failed):
            self.notice.setText(f"Clearing follow-ups for {target}...")
        else:
            self.notice.setText("The schedule is still loading. Try again in a moment.")

    # -- Calendar -----------------------------------------------------------------------

    def set_calendar_mode(self, mode: str) -> None:
        self.calendar_mode = mode
        self.render_calendar()
        self._write_summary()

    def move_month(self, delta: int) -> None:
        year, index = divmod(self.month.year * 12 + self.month.month - 1 + delta, 12)
        if 2 <= year <= 9998:
            self.month = date(year, index + 1, 1)
            self.render_calendar()

    def show_today(self) -> None:
        self.month = date.today().replace(day=1)
        self.render_calendar()

    def calendar_entries(self) -> list:
        if self.snapshot is None:
            return []
        if self.calendar_mode == QUOTES:
            return list(quote_reminders(self.visible_quotes()))
        rows = self.visible_rows()
        if self.calendar_mode == INVOICE_DUE:
            # Closed, fully paid lines still show when their invoices were due.
            visible_ids = {row.line_id for row in self.rows}
            rows = self.filtered([*self.rows, *(
                row for row in self.snapshot.rows if row.line_id not in visible_ids
                and row.closed and row.invoices and not row.unpaid_invoices
            )])
        return list(group_due_rows(rows, self.calendar_mode))

    def render_calendar(self) -> None:
        colors = colors_for(self)
        quotes = self.calendar_mode == QUOTES
        self.calendar_hint.setText(_QUOTES_HINT if quotes else _SCHEDULE_HINT)
        self.undated_group.setTitle("Undated / invalid reminder dates" if quotes else "Undated / invalid due dates")
        self.month_label.setText(self.month.strftime("%B %Y"))
        entries = self.calendar_entries()
        by_day: dict[date | None, list] = {}
        for entry in entries:
            by_day.setdefault(entry.due, []).append(entry)
        weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(self.month.year, self.month.month)
        days = [day for week in weeks for day in week]
        today = date.today()
        for index, (cell, label, listing) in enumerate(self.day_cells):
            if index >= len(days):
                cell.hide()
                continue
            cell.show()
            day = days[index]
            label.setText(f"{day.day} *" if day == today else str(day.day))
            label.setObjectName("calendarToday" if day == today else "hint" if day.month != self.month.month else "")
            restyle(label)
            self._fill_list(listing, by_day.get(day, []), colors)
        undated = by_day.get(None, [])
        self._fill_list(self.undated_list, undated, colors)
        self.undated_group.setVisible(bool(undated))

    @staticmethod
    def _fill_list(listing: QListWidget, entries: list, colors: dict[str, str]) -> None:
        listing.clear()
        for entry in entries:
            item = QListWidgetItem(entry.label)
            item.setForeground(QColor(entry.color(colors)))
            item.setToolTip(read_only_details(entry.details))
            listing.addItem(item)

    # -- summary ------------------------------------------------------------------------

    def _write_summary(self) -> None:
        if self.snapshot is None:
            return
        today = date.today()
        tab = self.tabs.currentIndex()
        if tab == 3 and self.calendar_mode == QUOTES:
            records = self.visible_quotes()
            due = sum(needs_follow_up(record, today) for record in records)
            self.summary.setText(f"{len(records)} open quote follow-ups   |   {due} reminders due")
            return
        if tab == 1:
            totals = summarize_blankets(self.blankets)
            stock_text = (
                "Stock unavailable" if self.snapshot.stock_error
                else f"From stock {totals.stock:,}   |   To make {totals.to_make:,}   |   "
                f"Covered by stock {totals.covered_count}"
            )
            self.summary.setText(
                f"Open blankets: {totals.open_count} parts on {totals.po_count} POs   |   "
                f"Total qty {totals.blanket_quantity:,}   |   Released {totals.released:,}   |   "
                f"Remaining {totals.remaining:,}   |   {stock_text}   |   "
                f"Remaining value ${totals.remaining_value:,.2f}"
            )
            return
        summary = summarize(self.rows, today)
        components = sum(row.is_component_job and not row.closed for row in self.rows)
        component_text = f"   |   Component jobs {components}" if components else ""
        if self.limited:
            self.summary.setText(
                f"{summary.line_count} open lines   |   Late {summary.late_count}   |   "
                f"Due this week {summary.due_this_week}{component_text}"
            )
            return
        self.summary.setText(
            f"{summary.line_count} open lines (production follows board; billing separate)   |   "
            f"Open value ${summary.open_value:,.2f}   |   "
            f"Late {summary.late_count}   |   Due this week {summary.due_this_week}   |   "
            f"Invoiced, not yet due ${summary.invoiced_not_due:,.2f}   |   "
            f"Past-due invoices {summary.past_due_invoice_count} (${summary.past_due_invoice_amount:,.2f})"
            f"{component_text}"
        )


class ShopBoardPage(_PlanningPage):
    title = "Shop Board"
    connected_notice = (
        "Invoiced and Delivered require full invoice coverage. Moving cards does not change invoices or payments."
    )
    is_schedule = False

    def _build_content(self, layout: PageLayout) -> None:
        layout.addWidget(self.board, 1)
        self.board.show()

    def ribbon_menu(self) -> QMenu:
        menu = QMenu(self.title, self)
        refresh = menu.addAction("Refresh")
        refresh.setEnabled(self.client is not None)
        refresh.triggered.connect(self.refresh_button.click)
        return menu

    def board_cards(self) -> list[BoardCard]:
        rows = self.visible_rows()
        by_id = {card.row.line_id: card for card in self.snapshot.board[1]}
        visible_ids = {row.line_id for row in rows}
        cards = [by_id[row.line_id] for row in rows if row.line_id in by_id]
        if not any(row.is_component_job for row in self.rows):
            cards.extend(card for card in by_id.values() if card.row.is_component_job
                         and card.row.root_line_id in visible_ids and card.row.line_id not in visible_ids)
        return cards

    def _populate_content(self) -> None:
        if self.snapshot.board is None:
            self.board.show_unavailable("The board is not available right now.", defer_render=self._pending_render)
            return
        stages, _cards, machines = self.snapshot.board
        lines: dict[str, list[ScheduleRow]] = {}
        for row in self.snapshot.rows:
            lines.setdefault(row.purchase_order_id, []).append(row)
        # Whole-PO progress, as in By PO, even when only some cards pass the filters.
        orders = {order: OrderProgress.from_lines(rows) for order, rows in lines.items()}
        self.board.set_data(stages, self.board_cards(), machines, orders, defer_render=self._pending_render)
