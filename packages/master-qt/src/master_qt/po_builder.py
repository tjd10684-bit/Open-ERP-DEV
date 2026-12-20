"""Qt Purchase Order Builder using the existing PO API and model."""

from copy import deepcopy
from datetime import date

from PySide6.QtWidgets import (
    QDialog, QGridLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QPushButton,
    QScrollArea, QSizePolicy, QTableWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from po_builder.persistence import DueDateChange
from po_builder.po_model import ORDER_TYPES, PurchaseOrder, optional_unit_price
from qms_common.number_input import positive_whole_number

from .editing import BuilderPage, confirm_discard
from .date_field import DateField, date_input_dialog
from .ribbon import unavailable_action
from .widgets import RecordPicker, table


def read_purchase_order(client: ApiClient, entity_id: str) -> PurchaseOrder:
    order = client.purchase_order(entity_id)
    if order is None:
        raise ValueError("This purchase order no longer exists. Open the PO list again.")
    return order


def save_order(client: ApiClient, draft: PurchaseOrder, baseline: PurchaseOrder | None) -> PurchaseOrder:
    if baseline:
        current = read_purchase_order(client, draft.entity_id)
        if current != baseline:
            raise ValueError("This PO has changed. Reopen it before saving.")
        removed = {line.entity_id for line in current.line_items} - {line.entity_id for line in draft.line_items}
        if removed and client.purchase_order_line_usage(list(removed)):
            raise ValueError("A removed line is in use. Reopen the PO and review it.")

    def release_lines(order):
        return sorted((item.part_number.casefold(), item.revision.casefold(), item.quantity, item.due_date)
                      for item in order.line_items)

    for row in client.purchase_order_summaries():
        if row["id"] == draft.entity_id or row["order_type"] != draft.order_type:
            continue
        if (str(row["po_number"]).strip().casefold(), str(row["customer"]).strip().casefold()) != (
            draft.po_number.casefold(), draft.customer.casefold(),
        ):
            continue
        if draft.order_type == "Release":
            other = read_purchase_order(client, str(row["id"]))
            if (other.blanket_order_id != draft.blanket_order_id or other.date_received != draft.date_received
                    or release_lines(other) != release_lines(draft)):
                continue
        raise ValueError("A matching PO already exists. Open it instead of creating a duplicate.")
    return client.save_purchase_order(draft, as_new=baseline is None)


class PurchaseOrderBuilderPage(BuilderPage):
    def __init__(self, client: ApiClient | None = None, employee_id: str = "", employee_name: str = "") -> None:
        super().__init__(client)
        self.employee_id, self.employee_name = employee_id, employee_name
        self.baseline: PurchaseOrder | None = None
        self.part_id = ""
        self.purchase_order: PurchaseOrder | None = None
        self.picker: RecordPicker | None = None
        self.actions: dict[str, QPushButton] = {}
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)

        toolbar = QHBoxLayout()
        for name in ("New PO", "Open...", "Save", "Documents..."):
            toolbar.addWidget(self.unavailable_button(name))
        self.actions["Open..."].setEnabled(client is not None)
        self.actions["Open..."].clicked.connect(self.open_purchase_orders)
        self.file_label = QLabel("(unsaved PO)")
        self.file_label.setObjectName("hint")
        toolbar.addStretch()
        toolbar.addWidget(self.file_label)
        layout.addLayout(toolbar)

        self.notice = self.hint(
            "Open a saved purchase order or choose New PO."
            if client is not None else "No workspace connected. PO Builder layout only."
        )
        layout.addWidget(self.notice)

        header = QGroupBox("Customer / PO Info")
        grid = QGridLayout(header)
        grid.setContentsMargins(12, 18, 12, 12)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.po_number = self.field("Customer PO number")
        self.customer = self.field("Customer")
        self.date_received = self.date_field("Date received")
        self.order_type = self.field("Order type")
        self.blanket = self.field("Parent Blanket")
        for label, field, row, column in (
            ("Customer PO #", self.po_number, 0, 0),
            ("Customer", self.customer, 0, 2),
            ("Date Received", self.date_received, 1, 0),
            ("Order Type", self.order_type, 1, 2),
        ):
            grid.addWidget(QLabel(label), row, column)
            grid.addWidget(field, row, column + 1)
        self.blanket_label = QLabel("Parent Blanket (Release)")
        grid.addWidget(self.blanket_label, 2, 0)
        grid.addWidget(self.blanket, 2, 1, 1, 3)
        self.blanket_label.hide()
        self.blanket.hide()
        layout.addWidget(header)

        add_line = QGroupBox("Add PO Line")
        add_layout = QGridLayout(add_line)
        add_layout.setContentsMargins(12, 18, 12, 12)
        add_layout.setHorizontalSpacing(12)
        add_layout.setVerticalSpacing(8)
        load_part = self.unavailable_button("Load Part Build...")
        add_layout.addWidget(load_part, 0, 0)
        self.part_build_label = self.hint("No part build loaded.")
        add_layout.addWidget(self.part_build_label, 0, 1, 1, 3)
        self.part_number = self.field("Part number")
        self.revision = self.field("Revision")
        self.quantity = self.field("Quantity")
        self.due_date = self.date_field("Due date")
        self.unit_price = self.field("Unit price")
        self.entry_fields = (self.part_number, self.revision, self.quantity, self.due_date, self.unit_price)
        self.part_number_label = QLabel("Part #")
        self.revision_label = QLabel("Revision")
        self.quantity_label = QLabel("Quantity")
        self.due_date_label = QLabel("Due Date")
        self.unit_price_label = QLabel("Unit Price")
        add_layout.addWidget(self.part_number_label, 1, 0)
        add_layout.addWidget(self.part_number, 1, 1, 1, 3)
        add_layout.addWidget(self.revision_label, 2, 0)
        add_layout.addWidget(self.revision, 2, 1)
        add_layout.addWidget(self.quantity_label, 2, 2)
        add_layout.addWidget(self.quantity, 2, 3)
        add_layout.addWidget(self.due_date_label, 3, 0)
        add_layout.addWidget(self.due_date, 3, 1)
        add_layout.addWidget(self.unit_price_label, 3, 2)
        add_layout.addWidget(self.unit_price, 3, 3)
        add_layout.addWidget(self.unavailable_button("Add to PO"), 4, 0)
        add_layout.addWidget(self.unavailable_button("Clear Entry"), 4, 1)
        add_layout.addWidget(
            self.hint("Dates use YYYY-MM-DD. Leave Unit Price blank to look up a quoted price."), 4, 2, 1, 2,
        )
        layout.addWidget(add_line)

        lines_group = QGroupBox("PO Lines")
        lines_layout = QVBoxLayout(lines_group)
        lines_layout.setContentsMargins(12, 18, 12, 12)
        self.lines = table(["Part #", "Revision", "Qty", "Unit Price", "Due Date"], multiple=True)
        lines_layout.addWidget(self.lines)
        actions = QGridLayout()
        names = ("Remove", "Edit Unit Price...", "Change Due Date...", "Cancel / Review Line...")
        for index, name in enumerate(names):
            actions.addWidget(self.unavailable_button(name), index // 2, index % 2)
        actions.setColumnStretch(2, 1)
        lines_layout.addLayout(actions)
        layout.addWidget(lines_group, 1)
        self.setWidget(body)

        if client is not None:
            self.actions["New PO"].clicked.connect(self.new)
            self.actions["New PO"].setToolTip("")
            for field in (self.po_number, self.customer, self.date_received):
                field.textChanged.connect(self.mark_dirty)
            self.part_number.textEdited.connect(self.unlink_part)
            self.revision.textEdited.connect(self.unlink_part)
            self.editor_actions = {
                "Save": self.save, "Add to PO": self.add_line, "Load Part Build...": lambda: self.pick_part(self.stage),
                "Remove": self.remove, "Edit Unit Price...": self.edit_price,
                "Change Due Date...": self.reschedule,
                "Clear Entry": self.clear_entry,
            }
            for name, action in self.editor_actions.items():
                self.actions[name].clicked.connect(lambda checked=False, fn=action: fn())
                self.actions[name].setToolTip("")
            self.load_newest()

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("PO Builder", self)
        unavailable_action(menu, "Delete PO...")
        return menu

    def new(self) -> None:
        if not self.confirm_close():
            return
        kind, ok = QInputDialog.getItem(self, "New PO", "Order type", list(ORDER_TYPES), 0, False)
        if not ok:
            return
        if kind != "Release":
            self.show_purchase_order(PurchaseOrder(order_type=kind), new=True)
            return

        def pick(rows):
            blankets = [row for row in rows if row["order_type"] == "Blanket"]
            picker = RecordPicker(self, blankets, title="Parent Blanket", columns=(
                ("Blanket", "po_number"), ("Customer", "customer"), ("Received", "date_received"),
            ))
            if picker.exec() and picker.selected_id:
                parent = next(row for row in blankets if row["id"] == picker.selected_id)
                self.show_purchase_order(PurchaseOrder(
                    order_type=kind, customer=parent["customer"], po_number=parent["po_number"],
                    blanket_order_id=parent["id"], blanket_po_number=parent["po_number"],
                ), new=True)

        self.run(lambda: self.client.purchase_order_summaries(exclude_fully_closed=True), pick)

    def entry_pending(self) -> bool:
        return any(field.text().strip() for field in self.entry_fields)

    def confirm_close(self) -> bool:
        if self.entry_pending() and not self.dirty:
            return not self.busy and confirm_discard(self, "Unadded PO Line")
        return super().confirm_close()

    def save(self) -> None:
        if self.entry_pending():
            self.notice.setText("Use Add to PO or Clear Entry before saving.")
            return
        draft = deepcopy(self.purchase_order)
        draft.customer, draft.po_number = self.customer.text().strip(), self.po_number.text().strip()
        draft.date_received = self.date_received.text().strip()
        if not draft.po_number or not draft.customer:
            self.notice.setText("Enter the PO number and customer.")
            return
        try:
            if draft.date_received:
                draft.date_received = date.fromisoformat(draft.date_received).isoformat()
        except ValueError:
            self.notice.setText("Date Received must use YYYY-MM-DD.")
            return
        baseline = self.baseline

        def saved(order):
            self.show_purchase_order(order)
            self.notice.setText(f"Saved PO {order.display_number}.")
            self.changed.emit()

        self.run(lambda: save_order(self.client, draft, baseline), saved)

    def unlink_part(self) -> None:
        self.part_id = ""
        self.part_build_label.setText("No part build loaded.")

    def stage(self, part) -> None:
        if self.customer.text().strip() and part.customer and self.customer.text().strip().casefold() != part.customer.casefold():
            self.notice.setText("Choose a part for this customer.")
            return
        if not self.customer.text().strip():
            self.customer.setText(part.customer)
        self.part_id = part.entity_id
        self.part_number.setText(part.part_number)
        self.revision.setText(part.revision)
        self.unit_price.clear()
        self.part_build_label.setText(f"{part.part_number} Rev {part.revision}  |  {part.description}")

    def clear_entry(self) -> None:
        self.unlink_part()
        for field in (self.part_number, self.revision, self.quantity, self.due_date, self.unit_price):
            field.clear()

    def add_line(self) -> None:
        part, rev = self.part_number.text().strip(), self.revision.text().strip()
        customer = self.customer.text().strip()
        try:
            if not part or not customer:
                raise ValueError("Enter a customer and part number.")
            qty = positive_whole_number(self.quantity.text(), "Quantity")
            due = date.fromisoformat(self.due_date.text().strip()).isoformat()
            price = optional_unit_price(self.unit_price.text())
        except ValueError as error:
            self.failed(error)
            return
        parent_id = self.purchase_order.blanket_order_id

        def lookup():
            if parent_id:
                parent = read_purchase_order(self.client, parent_id)
                for line in parent.line_items:
                    if (line.part_number.casefold(), line.revision.casefold()) == (part.casefold(), rev.casefold()):
                        if line.unit_price is not None:
                            return line.unit_price
                        match = self.client.quote_line_price(customer, part, rev, line.quantity)
                        if match:
                            return float(match["price_each"])
            match = self.client.quote_line_price(customer, part, rev, qty)
            return float(match["price_each"]) if match else None

        def add(unit_price):
            self.purchase_order.add_line_item(part, rev, qty, due, self.part_id, unit_price)
            self.clear_entry()
            self.render_lines()
            self.mark_dirty()

        if price is None:
            self.run(lookup, add)
        else:
            add(price)

    def selected(self):
        rows = self.lines.selectionModel().selectedRows()
        if len(rows) != 1:
            self.notice.setText("Select one PO line.")
            return None
        return self.purchase_order.line_items[rows[0].row()]

    def remove(self) -> None:
        line = self.selected()
        if line is None:
            return

        def checked(usage):
            if line.entity_id in usage:
                self.notice.setText(f"Cannot remove this line: {usage[line.entity_id]}")
                return
            self.purchase_order.line_items.remove(line)
            self.render_lines()
            self.mark_dirty()

        self.run(lambda: self.client.purchase_order_line_usage([line.entity_id]), checked)

    def edit_price(self) -> None:
        line = self.selected()
        if line:
            value, ok = QInputDialog.getText(self, "Unit Price", "Price each (blank to clear)",
                                             text="" if line.unit_price is None else str(line.unit_price))
            if ok:
                try:
                    line.unit_price = optional_unit_price(value)
                except ValueError as error:
                    self.failed(error)
                    return
                self.render_lines()
                self.mark_dirty()

    def reschedule(self) -> None:
        if self.dirty or self.is_new or self.entry_pending():
            self.notice.setText("Save the PO and pending edits first.")
            return
        rows = self.lines.selectionModel().selectedRows()
        if not rows:
            self.notice.setText("Select one or more lines to reschedule.")
            return
        initial = self.purchase_order.line_items[rows[0].row()].due_date
        due = date_input_dialog(self, "Change Due Date", initial)
        if due is None:
            return
        order = self.purchase_order
        changes = []
        for row in rows:
            line = order.line_items[row.row()]
            if due.strip() != line.due_date:
                changes.append((line.entity_id, DueDateChange(
                    line.due_date, due.strip(), self.employee_id, self.employee_name, [],
                )))
        if not changes:
            self.notice.setText("All selected lines already have that due date.")
            return

        def updated(_):
            self.changed.emit()
            self.load_purchase_order(order.entity_id)

        self.run(lambda: self.client.change_purchase_order_dates(order.entity_id, changes), updated)

    def load_newest(self) -> None:
        if self.client is None or self.busy:
            return
        self.notice.setText("Looking for the most recent saved purchase order...")
        self.actions["Open..."].setEnabled(False)
        client = self.client
        self.run(lambda: client.newest_purchase_order_id(exclude_prefix="INT"), self._newest_loaded)

    def _newest_loaded(self, entity_id: str | None) -> None:
        self.actions["Open..."].setEnabled(True)
        self.actions["New PO"].setEnabled(True)
        if entity_id is None:
            self.show_purchase_order(PurchaseOrder(), new=True)
            return
        self.load_purchase_order(entity_id)

    def open_purchase_orders(self) -> None:
        if self.client is None or self.busy:
            return
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading saved purchase orders...")
        client = self.client
        self.run(client.purchase_order_summaries, self.show_picker)

    def show_picker(self, summaries: list[dict[str, object]]) -> None:
        self.actions["Open..."].setEnabled(True)
        self.notice.clear()
        self.picker = RecordPicker(self, summaries, title="Open Purchase Order", columns=(
            ("PO #", "display_number"), ("Customer", "customer"), ("Date Received", "date_received"),
            ("Order Type", "order_type"),
        ))
        if self.picker.exec() == QDialog.DialogCode.Accepted and self.picker.selected_id is not None:
            self.load_purchase_order(self.picker.selected_id)

    def load_purchase_order(self, entity_id: str) -> None:
        if self.client is None or not self.confirm_close():
            return
        client = self.client
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading purchase order...")
        self.run(lambda: read_purchase_order(client, entity_id), self.show_purchase_order)

    def show_purchase_order(self, order: PurchaseOrder, *, new: bool = False) -> None:
        self.purchase_order = order
        self.baseline = None if new else deepcopy(order)
        self.clear_entry()
        self.po_number.setText(order.po_number)
        self.customer.setText(order.customer)
        self.date_received.setText(order.date_received)
        self.order_type.setText(order.order_type)
        is_release = order.order_type == "Release"
        self.blanket_label.setVisible(is_release)
        self.blanket.setVisible(is_release)
        self.blanket.setText(
            (order.blanket_po_number or order.blanket_order_id) if is_release else ""
        )
        self.render_lines()
        self.file_label.setText("(unsaved PO)" if new else f"{order.display_number} [{order.entity_id[:8]}]")
        self.notice.setText(order.order_type)
        self.is_new, self.dirty = new, False
        if self.client:
            for field in (self.po_number, self.customer, self.date_received, *self.entry_fields):
                field.setReadOnly(False)
            self.customer.setReadOnly(is_release)
            for name in self.editor_actions:
                self.actions[name].setEnabled(True)
            self.actions["Open..."].setEnabled(True)
            self.actions["New PO"].setEnabled(True)

    def render_lines(self) -> None:
        order = self.purchase_order
        self.lines.setRowCount(len(order.line_items))
        for row, line in enumerate(order.line_items):
            values = (
                line.part_number,
                line.revision,
                str(line.quantity),
                "" if line.unit_price is None else f"{line.unit_price:,.2f}",
                line.due_date,
            )
            for column, value in enumerate(values):
                self.lines.setItem(row, column, QTableWidgetItem(value))

    def failed(self, error: Exception) -> None:
        self.actions["Open..."].setEnabled(self.client is not None)
        self.actions["New PO"].setEnabled(self.client is not None)
        self.notice.setText(f"PO Builder: {error}")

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

    def date_field(self, name: str) -> DateField:
        field = DateField(parent=self)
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
