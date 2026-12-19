"""Scrollable reconciliation cards and interactive allocation and suggestion links."""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPainterPath, QPainterPathStroker, QRegion
from PySide6.QtWidgets import QAbstractScrollArea

from finance.reconciliation_board_layout import (
    CARD_COLORS, CardKey, board_columns, card_content, card_key, layout_rows, link_state,
)

from .charts import pen, text
from .widgets import colors_for


CONFIDENCE = {"amount": "Amount match", "strong": "Payee hint + amount"}
_DASHES = {"matched": (), "partial": (3, 4), "changed": (3, 4), "amount": (7, 4), "strong": ()}
_GAPS = (104, 24, 104)
_MARGIN = 8


@dataclass
class _Link:
    bank: CardKey
    source: CardKey
    state: str
    tip: str
    path: QPainterPath = field(default_factory=QPainterPath)
    badge: QRectF = field(default_factory=QRectF)


class ReconciliationBoard(QAbstractScrollArea):
    selectionRequested = Signal(object, object)
    linkRequested = Signal()
    sourceActivated = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setAccessibleName("Reconciliation board")
        self.setMinimumHeight(260)
        self.viewport().setMouseTracking(True)
        self.bank_id: str | None = None
        self.source: CardKey | None = None
        self.cards: dict[CardKey, tuple[str, list[str]]] = {}
        self.positions: dict[CardKey, QRectF] = {}
        self.links: list[_Link] = []
        self._pressed: CardKey | _Link | None = None
        self._hover: _Link | None = None
        self._drag: QPointF | None = None
        self._hit_stroke = QPainterPathStroker()
        self._hit_stroke.setWidth(12)
        self.set_records([], [], [])

    def set_records(self, entries: list[dict], sources: list[dict], suggestions: list[dict] | None) -> None:
        self._columns = board_columns(entries, sources)
        self._rows, self._count = layout_rows(self._columns, entries)
        self.cards = {
            card_key(column, item): card_content(column, item)
            for column, (_, items) in enumerate(self._columns) for item in items
        }
        self._pressed = self._hover = self._drag = None
        self.viewport().setToolTip("")
        self._show_suggestions = suggestions is not None
        self.links = []
        by_bank = {("Bank", entry["id"]): entry for entry in entries}
        by_source = {(item["kind"], item["id"]): item for item in sources if item["kind"] != "Delivery"}
        for bank, entry in by_bank.items():
            for allocation in entry["allocations"]:
                key = (allocation["source"], allocation["source_id"])
                if key in by_source:
                    state = link_state(entry, by_source[key])
                    self.links.append(_Link(bank, key, state, f"{state.title()} | Allocated ${allocation['amount']}"))
        for suggestion in suggestions or ():
            bank = ("Bank", suggestion["bank_id"])
            key = (suggestion["source"], suggestion["source_id"])
            if bank in by_bank and key in by_source:
                confidence = suggestion["confidence"]
                tip = f"Suggestion: {CONFIDENCE[confidence]}."
                if key[0] == "Invoice":
                    tip += " The amount can include invoices paid together."
                tip += f"\n{by_bank[bank]['description']} | {key[0]} {by_source[key]['reference']}"
                self.links.append(_Link(bank, key, confidence, tip + "\nClick to review before linking."))
        self._layout_cards()

    def set_selection(self, bank_id: str | None, source: CardKey | None) -> None:
        self.bank_id, self.source = bank_id, source
        self.viewport().update()

    def reveal(self, key: CardKey) -> None:
        rect = self.positions[key].adjusted(-4, -4, 4, 4)
        for bar, start, end in (
            (self.verticalScrollBar(), rect.top() - self._header, rect.bottom() - self._header),
            (self.horizontalScrollBar(), rect.left(), rect.right()),
        ):
            if start < bar.value() or end > bar.value() + bar.pageStep():
                bar.setValue(round((start + end - bar.pageStep()) / 2))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._layout_cards()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        self._hover = None
        self.viewport().setToolTip("")
        super().scrollContentsBy(dx, dy)

    def leaveEvent(self, event) -> None:
        self._hover = None
        self.viewport().update()
        super().leaveEvent(event)

    def _layout_cards(self) -> None:
        line = self.fontMetrics().height()
        self._header = 2 * line + 22
        height = 4 * line + 12
        self._width = max(170, (self.viewport().width() - sum(_GAPS) - 2 * _MARGIN) / 4)
        self._left = [_MARGIN + index * self._width + sum(_GAPS[:index]) for index in range(4)]
        self.positions = {}
        for index, (_, items) in enumerate(self._columns):
            for item in items:
                key = card_key(index, item)
                y = self._header + _MARGIN + self._rows[key] * (height + _MARGIN)
                self.positions[key] = QRectF(self._left[index], y, self._width, height)
        occupied = QRegion()
        for link in self.links:
            self._route_link(link, occupied)
        for bar, size, page in (
            (self.horizontalScrollBar(), self._left[-1] + self._width + _MARGIN, self.viewport().width()),
            (self.verticalScrollBar(), self._count * (height + _MARGIN) + _MARGIN,
             self.viewport().height() - self._header),
        ):
            bar.setPageStep(page)
            bar.setSingleStep(line)
            bar.setRange(0, max(0, round(size) - page))
        self.viewport().update()

    def _route_link(self, link: _Link, occupied: QRegion) -> None:
        left, right = sorted((self.positions[link.bank], self.positions[link.source]), key=QRectF.left)
        start, end = QPointF(left.right(), left.center().y()), QPointF(right.left(), right.center().y())
        target = end
        # A refund or fee crosses the debit column. Never run it through an unrelated bank card.
        if link.source[0] == "Expense" and right.left() == self._left[2]:
            y = (start.y() + end.y()) / 2
            for debit in self._columns[1][1]:
                rect = self.positions[("Bank", debit["id"])]
                if rect.top() - 4 < y < rect.bottom() + 4:
                    y = rect.top() - 4 if y <= rect.center().y() else rect.bottom() + 4
                    break
            target = QPointF(self._left[1] - 4, y)
        mid = (start.x() + target.x()) / 2
        link.path = QPainterPath(start)
        link.path.cubicTo(mid, start.y(), mid, target.y(), target.x(), target.y())
        if link.state in CONFIDENCE:
            metrics = self.fontMetrics()
            badge = QRectF(0, 0, metrics.horizontalAdvance(link.state.title()) + 14, metrics.height() + 6)
            link.badge = QRectF()
            # Keep crossed suggestions distinguishable. Crowded links still have a line style and tooltip.
            for fraction in (.3, .7, .5) if start.y() != target.y() else (.5,):
                badge.moveCenter(link.path.pointAtPercent(fraction))
                bounds = badge.adjusted(-2, -2, 2, 2).toAlignedRect()
                if bounds.left() >= start.x() and bounds.right() <= target.x() and not occupied.intersects(bounds):
                    link.badge = badge
                    occupied += bounds
                    break
        if target != end:
            mid = end.x() - _GAPS[1] / 2
            link.path.lineTo(mid - 6, target.y())
            link.path.cubicTo(mid, target.y(), mid, end.y(), end.x(), end.y())

    def _offset(self) -> QPointF:
        return QPointF(self.horizontalScrollBar().value(), self.verticalScrollBar().value())

    def paintEvent(self, event) -> None:
        colors = colors_for(self)
        dark = QColor(colors["field"]).lightness() < 128
        blue = "#76b3ff" if dark else "#2165cd"
        ink = {"matched": colors["success"], "changed": colors["warning"],
               "partial": "#e6b842" if dark else "#b17a00", "amount": blue, "strong": blue}
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.viewport().rect(), QColor(colors["field"]))
        offset = self._offset()
        painter.translate(-offset)
        visible = QRectF(event.rect()).translated(offset)
        badges = []
        for link in self.links:
            if not link.path.controlPointRect().adjusted(-4, -4, 4, 4).intersects(visible):
                continue
            width = 4 if link is self._hover else 2.5
            painter.setPen(pen(ink[link.state], width, _DASHES[link.state]))
            painter.drawPath(link.path)
            if not link.badge.isEmpty():
                badges.append(link)
        for link in badges:
            strong = link.state == "strong"
            painter.setPen(pen(blue, 2 if link is self._hover else 1))
            painter.setBrush(QColor(blue if strong else colors["field"]))
            painter.drawRoundedRect(link.badge, 7, 7)
            painter.setPen(QColor(colors["field"] if strong else blue))
            painter.drawText(link.badge, Qt.AlignmentFlag.AlignCenter, link.state.title())
        for key, rect in self.positions.items():
            if rect.adjusted(-4, -4, 4, 4).intersects(visible):
                self._draw_card(painter, key, rect, colors["select_bg"])
        if self._drag is not None:
            painter.setPen(pen(colors["fg"], 2, (5, 4)))
            painter.drawLine(self._origin, self._drag)
        painter.translate(0, offset.y())
        painter.fillRect(QRectF(0, 0, self._left[-1] + self._width + _MARGIN, self._header), QColor(colors["field"]))
        labels = [("matched", "Matched"), ("partial", "Partial"), ("changed", "Changed source")]
        if self._show_suggestions:
            labels.extend([("amount", "Amount only"), ("strong", "Strong: amount + payee hint")])
        x, y = _MARGIN, self._header / 4
        for state, label in labels:
            painter.setPen(pen(ink[state], 2.5, _DASHES[state]))
            painter.drawLine(QPointF(x, y), QPointF(x + 30, y))
            x = text(painter, x + 36, y, label, colors["fg"], "w").right() + 20
        font = self.font()
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(colors["fg"]))
        metrics = painter.fontMetrics()
        for left, (heading, items) in zip(self._left, self._columns):
            heading_rect = QRectF(left, self._header / 2, self._width, self._header / 2)
            painter.fillRect(heading_rect, QColor(colors["readonly_field"]))
            count = f" ({len(items)})"
            space = int(self._width) - 14 - metrics.horizontalAdvance(count)
            title = metrics.elidedText(heading, Qt.TextElideMode.ElideRight, space)
            painter.drawText(heading_rect.adjusted(7, 0, -7, 0), Qt.AlignmentFlag.AlignVCenter, title + count)
        if not self.cards:
            text(painter, _MARGIN, self._header + 16, "No transactions or sources to show.", colors["hint"], "nw")
        painter.end()

    def _draw_card(self, painter: QPainter, key: CardKey, rect: QRectF, highlight: str) -> None:
        state, lines = self.cards[key]
        selected = key == ("Bank", self.bank_id) or key == self.source
        if selected or (self._hover and key in (self._hover.bank, self._hover.source)):
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(pen(highlight, 2.5 if selected else 1))
            painter.drawRoundedRect(rect.adjusted(-2.5, -2.5, 2.5, 2.5), 7, 7)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(CARD_COLORS[state]))
        painter.drawRoundedRect(rect, 5, 5)
        painter.setPen(QColor("#161616" if state == "partial" else "#ffffff"))
        font = painter.font()
        line_height = self.fontMetrics().height()
        area = QRectF(rect.left() + 8, rect.top() + 6, rect.width() - 16, line_height)
        for index, line in enumerate(lines):
            font.setBold(index == 1)
            painter.setFont(font)
            label = painter.fontMetrics().elidedText(
                " ".join(line.split()), Qt.TextElideMode.ElideRight, int(area.width()),
            )
            painter.drawText(area, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            area.translate(0, line_height)

    def _hit(self, position: QPointF) -> CardKey | _Link | None:
        if position.y() < self._header:
            return None
        point = position + self._offset()
        for key, rect in self.positions.items():
            if rect.contains(point):
                return key
        for link in reversed(self.links):
            if link.badge.contains(point):
                return link
        for link in reversed(self.links):
            if link.path.controlPointRect().adjusted(-6, -6, 6, 6).contains(point):
                if self._hit_stroke.createStroke(link.path).contains(point):
                    return link
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = self._hit(event.position())
            self._origin = event.position() + self._offset()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if isinstance(self._pressed, tuple) and self._pressed[0] != "Delivery":
            self._drag = event.position() + self._offset()
            self.viewport().update()
            return
        hit = self._hit(event.position())
        link = hit if isinstance(hit, _Link) else None
        if link is not self._hover:
            self._hover = link
            self.viewport().update()
        if isinstance(hit, tuple):
            tip = "\n".join(self.cards[hit][1])
            clickable = hit[0] != "Delivery"
        else:
            tip = link.tip if link else ""
            clickable = link is not None and link.state in CONFIDENCE
        self.viewport().setToolTip(tip)
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        first, last = self._pressed, self._hit(event.position())
        self._pressed = self._drag = None
        self.viewport().update()
        if isinstance(first, _Link):
            if first is last and first.state in CONFIDENCE:
                self.selectionRequested.emit(first.bank[1], first.source)
                self.linkRequested.emit()
        elif isinstance(first, tuple) and isinstance(last, tuple):
            if first == last:
                if first[0] == "Bank":
                    self.selectionRequested.emit(first[1], self.source)
                else:
                    self.selectionRequested.emit(self.bank_id, None if first[0] == "Delivery" else first)
            elif "Bank" in (first[0], last[0]):
                bank, source = (first, last) if first[0] == "Bank" else (last, first)
                if source[0] in ("Expense", "Invoice"):
                    self.selectionRequested.emit(bank[1], source)
                    self.linkRequested.emit()
        elif first is None and last is None and event.position().y() >= self._header:
            self.selectionRequested.emit(None, None)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        hit = self._hit(event.position())
        if event.button() == Qt.MouseButton.LeftButton and isinstance(hit, tuple) and hit[0] in ("Expense", "Invoice"):
            self.selectionRequested.emit(self.bank_id, hit)
            self.sourceActivated.emit()
