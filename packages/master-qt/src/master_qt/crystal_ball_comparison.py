"""Forecasting > Customer Comparison: monthly outlooks or annual trends for chosen customers (port of
customer_comparison)."""

from calendar import month_abbr
from datetime import date
from html import escape

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QPainter
from PySide6.QtWidgets import (
    QComboBox, QLabel, QMessageBox, QPushButton, QSplitter, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from crystal_ball.forecast_model import ForecastGroup, comparison_values, grouped_outlooks
from crystal_ball.projection_model import PartRecord
from crystal_ball.trend_model import AnnualTrend, annual_trend

from .charts import ChartView, pen, text
from .crystal_ball_dialogs import YearsDialog, notes_box
from .crystal_ball_trend import keep_choices
from .flow_layout import flow_row, labelled
from .widgets import colors_for, hint, tree

MONTHLY, TREND = "Monthly Outlook", "Multi-Year Trend"
UNITS, PERCENT, INDEXED = "Order units", "% of annual outlook", "Indexed growth (first year = 100)"
ROLES = ("charge", "historical", "success", "purchase_stock", "warning", "select_bg")
DASHES: tuple[tuple[float, ...], ...] = ((), (6, 3), (2, 3), (8, 3, 2, 3))
MONTHLY_HEADINGS = ("Customer", "3yr Baseline", "Recorded Due", "Est. Additional", "Annual Outlook")
MONTHLY_NOTES = (
    "Uses Year and Search above; ignores the single-customer dropdown and inactive/short-only flags. "
    "Selections are retained during this session, including customers temporarily hidden by Search.",
    "Baseline = same-month due units in the prior 3 years / 3. Additional = max(baseline - "
    "recorded, 0) per customer/month. Customers forecast independently; totals may exceed the "
    "combined Demand Outlook. Percentage mode divides each month by that customer's annual outlook. "
    "Zero annual outlook is shown as 0% (no seasonal pattern available).",
)


def customer_name(group: ForecastGroup) -> str:
    return group.customer or "(No customer)"


def series_style(colors: dict[str, str], index: int) -> tuple[str, tuple[float, ...]]:
    return colors[ROLES[index % len(ROLES)]], DASHES[(index // len(ROLES)) % len(DASHES)]


class ComparisonChart(ChartView):
    def __init__(self, panel: "CustomerComparisonPanel") -> None:
        super().__init__(150)
        self.panel = panel
        self.setAccessibleName("Customer comparison chart")

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        if width < 150 or height < 80:
            return
        groups = self.panel.visible_selected()
        if not groups:
            self.message(painter, colors, "Select customers to display their comparison.")
            return
        if self.panel.view.currentText() == TREND:
            self._draw_trends(painter, colors, groups, width, height)
        else:
            self._draw_monthly(painter, colors, groups, width, height)

    def _draw_monthly(self, painter: QPainter, colors: dict[str, str], groups: list[ForecastGroup],
                      width: int, height: int) -> None:
        percent = self.panel.mode.currentText() == PERCENT
        series = [comparison_values(group.outlook, percent=percent) for group in groups]
        maximum = (max((max(values) for values in series), default=0) or 1) * 1.1
        left, right, top, bottom = 65, 15, 16, 32
        plot_height = height - top - bottom
        for step in range(5):
            value = maximum * step / 4
            y = height - bottom - value / maximum * plot_height
            painter.setPen(pen(colors["border"]))
            painter.drawLine(QPointF(left, y), QPointF(width - right, y))
            text(painter, left - 4, y, f"{value:,.1f}" + ("%" if percent else ""), colors["fg"], "e")
        spacing = (width - left - right) / 12
        for month in range(12):
            text(painter, left + spacing * (month + .5), height - 12, month_abbr[month + 1], colors["fg"])
        for index, (group, values) in enumerate(zip(groups, series)):
            color, dash = series_style(colors, index)
            points = [QPointF(left + spacing * (month + .5), height - bottom - value / maximum * plot_height)
                      for month, value in enumerate(values)]
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(pen(color, 2, dash))
            painter.drawPolyline(points)
            text(painter, points[-1].x(), points[-1].y() - 8, str(index + 1), color)
            painter.setPen(pen(color))
            painter.setBrush(QColor(color))
            for month, (point, value) in enumerate(zip(points, values)):
                painter.drawEllipse(point, 2, 2)
                self.add_hover(point.x(), point.y(), (
                    f"{index + 1}: {customer_name(group)}\n{month_abbr[month + 1]}: "
                    f"{value:,.1f}{'%' if percent else ' units'}"
                ))

    def _draw_trends(self, painter: QPainter, colors: dict[str, str], groups: list[ForecastGroup],
                     width: int, height: int) -> None:
        trends_by_key = self.panel.trends
        indexed = self.panel.mode.currentText() != UNITS
        trends = [trends_by_key[group.key] for group in groups if group.key in trends_by_key]
        if not trends:
            return
        first, last = trends[0].years[0], trends[0].future_years[-1]
        values = [
            value for trend in trends
            for data in (trend.actual, trend.fitted, trend.projected, trend.recorded)
            for value in trend.scaled(data, indexed=indexed)
        ]
        low = min([0.0, *values])
        high = max([1.0, *values])
        span = (high - low) * 1.1
        left, right, top, bottom = 65, 20, 16, 32

        def x_for(year: int) -> float:
            return left + (year - first) / (last - first) * (width - left - right)

        def y_for(value: float) -> float:
            return height - bottom - (value - low) / span * (height - top - bottom)

        for step in range(5):
            value = low + span * step / 4
            y = y_for(value)
            painter.setPen(pen(colors["border"]))
            painter.drawLine(QPointF(left, y), QPointF(width - right, y))
            text(painter, left - 4, y, f"{value:,.1f}", colors["fg"], "e")
        stride = max(1, (last - first + 1) // max(2, int(width - left - right) // 55))
        for year in range(first, last + 1):
            if (year - first) % stride == 0 or year == last:
                text(painter, x_for(year), height - 12, str(year), colors["fg"])
        for index, group in enumerate(groups):
            trend = trends_by_key.get(group.key)
            if trend is None:
                continue
            color, _dash = series_style(colors, index)
            for years, data, dash, actual in (
                (trend.years, trend.actual, (), True),
                (trend.years, trend.fitted, (2, 3), False),
                ((trend.years[-1], *trend.future_years),
                 (trend.fitted[-1], *trend.projected) if trend.fitted else (), (7, 4), False),
            ):
                points = [QPointF(x_for(year), y_for(value))
                          for year, value in zip(years, trend.scaled(data, indexed=indexed))]
                if len(points) >= 2:
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.setPen(pen(color, 2, dash))
                    painter.drawPolyline(points)
                if actual:
                    painter.setPen(pen(color))
                    painter.setBrush(QColor(color))
                    for year, point, value in zip(years, points, trend.scaled(data, indexed=indexed)):
                        painter.drawEllipse(point, 3, 3)
                        self.add_hover(point.x(), point.y(),
                                       f"{index + 1}: {customer_name(group)}\n{year}: {value:,.1f}")
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(pen(color))
            for year, value in zip(trend.future_years, trend.scaled(trend.recorded, indexed=indexed)):
                x, y = x_for(year), y_for(value)
                painter.drawRect(QRectF(x - 3, y - 3, 6, 6))
            endpoint = trend.scaled(trend.projected, indexed=indexed)
            if endpoint:
                text(painter, x_for(trend.future_years[-1]), y_for(endpoint[-1]) - 8, str(index + 1), color)


class CustomerComparisonPanel(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.groups: list[ForecastGroup] = []
        self.selected: set[tuple[str, ...]] = set()
        self.initialized = False
        self.range_initialized = False
        self.year = date.today().year
        self.parts: list[PartRecord] = []
        self.trends: dict[tuple[str, ...], AnnualTrend] = {}
        self.excluded_years: set[int] = set()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 0)
        self.view = QComboBox()
        self.view.setAccessibleName("Comparison view")
        self.view.addItems([MONTHLY, TREND])
        self.view.currentTextChanged.connect(lambda _text: self.change_view())
        self.mode = QComboBox()
        self.mode.setAccessibleName("Comparison values")
        self.mode.addItems([UNITS, PERCENT])
        self.mode.currentTextChanged.connect(lambda _text: self.render())
        clear = QPushButton("Clear selection")
        clear.clicked.connect(self.clear)
        layout.addWidget(flow_row(self.view, self.mode, clear))

        self.start_year = QComboBox()
        self.start_year.setAccessibleName("Fit start year")
        self.end_year = QComboBox()
        self.end_year.setAccessibleName("Fit end year")
        self.horizon = QComboBox()
        self.horizon.setAccessibleName("Projection years")
        self.horizon.addItems(["1", "2", "3"])
        self.horizon.setCurrentText("3")
        for widget in (self.start_year, self.end_year, self.horizon):
            widget.currentTextChanged.connect(lambda _text: self.render())
        exclude = QPushButton("Exclude years...")
        exclude.clicked.connect(self.choose_exclusions)
        self.trend_controls = flow_row(
            labelled(QLabel("Fit years"), self.start_year), labelled(QLabel("through"), self.end_year), exclude,
            labelled(QLabel("Project"), labelled(self.horizon, QLabel("years"))),
        )
        self.trend_controls.hide()
        layout.addWidget(self.trend_controls)

        body = QSplitter(Qt.Orientation.Horizontal)
        body.setChildrenCollapsible(False)
        customers = QWidget()
        customers_layout = QVBoxLayout(customers)
        customers_layout.setContentsMargins(0, 0, 0, 0)
        customers_layout.addWidget(hint("Click a customer or press Space to toggle."))
        self.customers = tree((("checked", "Use", 44), ("customer", "Customer", 170)))
        self.customers.setSortingEnabled(False)
        self.customers.setAccessibleName("Customers to compare")
        self.customers.setMinimumSize(160, 100)
        self.customers.itemClicked.connect(lambda item, _column: self.toggle(item))
        self.customers.installEventFilter(self)
        customers_layout.addWidget(self.customers, 1)
        body.addWidget(customers)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setAccessibleName("Comparison summary")
        detail_layout.addWidget(self.summary)
        charts = QSplitter(Qt.Orientation.Vertical)
        charts.setChildrenCollapsible(False)
        self.chart = ComparisonChart(self)
        charts.addWidget(self.chart)
        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 0, 0, 0)
        self.legend = QLabel("")
        self.legend.setWordWrap(True)
        self.legend.setTextFormat(Qt.TextFormat.RichText)
        self.legend.setAccessibleName("Comparison legend")
        lower_layout.addWidget(self.legend)
        self.totals = QTreeWidget()
        self.totals.setRootIsDecorated(False)
        self.totals.setUniformRowHeights(True)
        self.totals.setAccessibleName("Comparison totals")
        self.totals.header().setStretchLastSection(False)
        self.totals.setMinimumHeight(80)
        lower_layout.addWidget(self.totals, 1)
        charts.addWidget(lower)
        charts.setStretchFactor(0, 3)
        charts.setStretchFactor(1, 2)
        detail_layout.addWidget(charts, 1)
        self.notes = notes_box(3)
        self.notes.setAccessibleName("Comparison notes")
        detail_layout.addWidget(self.notes)
        body.addWidget(detail)
        body.setStretchFactor(0, 1)
        body.setStretchFactor(1, 3)
        layout.addWidget(body, 1)

    def refresh(self, parts: list[PartRecord], year: int) -> None:
        self.year = year
        self.parts = parts
        self.groups = []
        self.customers.clear()
        today = date.today()
        try:
            groups = grouped_outlooks(parts, year, today, by="customer")
            data_years = set().union(*(part.data_years() for part in parts)) if parts else set()
        except ValueError as error:
            self.render()
            self.summary.setText("Customer comparison unavailable")
            self.notes.setPlainText(str(error))
            QMessageBox.warning(self, "Customer Comparison", str(error))
            return
        last_complete = today.year - 1
        first = min(data_years | {last_complete - 4})
        choices = [str(item) for item in range(first, max(data_years | {today.year}) + 1)]
        for widget in (self.start_year, self.end_year):
            keep_choices(widget, choices)
        if not self.range_initialized:
            for widget, item in ((self.start_year, first), (self.end_year, last_complete)):
                widget.blockSignals(True)
                widget.setCurrentText(str(item))
                widget.blockSignals(False)
            self.range_initialized = True
        if not self.initialized and groups:
            self.selected = {group.key for group in groups[:2]}
            self.initialized = True
        self.groups = groups
        for index, group in enumerate(groups):
            item = QTreeWidgetItem(self.customers, ["", customer_name(group)])
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
            item.setData(0, Qt.ItemDataRole.UserRole, index)
            item.setTextAlignment(0, Qt.AlignmentFlag.AlignCenter)
            self._show_check(item)
        self.render()

    def _show_check(self, item: QTreeWidgetItem) -> None:
        checked = self.groups[item.data(0, Qt.ItemDataRole.UserRole)].key in self.selected
        item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        item.setData(0, Qt.ItemDataRole.AccessibleTextRole, "Used" if checked else "Not used")

    def toggle(self, item: QTreeWidgetItem) -> None:
        key = self.groups[item.data(0, Qt.ItemDataRole.UserRole)].key
        if key in self.selected:
            self.selected.remove(key)
        else:
            self.selected.add(key)
        self._show_check(item)
        self.render()

    def clear(self) -> None:
        self.selected.clear()
        for index in range(self.customers.topLevelItemCount()):
            self._show_check(self.customers.topLevelItem(index))
        self.render()

    def visible_selected(self) -> list[ForecastGroup]:
        return [group for group in self.groups if group.key in self.selected]

    def change_view(self) -> None:
        trend = self.view.currentText() == TREND
        self.mode.blockSignals(True)
        self.mode.clear()
        self.mode.addItems([UNITS, INDEXED] if trend else [UNITS, PERCENT])
        self.mode.setCurrentText(UNITS)
        self.mode.blockSignals(False)
        self.trend_controls.setVisible(trend)
        self.render()

    def choose_exclusions(self) -> None:
        try:
            start, end = int(self.start_year.currentText()), int(self.end_year.currentText())
        except ValueError:
            QMessageBox.warning(self, "Trend years", "Choose a start and end year.")
            return
        if start > end:
            QMessageBox.warning(self, "Trend years", "Start year must not be after end year.")
            return
        years = range(start, end + 1)
        dialog = YearsDialog(self, "Exclude incomplete years from trend",
                             "Checked years are excluded from the fit and historical display.",
                             years, self.excluded_years)
        if dialog.exec():
            self.excluded_years.difference_update(years)
            self.excluded_years.update(dialog.excluded())
            self.render()

    def _set_columns(self, headings: list[str], width: int) -> None:
        self.totals.clear()
        self.totals.setColumnCount(len(headings))
        self.totals.setHeaderLabels(headings)
        for index in range(len(headings)):
            self.totals.header().resizeSection(index, width)
            alignment = Qt.AlignmentFlag.AlignLeft if index == 0 else Qt.AlignmentFlag.AlignRight
            self.totals.headerItem().setTextAlignment(index, alignment | Qt.AlignmentFlag.AlignVCenter)

    def _add_row(self, values: list[str]) -> None:
        item = QTreeWidgetItem(self.totals, values)
        for index in range(len(values)):
            alignment = Qt.AlignmentFlag.AlignLeft if index == 0 else Qt.AlignmentFlag.AlignRight
            item.setTextAlignment(index, alignment | Qt.AlignmentFlag.AlignVCenter)

    def render(self) -> None:
        if self.view.currentText() == TREND:
            self.render_trends()
            return
        groups = self.visible_selected()
        percent = self.mode.currentText() == PERCENT
        self._set_columns([*MONTHLY_HEADINGS, *(month_abbr[month] + (" %" if percent else " Units")
                                                for month in range(1, 13))], 110)
        for group in groups:
            outlook = group.outlook
            self._add_row([
                customer_name(group), f"{outlook.baseline:,.1f}", f"{outlook.recorded:,}",
                f"{outlook.additional:,.1f}", f"{outlook.total:,.1f}",
                *(f"{value:,.1f}" + ("%" if percent else "") for value in comparison_values(outlook, percent=percent)),
            ])
        prompt = "Select at least two customers to compare." if len(groups) < 2 else ""
        self.summary.setText(
            f"{self.year} | {len(groups)} customers selected | {self.mode.currentText()}. {prompt}\n"
            "Lines show recorded + estimated additional demand. Annual table totals remain order units."
        )
        notes = list(MONTHLY_NOTES)
        for group in groups:
            notes.append(f"\n{customer_name(group)}:\n" + "\n".join(group.outlook.warnings))
        self.notes.setPlainText("\n".join(notes))
        self._paint_series()

    def render_trends(self) -> None:
        groups = self.visible_selected()
        self.trends = {}
        self.totals.clear()
        today = date.today()
        try:
            start, end = int(self.start_year.currentText()), int(self.end_year.currentText())
            years = tuple(year for year in range(start, end + 1) if year not in self.excluded_years)
            horizon = int(self.horizon.currentText())
            # Validate even when no customers are selected.
            annual_trend([], years, horizon, today)
            for group in groups:
                members = [part for part in self.parts if part.key[:1] == group.key]
                self.trends[group.key] = annual_trend(members, years, horizon, today)
        except ValueError as error:
            self.trends = {}
            self.summary.setText(f"Trend unavailable: {error}")
            self.notes.setPlainText(str(error))
            self._paint_series()
            return
        future = tuple(range(years[-1] + 1, years[-1] + horizon + 1))
        self._set_columns([
            "Customer", "Units / Year", *(f"Actual {year}" for year in years),
            *(f"Projected {year}" for year in future), *(f"Recorded Due {year}" for year in future),
        ], 115)
        for group in groups:
            trend = self.trends[group.key]
            self._add_row([
                customer_name(group), "N/A" if trend.slope is None else f"{trend.slope:+,.1f}",
                *(f"{quantity:,}" for quantity in trend.actual),
                *((f"{quantity:,.1f}" for quantity in trend.projected) if trend.projected else ("N/A",) * horizon),
                *(f"{quantity:,}" for quantity in trend.recorded),
            ])
        self.summary.setText(f"Annual trend {years[0]}-{years[-1]} | {len(groups)} customers | {self.mode.currentText()}")
        notes = ["Solid: recorded annual totals. Dotted: fitted trend. Dashed: projection. "
                 "Squares: recorded due orders in projection years (not added). Table stays in order units.",
                 "Selected fit years: " + ", ".join(map(str, years)) +
                 ". Current/unfinished year excluded by default. Use Exclude years for known partial history.",
                 "Year above does not limit this annual view: use Fit years. Search still applies; "
                 "the single-customer dropdown does not. Indexed growth uses the first selected year = 100."]
        if not groups:
            notes.append("Select customers to display their annual trends.")
        for group in groups:
            notes.append(f"\n{customer_name(group)}:\n" + "\n".join(self.trends[group.key].warnings))
        self.notes.setPlainText("\n".join(notes))
        self._paint_series()

    def _paint_series(self) -> None:
        """Color the legend and table rows to match their chart series, then redraw the chart."""
        colors = colors_for(self)
        legend = []
        for index, group in enumerate(self.visible_selected()):
            color, _dash = series_style(colors, index)
            legend.append(f'<span style="color:{color}">{index + 1}: {escape(customer_name(group))}</span>')
            row = self.totals.topLevelItem(index)
            if row is not None:
                for column in range(self.totals.columnCount()):
                    row.setForeground(column, QBrush(QColor(color)))
        self.legend.setText("&nbsp;&nbsp;&nbsp;&nbsp;".join(legend))
        self.chart.update()

    def eventFilter(self, watched, event: QEvent) -> bool:
        if (watched is self.customers and event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Space and self.customers.currentItem() is not None):
            self.toggle(self.customers.currentItem())
            return True
        return super().eventFilter(watched, event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange) and hasattr(self, "chart"):
            self._paint_series()
