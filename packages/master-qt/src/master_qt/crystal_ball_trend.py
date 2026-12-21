"""Rankings: the selected part's annual history and three-year planning trend (port of ranking_trend)."""

from datetime import date
from math import isclose

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QComboBox, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from crystal_ball.projection_model import QUANTITY, REVENUE, PartRecord, year_fraction_elapsed
from crystal_ball.trend_model import AVERAGE_PRICE, AnnualTrend, annual_trend
from erp_api.client import ApiClient
from qms_common.inflation import dollar_base_year, inflation_factor

from .charts import ChartView, pen, text
from .crystal_ball_dialogs import YearsDialog, show_notes
from .flow_layout import flow_row, labelled
from .requests import api_context
from .widgets import segmented

CHART_METRICS = {"Order quantity": QUANTITY, "Total sales dollars": REVENUE,
                 "Average price / part": AVERAGE_PRICE}
NOMINAL = "Nominal"
CPI_ADJUSTED = "CPI-adjusted"
DOLLAR_OPTIONS = (NOMINAL, CPI_ADJUSTED)
EMPTY_TITLE = "Select a ranked part to display its trend."
RECORDED_HISTORY = "Recorded history"
CURRENT_PACE = "Current-year pace"


def keep_choices(widget: QComboBox, values: list[str]) -> None:
    """Offer ``values`` without signalling, still offering (and keeping) the current choice."""
    current = widget.currentText()
    if current and current not in values:
        values = sorted({*values, current}, key=int)
    widget.blockSignals(True)
    widget.clear()
    widget.addItems(values)
    if current:
        widget.setCurrentText(current)
    widget.blockSignals(False)


class TrendChart(ChartView):
    def __init__(self, panel: "RankingTrendPanel") -> None:
        super().__init__(160)
        self.panel = panel
        self.setAccessibleName("Part trend chart")

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        panel = self.panel
        if width < 200 or height < 90:
            return
        trend = panel.trend
        if trend is None:
            self.message(painter, colors, panel.title.text())
            return
        part, by = panel.part, panel.by
        recorded = [
            (year, value) for year, value in zip(trend.future_years, trend.recorded)
            if part is not None and any(
                order.year == year and (by == QUANTITY or order.unit_price is not None)
                and (by != AVERAGE_PRICE or order.quantity > 0)
                for order in part.orders
            )
        ]
        today = date.today()
        current_year = today.year
        current_value = panel.current_value(today) if panel.has_evidence(current_year) else None
        current_point = (current_year, current_value) if current_value is not None else None
        actual = [(year, value) for year, value in zip(trend.years, trend.actual)
                  if year < current_year and panel.has_evidence(year)]
        values = (*(value for _, value in actual), *trend.fitted, *trend.projected,
                  *(value for _, value in recorded), *((current_value,) if current_value is not None else ()))
        if not values:
            self.message(painter, colors, "No recorded evidence in selected fit years.")
            return
        low, high = min(values), max(values)
        padding = max((high - low) * .1, abs(high) * .02, .01 if by != QUANTITY else 1.0)
        low = max(0.0, low - padding) if low >= 0 else low - padding
        high += padding
        panel.y_limits = (low, high)
        span = high - low
        left, right, top, bottom = min(110, width * .25), 24, 20, 30
        first, last = min(trend.years[0], current_year), trend.future_years[-1]

        def x_for(year: int) -> float:
            return left + (year - first) / (last - first) * (width - left - right)

        def y_for(value: float) -> float:
            return height - bottom - (value - low) / span * (height - top - bottom)

        for step in range(5):
            value = low + span * step / 4
            y = y_for(value)
            painter.setPen(pen(colors["border"]))
            painter.drawLine(QPointF(left, y), QPointF(width - right, y))
            text(painter, left - 5, y, panel.value_text(value), colors["fg"], "e")
        stride = max(1, (last - first + 1) // max(int((width - left - right) / 55), 1))
        for year in range(first, last + 1):
            if (year - first) % stride == 0 or year == last:
                text(painter, x_for(year), height - 12, str(year), colors["fg"])

        def series(years, data, color: str, label: str, dash: tuple[float, ...] = ()) -> None:
            points = [QPointF(x_for(year), y_for(value)) for year, value in zip(years, data)]
            if len(points) >= 2:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(pen(color, 2, dash))
                painter.drawPolyline(points)
            painter.setPen(pen(color))
            painter.setBrush(QColor(color))
            for point in points:
                painter.drawEllipse(point, 3, 3)
            for point, year, value in zip(points, years, data):
                self.add_hover(point.x(), point.y(), panel.hover_text(year, value, label))

        series(tuple(year for year, _ in actual), tuple(value for _, value in actual),
               colors["charge"], RECORDED_HISTORY)
        if current_point is not None:
            current_series = (*actual[-1:], current_point)
            series(tuple(year for year, _ in current_series), tuple(value for _, value in current_series),
                   colors["charge"], CURRENT_PACE, (2, 4))
        if trend.fitted:
            series(trend.years, trend.fitted, colors["historical"], "Fitted trend", (2, 4))
            series((trend.years[-1], *trend.future_years), (max(trend.fitted[-1], 0.0), *trend.projected),
                   colors["success"], "Projection", (7, 4))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(pen(colors["warning"], 2))
        for year, value in recorded:
            x, y = x_for(year), y_for(value)
            painter.drawRect(QRectF(x - 4, y - 4, 8, 8))
            self.add_hover(x, y, panel.hover_text(year, value, "Recorded due orders"))


class RankingTrendPanel(QWidget):
    def __init__(self, client: ApiClient | None) -> None:
        super().__init__()
        self.client = client
        self.part: PartRecord | None = None
        self.trend: AnnualTrend | None = None
        self.by = QUANTITY
        self.ranking_by = QUANTITY
        self.initialized = False
        self.excluded: set[int] = set()
        self.notes_text = ""
        self.base_year: int | None = None
        self.base_error = ""
        self.y_limits = (0.0, 1.0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        self.start_year = QComboBox()
        self.start_year.setAccessibleName("Fit start year")
        self.end_year = QComboBox()
        self.end_year.setAccessibleName("Fit end year")
        for widget in (self.start_year, self.end_year):
            widget.currentTextChanged.connect(lambda _text: self.render())
        exclude = QPushButton("Exclude years...")
        exclude.clicked.connect(self.choose_exclusions)
        notes = QPushButton("Chart notes...")
        notes.clicked.connect(lambda: show_notes(self, "Part trend - chart notes", self.notes_text))
        self.metric = QComboBox()
        self.metric.setAccessibleName("Chart metric")
        self.metric.addItems(list(CHART_METRICS))
        self.metric.currentTextChanged.connect(lambda _text: self.change_metric())
        self.dollars_switch, self.dollars = segmented(DOLLAR_OPTIONS, lambda _choice: self.render())
        self.dollars_switch.setEnabled(False)
        layout.addWidget(flow_row(
            labelled(QLabel("Fit years"), self.start_year), labelled(QLabel("to"), self.end_year), exclude, notes,
            labelled(QLabel("Chart metric"), self.metric), self.dollars_switch,
        ))
        self.title = QLabel(EMPTY_TITLE)
        self.title.setWordWrap(True)
        self.title.setAccessibleName("Part trend")
        layout.addWidget(self.title)
        self.chart = TrendChart(self)
        layout.addWidget(self.chart, 1)

    @property
    def adjusted(self) -> bool:
        return self.dollars.checkedId() == DOLLAR_OPTIONS.index(CPI_ADJUSTED)

    def set_part(self, part: PartRecord | None, by: str, ranking_year: int) -> None:
        self.part = part
        if by != self.ranking_by:
            self.metric.blockSignals(True)
            self.metric.setCurrentText(next(label for label, metric in CHART_METRICS.items() if metric == by))
            self.metric.blockSignals(False)
        self.ranking_by = by
        self.by = CHART_METRICS[self.metric.currentText()]
        self.dollars_switch.setEnabled(self.by != QUANTITY)
        today = date.today()
        last_complete = min(ranking_year, today.year - 1)
        data_years = part.data_years() if part else set()
        first = min(data_years | {last_complete - 4})
        choices = [str(year) for year in range(first, max(data_years | {today.year}) + 1)]
        for widget in (self.start_year, self.end_year):
            keep_choices(widget, choices)
        if part and not self.initialized:
            for widget, year in ((self.start_year, first), (self.end_year, last_complete)):
                widget.blockSignals(True)
                widget.setCurrentText(str(year))
                widget.blockSignals(False)
            self.initialized = True
        self.render()

    def change_metric(self) -> None:
        self.by = CHART_METRICS[self.metric.currentText()]
        self.dollars_switch.setEnabled(self.by != QUANTITY)
        self.render()

    def years(self, *, include_excluded: bool = False) -> tuple[int, ...]:
        try:
            start, end = int(self.start_year.currentText()), int(self.end_year.currentText())
        except ValueError as error:
            raise ValueError("Choose start and end fit years.") from error
        if not 1 <= start <= end <= 9996:
            raise ValueError("Choose ordered fit years between 1 and 9996.")
        return tuple(year for year in range(start, end + 1) if include_excluded or year not in self.excluded)

    def choose_exclusions(self) -> None:
        try:
            years = self.years(include_excluded=True)
        except ValueError as error:
            QMessageBox.warning(self, "Part trend", str(error))
            return
        dialog = YearsDialog(self, "Exclude incomplete years", "Checked years are excluded from the chart and fit.",
                             years, self.excluded)
        if dialog.exec():
            self.excluded.difference_update(years)
            self.excluded.update(dialog.excluded())
            self.render()

    def render(self) -> None:
        self.trend = None
        if self.part is None:
            self.title.setText(EMPTY_TITLE)
            self.notes_text = ""
            self.chart.update()
            return
        today = date.today()
        dollars = self.by != QUANTITY
        try:
            years = self.years()
            # Three future calendar years, not three years from an old historical selection.
            start = max(today.year, years[-1] if years else 0) + 1
            with api_context(self.client):
                self.trend = annual_trend([self.part], years, 3, today, by=self.by, projection_start_year=start,
                                          inflation_adjusted=dollars and self.adjusted)
                self.base_year, self.base_error = None, ""
                if dollars:
                    try:
                        self.base_year = dollar_base_year(today)
                    except ValueError as error:
                        if self.adjusted:
                            raise
                        self.base_error = str(error)
        except ValueError as error:
            self.trend = None
            self.title.setText(f"Trend unavailable: {error}")
            self.notes_text = str(error)
            self.chart.update()
            return
        trend = self.trend
        metric = self.metric.currentText()
        if dollars:
            metric += f" | {self.base_year} dollars (CPI-U)" if self.adjusted else " | Nominal dollars"
        direction = "Insufficient history" if trend.slope is None else (
            "Flat" if isclose(trend.slope, 0, abs_tol=1e-9) else "Growing" if trend.slope > 0 else "Declining"
        )
        change = "" if trend.slope is None else f" ({self.value_text(trend.slope, signed=True)}/year)"
        projections = ", ".join(f"{year}: {self.value_text(value)}"
                                for year, value in zip(trend.future_years, trend.projected))
        self.title.setText(
            f"{self.part.customer} | {self.part.part_number} | Rev {self.part.revision or '-'}"
            f" | {metric} | {direction}{change}\n"
            f"Projection {projections or 'unavailable: at least two years with recorded evidence required.'}"
        )
        self.notes_text = (
            "Solid: recorded history. Dotted: fitted trend. Dashed: three-year projection. "
            "Dotted current-year point: annualized pace from current-year-to-date data; "
            "the average-price point is the weighted average of known current-year prices. "
            "Current-year dollar values are nominal and are not CPI-adjusted. "
            + ("Squares: recorded due orders, not added to the projection. " if trend.recorded else "")
            + "Hover over points for values; historical dollars show nominal and CPI-adjusted values. "
            "The Y-axis fits visible data with padding and need not start at zero. "
            "Years without evidence have no history point. "
            "Chart metric/dollar basis do not change ranking order. "
            f"Fit years: {', '.join(map(str, years))}. Linear least-squares fit; not guaranteed orders.\n"
            + "\n".join(trend.warnings)
        )
        self.chart.update()

    def value_text(self, value: float, *, signed: bool = False) -> str:
        precision = 1 if self.by == QUANTITY else 2
        result = format(value, f"{'+' if signed else ''},.{precision}f")
        return f"${result}" if self.by != QUANTITY else result

    def has_evidence(self, year: int) -> bool:
        part, by = self.part, self.by
        if part is None:
            return False
        entry = part.history.get(year)
        if entry is not None and (
            by == QUANTITY or entry.revenue is not None and (by != AVERAGE_PRICE or entry.quantity > 0)
        ):
            return True
        return any(order.year == year and (
            by == QUANTITY or order.unit_price is not None and (by != AVERAGE_PRICE or order.quantity > 0)
        ) for order in part.orders)

    def current_value(self, today: date) -> float:
        part = self.part
        if part is None:
            return 0.0
        if self.by == QUANTITY:
            return part.pace(today.year, today)
        if self.by == REVENUE:
            return part.revenue(today.year) / year_fraction_elapsed(today)
        quantity = 0
        revenue = 0.0
        entry = part.history.get(today.year)
        if entry is not None and entry.revenue is not None and entry.quantity > 0:
            quantity += entry.quantity
            revenue += entry.revenue
        for order in part.orders_in(today.year):
            if order.unit_price is not None and order.quantity > 0:
                quantity += order.quantity
                revenue += order.unit_price * order.quantity
        return revenue / quantity if quantity else 0.0

    def hover_text(self, year: int, value: float, label: str) -> str:
        metric = self.metric.currentText()
        result = f"{year} | {label}\n{metric}: {self.value_text(value)}"
        if self.by == QUANTITY:
            return result
        if label == RECORDED_HISTORY:
            try:
                if self.base_year is None:
                    raise ValueError(self.base_error)
                factor = inflation_factor(year, self.base_year)
            except ValueError as error:
                return result + f"\nInflation adjustment unavailable: {error}"
            nominal = value / factor if self.adjusted else value
            return (f"{year} | {label} | {metric}\n"
                    f"Nominal: {self.value_text(nominal)}\n"
                    f"Inflation-adjusted ({self.base_year} dollars): {self.value_text(nominal * factor)}")
        if label == CURRENT_PACE:
            return f"{year} | Current-year pace | {metric}\nNominal (not CPI-adjusted): {self.value_text(value)}"
        return result + (f"\nConstant {self.base_year} dollars" if self.adjusted else "\nNominal dollars")
