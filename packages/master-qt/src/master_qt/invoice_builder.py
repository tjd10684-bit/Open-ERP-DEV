"""PO-driven Invoice Builder. Billing and shop-board moves are separate operations."""

from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QDate, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGridLayout,
    QGroupBox, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QScrollArea, QSpinBox,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from customer_registry.customer_model import Contact, Customer
from invoicing.invoice_model import CloseoutRow, Invoice, InvoiceLineItem
from invoicing.payment_documents import check_payment_document
from invoicing.persistence import PAYMENT_METHODS, PaidInvoiceError
from invoicing.pricing import PricingBasis
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.document_store import workspace_file_key
from qms_common.session_core import jsonable

from . import opened_files
from .editing import add_buttons, button, confirm_discard
from .date_field import DateField, ISO_DATE_FORMAT
from .flow_layout import flow_row, labelled
from .invoice_data import InvoiceData, line_price, read_invoice, read_scan, save_invoice
from .opening import open_local_or_alert
from .order_lines import ORDER_COLUMNS
from .requests import RequestOwner
from .widgets import PO_CUSTOMER_FILTER, ColumnMemory, PageLayout, RecordPicker, hint, table


def choose_price(parent: QWidget, basis: PricingBasis, increment: float, quantity: int) -> float | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle("Price Non-Quoted Quantity")
    form = QFormLayout(dialog)
    form.addRow(QLabel(basis.source))
    form.addRow("Ordered", QLabel(str(quantity)))
    preset = QComboBox()
    preset.addItems(basis.preset_names)
    preset.setCurrentText(basis.default_preset)
    markup = QDoubleSpinBox()
    markup.setRange(0, 100000)
    markup.setDecimals(4)
    price = QLabel()
    form.addRow("Preset", preset)
    form.addRow("Markup %", markup)
    form.addRow("Price each", price)
    add_buttons(dialog, form)

    def calculate() -> float:
        return basis.price_each(quantity, markup.value(), increment, preset_name=preset.currentText())

    def update() -> None:
        price.setText(f"${calculate():,.2f}")

    def apply(name: str) -> None:
        markup.setValue(basis.preset_markup(name, quantity))
        update()

    preset.currentTextChanged.connect(apply)
    markup.valueChanged.connect(update)
    apply(preset.currentText())
    return calculate() if dialog.exec() else None


def payment_details(parent: QWidget, invoice: Invoice) -> tuple[str, str, str] | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle("Customer Payment")
    form = QFormLayout(dialog)
    form.addRow(QLabel(f"Record full payment of {invoice.invoice_number}  |  ${invoice.total:,.2f}"))
    paid = DateField(invoice.paid_date or QDate.currentDate().toString(ISO_DATE_FORMAT), clearable=False)
    method = QComboBox()
    method.addItems(PAYMENT_METHODS)
    method.setCurrentText(invoice.payment_method)
    document = QLineEdit(invoice.payment_document)

    def browse() -> None:
        path, _ = QFileDialog.getOpenFileName(
            dialog, "Payment document", "", "PDF or image (*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.bmp)",
        )
        if path:
            document.setText(path)

    form.addRow("Date paid", paid)
    form.addRow("Method (optional)", method)
    form.addRow(button("Document...", browse), document)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)

    def accept_payment() -> None:
        if paid.date().isValid():
            dialog.accept()
        else:
            QMessageBox.warning(dialog, "Customer Payment", "Enter a valid payment date.")

    buttons.accepted.connect(accept_payment)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    if dialog.exec():
        return paid.date().toString(ISO_DATE_FORMAT), method.currentText(), document.text().strip()
    return None


def fill(view: QTableWidget, rows: list[tuple]) -> None:
    view.setRowCount(0)
    view.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            item = QTableWidgetItem(str(value))
            item.setToolTip(item.text())
            view.setItem(i, j, item)


class InvoiceBuilderPage(RequestOwner, QScrollArea):
    changed = Signal()
    session_key = "invoicing.invoice"

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        layout = PageLayout(body)
        layout.setContentsMargins(20, 16, 20, 16)
        self.save_button = button("Save", self.save)
        self.generate = button("Generate Invoice", self.report)
        self.labels = button("Packing Labels...", lambda: self.report(labels=True))
        self.gather = button("Gather Documents...", self.gather_documents)
        self.packets = button("Saved Packets...", self.open_packets)
        layout.addWidget(flow_row(
            button("New Invoice", self.new), button("Open...", self.open_invoices),
            self.save_button, self.generate, self.labels, self.gather, self.packets,
        ))
        self.notice = hint()
        layout.addWidget(self.notice)
        header = QGroupBox("Invoice / Customer")
        grid = QGridLayout(header)
        self.scan = QLineEdit()
        self.scan.setPlaceholderText("Scan Traveler")
        self.scan.returnPressed.connect(self.scan_traveler)
        grid.addWidget(button("Select PO...", self.select_po), 0, 0)
        grid.addWidget(self.scan, 0, 1, 1, 2)
        grid.addWidget(button("Use Traveler", self.scan_traveler), 0, 3)
        self.number, self.customer, self.po_number, self.due = (QLabel() for _ in range(4))
        self.date = DateField(clearable=False)
        self.terms, self.attn = QLineEdit(), QLineEdit()
        for i, (name, field) in enumerate((
            ("Invoice #", self.number), ("Date", self.date), ("Customer", self.customer),
            ("PO / Release", self.po_number), ("Terms", self.terms), ("Due", self.due), ("Attn", self.attn),
        )):
            if isinstance(field, QLabel):
                field.setWordWrap(True)
            grid.addWidget(QLabel(name), 1 + i // 2, 2 * (i % 2))
            grid.addWidget(field, 1 + i // 2, 2 * (i % 2) + 1, 1, 3 if field is self.attn else 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.payment = QLabel()
        self.pay = button("Mark Paid...", self.mark_paid)
        self.clear = button("Clear Paid", self.clear_paid)
        self.open_doc = button("Open Payment Document", self.open_payment)
        grid.addWidget(flow_row(self.payment, self.pay, self.clear, self.open_doc), 5, 0, 1, 4)
        layout.addWidget(header)
        self.po_group = QGroupBox("Purchase Order Lines")
        po_layout = QVBoxLayout(self.po_group)
        self.po_lines = table([
            "Part #", "Revision", "Ordered", "Invoiced", "Remaining", "Unit $", "Due Date", "Description",
        ])
        self.po_columns = ColumnMemory(self.po_lines, ORDER_COLUMNS)
        po_layout.addWidget(self.po_lines)
        self.quantity = QSpinBox()
        self.quantity.setRange(0, 0)
        self.add = button("Add to Invoice", self.add_line)
        po_layout.addWidget(flow_row(labelled(QLabel("Qty to Invoice"), self.quantity), self.add))
        layout.addWidget(self.po_group)
        lines = QGroupBox("Invoice Lines")
        line_layout = QVBoxLayout(lines)
        self.lines = table([
            "Part #", "Revision", "Qty Invoiced", "Qty Shipped", "Price Each", "Ext Price", "Description",
        ])
        self.line_columns = ColumnMemory(self.lines, ORDER_COLUMNS)
        line_layout.addWidget(self.lines)
        self.total = QLabel()
        self.edit_price = button("Edit Price Each...", self.change_price)
        self.edit_qty = button("Edit Qty Shipped...", self.change_shipped)
        self.remove = button("Remove", self.remove_line)
        line_layout.addWidget(flow_row(self.edit_price, self.edit_qty, self.remove, self.total))
        layout.addWidget(lines)
        self.setWidget(body)
        self.menu = QMenu("Invoice Builder", self)
        self.delete_action = self.menu.addAction("Delete Invoice...", self.delete_invoice)
        self.po_lines.itemSelectionChanged.connect(self.selection)
        self.lines.itemSelectionChanged.connect(self.selection)
        self.show_data(InvoiceData(Invoice(), None, None, {}, set(), [], False))
        self.date.textChanged.connect(self.header_changed)
        self.terms.textChanged.connect(self.header_changed)
        self.attn.textChanged.connect(self.header_changed)
        body.setEnabled(client is not None)

    def ribbon_menu(self) -> QMenu:
        return self.menu

    @property
    def invoice(self) -> Invoice:
        return self.data.invoice

    def confirm_close(self) -> bool:
        return not self.busy and (self.invoice == self.baseline or confirm_discard(self, "Invoice Builder"))

    def has_unsaved_changes(self) -> bool:
        return (
            self.invoice != self.baseline or bool(self.scan.text().strip())
            or (not self.data.saved and self.data.order is not None)
            or self.quantity.value() != self.quantity.maximum()
        )

    def session_title(self) -> str:
        return f"Invoice - {self.invoice.invoice_number or 'new invoice'}"

    def session_draft(self) -> dict:
        row = self.po_lines.currentRow()
        line_id = ""
        if self.data.order and 0 <= row < len(self.data.order.line_items):
            line_id = self.data.order.line_items[row].entity_id
        return {
            "data": jsonable(self.data),
            "baseline": jsonable(self.baseline),
            "date_text": self.date.text(),
            "terms_text": self.terms.text(),
            "attn_text": self.attn.text(),
            "scan": self.scan.text(),
            "selected_line_id": line_id,
            "quantity": self.quantity.value(),
        }

    def session_restore(self, draft: dict) -> None:
        if self.busy:
            raise RuntimeError("Wait for Invoice Builder to finish before restoring the draft.")

        def invoice_from_dict(payload: dict) -> Invoice:
            values = dict(payload)
            lines = [InvoiceLineItem(**line) for line in values.pop("line_items")]
            return Invoice(**values, line_items=lines)

        values = dict(draft["data"])
        invoice = invoice_from_dict(values["invoice"])
        baseline = invoice_from_dict(draft["baseline"])
        order_values = values["order"]
        order = None
        if order_values is not None:
            order_values = dict(order_values)
            lines = [PurchaseOrderLineItem(**line) for line in order_values.pop("line_items")]
            order = PurchaseOrder(**order_values, line_items=lines)
        customer_values = values["customer"]
        customer = None
        if customer_values is not None:
            customer_values = dict(customer_values)
            contacts = [Contact(**contact) for contact in customer_values.pop("contacts")]
            customer = Customer(**customer_values, contacts=contacts)
        data = InvoiceData(
            invoice, order, customer, dict(values["billed"]), set(values["closed"]),
            [CloseoutRow(**row) for row in values["closeout"]], values["saved"],
            dict(values.get("descriptions", {})),
        )
        if invoice.entity_id != baseline.entity_id:
            raise ValueError("The invoice draft has inconsistent record identifiers.")
        if order and (invoice.purchase_order_id != order.entity_id or any(
            line.entity_id not in data.billed for line in order.line_items
        )):
            raise ValueError("The invoice draft has inconsistent purchase order information.")
        date_text, terms_text, attn_text = draft["date_text"], draft["terms_text"], draft["attn_text"]
        scan, line_id, quantity = draft["scan"], draft["selected_line_id"], draft["quantity"]
        if not all(isinstance(value, str) for value in (date_text, terms_text, attn_text, scan, line_id)):
            raise ValueError("The invoice draft has invalid field values.")
        if not isinstance(quantity, int) or quantity < 0:
            raise ValueError("The invoice draft has an invalid quantity.")
        selected = next((line for line in order.line_items if line.entity_id == line_id), None) if order else None
        if line_id and selected is None:
            raise ValueError("The invoice draft's selected purchase order line is missing.")
        remaining = (
            max(0, data.remaining(selected))
            if selected and selected.entity_id not in data.closed and not data.closeout else 0
        )
        if not (int(remaining > 0) <= quantity <= remaining):
            raise ValueError("The invoice draft's unadded quantity is inconsistent with its order.")

        self.show_data(data, line_id)
        self.baseline = baseline
        self.date.setText(date_text)
        self.terms.setText(terms_text)
        self.attn.setText(attn_text)
        self.scan.setText(scan)
        self.quantity.setValue(quantity)
        self.update_actions()
        self.notice.setText("Recovered draft - order information may have changed; check it before saving.")

    def run(self, action, finished, message: str) -> None:
        if self.busy or not self.client:
            return
        self.notice.setText(message)
        self.delete_action.setEnabled(False)

        def done(result):
            self.notice.clear()
            self.update_actions()
            finished(result)

        self.launch(action, done, self.failed, freeze=True)

    def failed(self, error: Exception) -> None:
        self.notice.setText(str(error))
        self.update_actions()
        if isinstance(error, PaidInvoiceError):
            if QMessageBox.question(
                self, "Paid Invoice", f"{error}\n\nChange this paid invoice and keep its payment record?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                self.save(allow_paid=True)
        else:
            QMessageBox.critical(self, "Invoice Builder", str(error))

    def new(self) -> None:
        if self.confirm_close():
            self.show_data(InvoiceData(Invoice(), None, None, {}, set(), [], False))

    def open_invoices(self) -> None:
        def pick(rows):
            picker = RecordPicker(self, rows, title="Open Invoice", columns=(
                ("Invoice #", "invoice_number"), ("Date", "date"), ("Customer", "customer"),
                ("PO / Release", "display_po_number"), ("Last saved", "updated_at"),
            ))
            if picker.exec() and picker.selected_id:
                self.load_invoice(picker.selected_id)

        self.run(self.client.invoice_summaries, pick, "Loading invoices...")

    def select_po(self) -> None:
        def pick(rows):
            picker = RecordPicker(self, rows, title="Select Purchase Order", columns=(
                ("PO / Release", "display_number"), ("Customer", "customer"), ("Received", "date_received"),
            ), **PO_CUSTOMER_FILTER)
            if picker.exec() and picker.selected_id:
                self.start_invoice(picker.selected_id)

        self.run(lambda: self.client.purchase_order_summaries(exclude_fully_closed=True, exclude_blankets=True),
                 pick, "Loading orders...")

    def load_invoice(self, entity_id: str, *, payment: bool = False) -> None:
        def loaded(data):
            self.show_data(data)
            if payment:
                self.mark_paid()

        if self.confirm_close():
            self.run(lambda: read_invoice(self.client, invoice_id=entity_id), loaded, "Opening invoice...")

    def start_invoice(self, po_id: str, line_id: str = "") -> None:
        if self.confirm_close():
            self.run(lambda: read_invoice(self.client, po_id=po_id, line_id=line_id),
                     lambda data: self.show_data(data, line_id), "Loading purchase order...")

    def scan_traveler(self) -> None:
        scan = self.scan.text().strip()
        if self.confirm_close():
            self.run(lambda: read_scan(self.client, scan), lambda result: self.show_data(*result), "Checking traveler...")

    def show_data(self, data: InvoiceData, line_id: str = "") -> None:
        self.data = data
        invoice = self.invoice
        self.baseline = deepcopy(invoice)
        self.scan.clear()
        self.number.setText(invoice.invoice_number or "(assigned on save)")
        self.customer.setText(invoice.customer)
        self.po_number.setText(data.order.display_number if data.order else invoice.customer_po_number)
        for field in (self.date, self.terms, self.attn):
            field.blockSignals(True)
        self.date.setDate(QDate.fromString(invoice.date, ISO_DATE_FORMAT))
        self.terms.setText(invoice.terms)
        self.attn.setText(invoice.attn)
        for field in (self.date, self.terms, self.attn):
            field.blockSignals(False)
        if not self.client:
            self.notice.setText("Connect to a workspace to open or create invoices.")
        elif data.closeout:
            self.notice.setText("Blanket closeout: the order and billed quantities are fixed.")
        elif data.saved and not data.order:
            self.notice.setText("The source purchase order is missing.")
        elif not data.order:
            self.notice.setText("Select a purchase order or scan a traveler to begin.")
        else:
            self.notice.setText("" if data.customer else "No registry address. Only the customer name will print.")
        self.render(line_id)

    def header_changed(self) -> None:
        self.invoice.date = self.date.text().strip()
        self.invoice.terms = self.terms.text().strip()
        self.invoice.attn = self.attn.text().strip()
        self.update_actions()

    def update_actions(self) -> None:
        invoice = self.invoice
        try:
            self.due.setText(invoice.due_date or "Unknown")
        except (OverflowError, ValueError):
            self.due.setText("Invalid terms")
        saved = self.data.saved and invoice == self.baseline
        self.delete_action.setEnabled(self.data.saved)
        self.save_button.setEnabled(bool(self.data.order and (invoice.line_items or self.data.closeout)))
        self.payment.setText(f"Paid {invoice.paid_date} {invoice.payment_method}" if invoice.paid_date else "Unpaid")
        self.pay.setEnabled(saved)
        self.pay.setText("Edit Payment..." if invoice.paid_date else "Mark Paid...")
        self.clear.setEnabled(saved and bool(invoice.paid_date))
        self.open_doc.setEnabled(bool(invoice.payment_document))
        printable = saved and self.data.order is not None
        self.generate.setEnabled(printable)
        self.labels.setEnabled(printable and bool(invoice.line_items))
        self.gather.setEnabled(printable and bool(invoice.line_items))
        self.packets.setEnabled(self.data.saved and bool(self.baseline.invoice_number))

    def render(self, line_id: str = "") -> None:
        data = self.data
        order_lines = data.order.line_items if data.order else []
        fill(self.po_lines, [
            (line.part_number, line.revision, line.quantity, data.billed[line.entity_id],
             "Closed" if line.entity_id in data.closed else data.remaining(line),
             "" if line.unit_price is None else f"{line.unit_price:,.2f}", line.due_date,
             data.descriptions.get(line.entity_id, "")) for line in order_lines
        ])
        for i, line in enumerate(order_lines):
            if line.entity_id == line_id:
                self.po_lines.selectRow(i)
                break
        # A saved invoice can retain a revision that has since changed on the PO.
        descriptions = {
            (line.entity_id, line.part_number, line.revision): data.descriptions.get(line.entity_id, "")
            for line in order_lines
        }
        fill(self.lines, [
            (line.part_number, line.revision, line.quantity_invoiced, line.quantity_shipped,
             f"{line.price_each:,.2f}", f"{line.extended_price:,.2f}",
             descriptions.get((line.purchase_order_line_item_id, line.part_number, line.revision), ""))
            for line in self.invoice.line_items
        ])
        self.total.setText(f"Total: ${self.invoice.total:,.2f}")
        self.selection()
        self.update_actions()

    def selection(self) -> None:
        i = self.po_lines.currentRow()
        remaining = 0
        if self.data.order and 0 <= i < len(self.data.order.line_items) and not self.data.closeout:
            line = self.data.order.line_items[i]
            if line.entity_id not in self.data.closed:
                remaining = max(0, self.data.remaining(line))
        self.quantity.setRange(int(remaining > 0), remaining)
        self.quantity.setValue(remaining)
        self.add.setEnabled(remaining > 0)
        for control in (self.edit_price, self.edit_qty, self.remove):
            control.setEnabled(not self.data.closeout and self.lines.currentRow() >= 0)

    def add_line(self) -> None:
        line = self.data.order.line_items[self.po_lines.currentRow()]
        qty = self.quantity.value()
        customer = self.invoice.customer

        def priced(result):
            price = choose_price(self, *result, line.quantity) if isinstance(result, tuple) else result
            if price is not None:
                self.invoice.add_line_item(line.entity_id, line.part_number, line.revision, qty, price)
                self.render(line.entity_id)

        self.run(lambda: line_price(self.client, customer, line), priced, "Checking quantity and price...")

    def change_price(self) -> None:
        line = self.invoice.line_items[self.lines.currentRow()]
        value, ok = QInputDialog.getText(self, "Edit Price Each", "Price for this invoice only", text=str(line.price_each))
        if ok:
            try:
                line.set_price_each(float(value))
            except ValueError as error:
                QMessageBox.warning(self, "Edit Price Each", str(error))
                return
            self.render()

    def change_shipped(self) -> None:
        line = self.invoice.line_items[self.lines.currentRow()]
        qty, ok = QInputDialog.getInt(self, "Edit Qty Shipped", "Qty shipped", line.quantity_shipped, 1)
        if ok:
            line.quantity_shipped = qty
            self.render()

    def remove_line(self) -> None:
        line = self.invoice.line_items.pop(self.lines.currentRow())
        self.render(line.purchase_order_line_item_id)

    def save(self, *, allow_paid: bool = False) -> None:
        draft = deepcopy(self.invoice)
        code = self.data.customer.customer_code if self.data.customer else ""
        baseline = self.baseline if self.data.saved else None
        if not self.date.date().isValid():
            QMessageBox.warning(self, "Invoice Builder", "Enter a valid invoice date.")
            return
        try:
            _ = draft.due_date
        except (OverflowError, ValueError):
            QMessageBox.warning(self, "Invoice Builder", "Enter valid payment terms.")
            return

        def saved(result: Invoice):
            self.data.invoice = result
            self.data.saved = True
            self.show_data(self.data)
            self.notice.setText(f"Saved invoice {result.invoice_number}.")
            self.changed.emit()

        self.run(lambda: save_invoice(self.client, draft, code, baseline=baseline, allow_paid=allow_paid),
                 saved, "Saving invoice...")

    def mark_paid(self) -> None:
        if details := payment_details(self, self.invoice):
            self.record_payment(*details)

    def clear_paid(self) -> None:
        if QMessageBox.question(
            self, "Clear Paid", "Clear the payment date, method and document link? The file will be kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self.record_payment("", "", "")

    def record_payment(self, paid: str, method: str, document: str) -> None:
        invoice = self.invoice
        key = invoice.entity_id
        expected = invoice.paid_date, invoice.payment_method, invoice.payment_document

        def write():
            if not paid:
                self.client.set_invoice_paid_date(key, "", expected=expected)
                return ""
            link = document if document == expected[2] else self.client.file_payment_document(
                document, paid, invoice.invoice_number,
            )
            self.client.record_invoice_payment([key], paid, method, link, expected_payments={key: expected})
            return link

        def saved(link):
            invoice.paid_date, invoice.payment_method, invoice.payment_document = paid, method, link
            self.baseline = deepcopy(invoice)
            self.update_actions()
            self.changed.emit()

        self.run(write, saved, "Updating payment...")

    def open_payment(self) -> None:
        link = self.invoice.payment_document

        def download() -> Path:
            key = workspace_file_key(link)
            check_payment_document(Path(key))
            return opened_files.read_only_copy(self.client, key).local

        self.run(download, lambda path: open_local_or_alert(self, "Invoice Builder", path, "the payment document"),
                 "Opening payment document...")

    def delete_invoice(self) -> None:
        key = self.invoice.entity_id

        def check():
            result = self.client.invoice_deletion_references(key)
            if self.client.invoice(key) != self.baseline:
                raise ValueError("This invoice changed. Reopen it before deleting.")
            return result

        def confirm(result):
            blockers, version, closeout = result
            if blockers:
                QMessageBox.warning(self, "Invoice Cannot Be Deleted", "\n".join(blockers))
                return
            effect = ("Closeout jobs will be removed and the blanket balance reopened." if closeout else
                      "Billed quantities will be released back to the PO.")
            text, ok = QInputDialog.getText(
                self, "Permanently Delete Invoice",
                f"Delete {self.invoice.invoice_number} for {self.invoice.customer}? {effect}\n"
                "Unsaved edits will be lost. A recovery snapshot is created; files are kept.\n"
                "Only if not issued and no goods shipped, type DELETE:",
            )
            if ok and text == "DELETE":
                self.run(lambda: self.client.delete_invoice(key, version, confirmed_unissued_and_unshipped=True),
                         deleted, "Deleting invoice...")

        def deleted(snapshot):
            self.show_data(InvoiceData(Invoice(), None, None, {}, set(), [], False))
            self.changed.emit()
            QMessageBox.information(self, "Invoice Deleted", f"Recovery snapshot:\n{snapshot}")

        self.run(check, confirm, "Checking references...")

    def report(self, *, labels: bool = False) -> None:
        from .invoice_documents import generate

        generate(self, labels)

    def gather_documents(self) -> None:
        from .invoice_documents import gather

        gather(self)

    def open_packets(self) -> None:
        from .invoice_documents import open_packets

        open_packets(self)
