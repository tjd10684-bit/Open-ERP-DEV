"""Production hand counts shared by Quality Builder and the Shop Board."""

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QGroupBox, QLabel, QLineEdit, QWidget,
)

from erp_api.client import ApiClient, RemoteProductionLookups
from inspection_front_end.modules.excel_storage import Batch, InspectionWorkbook
from inspection_front_end.traveler_jobs import ordered_quantity
from job_traveler.stock_check import stock_status
from qms_common.inspection_documents import ProductionCounts

from . import job_store
from .editing import ValidatedDialog, button
from .requests import RequestOwner
from .widgets import ElidedLabel, hint, set_style_property


def count_text(value: int | None) -> str:
    return "" if value is None else str(value)


class CountDialog(ValidatedDialog):
    def __init__(
        self, parent: QWidget, job: str, counts: ProductionCounts, *, finish: bool, board: bool = False,
    ) -> None:
        super().__init__(parent, "Finish Count" if finish else "Parts Cut", min_width=360)
        self.initial = counts
        self.finish = finish
        form = QFormLayout(self)
        title = QLabel(job)
        title.setTextFormat(Qt.TextFormat.PlainText)
        form.addRow(title)
        self.cut = QLineEdit(count_text(counts.parts_cut))
        form.addRow("Parts cut for this order:", self.cut)
        if finish:
            self.finished = QLineEdit(count_text(counts.finished_pieces))
            form.addRow("Finished pieces total:", self.finished)
            form.addRow(hint("Count all good pieces after inspection, not just the sample."))
            if counts.parts_cut is not None:
                self.finished.setFocus()
                self.finished.selectAll()
            else:
                self.cut.setPlaceholderText("Optional if unknown")
        else:
            self.cut.selectAll()
            if counts.finished_pieces is not None:
                form.addRow("Finished pieces total:", QLabel(str(counts.finished_pieces)))
        form.addRow(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        if board:
            self.skip = buttons.addButton("Skip", QDialogButtonBox.ButtonRole.ActionRole)
            self.skip.clicked.connect(lambda: QDialog.accept(self))
            form.addRow(hint("Skip finishes the operation without saving counts. Cancel keeps the card here."))
        form.addRow(buttons)

    def value(self) -> ProductionCounts:
        counts = ProductionCounts.parse(
            self.cut.text(), self.finished.text() if self.finish else self.initial.finished_pieces,
        )
        if counts.parts_cut is None and (not self.finish or self.initial.parts_cut is not None):
            raise ValueError("Enter how many pieces were cut.")
        if self.finish and counts.finished_pieces is None:
            raise ValueError("Enter the finished count, including zero if none were good.")
        return counts


class StockAndScrap(RequestOwner, QGroupBox):
    """Keep the workbook counts visible even when live workspace reads are unavailable."""

    def __init__(self, client: ApiClient | None, edit: Callable[[bool], None]) -> None:
        super().__init__("Stock and Scrap")
        self.client = client
        self.path: str | None = None  # the job's path in the document folder, which names it on the server
        self.batch: Batch | None = None
        self.ordered: int | None = None
        self.customer = ""
        self.line_id = ""
        self._generation = 0
        grid = QGridLayout(self)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(1, 1)
        self.cut_button = button("Set Cut Count...", lambda: edit(False))
        self.finish_button = button("Finish Count...", lambda: edit(True))
        self.stock_date = ElidedLabel()
        self.order = ElidedLabel()
        self.parts_cut, self.finished_pieces = QLabel(), QLabel()
        self.stock, self.change, self.scrap = QLabel(), QLabel(), QLabel()
        for row, (label, value, action) in enumerate((
            ("Parts cut for this order", self.parts_cut, self.cut_button),
            ("Finished pieces total", self.finished_pieces, self.finish_button),
            ("Crystal Ball stock", self.stock, self.stock_date),
            ("Expected stock change", self.change, self.order),
            ("Estimated scrap", self.scrap, None),
        )):
            grid.addWidget(QLabel(f"{label}:"), row, 0)
            value.setAccessibleName(label)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(value, row, 1, 1, 1 if action else 2)
            if action:
                grid.addWidget(action, row, 2)
        self.change.setToolTip("Finished pieces minus ordered quantity. Does not change Crystal Ball stock.")
        self.scrap.setToolTip("Parts cut minus finished pieces, as a percentage of parts cut.")

    @property
    def counts(self) -> ProductionCounts:
        return self.batch.counts if self.batch else ProductionCounts()

    def set_job(self, path: str | None, workbook: InspectionWorkbook | None, line_id: str = "") -> None:
        self._generation += 1
        self.path = path
        self.batch = workbook.batch if workbook else None
        self.customer = workbook.plan.customer if workbook else ""
        self.line_id = line_id
        self.stock_date.setText("")
        self.order.setText("")
        self.stock.setToolTip("")
        self.order.setToolTip("")
        self.stock.setText("Unavailable" if workbook else "")
        self._show_counts(None)
        if workbook and self.client is not None:
            self.refresh()

    def update_counts(self, counts: ProductionCounts) -> None:
        if self.batch is None:
            raise RuntimeError("Open an inspection job before updating production counts.")
        self.batch.parts_cut, self.batch.finished_pieces = counts
        self._show_counts(self.ordered)
        self.refresh()

    def _show_counts(self, ordered: int | None) -> None:
        self.ordered = ordered
        counts = self.counts
        self.parts_cut.setText(count_text(counts.parts_cut))
        self.finished_pieces.setText(count_text(counts.finished_pieces))
        change = counts.stock_change(ordered)
        self.change.setText(f"{change:+,}" if change else count_text(change))
        tone = "" if not change else "positive" if change > 0 else "negative"
        set_style_property(self.change, "stockChange", tone)
        text = count_text(counts.scrap)
        if (percent := counts.scrap_percent) is not None:
            rate = f"{percent:.2f}".rstrip("0").rstrip(".")
            text += f" ({rate}%)"
        self.scrap.setText(text)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.path:
            self.refresh(reload_counts=True)

    def refresh(self, *, reload_counts: bool = False) -> None:
        client, path, batch, customer = self.client, self.path, self.batch, self.customer
        if client is None or path is None or batch is None:
            return
        self._generation += 1
        generation = self._generation
        previous_link = self.line_id
        self.stock.setText("Checking...")

        def read():
            counts, link = batch.counts, previous_link
            if reload_counts:
                # A Saw or Inspection move may have saved counts while Job Info was hidden.
                job = job_store.read(client, path)
                current = job.workbook.batch
                if (current.batch_id, current.po_number, current.part_number, current.revision,
                        job.workbook.plan.customer) != (
                    batch.batch_id, batch.po_number, batch.part_number, batch.revision, customer,
                ):
                    raise ValueError("The inspection job changed. Reload the workbook.")
                counts = current.counts
                if previous_link and previous_link != job.line_id:
                    raise ValueError("The inspection link changed. Reload the workbook.")
                link = job.line_id
            ordered, order_error = None, ""
            try:
                ordered = ordered_quantity(RemoteProductionLookups(client), link, customer, batch)
            except (RuntimeError, ValueError, OSError) as error:
                order_error = str(error)
            stock, stock_error = None, ""
            try:
                stock = stock_status(
                    client.crystal_ball_stock_counts(), customer, batch.part_number, batch.revision, ordered or 0,
                )
            except (RuntimeError, ValueError, OSError) as error:
                stock_error = str(error)
            return counts, link, ordered, order_error, stock, stock_error

        def show(result) -> None:
            if generation != self._generation:
                return
            counts, self.line_id, ordered, order_error, stock, stock_error = result
            batch.parts_cut, batch.finished_pieces = counts
            self._show_counts(ordered)
            self.order.setText(f"{ordered:,} ordered" if ordered is not None else (
                "Order unavailable" if order_error else "No order link"
            ))
            self.order.setToolTip(order_error)
            self.stock.setText("Unavailable" if stock is None else (
                "Not counted" if stock.stock is None else f"{stock.stock:,}"
            ))
            self.stock_date.setText(stock.checked if stock else "")
            self.stock.setToolTip(stock_error or (f"Last counted: {stock.checked}" if stock and stock.checked else ""))

        def failed(error: Exception) -> None:
            if generation == self._generation:
                self._show_counts(None)
                self.stock.setText("Unavailable")
                self.stock.setToolTip(str(error))
                self.stock_date.setText("")
                self.order.setText("Reload job")
                self.order.setToolTip(str(error))

        self.launch(read, show, failed, queue=True)
