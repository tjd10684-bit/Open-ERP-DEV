"""Presentation and export of one Finance overview from the workspace report data."""

from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter

from expense_tracker.expense_model import ZERO
from finance.finance_model import ORDER_BASES, FinanceData, MonthResult
from finance.reporting import export_table

from .charts import ChartView, pen, text


def cash(value: Decimal) -> str:
    return f"${value:,.2f}"


class Overview:
    """Keep the displayed amounts, timing qualifications and CSV on the same snapshot."""

    def __init__(self, data: FinanceData, year: int, period: str, months: list[int], basis: str, today: date):
        self.year, self.period, self.months, self.basis, self.today = year, period, months, basis, today
        self.cash_basis = basis == "Reconciled Cash"
        self.actual = self.cash_basis or basis == "Invoice Date"
        self.orders = basis in ORDER_BASES
        self.value_label = "Revenue" if self.actual else "Order Value" if self.orders else "Invoice Value"
        self.net_label = "Net" if self.actual else "Timing Difference"
        self.rows = [row for row in data.overview(year, basis, as_of=today) if row.month in months]
        self.historical = {month: ZERO for month in months}
        for entry in data.historical_values(year, months, today, basis):
            self.historical[date.fromisoformat(entry.record_date).month] += entry.amount

        timed, warnings = data.timed_revenue(basis, today)
        self.warnings = data.reconciliation_warnings(year, months, today) if self.cash_basis else warnings
        self.note = self._note(sum(row.assumed_terms for row in timed))
        revenue = sum((row.revenue for row in self.rows), ZERO)
        expenses = sum((row.expenses for row in self.rows), ZERO)
        self.net = revenue - expenses
        margin = f"{self.net / revenue * 100:.1f}%" if revenue else "N/A"
        self.summary = (
            f"{year} {period}  |  {self.value_label}: {cash(revenue)}   Expenses: {cash(expenses)}   "
            f"{self.net_label}: {cash(self.net)}   {'Margin' if self.actual else 'Difference %'}: {margin}"
        )
        if any(self.historical.values()):
            self.summary += f"   Historical order value (separate): {cash(sum(self.historical.values(), ZERO))}"
        self.planning_context = f"{year} {period} / {basis}"
        if self.cash_basis:
            self.planning_context += f" (PROVISIONAL cash; {len(self.warnings)} coverage/exclusion notices; not taxable profit)"
        elif not self.actual:
            self.planning_context += " (timing estimate, not actual P&L)"
        self.receivables = self._receivables(data)

    def _note(self, assumed: int) -> str:
        if self.cash_basis:
            return (
                "PROVISIONAL Reconciled Cash: confirmed invoice receipts and bank Other Income less confirmed "
                "payments on posting dates, plus owner-account receipts on paid dates less owner-funded expenses "
                "on expense dates. Uses allocated amounts for partial payments and separates gross receipts "
                "from fees. Excludes projections, unpaid items, other off-bank items and stale matches. "
                "Not taxable profit or deduction approval."
            )
        if self.actual:
            note = (
                "Management P&L: invoice-date revenue minus recorded purchases by expense date. "
                "Not cash accounting; inventory, depreciation and unrecorded costs are not included."
            )
        elif self.orders:
            note = (
                f"Order timing by {self.basis}: billed value plus priced remaining work, including closed history. "
                "Blanket remainders are assumed due on their line due dates; linked releases reduce the balance "
                "and keep their own dates. Not actual P&L or cash flow."
            )
            if self.basis == "Expected Payment Date":
                note += (
                    " Payment date = line due date plus latest invoice terms, otherwise customer terms. "
                    f"Missing terms: NET45 assumed for {assumed} eligible line(s) across all dates. "
                    "Unrecognized terms are excluded."
                )
        else:
            note = (
                "Invoice payment timing: invoice date plus saved invoice terms, including paid history. "
                "Not actual P&L, collections or an unpaid cash forecast."
            )
        if not self.actual:
            note += " Expenses stay on recorded dates through today. Choose Full Year to see future estimates."
        if any(self.historical.values()):
            note += (
                " Purple historical orders (source price x quantity) follow PO Line Due Date when selected, "
                "otherwise PO Received Date, not workbook year. Separate from revenue, net, receivables and "
                "forecasts. See Historical Orders in Breakdowns."
            )
        return note + " Confirmed bank Other Income is included on its posting date."

    def _receivables(self, data: FinanceData) -> str:
        unpaid = data.receivables(self.today)
        outstanding = sum((row.amount for row in unpaid), ZERO)
        if self.cash_basis:
            return f"Outstanding invoices (source status, not cash receipts): {cash(outstanding)}."
        overdue = sum((row.amount for row in unpaid if row.aging(self.today) not in ("Not Due", "Due Date Unknown")), ZERO)
        collected = sum((
            row.amount for row in data.revenues if row.paid_date and row.paid_date <= self.today.isoformat()
            and date.fromisoformat(row.paid_date).year == self.year
            and date.fromisoformat(row.paid_date).month in self.months
        ), ZERO)
        return (
            f"All unpaid invoices as of {self.today}: {cash(outstanding)}   Overdue: {cash(overdue)}   "
            f"Collected invoice value in selected period: {cash(collected)}"
        )

    def coverage(self, row: MonthResult) -> str:
        if self.actual and date(self.year, row.month, 1) > self.today:
            return "Future - not actual"
        state = "No records"
        if row.invoice_count or row.expense_count or row.revenue:
            state = (f"{row.invoice_count} {'order lines' if self.orders else 'invoices'} / "
                     f"{row.expense_count} purchases")
        if not self.actual:
            state += " (timing, not actual P&L)"
        if self.cash_basis:
            state += " (provisional confirmed cash)"
        if (self.year, row.month) == (self.today.year, self.today.month):
            state += " (through today)"
        return state

    def export(self, path: Path) -> None:
        source = ("PROVISIONAL confirmed cash" if self.cash_basis else
                  "Actual" if self.actual else "Timing - not actual P&L")
        export_table(path, [
            "Year", "Month", "Source", "Revenue Timing", "Revenue" if self.actual else "Timing Value",
            "Expenses", "Net" if self.actual else "Timing Difference", "Scheduled Revenue",
            "Additional Revenue", "Remaining Overhead", "Historical Order Value (Separate; PO Due/Received Timing)",
            "Coverage / Exclusions",
        ], [
            [str(self.year), str(row.month), source, self.basis, f"{row.revenue:.2f}", f"{row.expenses:.2f}",
             f"{row.net:.2f}", f"{row.scheduled:.2f}", f"{row.added_revenue:.2f}", f"{row.overhead:.2f}",
             f"{self.historical[row.month]:.2f}", " | ".join(self.warnings) if self.cash_basis else ""]
            for row in self.rows
        ])


class MonthlyChart(ChartView):
    """Grouped monthly bars or a running total, sharing a true zero baseline."""

    month_clicked = Signal(int)

    def __init__(self, *, cumulative: bool = False) -> None:
        super().__init__()
        self.cumulative = cumulative
        self.labels: list[str] = []
        self.series: list[tuple[str, list[Decimal], str]] = []
        self.plot = QRectF()
        if not cumulative:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setAccessibleName("Monthly comparison. Click a month to open its breakdown.")
        else:
            self.setAccessibleName("Cumulative total for the selected period")

    def set_report(self, report: Overview) -> None:
        self.labels = [calendar.month_abbr[row.month] for row in report.rows]
        if self.cumulative:
            running, values = ZERO, []
            for row in report.rows:
                running += row.net
                values.append(running)
            self.series = [(f"Cumulative {report.net_label}", values, "success")]
        else:
            self.series = [
                (report.value_label, [row.revenue for row in report.rows], "charge"),
                ("Expenses", [row.expenses for row in report.rows], "warning"),
            ]
            if any(report.historical.values()):
                self.series.append(("Historical Orders", [report.historical[r.month] for r in report.rows], "historical"))
        self.update()

    def set_projection(self, months: list[MonthResult]) -> None:
        self.labels = [calendar.month_abbr[row.month] for row in months]
        self.series = [
            ("Actual Net", [row.net if not row.forecast else ZERO for row in months], "success"),
            ("Forecast Net", [row.net if row.forecast else ZERO for row in months], "historical"),
        ]
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if (not self.cumulative and self.labels and event.button() == Qt.MouseButton.LeftButton
                and self.plot.contains(event.position())):
            index = int((event.position().x() - self.plot.left()) * len(self.labels) / self.plot.width())
            if index < len(self.labels):
                self.month_clicked.emit(index)
                return
        super().mousePressEvent(event)

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        if not self.labels:
            self.message(painter, colors, "No records for this selection.")
            return
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        x, top = 10, 6
        for name, _, role in self.series:
            if x > 10 and x + metrics.horizontalAdvance(name) + 20 > width:
                x, top = 10, top + metrics.height() + 2
            painter.fillRect(QRectF(x, top + metrics.height() / 2 - 4, 8, 8), QColor(colors[role]))
            x = text(painter, x + 12, top, name, colors["fg"], "nw").right() + 14
        amounts = [v for _, values, _ in self.series for v in values]
        low, high = min(ZERO, min(amounts)), max(ZERO, max(amounts))
        if low == high:
            high = Decimal(1)
        ticks = [low, high]
        labels = [f"{v:,.2f}" if high - low < 10 else f"{v:,.0f}" for v in ticks]
        left = max(metrics.horizontalAdvance(label) for label in labels) + 10
        top += metrics.height() + 10
        self.plot = QRectF(left, top, max(1, width - left - 10), max(1, height - top - metrics.height() - 12))
        slot = self.plot.width() / len(self.labels)

        def y(value: Decimal) -> float:
            return self.plot.bottom() - float((value - low) / (high - low)) * self.plot.height()

        baseline = y(ZERO)
        painter.setPen(pen(colors["border"]))
        painter.drawLine(QPointF(left, baseline), QPointF(self.plot.right(), baseline))
        for value, label in zip(ticks, labels):
            text(painter, left - 5, y(value), label, colors["hint"], "e")
        previous = None
        bar = slot * .8 / len(self.series)
        for index, label in enumerate(self.labels):
            center = left + (index + .5) * slot
            tick = label if metrics.horizontalAdvance(label) + 2 <= slot else label[0]
            text(painter, center, self.plot.bottom() + 6, tick, colors["fg"], "n")
            for offset, (name, values, role) in enumerate(self.series):
                value = values[index]
                pos = y(value)
                color = QColor(colors[role])
                if self.cumulative:
                    point = QPointF(center, pos)
                    painter.setPen(pen(colors[role], 2))
                    if previous is not None:
                        painter.drawLine(previous, point)
                    painter.setBrush(color)
                    painter.drawEllipse(point, 2.5, 2.5)
                    previous = point
                    x = center
                else:
                    x = center - slot * .4 + offset * bar
                    painter.fillRect(QRectF(x, min(baseline, pos), bar, abs(pos - baseline)), color)
                    x += bar / 2
                self.add_hover(x, pos, f"{label} - {name}: {cash(value)}")


class BreakdownChart(ChartView):
    """Top-eight horizontal bar summary for the selected breakdown grouping."""

    def __init__(self) -> None:
        super().__init__(minimum_height=185)
        self.names: list[str] = []
        self.amounts: list[Decimal] = []
        self.role = "charge"
        self.setAccessibleName("Top eight breakdown groups by amount")

    def set_groups(self, rows: list[tuple[str, Decimal]], *, role: str = "charge") -> None:
        self.names = [name for name, _ in rows[:8]]
        self.amounts = [amount for _, amount in rows[:8]]
        self.role = role
        self.update()

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        if not self.names:
            self.message(painter, colors, "No records for this selection.")
            return
        metrics = painter.fontMetrics()
        left, right = min(210, width * .4), 78
        top, slot = 8, max(metrics.height() + 6, (height - 16) / len(self.names))
        largest = max([ZERO, *self.amounts])
        available = max(1, width - left - right - 12)
        for index, (name, amount) in enumerate(zip(self.names, self.amounts)):
            y = top + index * slot
            text(painter, left - 8, y + slot / 2, name[:32], colors["fg"], "e")
            length = float(amount / largest) * available if largest else 0
            painter.fillRect(QRectF(left, y + 3, length, max(slot - 6, 1)), QColor(colors[self.role]))
            text(painter, left + length + 6, y + slot / 2, cash(amount), colors["fg"], "w")
            self.add_hover(left + length, y + slot / 2, f"{name}: {cash(amount)}")
