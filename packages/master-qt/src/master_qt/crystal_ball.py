"""Qt Crystal Ball through the API: Projections, Rankings, Forecasting and Pricing.

Update Stock, Edit Part Info, Edit History, Add Part and revision changes save through the API.
"""

from calendar import month_abbr
from collections.abc import Callable, Sequence
from datetime import date

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QWheelEvent
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFormLayout, QGridLayout, QLabel, QLineEdit, QMenu, QMessageBox,
    QPushButton, QScrollArea, QSplitter, QStackedWidget, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QWidget,
)

from crystal_ball.forecast_model import DemandOutlook, ForecastGroup, demand_outlook, grouped_outlooks
from crystal_ball.projection_model import (
    AVERAGE_YEARS, QUANTITY, REVENUE, PartRecord, filter_parts, rank_parts, summarize,
)
from crystal_ball.stock_label import average_text, label_title, save_stock_label
from erp_api.client import ApiClient, RemoteCrystalBallStore
from master_front_end.access import ADMIN_PERMISSION, FULL_ACCESS, Access
from qms_common.cpi_updates import UPDATE_LABEL
from qms_common.inflation import refresh_cpi

from .charts import ChartView, pen, text
from .cpi import update_cpi
from .crystal_ball_comparison import CustomerComparisonPanel
from .crystal_ball_dialogs import FormDialog, HistoryDialog, notes_box
from .crystal_ball_pricing import PricingPanel
from .crystal_ball_trend import RankingTrendPanel
from .editing import add_buttons
from .flow_layout import flow_row, labelled
from .formatting import money
from .generated_files import GeneratedFilesDialog
from .requests import RequestOwner, api_context
from .toggle_switch import ToggleSwitch
from .widgets import PageLayout, SortItem, bold, colors_for, hint, set_notice, tree, tree_items

ANY = "(All)"
YEAR_COLUMNS = 5
SEARCH_DELAY_MS = 250
CONNECTED_NOTICE = (
    "Stock, part information, history and revision changes save through the API."
)
ROW_LEGEND = "Red = short (needs building)\nGray = no orders in the last 3 years"
COLOR_ROLE = Qt.ItemDataRole.UserRole + 1

# (column id, heading, width, anchor); year columns y0..y4 get their headings from the chosen year.
COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("customer", "Customer", 110, "w"),
    ("part", "Part #", 150, "w"),
    ("rev", "Rev", 45, "c"),
    ("treatment", "Treatment", 110, "w"),
    *((f"y{index}", "", 62, "e") for index in range(YEAR_COLUMNS)),
    ("avg", f"{AVERAGE_YEARS}yr Avg", 70, "e"),
    ("pace", "Pace", 65, "e"),
    ("delta", "Δ", 65, "e"),
    ("stock", "Stock", 60, "e"),
    ("short", "Short", 60, "e"),
    ("revenue", "Revenue", 95, "e"),
    ("last", "Last Order", 90, "c"),
)
COLUMN_IDS = tuple(column for column, *_ in COLUMNS)
TEXT_COLUMNS = ("customer", "part", "rev", "treatment")
RANK_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("rank", "Rank", 50, "c"),
    ("prev", "Prev", 50, "c"),
    ("move", "Move", 55, "c"),
    ("customer", "Customer", 130, "w"),
    ("part", "Part #", 170, "w"),
    ("rev", "Rev", 45, "c"),
    ("qty", "Qty", 75, "e"),
    ("revenue", "Revenue", 110, "e"),
    ("avg_price", "Avg Price Ea", 100, "e"),
)
ORDER_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("date", "PO Received", 85, "c"),
    ("due", "Due Date", 85, "c"),
    ("po", "PO #", 100, "w"),
    ("qty", "Qty", 60, "e"),
    ("unit", "Unit $", 75, "e"),
    ("ext", "Ext $", 90, "e"),
    ("invoices", "Invoices", 120, "w"),
)
GROUP_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("rank", "#", 40, "e"),
    ("customer", "Customer", 120, "w"),
    ("part", "Part #", 130, "w"),
    ("rev", "Rev", 50, "w"),
    ("baseline", f"{AVERAGE_YEARS}yr Baseline", 100, "e"),
    ("recorded", "Recorded Due", 100, "e"),
    ("additional", "Est. Additional", 110, "e"),
    ("outlook", "Outlook", 100, "e"),
)
MONTH_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("month", "Month", 90, "w"),
    *((f"h{index}", "", 90, "e") for index in range(AVERAGE_YEARS)),
    ("baseline", f"{AVERAGE_YEARS}yr Baseline", 105, "e"),
    ("recorded", "Recorded Due", 105, "e"),
    ("additional", "Est. Additional", 110, "e"),
    ("outlook", "Outlook", 100, "e"),
)
DEMAND_OUTLOOK, CUSTOMER_OUTLOOK, PART_DEMAND, CUSTOMER_COMPARISON = (
    "Demand Outlook", "Customer Outlook", "Part Demand", "Customer Comparison",
)
FORECAST_VIEWS = (DEMAND_OUTLOOK, CUSTOMER_OUTLOOK, PART_DEMAND, CUSTOMER_COMPARISON)
FORECAST_SCOPE = (
    "Uses Year, Customer and Search above. Inactive/short-only checkboxes do not "
    "limit forecasting. Additional demand is estimated for the full selected calendar year."
)
COMPARISON_SCOPE = (
    "Monthly mode uses Year and Search; annual trend uses Fit years and Search. "
    "Choose customers using the checkboxes below; "
    "the single-customer dropdown and inactive/short-only flags do not limit comparison."
)
GROUPS_HINT = (
    "Ranked by full-year outlook. Select a row for monthly detail.\n"
    "Each row forecasts independently; row totals may exceed the all-demand outlook."
)
FORECAST_LEGEND = (
    "Solid bars: recorded due demand (open + closed)   |   "
    "Hatched bars: estimated additional   |   Dashed line: 3-year same-month baseline"
)
FORECAST_METHOD = (
    "Method: baseline = same-month due units in the prior 3 years / 3. "
    "Estimated additional = max(baseline - recorded, 0) for each month in the selected scope.\n"
)
PROJECTIONS, RANKINGS, FORECASTING, PRICING = range(4)
ALIGNMENT = {
    "w": Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
    "c": Qt.AlignmentFlag.AlignCenter,
    "e": Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
}


def whole(value: float) -> str:
    return f"{round(value):,}"


def part_id(part: PartRecord) -> str:
    return "\x1f".join(part.key)


def column_year(year: int, index: int) -> int:
    return year - (YEAR_COLUMNS - 1) + index


def row_values(part: PartRecord, year: int, today: date) -> dict[str, str]:
    short = part.short(year)
    revenue = part.revenue(year)
    values = {
        "customer": part.customer,
        "part": part.part_number,
        "rev": part.revision,
        "treatment": part.treatment,
        "avg": whole(part.average(year)),
        "pace": whole(part.pace(year, today)),
        "delta": f"{part.delta(year, today):+,.0f}",
        "stock": "" if part.stock is None else f"{part.stock:,}",
        "short": f"{short:,}" if short else "",
        "revenue": money(revenue) if revenue else "",
        "last": part.last_order_date,
    }
    for index in range(YEAR_COLUMNS):
        quantity = part.quantity(column_year(year, index))
        values[f"y{index}"] = f"{quantity:,}" if quantity else ""
    return values


def sort_values(part: PartRecord, year: int, today: date) -> dict[str, object]:
    values: dict[str, object] = {
        "customer": part.customer.casefold(),
        "part": part.part_number.casefold(),
        "rev": part.revision.casefold(),
        "treatment": part.treatment.casefold(),
        "avg": part.average(year),
        "pace": part.pace(year, today),
        "delta": part.delta(year, today),
        "stock": -1 if part.stock is None else part.stock,
        "short": part.short(year),
        "revenue": part.revenue(year),
        "last": part.last_order_date,
    }
    for index in range(YEAR_COLUMNS):
        values[f"y{index}"] = part.quantity(column_year(year, index))
    return values


def totals_values(parts: Sequence[PartRecord], year: int, today: date) -> dict[str, str]:
    # Sum the displayed whole-piece values so the footer agrees with the visible rows.
    values = {
        "customer": "Totals",
        "avg": f"{sum(round(part.average(year)) for part in parts):,}",
        "pace": f"{sum(round(part.pace(year, today)) for part in parts):,}",
        "delta": f"{sum(round(part.delta(year, today)) for part in parts):+,}",
        "stock": f"{sum(part.stock or 0 for part in parts):,}",
        "short": f"{sum(part.short(year) for part in parts):,}",
        "revenue": money(sum(part.revenue(year) for part in parts)),
    }
    for index in range(YEAR_COLUMNS):
        values[f"y{index}"] = f"{sum(part.quantity(column_year(year, index)) for part in parts):,}"
    return values


def summary_text(visible: Sequence[PartRecord], parts: Sequence[PartRecord], year: int, today: date) -> str:
    summary = summarize(list(visible), year, today)
    pace_text = f"pace {whole(summary.pace)}   |   " if year == today.year else ""
    undated = sum(not order.due_date for part in parts for order in part.orders)
    return (
        f"{summary.part_count} parts   |   {year} due qty {whole(summary.quantity)}   |   {pace_text}"
        f"{AVERAGE_YEARS}yr avg {whole(summary.average)}   |   Revenue ${summary.revenue:,.2f}   |   "
        f"Parts short {summary.short_count}"
        + (f"   |   {undated} order lines missing due dates (excluded; Show inactive to inspect)" if undated else "")
    )


def load_parts(client: ApiClient) -> list[PartRecord]:
    """Worker-thread load: CPI first (inflation-adjusted charts read it), then every part's history."""
    with api_context(client):
        refresh_cpi(force=True)
    return RemoteCrystalBallStore(client).load_parts()


def aligned_tree(columns: tuple[tuple[str, str, int, str], ...], *, sortable: bool = False) -> QTreeWidget:
    view = tree(tuple((column, heading, width) for column, heading, width, _ in columns))
    view.setSortingEnabled(sortable)
    for index, (*_, anchor) in enumerate(columns):
        view.headerItem().setTextAlignment(index, ALIGNMENT[anchor])
    return view


def align_item(item: QTreeWidgetItem, columns: tuple[tuple[str, str, int, str], ...]) -> None:
    for index, (*_, anchor) in enumerate(columns):
        item.setTextAlignment(index, ALIGNMENT[anchor])


def combo(name: str, values: Sequence[str], characters: int = 10) -> QComboBox:
    widget = QComboBox()
    widget.setAccessibleName(name)
    widget.addItems(list(values))
    widget.setMinimumContentsLength(characters)
    widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    return widget


def set_choices(widget: QComboBox, values: Sequence[str], fallback: str) -> None:
    """Replace the choices without signalling; keep the current one when it is still offered."""
    current = widget.currentText()
    widget.blockSignals(True)
    widget.clear()
    widget.addItems(list(values))
    widget.setCurrentText(current if current in values else fallback)
    widget.blockSignals(False)


class TotalsRow(QTreeWidget):
    """The Projections footer: one row that follows the table's column widths, order and scrolling."""

    def __init__(self, table: QTreeWidget) -> None:
        super().__init__()
        self.table = table
        self.setColumnCount(table.columnCount())
        self.setHeaderHidden(True)
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setAccessibleName("Projection totals")
        self.header().setStretchLastSection(False)
        self.row = QTreeWidgetItem(self)
        bold_font = QFont(self.font())
        bold_font.setBold(True)
        for index in range(table.columnCount()):
            self.row.setFont(index, bold_font)
        source = table.header()
        for index in range(table.columnCount()):
            self.header().resizeSection(index, source.sectionSize(index))
        source.sectionResized.connect(lambda index, _old, size: self.header().resizeSection(index, size))
        source.sectionMoved.connect(lambda _logical, old, new: self.header().moveSection(old, new))
        table.horizontalScrollBar().valueChanged.connect(self.horizontalScrollBar().setValue)
        self.horizontalScrollBar().rangeChanged.connect(lambda *_: self._follow_scroll())
        table.verticalScrollBar().rangeChanged.connect(lambda *_: QTimer.singleShot(0, self.fit_scrollbar))
        table.installEventFilter(self)
        self.setFixedHeight(self.sizeHintForRow(0) + 2 * self.frameWidth())

    def set_values(self, values: dict[str, str], columns: tuple[tuple[str, str, int, str], ...]) -> None:
        for index, (column, *_) in enumerate(columns):
            self.row.setText(index, values.get(column, ""))
        align_item(self.row, columns)
        self.setFixedHeight(self.sizeHintForRow(0) + 2 * self.frameWidth())

    def _follow_scroll(self) -> None:
        self.horizontalScrollBar().setValue(self.table.horizontalScrollBar().value())

    def fit_scrollbar(self) -> None:
        # Leave room for the table's vertical scrollbar so the columns line up to the right edge.
        bar = self.table.verticalScrollBar()
        self.setViewportMargins(0, 0, bar.width() if bar.isVisible() else 0, 0)
        self._follow_scroll()

    def eventFilter(self, watched, event: QEvent) -> bool:
        if watched is self.table and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            QTimer.singleShot(0, self.fit_scrollbar)
        return False

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()


class HistoryChart(ChartView):
    """Yearly quantities for the selected part, with this year's pace and the 3-year average."""

    def __init__(self) -> None:
        super().__init__(160)
        self.part: PartRecord | None = None
        self.year = date.today().year
        self.setAccessibleName("Part history chart")

    def show_part(self, part: PartRecord | None, year: int) -> None:
        self.part, self.year = part, year
        self.update()

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        part = self.part
        if part is None or width < 50 or height < 50:
            return
        year = self.year
        today = date.today()
        first_year = min(part.data_years() | {column_year(year, 0)})
        years = list(range(max(first_year, year - 13), year + 1))
        values = [part.quantity(item) for item in years]
        pace = part.pace(year, today) if year == today.year else 0.0
        average = part.average(year)
        top = max([*values, pace, average, 1])
        left, right, top_margin, bottom = 8, 8, 18, 20
        plot_height = height - top_margin - bottom
        slot = (width - left - right) / len(years)
        bar = max(slot * 0.6, 4)

        def y_for(value: float) -> float:
            return top_margin + plot_height * (1 - value / top)

        for index, (item_year, value) in enumerate(zip(years, values)):
            x0 = left + slot * index + (slot - bar) / 2
            center = x0 + bar / 2
            if item_year == year and pace > value:
                painter.setPen(pen(colors["charge"], 1, (3, 2)))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(QRectF(x0, y_for(pace), bar, y_for(0) - y_for(pace)))
                self.add_hover(center, y_for(pace), f"{item_year} pace {whole(pace)}")
            if value:
                painter.fillRect(QRectF(x0, y_for(value), bar, y_for(0) - y_for(value)), QColor(colors["charge"]))
                text(painter, center, y_for(value) - 2, f"{value:,}", colors["fg"], "s", size=7)
                self.add_hover(center, y_for(value), f"{item_year}: {value:,}")
            text(painter, center, height - 4, f"'{item_year % 100:02d}", colors["hint"], "s", size=8)
        if average:
            y = y_for(average)
            painter.setPen(pen(colors["purchase_stock"], 1, (4, 3)))
            painter.drawLine(QPointF(left, y), QPointF(width - right, y))
            text(painter, width - right, y - 2, f"{AVERAGE_YEARS}yr avg {whole(average)}",
                 colors["purchase_stock"], "se", size=8)


class ForecastChart(ChartView):
    """Monthly recorded due demand, estimated additional demand and the same-month baseline."""

    def __init__(self) -> None:
        super().__init__(150)
        self.outlook: DemandOutlook | None = None
        self.setAccessibleName("Demand outlook chart")

    def show_outlook(self, outlook: DemandOutlook | None) -> None:
        self.outlook = outlook
        self.update()

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        outlook = self.outlook
        if outlook is None or width < 150 or height < 80:
            return
        left, right, top, bottom = 65, 15, 20, 30
        plot_height = height - top - bottom
        maximum = max((max(month.outlook, month.baseline) for month in outlook.months), default=0)
        maximum = maximum * 1.1 if maximum else 1.0

        def y_for(value: float) -> float:
            return height - bottom - value / maximum * plot_height

        for step in range(5):
            value = maximum * step / 4
            y = y_for(value)
            painter.setPen(pen(colors["border"]))
            painter.drawLine(QPointF(left, y), QPointF(width - right, y))
            tick = f"{value:,.1f}" if maximum < 10 else f"{value:,.0f}"
            text(painter, left - 5, y, tick, colors["fg"], "e", size=8)
        spacing = (width - left - right) / 12
        points = []
        for index, month in enumerate(outlook.months):
            center = left + spacing * (index + 0.5)
            half = spacing * 0.3
            if month.recorded:
                painter.setPen(pen(colors["charge"]))
                painter.setBrush(QColor(colors["charge"]))
                painter.drawRect(QRectF(center - half, y_for(month.recorded), 2 * half,
                                        y_for(0) - y_for(month.recorded)))
            if month.additional:
                painter.setPen(pen(colors["historical"]))
                painter.setBrush(QBrush(QColor(colors["historical"]), Qt.BrushStyle.Dense4Pattern))
                painter.drawRect(QRectF(center - half, y_for(month.outlook), 2 * half,
                                        y_for(month.recorded) - y_for(month.outlook)))
            points.append(QPointF(center, y_for(month.baseline)))
            text(painter, center, height - 12, month_abbr[month.month], colors["fg"], size=8)
            self.add_hover(center, y_for(month.outlook), (
                f"{month_abbr[month.month]}: recorded {month.recorded:,}, estimated additional "
                f"{month.additional:,.1f}, baseline {month.baseline:,.1f}"
            ))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(pen(colors["purchase_stock"], 2, (5, 3)))
        painter.drawPolyline(points)


class CrystalBallPage(RequestOwner, QScrollArea):
    changed = Signal()
    cpi_updated = Signal()

    def __init__(self, client: ApiClient | None = None, *, access: Access = FULL_ACCESS,
                 cpi_available: bool = True) -> None:
        super().__init__()
        self.client = client
        self.access = access
        self.cpi_available = cpi_available
        self.store = RemoteCrystalBallStore(client) if client is not None else None
        self.parts: list[PartRecord] = []
        self.parts_by_id: dict[str, PartRecord] = {}
        self.loaded = False
        self.stale: set[int] = set()
        self.forecast_groups: list[ForecastGroup] = []
        self._select_after: str | None = None
        self._populating = False
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)

        body = QWidget()
        layout = PageLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)

        this_year = date.today().year
        self.search = QLineEdit()
        self.search.setAccessibleName("Search")
        self.search.setPlaceholderText("Part, customer or treatment")
        self.search.setMinimumWidth(200)
        self.customer = combo("Customer", (ANY,), 14)
        self.year_box = combo("Year", (str(this_year + 1), str(this_year)), 5)
        self.year_box.setCurrentText(str(this_year))
        self.show_inactive = ToggleSwitch("Show inactive")
        self.only_short = ToggleSwitch("Only parts that need building")
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(lambda: self.refresh())
        self.refresh_button.setEnabled(client is not None)
        layout.addWidget(flow_row(
            labelled(QLabel("Search"), self.search), labelled(QLabel("Customer"), self.customer),
            labelled(QLabel("Year"), self.year_box), self.show_inactive, self.only_short, self.refresh_button,
        ))
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(SEARCH_DELAY_MS)
        self.search_timer.timeout.connect(self.populate)
        self.search.textChanged.connect(lambda _text: self.search_timer.start())
        self.customer.currentTextChanged.connect(lambda _text: self.populate())
        self.year_box.currentTextChanged.connect(lambda _text: self.populate())
        self.show_inactive.toggled.connect(lambda _checked: self.populate())
        self.only_short.toggled.connect(lambda _checked: self.populate())

        self.notice = hint(
            CONNECTED_NOTICE if client is not None else "No workspace connected. Crystal Ball layout only."
        )
        layout.addWidget(self.notice)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setAccessibleName("Projection summary")
        layout.addWidget(self.summary)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._build_projections(), "Projections")
        self.tabs.addTab(self._build_rankings(), "Rankings")
        self.tabs.addTab(self._build_forecasting(), "Forecasting")
        self.pricing = PricingPanel(client)
        self.tabs.addTab(self.pricing, "Pricing")
        self.tabs.currentChanged.connect(lambda _index: self._render_current_tab())
        layout.addWidget(self.tabs, 1)
        self.setWidget(body)
        self._show_detail()

        if client is not None:
            self.refresh()

    # -- layout -------------------------------------------------------------------------

    def _build_projections(self) -> QWidget:
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)

        table = QWidget()
        table_layout = QVBoxLayout(table)
        table_layout.setContentsMargins(0, 8, 0, 0)
        table_layout.setSpacing(0)
        self.table = aligned_tree(COLUMNS, sortable=True)
        self.table.setAccessibleName("Projections")
        self.table.setMinimumHeight(110)
        header_item = self.table.headerItem()
        for index, column in enumerate(COLUMN_IDS):
            # A first click sorts text columns A-Z and number columns largest first, as in Tk.
            order = Qt.SortOrder.AscendingOrder if column in TEXT_COLUMNS else Qt.SortOrder.DescendingOrder
            header_item.setData(index, Qt.ItemDataRole.InitialSortOrderRole, order)
        self.table.sortByColumn(COLUMN_IDS.index("short"), Qt.SortOrder.DescendingOrder)
        self.table.itemSelectionChanged.connect(self._show_detail)
        self.table.itemDoubleClicked.connect(lambda _item, _column: self.update_stock())
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_part_menu)
        self.totals = TotalsRow(self.table)
        table_layout.addWidget(self.table, 1)
        table_layout.addWidget(self.totals)
        splitter.addWidget(table)

        detail = QWidget()
        grid = QGridLayout(detail)
        grid.setContentsMargins(0, 8, 0, 0)
        grid.setHorizontalSpacing(8)
        self.detail_title = bold(QLabel("Select a part"))
        grid.addWidget(self.detail_title, 0, 0, 1, 3)
        self.chart = HistoryChart()
        self.chart.setMinimumWidth(180)
        grid.addWidget(self.chart, 1, 0)
        self.orders = aligned_tree(ORDER_COLUMNS)
        self.orders.setAccessibleName("Part orders")
        self.orders.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.orders.header().setStretchLastSection(True)
        self.orders.setMinimumSize(220, 120)
        grid.addWidget(self.orders, 1, 1)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(6)
        self.detail_info = QLabel("")
        self.detail_info.setWordWrap(True)
        self.detail_info.setMinimumWidth(210)
        self.detail_info.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.detail_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        side_layout.addWidget(self.detail_info)
        self.stock_button = QPushButton("Update Stock...")
        self.info_button = QPushButton("Edit Part Info...")
        self.history_button = QPushButton("Edit History...")
        self.add_button = QPushButton("Add Part...")
        for button, action in (
            (self.stock_button, self.update_stock), (self.info_button, self.edit_part_info),
            (self.history_button, self.edit_history), (self.add_button, self.add_part),
        ):
            button.clicked.connect(action)
            side_layout.addWidget(button)
        self.add_button.setEnabled(self.client is not None)
        side_layout.addStretch()
        grid.addWidget(side, 1, 2)
        grid.setColumnStretch(0, 2)
        grid.setColumnStretch(1, 3)
        grid.setRowStretch(1, 1)
        legend = hint(ROW_LEGEND)
        grid.addWidget(legend, 2, 0, 1, 3)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        return splitter

    def _build_rankings(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        self.top_n = combo("Top", ("10", "20", "50", "100"), 4)
        self.top_n.setCurrentText("20")
        self.rank_by = combo("Rank by", ("Quantity", "Revenue"), 8)
        layout.addWidget(flow_row(
            labelled(QLabel("Top"), self.top_n), labelled(QLabel("Rank by"), self.rank_by),
            hint("Uses the Customer and Year filters above. Prev = rank the year before."),
        ))
        self.top_n.currentTextChanged.connect(lambda _text: self.populate_rankings())
        self.rank_by.currentTextChanged.connect(lambda _text: self.populate_rankings())
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        self.rank_table = aligned_tree(RANK_COLUMNS)
        self.rank_table.setAccessibleName("Rankings")
        self.rank_table.setMinimumHeight(100)
        self.rank_table.itemSelectionChanged.connect(self._select_ranked_part)
        splitter.addWidget(self.rank_table)
        self.trend = RankingTrendPanel(self.client)
        splitter.addWidget(self.trend)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)
        return page

    def _build_forecasting(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        self.forecast_view = combo("Forecast view", FORECAST_VIEWS, 18)
        self.forecast_view.currentTextChanged.connect(lambda _text: self.populate_forecast())
        layout.addWidget(flow_row(
            labelled(QLabel("View"), labelled(self.forecast_view, QLabel("Monthly demand by due date"))),
        ))
        self.forecast_scope = hint(FORECAST_SCOPE)
        layout.addWidget(self.forecast_scope)

        self.forecast_stack = QStackedWidget()
        self.forecast_body = QSplitter(Qt.Orientation.Horizontal)
        self.forecast_body.setChildrenCollapsible(False)
        self.forecast_groups_pane = QWidget()
        groups_layout = QVBoxLayout(self.forecast_groups_pane)
        groups_layout.setContentsMargins(0, 6, 0, 0)
        groups_layout.addWidget(hint(GROUPS_HINT))
        self.group_table = aligned_tree(GROUP_COLUMNS)
        self.group_table.setAccessibleName("Forecast groups")
        self.group_table.setMinimumSize(220, 100)
        self.group_table.itemSelectionChanged.connect(self._select_forecast_group)
        groups_layout.addWidget(self.group_table, 1)
        self.forecast_body.addWidget(self.forecast_groups_pane)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 6, 0, 0)
        self.forecast_summary = bold(QLabel(""))
        self.forecast_summary.setWordWrap(True)
        detail_layout.addWidget(self.forecast_summary)
        detail_layout.addWidget(hint(FORECAST_LEGEND))
        charts = QSplitter(Qt.Orientation.Vertical)
        charts.setChildrenCollapsible(False)
        self.forecast_chart = ForecastChart()
        charts.addWidget(self.forecast_chart)
        self.month_table = aligned_tree(MONTH_COLUMNS)
        self.month_table.setAccessibleName("Monthly outlook")
        self.month_table.setMinimumHeight(90)
        charts.addWidget(self.month_table)
        charts.setStretchFactor(0, 3)
        charts.setStretchFactor(1, 2)
        detail_layout.addWidget(charts, 1)
        self.forecast_notes = notes_box(3)
        self.forecast_notes.setAccessibleName("Forecast notes")
        detail_layout.addWidget(self.forecast_notes)
        self.forecast_body.addWidget(detail)
        self.forecast_body.setStretchFactor(0, 2)
        self.forecast_body.setStretchFactor(1, 3)
        self.forecast_stack.addWidget(self.forecast_body)
        self.comparison = CustomerComparisonPanel()
        self.forecast_stack.addWidget(self.comparison)
        layout.addWidget(self.forecast_stack, 1)
        self.forecast_groups_pane.hide()
        return page

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Crystal Ball", self)
        menu.addAction("Combine / Set Revision...", self.combine_revisions).setEnabled(self.store is not None)
        cpi = menu.addAction(UPDATE_LABEL)
        cpi.setEnabled(self.client is not None and self.cpi_available and self.access.allows(ADMIN_PERMISSION))
        if not self.cpi_available:
            cpi.setToolTip("Not available on a private server workspace yet.")
        cpi.triggered.connect(self.update_cpi)
        return menu

    def update_cpi(self) -> None:
        if self.client is None or not self.cpi_available or not self.access.allows(ADMIN_PERMISSION) or self.busy:
            return

        def finished(year: int) -> None:
            self._set_notice(f"Workspace CPI data updated through {year}.", warning=False)
            self.refresh_cpi_views()
            self.cpi_updated.emit()

        self._set_notice("Checking published annual CPI data...", warning=False)
        self.launch(
            lambda: update_cpi(self.client, self.access.employee_name, manual=True), finished,
            lambda error: self._set_notice(f"Could not update CPI data: {error}", warning=True),
        )

    def refresh_cpi_views(self) -> None:
        with api_context(self.client):
            self.trend.render()
        self.pricing.show_dollars()

    # -- data ---------------------------------------------------------------------------

    @property
    def year(self) -> int:
        try:
            return int(self.year_box.currentText())
        except ValueError:
            return date.today().year

    def customer_filter(self) -> str:
        customer = self.customer.currentText()
        return "" if customer == ANY else customer

    def refresh(self, select: str | None = None) -> None:
        if select is not None:
            self._select_after = select
        if self.client is None or self.busy:
            return
        client = self.client
        self.refresh_button.setEnabled(False)
        self.summary.setText("Loading part history...")
        self.launch(lambda: load_parts(client), self._loaded, self._failed)

    def _loaded(self, parts: list[PartRecord]) -> None:
        self.refresh_button.setEnabled(True)
        try:
            years = set().union(*(part.data_years() for part in parts)) if parts else set()
        except ValueError as error:
            self._failed(error)
            return
        self._set_notice(CONNECTED_NOTICE, warning=False)
        self._apply_parts(parts, years)

    def _failed(self, error: Exception) -> None:
        self.refresh_button.setEnabled(True)
        self._set_notice(f"Could not load part history:\n{error}", warning=True)
        self._apply_parts([], set())

    def _set_notice(self, value: str, *, warning: bool) -> None:
        set_notice(self.notice, value, warning=warning)

    def _apply_parts(self, parts: list[PartRecord], data_years: set[int]) -> None:
        self.parts = parts
        self.parts_by_id = {part_id(part): part for part in parts}
        self.loaded = True
        customers: dict[str, str] = {}
        for part in parts:
            if part.customer.strip():
                customers.setdefault(part.customer.strip().casefold(), part.customer.strip())
        set_choices(self.customer, (ANY, *sorted(customers.values(), key=str.casefold)), ANY)
        this_year = date.today().year
        first, last = min(data_years | {this_year}), max(data_years | {this_year + 1})
        set_choices(self.year_box, [str(year) for year in range(last, first - 1, -1)], str(this_year))
        self.populate()

    def visible_parts(self, *, search: str | None = None) -> list[PartRecord]:
        return filter_parts(
            self.parts, self.year, customer=self.customer_filter(),
            search=self.search.text() if search is None else search,
            include_inactive=self.show_inactive.isChecked(), only_short=self.only_short.isChecked(),
        )

    def selected_id(self) -> str | None:
        items = self.table.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if items else None

    def selected_part(self) -> PartRecord | None:
        return self.parts_by_id.get(self.selected_id() or "")

    def _paint(self, item: QTreeWidgetItem, role: str | None, columns: int) -> None:
        item.setData(0, COLOR_ROLE, role)
        brush = QBrush(QColor(colors_for(self)[role])) if role else QBrush()
        for column in range(columns):
            item.setForeground(column, brush)

    def populate(self) -> None:
        self.search_timer.stop()
        today = date.today()
        year = self.year
        header = self.table.headerItem()
        for index in range(YEAR_COLUMNS):
            item_year = column_year(year, index)
            header.setText(COLUMN_IDS.index(f"y{index}"), f"{item_year} YTD" if item_year == today.year else str(item_year))
        header.setText(COLUMN_IDS.index("revenue"), f"{year} Revenue")

        selected = self._select_after or self.selected_id()
        self._select_after = None
        visible = self.visible_parts()
        self._populating = True
        view = self.table
        view.setSortingEnabled(False)
        view.clear()
        for part in visible:
            item = SortItem(view, COLUMN_IDS, row_values(part, year, today), sort_values(part, year, today))
            item.setData(0, Qt.ItemDataRole.UserRole, part_id(part))
            align_item(item, COLUMNS)
            role = "warning" if part.short(year) > 0 else None if part.is_active(year) else "disabled_fg"
            self._paint(item, role, len(COLUMNS))
        view.setSortingEnabled(True)
        for item in tree_items(view):
            if item.data(0, Qt.ItemDataRole.UserRole) == selected:
                view.setCurrentItem(item)
                view.scrollToItem(item)
                break
        self._populating = False
        self.totals.set_values(totals_values(visible, year, today), COLUMNS)
        if self.loaded:
            self.summary.setText(summary_text(visible, self.parts, year, today))
        self._show_detail()
        self.stale = {RANKINGS, FORECASTING, PRICING}
        self._render_current_tab()

    def _render_current_tab(self) -> None:
        index = self.tabs.currentIndex()
        if index not in self.stale:
            return
        self.stale.discard(index)
        if index == PRICING:
            self.pricing.load(self.selected_part(), self.year)
        elif index == RANKINGS:
            self.populate_rankings()
        elif index == FORECASTING:
            self.populate_forecast()

    # -- projections detail ---------------------------------------------------------------

    def _show_detail(self) -> None:
        if self._populating:
            return
        part = self.selected_part()
        self.stale.add(PRICING)
        if self.tabs.currentIndex() == PRICING:
            self._render_current_tab()
        self.orders.clear()
        for button in (self.stock_button, self.info_button, self.history_button):
            button.setEnabled(part is not None and self.client is not None)
        self.chart.show_part(part, self.year)
        if part is None:
            self.detail_title.setText("Select a part")
            self.detail_info.setText("")
            self.detail_info.setMinimumHeight(0)
            return
        revision = f" rev {part.revision}" if part.revision else ""
        self.detail_title.setText(f"{part.customer} - {part.part_number}{revision}")
        for order in sorted(part.orders, key=lambda order: order.order_date, reverse=True):
            item = QTreeWidgetItem(self.orders, [
                order.order_date,
                order.due_date or "Missing (excluded)",
                order.display_number,
                f"{order.quantity:,}",
                money(order.unit_price),
                money(order.extended_price),
                ", ".join(order.invoice_numbers),
            ])
            align_item(item, ORDER_COLUMNS)
        typical = part.typical_order_quantity
        interval = part.typical_interval_days
        lines = [
            f"Treatment: {part.treatment or '-'}",
            "Stock: " + ("-" if part.stock is None else f"{part.stock:,}")
            + (f" (counted {part.stock_checked})" if part.stock_checked else ""),
            f"Typical order: {'-' if typical is None else f'{typical:,}'}",
            f"Orders about every: {'-' if interval is None else f'{interval} days'}",
            f"Last order: {part.last_order_date or '-'}",
            f"Next expected: {part.next_expected_date or '-'}",
        ]
        if part.notes:
            lines.append(f"Notes: {part.notes}")
        self.detail_info.setText("\n".join(lines))
        # A wrapped label under-reports its height, so reserve what it needs at its narrowest width.
        self.detail_info.setMinimumHeight(self.detail_info.heightForWidth(self.detail_info.minimumWidth()))

    def part_menu(self) -> QMenu:
        enabled = self.selected_part() is not None and self.client is not None
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        menu.addAction("Print Stock Label...", self.print_stock_label).setEnabled(enabled)
        menu.addSeparator()
        for name, action in (("Update Stock...", self.update_stock), ("Edit Part Info...", self.edit_part_info),
                             ("Edit History...", self.edit_history)):
            menu.addAction(name, action).setEnabled(enabled)
        return menu

    def _show_part_menu(self, position: QPoint) -> None:
        item = self.table.itemAt(position)
        if item is None:
            return
        self.table.setCurrentItem(item)
        self.part_menu().exec(self.table.viewport().mapToGlobal(position))

    def print_stock_label(self) -> None:
        part, store = self.selected_part(), self.store
        if part is None or store is None or self.busy:
            return
        customer, number, revision = part.customer, part.part_number, part.revision
        year, average = self.year, part.average(self.year)

        def generate():
            return save_stock_label(
                customer, number, revision, year, average, company=store.load_stock_label_settings(),
            )

        def saved(paths):
            png, _pdf = paths
            GeneratedFilesDialog(
                self, "Stock Label Saved", png, folder=png.parent,
                erp_message="Temporary stock label; no ERP copy is kept.",
                details=(
                    f"{label_title(number, revision)}   {year} AVG {average_text(average)}\n"
                    "A PDF is saved beside the PNG. Brother QL-800: import the PNG into P-touch Editor "
                    "on the 62 mm roll, 25 mm long, at Actual Size / 100% (not Fit). "
                    "The barcode is the part number."
                ),
            ).show()

        self.launch(generate, saved, lambda error: QMessageBox.critical(
            self, "Print Stock Label",
            f"{error}\n\nIf saving failed, some label files may already exist in Downloads.",
        ))

    # -- edits ----------------------------------------------------------------------------

    def ask(self, title: str, prompt: str, fields: tuple[tuple[str, str], ...]) -> dict[str, str] | None:
        dialog = FormDialog(self, title, prompt, fields)
        return dialog.values() if dialog.exec() == QDialog.DialogCode.Accepted else None

    def _save(self, title: str, action: Callable[[], object], select: str | None = None) -> None:
        if self.busy:
            return

        def failed(error: Exception) -> None:
            QMessageBox.warning(self, title, str(error))

        def saved(_result):
            self.changed.emit()
            self.refresh(select)

        self.launch(action, saved, failed)

    def combine_revisions(self) -> None:
        part, store = self.selected_part(), self.store
        title = "Combine / Set Revision"
        if not part or not store or self.busy:
            QMessageBox.information(self, title, "Wait for loading to finish and select a part in Projections.")
            return

        def choose(usages):
            dialog = QDialog(self)
            dialog.setWindowTitle(title)
            form = QFormLayout(dialog)
            form.addRow(QLabel(f"{part.customer} | {part.part_number}\nSelect revisions to rewrite across all modules."))
            switches = []
            for usage in usages:
                switch = ToggleSwitch(f"Rev {usage.label}")
                switch.setEnabled(not usage.locked)
                form.addRow(switch, QLabel("Locked: prior-year history" if usage.locked else usage.summary()))
                switches.append(switch)
            target, typed = QLineEdit(part.revision), QLineEdit()
            form.addRow("New revision (blank allowed)", target)
            form.addRow("Type the part number to confirm", typed)
            add_buttons(dialog, form)
            if not dialog.exec():
                return
            revisions = [u.revision for u, switch in zip(usages, switches) if switch.isChecked() and not u.locked]
            new = target.text().strip()
            if typed.text().strip() != part.part_number or not any(rev != new for rev in revisions):
                QMessageBox.warning(self, title, "Select revisions to change and type the exact part number.")
                return
            if any(u.locked and u.revision.casefold() == new.casefold() for u in usages):
                QMessageBox.warning(self, title, "The target revision has locked history.")
                return
            names = ", ".join(rev or "(blank)" for rev in revisions)
            if QMessageBox.question(
                self, title, f"Change {part.part_number} revisions {names} to {new or '(blank)'} across all modules?\n"
                "Paid invoice lines keep their billed revision. A recovery snapshot will be saved first.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            key = "\x1f".join((part.key[0], part.key[1], new.casefold()))
            self._save(title, lambda: store.combine_revisions(part.customer, part.part_number, revisions, new), key)

        self.launch(lambda: store.revision_usage(part.customer, part.part_number),
                    choose, lambda error: QMessageBox.warning(self, title, str(error)))

    def update_stock(self) -> None:
        part = self.selected_part()
        if part is None or self.store is None:
            return
        values = self.ask(
            "Update Stock",
            f"Parts on the shelf for {part.part_number}.\nToday's date is recorded as the count date. "
            "Leave blank to clear.",
            (("Stock", "" if part.stock is None else str(part.stock)),),
        )
        if values is None:
            return
        entered = values["Stock"].replace(",", "").strip()
        try:
            stock = int(entered) if entered else None
        except ValueError:
            QMessageBox.warning(self, "Update Stock", "Enter a whole number.")
            return
        store = self.store
        self._save("Update Stock", lambda: store.set_stock(part.customer, part.part_number, part.revision, stock))

    def edit_part_info(self) -> None:
        part = self.selected_part()
        if part is None or self.store is None:
            return
        values = self.ask("Edit Part Info", f"{part.customer} - {part.part_number}",
                          (("Treatment", part.treatment), ("Notes", part.notes)))
        if values is None:
            return
        store = self.store
        self._save("Edit Part Info", lambda: store.save_part_info(
            part.customer, part.part_number, part.revision, values["Treatment"], values["Notes"]))

    def add_part(self) -> None:
        if self.store is None:
            return
        values = self.ask(
            "Add Part", "Add a part with no PO Builder orders yet (e.g. to enter its history or stock).",
            (("Customer", self.customer_filter()), ("Part #", ""), ("Rev", ""), ("Treatment", ""), ("Notes", "")),
        )
        if values is None:
            return
        store = self.store
        key = "\x1f".join(values[name].strip().casefold() for name in ("Customer", "Part #", "Rev"))
        self.show_inactive.blockSignals(True)
        self.show_inactive.setChecked(True)
        self.show_inactive.blockSignals(False)
        self._save("Add Part", lambda: store.save_part_info(
            values["Customer"], values["Part #"], values["Rev"], values["Treatment"], values["Notes"]), key)

    def edit_history(self) -> None:
        part = self.selected_part()
        if part is None or self.store is None:
            return
        HistoryDialog(self, part, self.store).exec()
        self.refresh(part_id(part))

    # -- rankings -------------------------------------------------------------------------

    def rank_key(self) -> str:
        return REVENUE if self.rank_by.currentText() == "Revenue" else QUANTITY

    def populate_rankings(self) -> None:
        selected = self.rank_table.selectedItems()
        previous = selected[0].data(0, Qt.ItemDataRole.UserRole) if selected else ""
        view = self.rank_table
        view.blockSignals(True)
        view.clear()
        year = self.year
        parts = filter_parts(self.parts, year, customer=self.customer_filter(), include_inactive=True)
        for ranked in rank_parts(parts, year, by=self.rank_key(), top_n=int(self.top_n.currentText())):
            part = ranked.part
            quantity = part.quantity(year)
            revenue = part.revenue(year)
            item = QTreeWidgetItem(view, [
                str(ranked.rank),
                "" if ranked.previous_rank is None else str(ranked.previous_rank),
                ranked.movement,
                part.customer,
                part.part_number,
                part.revision,
                f"{quantity:,}",
                money(revenue) if revenue else "",
                money(revenue / quantity) if revenue and quantity else "",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, part_id(part))
            align_item(item, RANK_COLUMNS)
        items = list(tree_items(view))
        wanted = next((item for item in items if item.data(0, Qt.ItemDataRole.UserRole) == previous),
                      view.topLevelItem(0))
        if wanted is not None:
            view.setCurrentItem(wanted)
        view.blockSignals(False)
        self._select_ranked_part()

    def _select_ranked_part(self) -> None:
        items = self.rank_table.selectedItems()
        part = self.parts_by_id.get(items[0].data(0, Qt.ItemDataRole.UserRole)) if items else None
        self.trend.set_part(part, self.rank_key(), self.year)

    # -- forecasting ----------------------------------------------------------------------

    def populate_forecast(self) -> None:
        view = self.forecast_view.currentText()
        if view == CUSTOMER_COMPARISON:
            self.forecast_stack.setCurrentWidget(self.comparison)
            self.forecast_scope.setText(COMPARISON_SCOPE)
            parts = filter_parts(self.parts, self.year, search=self.search.text(), include_inactive=True)
            self.comparison.refresh(parts, self.year)
            return
        self.forecast_stack.setCurrentWidget(self.forecast_body)
        self.forecast_scope.setText(FORECAST_SCOPE)
        parts = filter_parts(self.parts, self.year, customer=self.customer_filter(),
                             search=self.search.text(), include_inactive=True)
        selected = self.group_table.selectedItems()
        previous = self.forecast_groups[selected[0].data(0, Qt.ItemDataRole.UserRole)].key if selected else None
        grouped = view != DEMAND_OUTLOOK
        self.forecast_groups_pane.setVisible(grouped)
        table = self.group_table
        table.blockSignals(True)
        table.clear()
        self.forecast_groups = []
        try:
            if grouped:
                by_customer = view == CUSTOMER_OUTLOOK
                self.forecast_groups = grouped_outlooks(
                    parts, self.year, date.today(), by="customer" if by_customer else "part")
                for column in ("part", "rev"):
                    table.setColumnHidden([column for column, *_ in GROUP_COLUMNS].index(column), by_customer)
                wanted = None
                for index, group in enumerate(self.forecast_groups):
                    outlook = group.outlook
                    item = QTreeWidgetItem(table, [
                        str(index + 1), group.customer or "(No customer)", group.part_number, group.revision,
                        f"{outlook.baseline:,.1f}", f"{outlook.recorded:,}",
                        f"{outlook.additional:,.1f}", f"{outlook.total:,.1f}",
                    ])
                    item.setData(0, Qt.ItemDataRole.UserRole, index)
                    align_item(item, GROUP_COLUMNS)
                    if wanted is None and (previous is None or group.key == previous):
                        wanted = item
                if wanted is None:
                    wanted = table.topLevelItem(0)
                if wanted is not None:
                    table.setCurrentItem(wanted)
                    table.scrollToItem(wanted)
                    table.blockSignals(False)
                    self._select_forecast_group()
                    return
            outlook = demand_outlook(parts, self.year, date.today())
        except ValueError as error:
            table.blockSignals(False)
            self.month_table.clear()
            self.forecast_summary.setText("Demand outlook unavailable")
            self.forecast_notes.setPlainText(str(error))
            self.forecast_chart.show_outlook(None)
            QMessageBox.warning(self, "Demand Outlook", str(error))
            return
        table.blockSignals(False)
        self._show_forecast(outlook, view)

    def _select_forecast_group(self) -> None:
        items = self.group_table.selectedItems()
        if not items:
            return
        group = self.forecast_groups[items[0].data(0, Qt.ItemDataRole.UserRole)]
        label = group.customer or "(No customer)"
        if self.forecast_view.currentText() == PART_DEMAND:
            label += f" / {group.part_number} / Rev {group.revision or '(blank)'}"
        self._show_forecast(group.outlook, label)

    def _show_forecast(self, outlook: DemandOutlook, label: str) -> None:
        header = self.month_table.headerItem()
        for index, year in enumerate(outlook.history_years):
            header.setText(1 + index, str(year))
        self.month_table.clear()
        for month in outlook.months:
            item = QTreeWidgetItem(self.month_table, [
                month_abbr[month.month], *(f"{quantity:,}" for quantity in month.historical),
                f"{month.baseline:,.1f}", f"{month.recorded:,}",
                f"{month.additional:,.1f}", f"{month.outlook:,.1f}",
            ])
            align_item(item, MONTH_COLUMNS)
        recorded = sum(month.recorded for month in outlook.months)
        additional = sum(month.additional for month in outlook.months)
        self.forecast_summary.setText(
            f"{outlook.year} {label} | Recorded {recorded:,} | "
            f"Estimated additional {additional:,.1f} | Total outlook {recorded + additional:,.1f} order units"
        )
        self.forecast_notes.setPlainText(FORECAST_METHOD + "\n".join(outlook.warnings))
        self.forecast_chart.show_outlook(outlook)

    # -- theme ----------------------------------------------------------------------------

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        # Row colors come from the active Light/Dark palette; repaint them when the theme changes.
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange) and hasattr(self, "table"):
            for item in tree_items(self.table):
                self._paint(item, item.data(0, COLOR_ROLE), len(COLUMNS))
