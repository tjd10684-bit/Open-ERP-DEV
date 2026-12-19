"""PO-driven traveler review and version-checked saves through the Job Builder API."""

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCompleter, QDialog, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QPushButton, QScrollArea, QSizePolicy, QTableWidgetItem, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QInputDialog, QMessageBox, QWidget,
)

from erp_api.client import ApiClient, RemoteCrystalBallStore, RemoteJobReviewStore
from job_traveler.job_model import JobTraveler, JobTree
from job_traveler.po_review import LineReview, OrderReview, ReviewStore, expected_header
from job_traveler.stock_check import stock_status
from po_builder.po_model import PurchaseOrder
from qms_common.part_stock import StockCounts

from .requests import Request, api_context
from .widgets import RecordPicker, table

UNAVAILABLE = ("Create Traveler", "Generate PDF", "Component PDF...", "Traveler Packet...", "Update Stock...")


@dataclass
class OrderSnapshot:
    """A PO's review, the shelf counts and the review of the line to show, read in one request."""

    review: OrderReview
    stock: StockCounts | None
    line_id: str = ""
    line: LineReview | None = None
    line_error: str = ""


def read_order(
    store: ReviewStore, stock_store, po_id: str, line_id: str = "", traveler_id: str | None = None,
) -> OrderSnapshot:
    review = store.review_order(po_id)
    lines = review.order.line_items
    if line_id and all(line.entity_id != line_id for line in lines):
        raise ValueError("The requested PO line no longer exists. Choose another line.")
    try:
        stock = stock_store.stock_counts()
    except (OSError, RuntimeError, ValueError):
        stock = None
    snapshot = OrderSnapshot(review, stock, line_id or (lines[0].entity_id if lines else ""))
    if snapshot.line_id:
        # A line that cannot be reviewed still leaves the PO's lines browsable, as in Tk.
        try:
            snapshot.line = store.review_line(po_id, snapshot.line_id, traveler_id)
        except (OSError, RuntimeError, ValueError) as error:
            snapshot.line_error = str(error)
    return snapshot


def quantity_text(value: float) -> str:
    return f"{value:g}"


class JobBuilderPage(QScrollArea):
    changed = Signal()

    def __init__(self, client: ApiClient | None = None, *, stock_allowed: bool = False,
                 initial_line: tuple[str, str] | None = None) -> None:
        super().__init__()
        self.client = client
        self.stock_allowed = stock_allowed
        self.inspection_open = lambda: False
        self.store = RemoteJobReviewStore(client) if client is not None else None
        self.stock_store = RemoteCrystalBallStore(client) if client is not None else None
        self.request: Request | None = None
        self.picker: RecordPicker | None = None
        self.order: PurchaseOrder | None = None
        self.line_id = ""
        self.line_review: LineReview | None = None
        self.traveler = JobTraveler()
        self.job_tree: JobTree | None = None
        self.stock_counts: StockCounts | None = None
        self.summaries: dict[str, str] = {}
        self.actions: dict[str, QPushButton] = {}
        self._filling_lines = False
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("Find PO"))
        self.find_po = QLineEdit()
        self.find_po.setAccessibleName("Find PO")
        self.find_po.setPlaceholderText("PO number or customer")
        self.find_po.setFixedWidth(240)
        self.find_po.setEnabled(False)
        self.completer = QCompleter([], self)
        self.completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.completer.activated.connect(self._found_po)
        self.find_po.setCompleter(self.completer)
        toolbar.addWidget(self.find_po)
        self.choose_button = QPushButton("Choose PO...")
        self.choose_button.clicked.connect(self.choose_po)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.choose_button)
        toolbar.addWidget(self.refresh_button)
        toolbar.addStretch()
        layout.addLayout(toolbar)
        self.file_label = self.hint("Select a PO to review its lines.")
        layout.addWidget(self.file_label)

        self.notice = self.hint(
            "Review the selected PO line, then create or update its traveler."
            if client is not None else "No workspace connected. Job Builder layout only."
        )
        layout.addWidget(self.notice)

        lines_group = QGroupBox("PO Lines - select a line to review")
        lines_layout = QVBoxLayout(lines_group)
        lines_layout.setContentsMargins(12, 18, 12, 12)
        self.po_lines = table(["Part #", "Revision", "Qty", "Due Date", "Stock", "Traveler"])
        self.po_lines.setFixedHeight(150)
        self.po_lines.itemSelectionChanged.connect(self._line_selected)
        self.po_lines.cellDoubleClicked.connect(lambda _row, _column: self._retry_line())
        lines_layout.addWidget(self.po_lines)
        layout.addWidget(lines_group)

        header = QGroupBox("Job Info - from selected PO line (read-only)")
        grid = QGridLayout(header)
        grid.setContentsMargins(12, 18, 12, 12)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.fields: dict[str, QLineEdit] = {}
        for index, (key, label) in enumerate((
            ("po_number", "PO #"), ("customer", "Customer"), ("part_number", "Part #"),
            ("revision", "Revision"), ("quantity", "Quantity"), ("due_date", "Due Date"),
        )):
            row, column = divmod(index, 2)
            self.fields[key] = self.field(label)
            grid.addWidget(QLabel(label), row, column * 2)
            grid.addWidget(self.fields[key], row, column * 2 + 1)
        self.part_build_label = self.hint("")
        grid.addWidget(self.part_build_label, 3, 0, 1, 4)
        self.stock_label = QLabel("")
        self.stock_label.setWordWrap(True)
        grid.addWidget(self.stock_label, 4, 0, 1, 3)
        grid.addWidget(self.unavailable_button("Update Stock..."), 4, 3, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(header)

        self.review_status = self.hint("Select a PO line.")
        layout.addWidget(self.review_status)

        self.component_group = QGroupBox("Assembly Components")
        components_layout = QVBoxLayout(self.component_group)
        components_layout.setContentsMargins(12, 18, 12, 12)
        self.components = QTreeWidget()
        self.components.setHeaderLabels(["Type", "Part / Requirement", "Rev", "Required Qty", "Due Date", "Readiness"])
        self.components.setFixedHeight(150)
        self.components.header().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        components_layout.addWidget(self.components)
        self.components.itemDoubleClicked.connect(self.edit_component)
        self.component_readiness = self.hint("")
        components_layout.addWidget(self.component_readiness)
        self.component_group.hide()
        layout.addWidget(self.component_group)

        actions = QGridLayout()
        for index, name in enumerate(UNAVAILABLE[:-1]):
            actions.addWidget(self.unavailable_button(name), index // 2, index % 2)
        self.actions["Create Traveler"].clicked.connect(lambda: self.save_traveler())
        self.actions["Update Stock..."].clicked.connect(self.update_stock)
        self.relink = QPushButton("Relink Part Build...")
        self.relink.clicked.connect(self.relink_build)
        self.relink.hide()
        actions.addWidget(self.relink, 2, 0)
        actions.setColumnStretch(2, 1)
        layout.addLayout(actions)

        steps_group = QGroupBox("Operation Review")
        steps_layout = QVBoxLayout(steps_group)
        steps_layout.setContentsMargins(12, 18, 12, 12)
        self.steps = table(["Step", "Op Type", "Description", "Value Add"])
        self.steps.setMinimumHeight(180)
        steps_header = self.steps.horizontalHeader()
        for column in (0, 1, 3):
            steps_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        steps_layout.addWidget(self.steps)
        layout.addWidget(steps_group, 1)
        self.setWidget(body)
        self._set_busy(False)

        if client is not None:
            self.load_initial_order(initial_line)

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Job Builder", self)
        menu.addAction("(No additional settings yet)").setEnabled(False)
        return menu

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def load_initial_order(self, target: tuple[str, str] | None) -> None:
        if self.store is None or self.busy:
            return
        store, stock_store = self.store, self.stock_store

        def read() -> tuple[list[dict[str, str]], OrderSnapshot | None]:
            summaries = store.production_order_summaries()
            po_id, line_id = target or (store.newest_order_id(), "")
            return summaries, read_order(store, stock_store, po_id, line_id) if po_id else None

        self._start("Loading purchase orders...", read, self._initial_order_loaded)

    def _initial_order_loaded(self, result: tuple[list[dict[str, str]], OrderSnapshot | None]) -> None:
        summaries, snapshot = result
        self._set_summaries(summaries)
        self._set_busy(False)
        if snapshot is None:
            self.set_status("No open purchase orders. Choose a PO when one is saved.", "hint")
        else:
            self.show_order(snapshot)

    def choose_po(self) -> None:
        if self.store is None or self.busy:
            return
        self._start("Loading open purchase orders...", self.store.production_order_summaries, self._show_picker)

    def _show_picker(self, summaries: list[dict[str, str]]) -> None:
        self._set_summaries(summaries)
        self._set_busy(False)
        self.set_status("Choose a PO to review its lines.", "hint")
        self.picker = RecordPicker(self, summaries, title="Choose PO for Traveler Review", columns=(
            ("PO / Release", "display_number"), ("Customer", "customer"), ("Received", "date_received"),
            ("Type", "order_type"),
        ))
        if self.picker.exec() == QDialog.DialogCode.Accepted and self.picker.selected_id is not None:
            self.load_order(self.picker.selected_id)

    def refresh(self) -> None:
        if self.order is None:
            self.choose_po()
        else:
            traveler_id = self.traveler.entity_id if self.line_review is not None and self.line_review.job else None
            self.load_order(self.order.entity_id, self.line_id, traveler_id)

    def load_order(self, po_id: str, line_id: str = "", traveler_id: str | None = None) -> None:
        if self.store is None or self.busy:
            return
        store, stock_store = self.store, self.stock_store
        self._start(
            "Loading purchase order...", lambda: read_order(store, stock_store, po_id, line_id, traveler_id),
            self._order_loaded,
        )

    def _order_loaded(self, snapshot: OrderSnapshot) -> None:
        self._set_busy(False)
        self.show_order(snapshot)

    def show_order(self, snapshot: OrderSnapshot) -> None:
        review = snapshot.review
        order = review.order
        self.order = order
        self.stock_counts = snapshot.stock
        self.find_po.setText(order.display_number)
        self._filling_lines = True
        try:
            self.po_lines.clearSelection()
            self.po_lines.setRowCount(len(order.line_items))
            for row, line in enumerate(order.line_items):
                status = self._stock(order.customer, line.part_number, line.revision, line.quantity)
                traveler = (
                    "OUT OF SYNC" if line.entity_id in review.out_of_sync
                    else "Saved traveler" if line.entity_id in review.covered_lines else "Not created"
                )
                values = (
                    line.part_number, line.revision, str(line.quantity), line.due_date,
                    status.column_text if status else "-", traveler,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, line.entity_id)
                    self.po_lines.setItem(row, column, item)
                if line.entity_id == snapshot.line_id:
                    self.po_lines.selectRow(row)
        finally:
            self._filling_lines = False
        self.clear_review()
        self.line_id = snapshot.line_id
        if snapshot.line is not None:
            self.show_line(snapshot.line, snapshot.line_id)
        elif snapshot.line_error:
            self._show_header(snapshot.line_id)
            self.set_status(snapshot.line_error, "warning")
        else:
            self.set_status("This PO has no lines.", "hint")

    def review_line(self, line_id: str, traveler_id: str | None = None, reviewed_version: str | None = None) -> None:
        if self.store is None or self.order is None or self.busy:
            return
        store, po_id = self.store, self.order.entity_id
        self.clear_review()
        self.line_id = line_id
        self._show_header(line_id)
        self._start(
            "Reviewing PO line...",
            lambda: store.review_line(po_id, line_id, traveler_id, reviewed_version=reviewed_version),
            lambda review: self._line_loaded(review, line_id),
        )

    def _line_loaded(self, review: LineReview, line_id: str) -> None:
        self._set_busy(False)
        if line_id == self.line_id:
            self.show_line(review, line_id)

    def show_line(self, review: LineReview, line_id: str) -> None:
        self.order = review.order
        self.line_id = line_id
        self._show_header(line_id)
        if review.job is None and len(review.choices) > 1:
            self._choose_traveler(review, line_id)
            return
        self.line_review = review
        if review.choices:
            if review.job is None or review.traveler is None:
                self.set_status("The saved job/traveler is no longer available.", "warning")
                return
            self.traveler = review.traveler
            self.actions["Create Traveler"].setText("Update Traveler")
            self.file_label.setText(f"Saved traveler [{review.traveler.entity_id[:8]}]")
            self.part_build_label.setText("Showing saved operation instructions.")
            if review.changes:
                self.set_status(
                    "OUT OF SYNC: " + ", ".join(review.changes)
                    + ". Update the traveler before printing.", "warning",
                )
            else:
                self.set_status("Saved traveler matches the PO.", "hint")
        elif review.tree is None:
            self._show_relink(review)
            return
        else:
            self.traveler = review.tree.traveler
            self.file_label.setText("Preview only - traveler not created")
            self.part_build_label.setText("Preview from the linked part build; browsing does not save it.")
            self.set_status("Review the preview, then choose Create Traveler.", "hint")
        if review.build is None:
            self._show_relink(review)
        self.job_tree = review.tree
        self._show_steps()
        self._show_components()
        self._set_busy(False)

    def save_traveler(self, *, due_dates=None, received=None) -> None:
        review = self.line_review
        if not review or not review.tree or not self.store or self.busy:
            return
        traveler_id = review.traveler.entity_id if review.traveler else None
        po_id, line_id = review.order.entity_id, self.line_id
        if traveler_id:
            changes = ", ".join(review.changes) or "Rebuild the saved traveler from the reviewed PO and part build."
            if QMessageBox.question(
                self, "Update Traveler", f"{changes}\n\nSave this update to the traveler and its components?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        sync_inspection = not self.inspection_open()

        def write():
            job, traveler = self.store.save_reviewed(
                po_id, line_id, traveler_id, reviewed_version=review.version,
                due_date_overrides=due_dates, received_overrides=received,
            )
            if not sync_inspection:
                return traveler.entity_id, "Inspection open. Close the job and Update Traveler to sync inspection."
            from master_front_end import module_registry

            try:
                with api_context(self.client):
                    module_registry.set_api_client(self.client)
                    _, note = module_registry._sync_traveler_inspection(job, traveler)
            except (RuntimeError, ValueError, OSError) as error:
                note = f"Inspection not synced: {error}"
            return traveler.entity_id, note

        def saved(result):
            key, note = result
            self.notice.setText(f"Traveler saved. {note}")
            self.changed.emit()
            self.load_order(po_id, line_id, key)

        self._start("Saving reviewed traveler...", write, saved)

    def edit_component(self, item, _column: int) -> None:
        if self.busy:
            return
        kind, path = item.data(0, Qt.ItemDataRole.UserRole)
        if kind == "Purchased":
            value = item.text(5) != "Received"
            label = "Received" if value else "Needed"
            if QMessageBox.question(self, "Purchased Component", f"Mark {item.text(1)} {label} and save traveler?") == (
                QMessageBox.StandardButton.Yes
            ):
                self.save_traveler(received={tuple(path): value})
        else:
            value, ok = QInputDialog.getText(self, "Component Due Date", "Save traveler with due date (YYYY-MM-DD)",
                                             text=item.text(4))
            if ok:
                self.save_traveler(due_dates={tuple(path): value.strip()})

    def relink_build(self) -> None:
        review = self.line_review
        if self.busy or not review or not review.relink_candidates:
            return
        picker = RecordPicker(self, review.relink_candidates, title="Relink Part Build", action="Save Link")
        if picker.exec() and picker.selected_id:
            key, po_id, line_id = picker.selected_id, review.order.entity_id, self.line_id
            self._start("Saving build link...",
                        lambda: self.store.relink_build(po_id, line_id, key, reviewed_version=review.version),
                        lambda _: self.load_order(po_id, line_id))

    def update_stock(self) -> None:
        if not self.stock_allowed or self.busy or not self.line_review:
            return
        customer, part, revision = (self.fields[key].text() for key in ("customer", "part_number", "revision"))
        value, ok = QInputDialog.getInt(self, "Update Stock", f"New shelf count for {part} Rev {revision}", 0, 0)
        if ok:
            self._start("Saving stock...", lambda: self.stock_store.set_stock(customer, part, revision, value),
                        lambda _: self.refresh())

    def clear_review(self) -> None:
        self.line_id = ""
        self.line_review = None
        self.traveler = JobTraveler()
        self.job_tree = None
        self.actions["Create Traveler"].setText("Create Traveler")
        self.actions["Create Traveler"].setEnabled(False)
        self.actions["Update Stock..."].setEnabled(False)
        self.relink.hide()
        for field in self.fields.values():
            field.clear()
        self.part_build_label.clear()
        self.file_label.setText("No traveler selected.")
        self._show_stock()
        self._show_steps()
        self._show_components()

    def failed(self, error: Exception) -> None:
        self._set_busy(False)
        self.set_status(f"Job Builder: {error}", "warning")

    def set_status(self, text: str, role: str) -> None:
        self.review_status.setText(text)
        self._restyle(self.review_status, "objectName", role)

    def _start(self, message: str, action, finished) -> None:
        self.set_status(message, "hint")
        self._set_busy(True)
        self.request = Request(self, action, finished, self.failed)

    def _set_busy(self, busy: bool) -> None:
        connected = self.store is not None
        for widget in (self.find_po, self.choose_button, self.refresh_button, self.po_lines):
            widget.setEnabled(connected and not busy)
        ready = connected and not busy and self.line_review is not None
        self.actions["Create Traveler"].setEnabled(bool(ready and self.line_review.tree))
        self.actions["Update Stock..."].setEnabled(ready and self.stock_allowed)
        self.relink.setEnabled(ready)
        for name in ("Create Traveler", "Update Stock..."):
            self.actions[name].setToolTip("")

    def _set_summaries(self, summaries: list[dict[str, str]]) -> None:
        self.summaries = {
            " | ".join(str(summary.get(key, "")) for key in ("display_number", "customer", "date_received", "order_type")):
            str(summary["id"])
            for summary in summaries
        }
        self.completer.model().setStringList(list(self.summaries))

    def _found_po(self, text: str) -> None:
        po_id = self.summaries.get(text)
        if po_id is not None:
            self.find_po.setText(text.split(" | ", 1)[0])
            self.load_order(po_id)

    def _line_selected(self) -> None:
        if self._filling_lines:
            return
        line_id = self._selected_line_id()
        if line_id and line_id != self.line_id:
            self.review_line(line_id)

    def _retry_line(self) -> None:
        line_id = self._selected_line_id()
        if line_id and self.line_review is None:
            self.review_line(line_id)

    def _selected_line_id(self) -> str:
        rows = self.po_lines.selectionModel().selectedRows()
        return self.po_lines.item(rows[0].row(), 0).data(Qt.ItemDataRole.UserRole) if rows else ""

    def _choose_traveler(self, review: LineReview, line_id: str) -> None:
        self.set_status(
            "Older duplicate travelers exist for this PO line. Choose one; no copies will be deleted.", "hint",
        )
        self.picker = RecordPicker(
            self, [{key: str(choice.get(key, "")) for key in ("id", "quantity", "due_date", "updated_at")}
                   for choice in review.choices],
            title="Choose Saved Traveler",
            columns=(("Traveler ID", "id"), ("Qty", "quantity"), ("Due Date", "due_date"), ("Last Saved", "updated_at")),
        )
        if self.picker.exec() == QDialog.DialogCode.Accepted and self.picker.selected_id is not None:
            self.review_line(line_id, self.picker.selected_id, review.version)
        else:
            self.set_status("Double-click the line or Refresh to choose a saved traveler.", "hint")

    def _show_relink(self, review: LineReview) -> None:
        if review.relink_candidates:
            builds = ", ".join(f"{build['part_number']} (Rev {build['revision']})" for build in review.relink_candidates)
            text = f"Select Relink Part Build to repair this PO line. Matching builds: {builds}."
            self.relink.show()
            self._set_busy(False)
        else:
            text = "This PO line has no available matching part build. Link a saved build in PO Builder first."
        self.set_status(text, "warning")

    def _show_header(self, line_id: str) -> None:
        order = self.order
        line = next((item for item in order.line_items if item.entity_id == line_id), None) if order else None
        if order is None or line is None:
            return
        for key, value in expected_header(order, line).items():
            self.fields[key].setText(str(value))
        self.fields["po_number"].setText(order.display_number)
        self._show_stock()

    def _stock(self, customer: str, part_number: str, revision: str, quantity: int):
        if self.stock_counts is None:
            return None
        return stock_status(self.stock_counts, customer, part_number, revision, quantity)

    def _show_stock(self) -> None:
        part_number = self.fields["part_number"].text()
        if not part_number:
            self.stock_label.clear()
            self._restyle(self.stock_label, "stock", "")
            return
        try:
            quantity = int(self.fields["quantity"].text().replace(",", "") or 0)
        except ValueError:
            quantity = 0
        status = self._stock(self.fields["customer"].text(), part_number, self.fields["revision"].text(), quantity)
        self.stock_label.setText("Stock: not available right now." if status is None else status.message)
        self._restyle(self.stock_label, "stock", "none" if status is None else status.level)

    def _show_steps(self) -> None:
        steps = self.traveler.operation_steps
        self.steps.setRowCount(len(steps))
        for row, step in enumerate(steps):
            values = (
                str(row + 1), step.op_type if step.step_kind == "operation" else "Note",
                step.description, "Yes" if step.value_add else "No",
            )
            for column, value in enumerate(values):
                self.steps.setItem(row, column, QTableWidgetItem(value))

    def _show_components(self) -> None:
        self.components.clear()
        tree = self.job_tree
        if tree is None or not tree.children and not tree.purchased_requirements:
            self.component_group.hide()
            return

        def requirement_item(parent, requirement, path) -> None:
            item = QTreeWidgetItem(parent, [
                "Purchased", requirement.name, "", quantity_text(requirement.required_quantity), "",
                "Received" if requirement.received else "Needed",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, ("Purchased", (*path, requirement.source_expense_id)))

        def job_item(parent, node: JobTree) -> None:
            job = node.job
            item = QTreeWidgetItem(parent, [
                "Manufactured", job.part_number, job.revision, str(job.quantity), job.due_date,
                "Complete" if job.status.casefold() == "complete" else "Open",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, ("Manufactured", node.component_path))
            for requirement in node.purchased_requirements:
                requirement_item(item, requirement, node.component_path)
            for child in node.children:
                job_item(item, child)

        for child in tree.children:
            job_item(self.components, child)
        for requirement in tree.purchased_requirements:
            requirement_item(self.components, requirement, tree.component_path)
        self.components.expandAll()
        requirements, jobs = [], []

        def gather(node: JobTree) -> None:
            requirements.extend(node.purchased_requirements)
            jobs.extend(node.children)
            for child in node.children:
                gather(child)

        gather(tree)
        ready = sum(item.received for item in requirements) + sum(
            item.job.status.casefold() == "complete" for item in jobs
        )
        self.component_readiness.setText(
            f"Ready: {ready} of {len(requirements) + len(jobs)} (informational). "
            "Double-click to change a component due date or Received and save the traveler."
        )
        self.component_group.show()

    @staticmethod
    def _restyle(label: QLabel, attribute: str, value: str) -> None:
        if attribute == "objectName":
            label.setObjectName(value)
        else:
            label.setProperty(attribute, value)
        label.style().unpolish(label)
        label.style().polish(label)

    @staticmethod
    def hint(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("hint")
        label.setWordWrap(True)
        return label

    def field(self, name: str) -> QLineEdit:
        field = QLineEdit()
        field.setAccessibleName(name)
        field.setReadOnly(True)
        field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field.setEnabled(self.client is not None)
        return field

    def unavailable_button(self, name: str) -> QPushButton:
        button = QPushButton(name)
        button.setEnabled(False)
        button.setToolTip("Not yet migrated. Use the Tk client for this action.")
        self.actions[name] = button
        return button
