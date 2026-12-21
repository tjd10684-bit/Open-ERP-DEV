"""Crystal Ball > Pricing: saved-build analysis with a local what-if price."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSplitter, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from crystal_ball.pricing import (
    CHART_TITLE, MARGIN_FILLS, NO_CHART_DATA, SCOPE_NOTES, STEP_COLUMNS, PricingAnalysis, adjust_for_inflation,
    chart_layout, chart_note, cpi_note, current_heading, dollar_basis, margin, margin_band, margin_text, money,
    price_text, profit_per_part, proposed_heading, proposed_price, save_analysis, step_table,
)
from crystal_ball.projection_model import PartRecord
from erp_api.client import ApiClient, RemoteCrystalBallStore
from qms_common.document_store import current_document_root
from quote_builder.margin import DEFAULT_LIMITS, MarginLimits

from .charts import ChartView, pen, text
from .crystal_ball_trend import CPI_ADJUSTED, DOLLAR_OPTIONS
from .generated_files import GeneratedFilesDialog
from .requests import Request, api_context
from .widgets import colors_for, hint, segmented, tree

EMPTY_TITLE = "Select a part on Projections, then open Pricing."
BASIS = ("PO lines due in the selected year. Selling price per line: invoiced, else imported, else PO Unit $. "
         "Cost: current saved Part Builder build.")
STEP_WIDTHS = (45, 150, 420, 60, 90)
STEP_ALIGN = ("c", "w", "w", "e", "e")
ALIGNMENT = {"w": Qt.AlignmentFlag.AlignLeft, "c": Qt.AlignmentFlag.AlignHCenter, "e": Qt.AlignmentFlag.AlignRight}
ORDER_COLUMNS = (("po", "PO", 110, "w"), ("qty", "Qty", 60, "e"), ("price", "Unit price", 90, "e"),
                 ("extended", "Extended price", 105, "e"))
CHIP_TEXT = "#111827"


def blend(color: str, background: str) -> str:
    """Halfway between two colors (the faded stored-history bars)."""
    first, second = QColor(color), QColor(background)
    return QColor((first.red() + second.red()) // 2, (first.green() + second.green()) // 2,
                  (first.blue() + second.blue()) // 2).name()


def chip_style(band: str) -> str:
    return f"background: {MARGIN_FILLS[band]}; color: {CHIP_TEXT}; padding: 4px 8px; border-radius: 3px;"


def aligned_table(columns: tuple[tuple[str, str, int, str], ...]):
    widget = tree(tuple((key, heading, width) for key, heading, width, _anchor in columns))
    widget.setSortingEnabled(False)
    widget.setMinimumHeight(90)
    for index, (_key, _heading, _width, anchor) in enumerate(columns):
        widget.headerItem().setTextAlignment(index, ALIGNMENT[anchor] | Qt.AlignmentFlag.AlignVCenter)
    return widget


def add_row(widget, values: tuple[str, ...], anchors: tuple[str, ...]) -> QTreeWidgetItem:
    item = QTreeWidgetItem(widget, list(values))
    for index, anchor in enumerate(anchors):
        item.setTextAlignment(index, ALIGNMENT[anchor] | Qt.AlignmentFlag.AlignVCenter)
    return item


class PricingChart(ChartView):
    def __init__(self) -> None:
        super().__init__(140)
        self.setMinimumWidth(300)
        self.analysis: PricingAnalysis | None = None
        self.setAccessibleName("Quantity and selling price by year")

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        analysis = self.analysis
        years = analysis.years if analysis is not None else ()
        layout = chart_layout(years, width, height, analysis.build_cost if analysis is not None else None)
        if years and not layout["bars"] and width >= 80:
            text(painter, width / 2, height / 2, NO_CHART_DATA, colors["hint"], size=9)
            return
        stored = blend(colors["charge"], colors["field"])
        painter.setPen(Qt.PenStyle.NoPen)
        for x0, y0, x1, y1, kind in layout["bars"]:
            painter.fillRect(QRectF(x0, y0, x1 - x0, y1 - y0), QColor(colors["charge"] if kind == "po" else stored))
        for x, y, label in layout["quantities"]:
            text(painter, x, y, label, colors["fg"], "s", size=7)
        by_center = {}
        for item, (x, y, label, selected) in zip(years, layout["years"]):
            by_center[round(x, 3)] = item
            text(painter, x, y, label, colors["fg"] if selected else colors["hint"], "s", size=8, bold=selected)
            quantity = f"{item.quantity:,} units" + (
                f" ({item.history_quantity:,} from stored history)" if item.history_quantity else "")
            price = item.adjusted_price
            self.add_hover(x, y - 6, f"{item.year}: {quantity}\nWeighted price: {money(price)}")
        for x0, y0, x1, y1 in layout["zero"]:
            painter.setPen(pen(colors["hint"], 1, (4, 3)))
            painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
            text(painter, x0 - 3, y0, "$0", colors["hint"], "e", size=7)
        series = {"price": colors["purchase_stock"], "profit": colors["historical"]}
        for kind, segments, points, anchor, offset in (
            ("price", layout["segments"], layout["points"], "s", -5),
            ("profit", layout["profit_segments"], layout["profit_points"], "n", 5),
        ):
            color = series[kind]
            painter.setPen(pen(color, 2))
            for x0, y0, x1, y1 in segments:
                painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
            for x, y, label in points:
                painter.setPen(pen(color))
                painter.setBrush(QColor(color))
                painter.drawEllipse(QPointF(x, y), 3, 3)
                if label:
                    text(painter, x, y + offset, label, color, anchor, size=7)
                item = by_center.get(round(x, 3))
                if item is not None and analysis is not None:
                    value = item.adjusted_price if kind == "price" else profit_per_part(
                        item.adjusted_price, analysis.build_cost)
                    name = "Weighted price" if kind == "price" else "Price - build cost"
                    self.add_hover(x, y, f"{item.year}: {name} {money(value)}")
        for x, y, kind, label in layout["legend"]:
            color = series[kind]
            painter.setPen(pen(color, 2))
            painter.drawLine(QPointF(x, y), QPointF(x + 12, y))
            painter.setPen(pen(color))
            painter.setBrush(QColor(color))
            painter.drawEllipse(QPointF(x + 6, y), 3, 3)
            text(painter, x + 16, y, label, color, "w", size=7)


class PricingPanel(QScrollArea):
    def __init__(self, client: ApiClient | None) -> None:
        super().__init__()
        self.client = client
        self.store = RemoteCrystalBallStore(client) if client is not None else None
        self.analysis: PricingAnalysis | None = None
        self.loaded: PricingAnalysis | None = None  # as charged; self.analysis is it in the chosen dollars
        self.scope: tuple[tuple[str, ...], int] | None = None
        self.margin_limits = DEFAULT_LIMITS
        self.request: Request | None = None
        self.save_request: Request | None = None
        self._request_id = 0
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 8, 0, 0)

        header = QHBoxLayout()
        self.title = QLabel(EMPTY_TITLE)
        self.title.setWordWrap(True)
        bold = QFont(self.title.font())
        bold.setBold(True)
        self.title.setFont(bold)
        header.addWidget(self.title, 1)
        self.dollars_switch, self.dollars = segmented(DOLLAR_OPTIONS, lambda _choice: self.show_dollars())
        header.addWidget(self.dollars_switch)
        layout.addLayout(header)
        layout.addWidget(hint(BASIS))

        summary = QHBoxLayout()
        quantities = QGroupBox("Quantity")
        self.current_frame = QGroupBox("Current pricing")
        self.proposed_frame = QGroupBox("Proposed pricing")
        self.quantity_label = QLabel()
        self.quantity_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        QVBoxLayout(quantities).addWidget(self.quantity_label)
        current = QVBoxLayout(self.current_frame)
        self.cost_label, self.price_label, self.current_profit = QLabel(), QLabel(), QLabel()
        self.current_margin = QLabel()
        for widget in (self.cost_label, self.price_label, self.current_profit, self.current_margin):
            current.addWidget(widget)
        proposed = QVBoxLayout(self.proposed_frame)
        self.proposed_cost = QLabel()
        proposed.addWidget(self.proposed_cost)
        entry = QHBoxLayout()
        entry.addWidget(QLabel("Proposed price $"))
        self.proposed = QLineEdit()
        self.proposed.setAccessibleName("Proposed price")
        self.proposed.setMaximumWidth(140)
        self.proposed.setEnabled(False)
        self.proposed.textChanged.connect(lambda _text: self.update_proposed())
        entry.addWidget(self.proposed)
        entry.addStretch(1)
        proposed.addLayout(entry)
        self.proposed_profit, self.proposed_margin = QLabel(), QLabel()
        proposed.addWidget(self.proposed_profit)
        proposed.addWidget(self.proposed_margin)
        for box in (quantities, self.current_frame, self.proposed_frame):
            summary.addWidget(box, 1)
        layout.addLayout(summary)

        body_split = QSplitter(Qt.Orientation.Vertical)
        body_split.setChildrenCollapsible(False)
        steps = QGroupBox("Build steps (traveler order)")
        self.cost_tree = aligned_table(tuple(
            (f"c{index}", title, width, anchor)
            for index, (title, width, anchor) in enumerate(zip(STEP_COLUMNS, STEP_WIDTHS, STEP_ALIGN))
        ))
        self.cost_tree.setAccessibleName("Build steps")
        QVBoxLayout(steps).addWidget(self.cost_tree)
        body_split.addWidget(steps)
        lower = QSplitter(Qt.Orientation.Horizontal)
        lower.setChildrenCollapsible(False)
        orders = QGroupBox("Customer PO lines due in selected year")
        self.order_tree = aligned_table(ORDER_COLUMNS)
        self.order_tree.setAccessibleName("Customer PO lines")
        QVBoxLayout(orders).addWidget(self.order_tree)
        lower.addWidget(orders)
        self.chart_frame = QGroupBox(CHART_TITLE)
        chart_layout_box = QVBoxLayout(self.chart_frame)
        self.chart = PricingChart()
        chart_layout_box.addWidget(self.chart, 1)
        self.chart_note = hint()
        self.chart_note.hide()
        chart_layout_box.addWidget(self.chart_note)
        lower.addWidget(self.chart_frame)
        lower.setStretchFactor(0, 2)
        lower.setStretchFactor(1, 3)
        body_split.addWidget(lower)
        body_split.setStretchFactor(0, 3)
        body_split.setStretchFactor(1, 2)
        layout.addWidget(body_split, 1)

        self.notice = QLabel("")
        self.notice.setObjectName("warning")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.scope_note = hint(" ".join(SCOPE_NOTES))
        layout.addWidget(self.scope_note)
        actions = QHBoxLayout()
        actions.addWidget(QLabel("Margin"))
        self.key_chips = []
        for band, _text in self.margin_limits.key:
            chip = QLabel()
            chip.setStyleSheet(chip_style(band))
            self.key_chips.append(chip)
            actions.addWidget(chip)
        actions.addStretch(1)
        self.save_button = QPushButton("Save PDF + JSON")
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self.save)
        actions.addWidget(self.save_button)
        layout.addLayout(actions)
        self.setWidget(body)
        self.show_key()
        self.load(None, date.today().year)

    def adjusted(self) -> bool:
        return self.dollars.checkedId() == DOLLAR_OPTIONS.index(CPI_ADJUSTED)

    def apply_margin_limits(self, limits: MarginLimits) -> None:
        """Recolor with limits just saved in Database > Margin Colors."""
        self.margin_limits = limits
        if self.loaded is not None:
            self.loaded = replace(self.loaded, margin_limits=limits)
        self.show_key()
        self.show_dollars()

    def show_key(self) -> None:
        for chip, (_band, label) in zip(self.key_chips, self.margin_limits.key):
            chip.setText(label)

    def color(self, label: QLabel, value: Decimal | None) -> None:
        label.setText(f"Margin: {margin_text(value)}")
        label.setStyleSheet(chip_style(margin_band(value, self.margin_limits)))

    def load(self, part: PartRecord | None, year: int) -> None:
        scope = (part.key, year) if part is not None else None
        self._request_id += 1
        self.analysis = self.loaded = None
        if scope != self.scope:
            self.proposed.clear()
        self.scope = scope
        self.proposed.setEnabled(False)
        self.save_button.setEnabled(False)
        self.cost_tree.clear()
        self.order_tree.clear()
        self.quantity_label.setText("Total: -\nPOs: -\nAverage order: -")
        self.cost_label.setText("Total build cost: unavailable")
        self.proposed_cost.setText("Total build cost: unavailable")
        self.price_label.setText("Weighted price: unavailable")
        self.current_profit.setText("Profit per part: Unavailable")
        self.proposed_profit.setText("Profit per part: Unavailable")
        self.current_frame.setTitle("Current pricing")
        self.proposed_frame.setTitle("Proposed pricing")
        self.color(self.current_margin, None)
        self.color(self.proposed_margin, None)
        self.chart_frame.setTitle(CHART_TITLE)
        self.scope_note.setText(" ".join(SCOPE_NOTES))
        self.title.setText(
            f"{part.customer} - {part.part_number} REV {part.revision} - {year} PRICING ANALYSIS"
            if part is not None else EMPTY_TITLE
        )
        self.notice.setText("")
        self.draw_chart()
        if part is None:
            return
        if self.store is None:
            self.notice.setText("Pricing analysis unavailable: no workspace connected.")
            return
        request_id = self._request_id
        store = self.store
        self.notice.setText("Loading pricing analysis...")
        self.request = Request(
            self, lambda: store.load_analysis(part.customer, part.part_number, part.revision, year),
            lambda analysis: self._loaded(request_id, analysis), lambda error: self._failed(request_id, error),
        )

    def _failed(self, request_id: int, error: Exception) -> None:
        if request_id == self._request_id:
            self.notice.setText(f"Pricing analysis unavailable: {error}")

    def _loaded(self, request_id: int, analysis: PricingAnalysis) -> None:
        if request_id != self._request_id:
            return
        self.notice.setText("")
        self.analysis = self.loaded = analysis
        self.margin_limits = analysis.margin_limits
        self.show_key()
        average = f"{analysis.average_quantity:.2f}" if analysis.average_quantity is not None else "unavailable"
        self.quantity_label.setText(f"Total: {analysis.quantity}\nPOs: {analysis.order_count}\nAverage order: {average}")
        cost = "unavailable" if analysis.build_cost is None else money(analysis.build_cost)
        self.cost_label.setText(f"Total build cost: {cost}")
        colors = colors_for(self)
        bold = QFont(self.cost_tree.font())
        bold.setBold(True)
        for kind, values in step_table(analysis):
            item = add_row(self.cost_tree, values, STEP_ALIGN)
            for column in range(len(values)):
                if kind in ("component", "total"):
                    item.setFont(column, bold)
                elif kind == "note":
                    item.setForeground(column, QBrush(QColor(colors["hint"])))
        for row in analysis.orders:
            add_row(self.order_tree, (row.po_number, str(row.quantity), money(row.unit_price), money(row.extended)),
                    tuple(anchor for *_rest, anchor in ORDER_COLUMNS))
        self.proposed.setEnabled(analysis.build_cost is not None)
        self.show_dollars()

    def show_dollars(self) -> None:
        """Show the loaded analysis as charged, or CPI-adjusted when the switch says so.

        The weighted price, current profit/margin and chart change, and Proposed pricing adds the
        planning inflation to its build cost; the PO lines and build steps stay as charged and costed.
        """
        if self.loaded is None:
            return
        analysis = self.loaded
        if self.adjusted():
            try:
                with api_context(self.client):
                    analysis = adjust_for_inflation(analysis, date.today())
            except ValueError as error:
                analysis = replace(analysis, warnings=(
                    *analysis.warnings, f"Inflation adjustment unavailable; showing nominal dollars: {error}",
                ))
        self.analysis = analysis
        self.price_label.setText(price_text(analysis))
        self.current_profit.setText(
            f"Profit per part: {money(profit_per_part(analysis.adjusted_price, analysis.build_cost))}")
        self.color(self.current_margin, margin(analysis.adjusted_price, analysis.build_cost))
        self.current_frame.setTitle(current_heading(analysis))
        self.proposed_frame.setTitle(proposed_heading(analysis))
        self.proposed_cost.setText("Total build cost: " + (
            "unavailable" if analysis.proposed_build_cost is None else money(analysis.proposed_build_cost)))
        self.chart_frame.setTitle(f"{CHART_TITLE} | {dollar_basis(analysis)}")
        self.scope_note.setText(" ".join(
            (*SCOPE_NOTES, *(() if analysis.base_year is None else (cpi_note(analysis.base_year),)))
        ))
        self.draw_chart()
        self.update_proposed()

    def draw_chart(self) -> None:
        self.chart.analysis = self.analysis
        note = chart_note(self.analysis) if self.analysis is not None else ""
        self.chart_note.setText(note)
        self.chart_note.setVisible(bool(note))
        self.chart.update()

    def update_proposed(self) -> None:
        self.proposed_profit.setText("Profit per part: Unavailable")
        self.save_button.setEnabled(False)
        if self.analysis is None:
            return
        warnings = "\n".join(self.analysis.warnings)
        if self.analysis.build_cost is None:
            self.color(self.proposed_margin, None)
            self.notice.setText(warnings)
            return
        try:
            price = proposed_price(self.proposed.text())
        except ValueError as error:
            self.color(self.proposed_margin, None)
            self.notice.setText(str(error))
            return
        self.proposed_profit.setText(
            f"Profit per part: {money(profit_per_part(price, self.analysis.proposed_build_cost))}")
        self.color(self.proposed_margin, margin(price, self.analysis.proposed_build_cost))
        self.notice.setText(warnings)
        self.save_button.setEnabled(
            self.store is not None and self.analysis.build_id is not None
            and (self.save_request is None or not self.save_request.running)
        )

    def save(self) -> None:
        analysis, store, client = self.analysis, self.store, self.client
        if analysis is None or store is None or client is None or analysis.build_id is None:
            return
        if self.save_request is not None and self.save_request.running:
            return
        try:
            snapshot = replace(analysis, proposed=proposed_price(self.proposed.text()))
        except ValueError as error:
            self.notice.setText(str(error))
            return
        if snapshot.build_cost is None:
            return
        build_id = snapshot.build_id

        def generate():
            with api_context(client):
                current_document_root()
                folder = store.prepare_pricing_folder(build_id)
                return save_analysis(snapshot, part_folder=folder)

        def saved(paths):
            self.update_proposed()
            pdf, sidecar = paths
            GeneratedFilesDialog(
                self, "Pricing Analysis Saved", pdf, folder=pdf.parent,
                erp_message="Dated PDF and JSON saved in this part revision's PRICING ANALYSIS folder.",
                details=f"{pdf.name}\n{sidecar.name}\nNo prices or build processes were changed.",
            ).show()

        def failed(error: Exception) -> None:
            self.update_proposed()
            QMessageBox.critical(self, "Save Pricing Analysis", str(error))

        self.save_button.setEnabled(False)
        self.save_request = Request(self, generate, saved, failed)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and self.loaded is not None:
            hint_color = QBrush(QColor(colors_for(self)["hint"]))
            kinds = [kind for kind, _values in step_table(self.loaded)]
            for index, kind in enumerate(kinds):
                item = self.cost_tree.topLevelItem(index)
                if item is not None and kind == "note":
                    for column in range(self.cost_tree.columnCount()):
                        item.setForeground(column, hint_color)
