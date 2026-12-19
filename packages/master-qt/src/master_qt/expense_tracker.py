"""Qt Expense Tracker editor backed only by the selected workspace API."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from erp_api.client import ApiClient, RemoteExpenseStore
from erp_api.client import RemoteFinanceStore
from expense_tracker.expense_model import (
    BUSINESS_FUNDS, CHARGE_CATEGORIES, PAID_FROM, CreditAllocation, ExpenseLine,
    Purchase, iso_date, money, number, purchase_to_dict,
)
from expense_tracker.reporting import expense_rows
from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem, QTextEdit,
    QVBoxLayout, QWidget,
)

from qms_common.document_store import (
    copy_into_folder, ensure_folder, is_root_relative, make_link, receipts_folder, resolve_link, to_relative,
)

from .requests import Request, api_context


class ExpenseTrackerPage(QWidget):
    """Purchase entry and a compact API-backed purchase overview."""

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.store = RemoteExpenseStore(client) if client is not None else None
        self.request: Request | None = None
        self._pending_purchase_id: str | None = None
        self.purchase = Purchase()
        self._original: Purchase | None = None
        self._saved_snapshot: dict | None = None
        self._suppliers: list[dict] = []
        self._categories: list[dict] = []
        self._purchases: list[Purchase] = []
        self._receipt_source = None
        self._busy = False
        root = QVBoxLayout(self)
        title = QLabel("Expense Tracker")
        title.setObjectName("pageTitle")
        root.addWidget(title)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        self.entry_tab = QWidget()
        self.overview_tab = QWidget()
        self.tabs.addTab(self.entry_tab, "Expense Entry")
        self.tabs.addTab(self.overview_tab, "Overview")
        self._build_entry()
        self._build_overview()
        self.status = QLabel("Connect to a workspace to load Expense Tracker data.")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self._saved_snapshot = self._snapshot()
        self._set_edit_enabled(client is not None)
        if client is not None:
            self.reload_references()

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    @property
    def dirty(self) -> bool:
        return self._snapshot() != self._saved_snapshot

    def confirm_close(self) -> bool:
        if self.busy:
            return False
        if not self.dirty:
            return True
        return QMessageBox.warning(
            self, "Unsaved Expense", "Discard unsaved purchase changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Discard

    def _build_entry(self) -> None:
        layout = QVBoxLayout(self.entry_tab)
        toolbar = QHBoxLayout()
        self.new_button = QPushButton("New Expense")
        self.credit_button = QPushButton("New Supplier Credit")
        self.duplicate_button = QPushButton("Duplicate...")
        self.save_button = QPushButton("Save")
        self.open_button = QPushButton("Open Expense...")
        for button in (self.new_button, self.credit_button, self.duplicate_button,
                       self.save_button, self.open_button):
            toolbar.addWidget(button)
        layout.addLayout(toolbar)
        header = QFormLayout()
        self.supplier = QComboBox()
        self.supplier.setEditable(False)
        self.date = QLineEdit(self.purchase.expense_date)
        self.reference = QLineEdit()
        self.notes = QLineEdit()
        self.kind = QComboBox()
        self.kind.addItems(("Expense", "Supplier Credit"))
        self.kind.setEnabled(False)
        self.paid_from = QComboBox()
        self.paid_from.addItems(PAID_FROM)
        self.bill = QCheckBox("Track as bill in Accounts Payable")
        self.due_date = QLineEdit()
        for label, field in (
            ("Supplier / Payee", self.supplier), ("Date (YYYY-MM-DD)", self.date),
            ("Purchase Reference", self.reference), ("Notes", self.notes), ("Kind", self.kind),
            ("Paid from", self.paid_from), ("Bill", self.bill), ("Due date (YYYY-MM-DD)", self.due_date),
        ):
            header.addRow(label, field)
        layout.addLayout(header)
        receipt_row = QHBoxLayout()
        self.receipt_path = QLineEdit()
        self.receipt_path.setReadOnly(True)
        self.receipt_browse_button = QPushButton("Attach Receipt...")
        self.receipt_open_button = QPushButton("Open")
        self.receipt_clear_button = QPushButton("Clear")
        receipt_row.addWidget(self.receipt_path, 1)
        for control in (self.receipt_browse_button, self.receipt_open_button, self.receipt_clear_button):
            receipt_row.addWidget(control)
        layout.addLayout(receipt_row)
        self.receipt_notice = QLabel(
            "Files are saved/opened only after the Finance API confirms the workspace document-root identity "
            "and the local folder marker matches. Selected external receipts are copied into "
            "300 FINANCE/RECEIPTS/<year>; existing root-relative links are preserved."
        )
        self.receipt_notice.setWordWrap(True)
        layout.addWidget(self.receipt_notice)
        editor = QFormLayout()
        self.category = QComboBox()
        self.part = QLineEdit()
        self.description = QTextEdit()
        self.description.setMaximumHeight(70)
        self.pricing_mode = QComboBox()
        self.pricing_mode.addItems(("Per Unit", "Flat Amount"))
        self.quantity = QLineEdit("1")
        self.price = QLineEdit()
        for label, field in (
            ("Category", self.category), ("Supplier Part #", self.part),
            ("Description", self.description), ("Pricing", self.pricing_mode),
            ("Quantity", self.quantity), ("Unit price / amount", self.price),
        ):
            editor.addRow(label, field)
        layout.addLayout(editor)
        actions = QHBoxLayout()
        self.add_line_button = QPushButton("Add Line")
        self.edit_line_button = QPushButton("Edit Selected")
        self.remove_line_button = QPushButton("Remove Selected")
        self.credit_allocations_button = QPushButton("Credit Links / Applications...")
        for button in (
            self.add_line_button, self.edit_line_button, self.remove_line_button, self.credit_allocations_button,
        ):
            actions.addWidget(button)
        layout.addLayout(actions)
        self.lines = QTableWidget(0, 7)
        self.lines.setHorizontalHeaderLabels(("Part #", "Description", "Pricing", "Qty", "Price", "Total", "Category"))
        self.lines.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.lines.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.lines.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.lines.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.lines, 1)
        totals = QHBoxLayout()
        self.tax = QLineEdit()
        self.shipping = QLineEdit()
        self.total_label = QLabel()
        totals.addWidget(QLabel("Tax"))
        totals.addWidget(self.tax)
        totals.addWidget(QLabel("Shipping"))
        totals.addWidget(self.shipping)
        totals.addWidget(self.total_label, 1)
        layout.addLayout(totals)
        self.new_button.clicked.connect(lambda: self._new("Expense"))
        self.credit_button.clicked.connect(lambda: self._new("Supplier Credit"))
        self.duplicate_button.clicked.connect(self.duplicate_current)
        self.save_button.clicked.connect(self.save)
        self.open_button.clicked.connect(lambda: self.tabs.setCurrentWidget(self.overview_tab))
        self.add_line_button.clicked.connect(self.add_line)
        self.edit_line_button.clicked.connect(self.edit_line)
        self.remove_line_button.clicked.connect(self.remove_line)
        self.credit_allocations_button.clicked.connect(self.edit_credit_allocations)
        self.receipt_browse_button.clicked.connect(self.browse_receipt)
        self.receipt_open_button.clicked.connect(self.open_receipt)
        self.receipt_clear_button.clicked.connect(lambda: self._clear_receipt())
        self.kind.currentTextChanged.connect(self._kind_changed)
        self.bill.toggled.connect(lambda checked: self.due_date.setEnabled(
            checked and self.kind.currentText() != "Supplier Credit"
        ))
        self.tax.textChanged.connect(self._update_total)
        self.shipping.textChanged.connect(self._update_total)

    def _build_overview(self) -> None:
        layout = QVBoxLayout(self.overview_tab)
        actions = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        self.show_lines = QCheckBox("Show line totals")
        self.summary = QLabel("No overview loaded.")
        actions.addWidget(self.refresh_button)
        actions.addWidget(self.show_lines)
        actions.addWidget(self.summary, 1)
        layout.addLayout(actions)
        self.register = QTableWidget(0, 6)
        self.register.setHorizontalHeaderLabels(("Date", "Supplier", "Kind", "Reference", "Description / Lines", "Total"))
        self.register.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.register.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.register.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.register, 1)
        self.refresh_button.clicked.connect(self.refresh_overview)
        self.show_lines.toggled.connect(self._render_overview)
        self.register.cellDoubleClicked.connect(lambda *_: self.open_selected())

    def _run(self, action, finished, failed=None) -> None:
        if self.client is None or self.busy:
            return
        self.setEnabled(False)
        def finish(result):
            self.setEnabled(True)
            finished(result)
            # On first open the supplier/category request starts an overview request.
            if self._pending_purchase_id and not self.busy:
                identity, self._pending_purchase_id = self._pending_purchase_id, None
                self.load_purchase(identity)
        def error(exc):
            self.setEnabled(True)
            self._pending_purchase_id = None
            self.status.setText(str(exc))
            if failed:
                failed(exc)
        client = self.client
        self.request = Request(self, lambda: self._with_api(client, action), finish, error)

    @staticmethod
    def _with_api(client, action):
        with api_context(client):
            return action()

    def reload_references(self) -> None:
        if self.store is None:
            return
        self._run(
            lambda: (
                self.store.references("suppliers"),
                self.store.references("categories"),
                self.store.supplier_choices(),
            ),
            self._references_loaded,
        )

    def _references_loaded(self, result) -> None:
        self._suppliers, self._categories, choices = result
        current = self.supplier.currentText()
        self.supplier.clear()
        self.supplier.addItem("")
        for row in choices:
            self.supplier.addItem(row["name"], row.get("id", ""))
        self.supplier.setCurrentText(current)
        self.category.clear()
        self.category.addItem("")
        for row in self._categories:
            if row["active"] and row["name"] not in CHARGE_CATEGORIES:
                self.category.addItem(row["name"], row["id"])
        self.status.setText("Expense suppliers and categories loaded.")
        self._set_edit_enabled(True)
        self.refresh_overview()

    def _set_edit_enabled(self, enabled: bool) -> None:
        for control in (
            self.new_button, self.credit_button, self.duplicate_button, self.save_button, self.supplier,
            self.date, self.reference, self.notes, self.paid_from, self.bill, self.due_date,
            self.category, self.part, self.description, self.pricing_mode, self.quantity, self.price,
            self.add_line_button, self.edit_line_button, self.remove_line_button, self.credit_allocations_button,
            self.tax, self.shipping, self.receipt_browse_button, self.receipt_open_button,
            self.receipt_clear_button,
        ):
            control.setEnabled(enabled)
        self.credit_allocations_button.setEnabled(enabled and self.purchase.kind == "Supplier Credit")

    def _snapshot(self) -> dict:
        return {
            "purchase": purchase_to_dict(self.purchase),
            "supplier_name": self.supplier.currentText(),
            "date": self.date.text(), "reference": self.reference.text(), "notes": self.notes.text(),
            "kind": self.kind.currentText(), "paid_from": self.paid_from.currentText(),
            "bill": self.bill.isChecked(), "due_date": self.due_date.text(),
            "tax": self.tax.text(), "shipping": self.shipping.text(),
            "receipt": self.receipt_path.text(),
        }

    def _write_purchase(self) -> None:
        self.kind.setCurrentText(self.purchase.kind)
        supplier = next((row["name"] for row in self._suppliers if row["id"] == self.purchase.supplier_id), "")
        self.supplier.setCurrentText(supplier)
        self.date.setText(self.purchase.expense_date)
        self.reference.setText(self.purchase.reference)
        self.notes.setText(self.purchase.notes)
        self.paid_from.setCurrentText(self.purchase.paid_from)
        self.bill.setChecked(self.purchase.is_bill)
        self.due_date.setText(self.purchase.due_date)
        self.tax.setText(str(self.purchase.tax) if self.purchase.tax is not None else "")
        self.shipping.setText(str(self.purchase.shipping) if self.purchase.shipping is not None else "")
        self.receipt_path.setText(self.purchase.receipt)
        self._receipt_source = None
        self._render_lines()
        self._kind_changed(self.purchase.kind)
        self._saved_snapshot = self._snapshot()

    def _kind_changed(self, kind: str) -> None:
        credit = kind == "Supplier Credit"
        self.purchase.kind = kind
        self.bill.setEnabled(not credit)
        self.due_date.setEnabled(not credit and self.bill.isChecked())
        self.paid_from.setEnabled(not credit)
        self.credit_allocations_button.setEnabled(credit and self.client is not None)
        if credit:
            self.bill.setChecked(False)
            self.paid_from.setCurrentText(BUSINESS_FUNDS)
            self.due_date.clear()
        self._update_total()

    def _read_header(self) -> None:
        if self.supplier.currentIndex() <= 0:
            raise ValueError("Choose a supplier / payee from the workspace list.")
        name = self.supplier.currentText().strip()
        stored = next((row for row in self._suppliers if row["name"].casefold() == name.casefold()), None)
        # A registry supplier's ID is not an expense-payee ID. Resolve it through the
        # existing API contract before saving, as the Tk workflow does.
        self.purchase.supplier_id = stored["id"] if stored else "pending-supplier"
        self.purchase.expense_date = iso_date(self.date.text())
        self.purchase.reference = self.reference.text().strip()
        self.purchase.notes = self.notes.text().strip()
        self.purchase.kind = self.kind.currentText()
        self.purchase.paid_from = self.paid_from.currentText()
        self.purchase.is_bill = self.bill.isChecked()
        self.purchase.due_date = self.due_date.text().strip()
        self.purchase.tax = money(self.tax.text(), "Tax") if self.tax.text().strip() else None
        self.purchase.shipping = money(self.shipping.text(), "Shipping") if self.shipping.text().strip() else None

    def _line_from_editor(self) -> ExpenseLine:
        category_id = self.category.currentData()
        if not category_id:
            raise ValueError("Choose an expense category.")
        mode = self.pricing_mode.currentText()
        quantity = number(self.quantity.text(), "Quantity", positive=True) if mode == "Per Unit" else None
        line = ExpenseLine(
            category_id=category_id, supplier_part=self.part.text().strip(),
            description=self.description.toPlainText().strip(), pricing_mode=mode,
            quantity=quantity, price=money(self.price.text(), "Price"),
        )
        line.validate()
        return line

    def add_line(self) -> None:
        try:
            line = self._line_from_editor()
            selected = self.lines.currentRow()
            if selected >= 0:
                line.entity_id = self.purchase.lines[selected].entity_id
                self.purchase.lines[selected] = line
            else:
                self.purchase.lines.append(line)
            self._render_lines()
            self.category.setCurrentIndex(0)
            self.part.clear()
            self.description.clear()
            self.pricing_mode.setCurrentText("Per Unit")
            self.quantity.setText("1")
            self.price.clear()
            self.status.setText("Line updated; changes are not saved yet.")
        except ValueError as error:
            self.status.setText(str(error))

    def edit_line(self) -> None:
        index = self.lines.currentRow()
        if index < 0:
            self.status.setText("Select an item to edit.")
            return
        line = self.purchase.lines[index]
        self.part.setText(line.supplier_part)
        self.description.setPlainText(line.description)
        self.category.setCurrentIndex(max(0, self.category.findData(line.category_id)))
        self.pricing_mode.setCurrentText(line.pricing_mode)
        self.quantity.setText(str(line.quantity) if line.quantity is not None else "")
        self.price.setText(str(line.price))

    def remove_line(self) -> None:
        index = self.lines.currentRow()
        if index >= 0:
            self.purchase.lines.pop(index)
            self._render_lines()
            self.status.setText("Line removed; changes are not saved yet.")

    def _render_lines(self) -> None:
        names = {row["id"]: row["name"] for row in self._categories}
        self.lines.setRowCount(len(self.purchase.lines))
        for row, line in enumerate(self.purchase.lines):
            values = (
                line.supplier_part, line.description.replace("\n", " "), line.pricing_mode,
                str(line.quantity) if line.quantity is not None else "", str(line.price),
                f"{line.total:.2f}", names.get(line.category_id, ""),
            )
            for col, value in enumerate(values):
                self.lines.setItem(row, col, QTableWidgetItem(value))
        self._update_total()

    def _update_total(self, *_args) -> None:
        try:
            total = self.purchase.items_total
            total += money(self.tax.text(), "Tax") if self.tax.text().strip() else Decimal("0")
            total += money(self.shipping.text(), "Shipping") if self.shipping.text().strip() else Decimal("0")
            if self.kind.currentText() == "Supplier Credit":
                total = -total
            self.total_label.setText(f"Purchase total: ${total:.2f}")
        except ValueError as error:
            self.total_label.setText(str(error))

    def _new(self, kind: str) -> None:
        if self.dirty and QMessageBox.warning(
            self, "Unsaved Expense", "Discard unsaved changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Discard:
            return
        self.purchase = Purchase(kind=kind)
        self._original = None
        self._write_purchase()
        self.status.setText(f"New {kind.lower()} - not saved.")

    def duplicate_current(self) -> None:
        try:
            self._read_header()
            self.purchase.validate()
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.purchase = self.purchase.duplicate()
        self._original = None
        self._write_purchase()
        self.status.setText("Duplicate draft; review the date and reference before saving.")

    def _save_candidate(self) -> Purchase:
        self._read_header()
        self.purchase.receipt = "" if not self.receipt_path.text().strip() else self.receipt_path.text().strip()
        self.purchase.validate()
        return deepcopy(self.purchase)

    def save(self) -> None:
        if self.store is None or self.busy:
            return
        try:
            candidate = self._save_candidate()
        except ValueError as error:
            self.status.setText(str(error))
            return
        supplier_name = self.supplier.currentText().strip()
        if candidate.supplier_id == "pending-supplier":
            candidate.supplier_id = ""
        receipt_source = self._receipt_source
        store = self.store
        original = deepcopy(self._original)
        self.status.setText("Checking duplicate references...")

        def duplicate_check():
            if not candidate.supplier_id:
                candidate.supplier_id = store.resolve_supplier(supplier_name)
            return store.duplicate_references(candidate)

        def checked(duplicates):
            if duplicates and QMessageBox.question(
                self, "Possible Duplicate",
                f"{len(duplicates)} other purchase(s) use this supplier and reference. Save anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                self.status.setText("Save cancelled.")
                return
            self._save_after_duplicate_check(store, candidate, original, receipt_source, supplier_name)

        self._run(duplicate_check, checked)

    def _save_after_duplicate_check(
        self, store, candidate: Purchase, original: Purchase | None, receipt_source, supplier_name: str,
    ) -> None:
        def write_action():
            if original is not None:
                current = store.load(original.entity_id)
                if current is None:
                    raise ValueError("This purchase is no longer saved. Refresh before retrying.")
                if purchase_to_dict(current) != purchase_to_dict(original):
                    raise ValueError("This purchase changed on another computer. Refresh before saving.")
            if receipt_source is not None:
                root = RemoteFinanceStore(self.client).document_root()
                candidate.receipt = self._store_receipt(receipt_source, root, candidate.expense_date, supplier_name)
            return store.save(candidate)

        def saved(identity):
            if identity is None:
                self.status.setText("Save cancelled.")
                return
            self.purchase = candidate
            self.purchase.entity_id = identity
            self._original = deepcopy(candidate)
            self._write_purchase()
            self.status.setText("Purchase saved.")
            self.refresh_overview()

        self._run(write_action, saved)

    def browse_receipt(self) -> None:
        if self.client is None:
            return
        client = self.client
        self.status.setText("Checking the workspace document folder...")
        self._run(
            lambda: RemoteFinanceStore(client).document_root(),
            self._choose_receipt,
        )

    def _choose_receipt(self, root) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select Receipt")
        if path:
            self._receipt_source = path
            self.receipt_path.setText(path)
            self.status.setText(f"Receipt selected; it will be copied or linked on save. Verified root: {root.name}")
        else:
            self.status.setText("Receipt selection cancelled.")

    @staticmethod
    def _store_receipt(source, root, expense_date: str, supplier_name: str) -> str:
        path = Path(source).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"The receipt file was not found: {path}")
        relative = to_relative(root, path)
        if relative is not None:
            return make_link(path, root)
        folder = ensure_folder(root, receipts_folder(expense_date))
        copied = copy_into_folder(path, folder, f"{expense_date} - {supplier_name} - {path.name}")
        return make_link(copied.path, root)

    def _clear_receipt(self) -> None:
        self.receipt_path.clear()
        self._receipt_source = None
        self.status.setText("Receipt link cleared; save to remove it from this purchase.")

    def open_receipt(self) -> None:
        link = self.receipt_path.text().strip()
        if not link:
            self.status.setText("No receipt is attached.")
            return
        if self._receipt_source is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._receipt_source)))
            return
        if not is_root_relative(link):
            self.status.setText(
                "This receipt is an absolute path outside the shared workspace. It cannot be opened safely here."
            )
            return
        client = self.client
        if client is None:
            return

        def locate():
            root = RemoteFinanceStore(client).document_root()
            path = resolve_link(link, root)
            if not path.is_file():
                raise ValueError("The receipt is missing from the verified workspace document folder.")
            return path

        def opened(path):
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self.status.setText(f"The file could not be opened: {path}")

        self._run(locate, opened)

    def refresh_overview(self) -> None:
        if self.store is None:
            return
        store = self.store
        self.status.setText("Loading purchases...")
        self._run(store.all_purchases, lambda rows: self._overview_loaded(rows))

    def _overview_loaded(self, rows: list[Purchase]) -> None:
        self._purchases = rows
        self._render_overview()
        self.status.setText(f"{len(rows)} purchase(s) loaded from the workspace API.")

    def _render_overview(self, *_args) -> None:
        names = {row["id"]: row["name"] for row in self._suppliers}
        categories = {row["id"]: row["name"] for row in self._categories}
        self.register.setRowCount(0)
        total = Decimal("0")
        for purchase in sorted(self._purchases, key=lambda row: row.expense_date, reverse=True):
            line_rows = expense_rows([purchase], self._suppliers, self._categories)
            total += purchase.signed_total
            if self.show_lines.isChecked():
                display_rows = [(f"{line.line}: {line.description or line.supplier_part}", line.amount)
                                for line in line_rows]
            else:
                display_rows = [(f"{len(purchase.lines)} item(s)", purchase.signed_total)]
            for description, amount in display_rows:
                row = self.register.rowCount()
                self.register.insertRow(row)
                values = (
                    purchase.expense_date, names.get(purchase.supplier_id, "Unknown supplier"),
                    purchase.kind, purchase.reference, description, f"${amount:.2f}",
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, purchase.entity_id)
                    self.register.setItem(row, column, item)
        self.summary.setText(f"{len(self._purchases)} records   |   Net recorded: ${total:.2f}")

    def open_selected(self) -> None:
        row = self.register.currentRow()
        if row < 0:
            return
        identity = self.register.item(row, 0).data(Qt.ItemDataRole.UserRole)
        self.load_purchase(identity)

    def load_purchase(self, identity: str) -> None:
        if self.busy:
            self._pending_purchase_id = identity
            return
        if self.store is None or not self.confirm_close():
            return
        self._run(
            lambda: self.store.load(identity),
            self._purchase_loaded,
        )

    def _purchase_loaded(self, purchase: Purchase | None) -> None:
        if purchase is None:
            self.status.setText("This purchase is no longer saved. Refresh the overview.")
            return
        self.purchase = purchase
        self._original = deepcopy(purchase)
        self._write_purchase()
        self.tabs.setCurrentWidget(self.entry_tab)
        self.status.setText("Purchase loaded for editing.")

    def edit_credit_allocations(self) -> None:
        if self.purchase.kind != "Supplier Credit" or self.store is None:
            return
        try:
            self._read_header()
        except ValueError as error:
            self.status.setText(str(error))
            return
        supplier_purchases = [
            item for item in self._purchases
            if item.kind == "Expense" and item.supplier_id == self.purchase.supplier_id
        ]
        if not supplier_purchases:
            self.status.setText("Save or load an expense from this supplier before adding an allocation.")
            return
        dialog = CreditAllocationDialog(self, supplier_purchases, self.purchase.credit_allocations)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.purchase.credit_allocations = dialog.allocations
            try:
                self.purchase.validate()
            except ValueError as error:
                self.status.setText(str(error))
                return
            self.status.setText("Credit allocations changed; Save to apply them.")


class CreditAllocationDialog(QDialog):
    """Small, validated editor for supplier-credit links and noncash applications."""

    def __init__(self, parent, purchases: list[Purchase], allocations: list[CreditAllocation]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Supplier Credit Links / Applications")
        self.purchases = purchases
        self.allocations = deepcopy(allocations)
        form = QFormLayout(self)
        self.target = QComboBox()
        for purchase in purchases:
            self.target.addItem(
                f"{purchase.expense_date} | {purchase.reference or '(no reference)'} | "
                f"${purchase.total:.2f}", purchase.entity_id,
            )
        self.purpose = QComboBox()
        self.purpose.addItems(("Related Purchase", "Applied to Purchase"))
        self.amount = QLineEdit()
        self.applied_date = QLineEdit()
        self.listing = QTableWidget(0, 4)
        self.listing.setHorizontalHeaderLabels(("Purchase", "Purpose", "Amount", "Applied Date"))
        self.add = QPushButton("Add / Replace")
        self.remove = QPushButton("Remove Selected")
        self.ok = QPushButton("OK")
        self.cancel = QPushButton("Cancel")
        form.addRow(QLabel(
            "Related Purchase links the original cost, not payment. Applied to Purchase records "
            "noncash settlement; bank refunds are matched separately in Finance."
        ))
        form.addRow("Purchase", self.target)
        form.addRow("Purpose", self.purpose)
        form.addRow("Positive amount", self.amount)
        form.addRow("Applied date (applications only)", self.applied_date)
        form.addRow(self.listing)
        row = QHBoxLayout()
        for control in (self.add, self.remove):
            row.addWidget(control)
        form.addRow(row)
        buttons = QDialogButtonBox()
        buttons.addButton(self.ok, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(self.cancel, QDialogButtonBox.ButtonRole.RejectRole)
        form.addRow(buttons)
        self.add.clicked.connect(self._add)
        self.remove.clicked.connect(self._remove)
        self.ok.clicked.connect(self.accept)
        self.cancel.clicked.connect(self.reject)
        self._render()

    def _add(self) -> None:
        try:
            if self.target.currentIndex() < 0:
                raise ValueError("Choose a purchase from the same supplier.")
            purpose = self.purpose.currentText()
            allocation = CreditAllocation(
                self.target.currentData(), money(self.amount.text(), "Allocation amount"), purpose,
                self.applied_date.text().strip() if purpose == "Applied to Purchase" else "",
            )
            allocation.validate()
            self.allocations = [
                item for item in self.allocations
                if (item.purchase_id, item.purpose) != (allocation.purchase_id, allocation.purpose)
            ]
            self.allocations.append(allocation)
            self._render()
        except ValueError as error:
            QMessageBox.warning(self, "Credit Allocation", str(error))

    def _remove(self) -> None:
        row = self.listing.currentRow()
        if row >= 0:
            self.allocations.pop(row)
            self._render()

    def _render(self) -> None:
        labels = {p.entity_id: f"{p.expense_date} {p.reference}".strip() for p in self.purchases}
        self.listing.setRowCount(len(self.allocations))
        for index, allocation in enumerate(self.allocations):
            values = (
                labels.get(allocation.purchase_id, allocation.purchase_id), allocation.purpose,
                f"${allocation.amount:.2f}", allocation.applied_date,
            )
            for column, value in enumerate(values):
                self.listing.setItem(index, column, QTableWidgetItem(value))
