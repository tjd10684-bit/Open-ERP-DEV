"""Read-only workspace quote history and quantity-separated unit price trends."""

from PySide6.QtCore import QPointF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSplitter, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from qms_common.inflation import CPI_SOURCE, refresh_cpi
from quote_builder.history import PricePoint, price_series

from .charts import ChartView, pen, text
from .editing import button, run_editor_request
from .requests import Request, api_context
from .toggle_switch import ToggleSwitch
from .widgets import SortItem, hint, tree


COLUMNS = (
    ("quoted_on", "Date", 102), ("quote_number", "Quote #", 125), ("customer", "Customer", 165),
    ("revision", "Rev", 90), ("quantity", "Qty", 72), ("price_each", "Unit price", 105),
    ("extended_price", "Line total", 115), ("source", "Source", 120), ("notes", "Notes", 240),
    ("source_sheet", "Sheet", 105), ("source_row", "Row", 65), ("source_file", "Source file", 280),
)


class PriceChart(ChartView):
    def __init__(self) -> None:
        super().__init__()
        self.series: dict[tuple[str, str, int], list[PricePoint]] = {}
        self.base_year: int | None = None

    def draw(self, painter: QPainter, colors: dict[str, str], width: int, height: int) -> None:
        points = [point for group in self.series.values() for point in group]
        if not points:
            self.message(painter, colors, "No price points for these filters.")
            return
        first, last = min(p.day for p in points), max(p.day for p in points)
        low, high = min(p.value for p in points), max(p.value for p in points)
        pad = max((high - low) * .1, high * .02, .01)
        low, high = max(0, low - pad), high + pad
        left, right, top, bottom = min(100, width / 4), width - 20, 36, height - 30
        for step in range(5):
            y = bottom - (bottom - top) * step / 4
            painter.setPen(pen(colors["border"]))
            painter.drawLine(QPointF(left, y), QPointF(right, y))
            text(painter, left - 6, y, f"${low + (high - low) * step / 4:,.2f}", colors["fg"], "e")
        if first == last:
            text(painter, (left + right) / 2, height - 13, first.isoformat(), colors["fg"])
        else:
            text(painter, left, height - 13, first.isoformat(), colors["fg"], "w")
            text(painter, right, height - 13, last.isoformat(), colors["fg"], "e")
        roles = ("charge", "historical", "success", "purchase_stock", "warning")
        quantities = sorted({key[2] for key in self.series})
        inks = {qty: colors[roles[i % len(roles)]] for i, qty in enumerate(quantities)}
        limit = max(1, int((right - left) / 105) - 1)
        for i, qty in enumerate(quantities[:limit]):
            text(painter, left + i * 105, 14, f"Qty {qty}", inks[qty], "w")
        if len(quantities) > limit:
            text(painter, right, 14, f"+{len(quantities) - limit} more", colors["fg"], "e")
        for (_, _, quantity), group in self.series.items():
            color = inks[quantity]
            previous = None
            for point in group:
                row = point.row
                x = (left + right) / 2 if first == last else (
                    left + (right - left) * (point.day - first).days / (last - first).days
                )
                pos = QPointF(x, bottom - (bottom - top) * (point.value - low) / (high - low))
                if previous:
                    start, unadjusted = previous
                    painter.setPen(pen(color, 2, (2, 4) if point.unadjusted or unadjusted else ()))
                    painter.drawLine(start, pos)
                previous = pos, point.unadjusted
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(color))
                painter.drawEllipse(pos, 4, 4)
                tip = (
                    f"{point.day} | {row['customer']} | Rev {row['revision'] or '(unknown)'} | Qty {row['quantity']}\n"
                    f"{row['source']} | Quote {row['quote_number']} | Nominal ${point.nominal:,.2f}"
                )
                if row["source_row"]:
                    tip += f"\n{row['source_sheet']} row {row['source_row']}"
                if self.base_year:
                    tip += "\nUnadjusted (current year)" if point.unadjusted else (
                        f"\nCPI-adjusted ({self.base_year}): ${point.value:,.2f}"
                    )
                self.add_hover(pos.x(), pos.y(), tip)


class QuoteHistoryDialog(QDialog):
    def __init__(self, parent: QWidget, client: ApiClient, number: str) -> None:
        super().__init__(parent)
        self.client = client
        self.request: Request | None = None
        self.loaded_number = ""
        self.records: list[tuple[SortItem, dict[str, object]]] = []
        self.series: dict[tuple[str, str, int], list[PricePoint]] = {}
        self.setWindowTitle("Quote History (Read Only)")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(960, 550)
        layout = QVBoxLayout(self)
        lookup = QHBoxLayout()
        self.number = QLineEdit(number)
        self.number.returnPressed.connect(self.load)
        lookup.addWidget(QLabel("Part #"))
        lookup.addWidget(self.number, 1)
        lookup.addWidget(button("Load / Refresh", self.load))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search results")
        self.search.textChanged.connect(self.filter_rows)
        lookup.addWidget(self.search, 1)
        layout.addLayout(lookup)
        filters = QHBoxLayout()
        self.filters = {}
        for key, label in (("customer", "Customer"), ("revision", "Revision"), ("quantity", "Quantity")):
            combo = QComboBox()
            combo.setAccessibleName(label)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.currentIndexChanged.connect(self.filter_rows)
            self.filters[key] = combo
            filters.addWidget(QLabel(label))
            filters.addWidget(combo, 1)
        layout.addLayout(filters)
        panes = QSplitter(Qt.Orientation.Vertical)
        self.table = tree(COLUMNS)
        self.table.headerItem().setToolTip(0, "Open ERP uses the quote's creation date, not the requested date.")
        self.table.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        panes.addWidget(self.table)
        self.chart = PriceChart()
        panes.addWidget(self.chart)
        layout.addWidget(panes, 1)
        self.status = hint()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        self.adjusted = ToggleSwitch("CPI-adjusted chart")
        self.adjusted.setToolTip(f"{CPI_SOURCE}. Adjusts purchasing power, not manufacturing costs.")
        self.adjusted.setEnabled(False)
        self.adjusted.toggled.connect(self.load)
        footer.addWidget(self.adjusted)
        footer.addWidget(hint("Lines connect only matching customers, revisions and quantities. Hover for prices."), 1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        layout.addLayout(footer)
        if number:
            self.load()
        else:
            self.status.setText("Enter a part number to load its history.")

    def load(self) -> None:
        number = self.number.text().strip()
        if not number:
            self.status.setText("Enter a part number to load its history.")
            self.number.setFocus()
            return
        adjusted = self.adjusted.isChecked()

        def read():
            with api_context(self.client):
                rows = self.client.quote_history(number)
                if adjusted and not refresh_cpi(force=True):
                    raise ValueError("Could not load CPI data for this workspace.")
                return rows, price_series(rows, adjusted=adjusted)

        def loaded(result):
            rows, (self.series, excluded, self.chart.base_year) = result
            same_part = self.loaded_number.casefold() == number.casefold()
            if not same_part:
                with QSignalBlocker(self.search):
                    self.search.clear()
            self.loaded_number = number
            self.adjusted.setEnabled(True)
            self.status.setToolTip("\n".join(excluded))
            for key, combo in self.filters.items():
                previous = combo.currentData() if same_part else None
                values = {row[key] for row in rows}
                with QSignalBlocker(combo):
                    combo.clear()
                    combo.addItem("All")
                    for value in sorted(values):
                        combo.addItem(str(value) or "(unknown)", value)
                    combo.setCurrentIndex(max(0, combo.findData(previous)))
            self.records.clear()
            self.table.clear()
            columns = [key for key, _, _ in COLUMNS]
            self.table.setSortingEnabled(False)
            for row in rows:
                values = {key: str(row[key]) if row[key] is not None else "" for key in columns}
                values["revision"] = values["revision"] or "(unknown)"
                for key in ("price_each", "extended_price"):
                    values[key] = f"${float(values[key]):,.2f}"
                self.records.append((SortItem(self.table, columns, values, row), row))
            self.table.setSortingEnabled(True)
            self.filter_rows()

        def failed(error: Exception) -> None:
            with QSignalBlocker(self.adjusted):
                self.adjusted.setChecked(self.chart.base_year is not None)
            previous = f" Still showing {self.loaded_number}." if self.loaded_number else ""
            self.status.setText(f"Could not load {number}: {error}{previous}")

        if self.request:
            if self.request.running:
                return
            self.request.deleteLater()
        self.status.setText("Loading quote history...")
        self.request = run_editor_request(self, read, loaded, failed)

    def filter_rows(self) -> None:
        if not self.loaded_number:
            return
        query = self.search.text().strip().casefold()
        filters = {key: box.currentData() for key, box in self.filters.items() if box.currentIndex() > 0}
        shown = set()
        for item, row in self.records:
            match = all(row[key] == value for key, value in filters.items())
            if query:
                match = match and any(query in item.text(i).casefold() for i in range(len(COLUMNS)))
            item.setHidden(not match)
            if match:
                shown.add(row["id"])
        self.chart.series = {}
        for key, group in self.series.items():
            visible = [point for point in group if point.row["id"] in shown]
            if visible:
                self.chart.series[key] = visible
        self.chart.update()
        plotted = sum(map(len, self.chart.series.values()))
        basis = f"{self.chart.base_year} dollars" if self.chart.base_year else "Nominal dollars"
        if any(p.unadjusted for group in self.chart.series.values() for p in group):
            basis += "; current year unadjusted (dotted)"
        note = f" {len(shown) - plotted} excluded from the chart only." if plotted < len(shown) else ""
        self.status.setText(f"{self.loaded_number}: {len(shown)} lines | Unit price in {basis}.{note}")

    def reject(self) -> None:
        if not self.request or not self.request.running:
            super().reject()
