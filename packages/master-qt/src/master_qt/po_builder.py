"""Qt Purchase Order Builder using the existing PO API and model."""

from copy import deepcopy
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QModelIndex, QPoint, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QAction, QPalette
from PySide6.QtWidgets import (
    QComboBox, QCompleter, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSizePolicy, QTableWidgetItem, QVBoxLayout, QWidget,
)

import qtawesome  # after PySide6, so QtAwesome's qtpy layer binds to the same Qt
from erp_api.client import ApiClient, RemotePurchaseOrderStore
from part_builder.part_model import PartBuild
from po_builder.folders import customer_documents, ensure_purchase_order_folder_by_id, purchase_order_target
from po_builder.persistence import (
    DueDateChange, DueDateHistoryEntry, OrderAction, OrderActionEntry, QuantityChange, QuantityHistoryEntry,
)
from po_builder.po_model import (
    ORDER_TYPES, PurchaseOrder, PurchaseOrderLineItem, optional_unit_price, without_typed_release_suffix,
)
from qms_common.database import DatabaseError
from qms_common.document_store import (
    DocumentRootNotConfigured, DocumentRootUnavailable, DocumentStoreError, current_document_root,
)
from qms_common.documents import add_documents, describe_added
from qms_common.number_input import positive_whole_number
from qms_common.part_stock import part_key
from qms_common.record_folders import PURCHASE_ORDER, move_record_folder, planned_move
from qms_common.session_core import jsonable

from .document_panel import DocumentList, DocumentSource, DocumentStrip
from .editing import BuilderPage, RefreshCombo, confirm_discard
from .date_field import DateField
from .opening import open_local_or_alert
from .part_search import PartCompleter, load_active_part, pick_active_part
from .requests import RequestOwner, api_context
from .widgets import PO_CUSTOMER_FILTER, ColumnMemory, ElidedLabel, RecordPicker, hint, menu_button, table

LINE_ACTIONS = (
    ("ph.trash-light", "Remove", "Remove the selected line from this PO."),
    ("ph.currency-dollar-light", "Edit Unit Price...", "Change the unit price of the selected line."),
    ("ph.hash-light", "Change Quantity...",
     "Change the ordered quantity of the selected line(s); saved to the PO at once."),
    ("ph.calendar-blank-light", "Change Due Date...", "Reschedule the selected line(s); saved to the PO at once."),
    ("ph.prohibit-light", "Cancel / Review Line...", "Place or finalize a cancellation hold on the selected line."),
)


def lookup_entry_unit_price(
    client: ApiClient, blanket_id: str, customer: str, part: str, revision: str, quantity: int | None,
) -> float | None:
    if blanket_id:
        blanket = read_purchase_order(client, blanket_id)
        if blanket.order_type != "Blanket":
            raise ValueError("The selected parent is no longer a saved Blanket. Select another parent.")
        key = part_key(customer, part, revision)
        for line in blanket.line_items:
            if part_key(blanket.customer, line.part_number, line.revision) != key:
                continue
            if line.unit_price is not None:
                return line.unit_price
            match = client.quote_line_price(blanket.customer, line.part_number, line.revision, line.quantity)
            if match is not None:
                return float(match["price_each"])
    if quantity is None:
        return None
    match = client.quote_line_price(customer, part, revision, quantity)
    return float(match["price_each"]) if match is not None else None


class LineChangeDialog(QDialog):
    """Shared parts of the audited PO line changes: supporting files, history and Save button."""

    def __init__(self, parent: QWidget, title: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.supporting_files: list[Path] = []

    def add_files_group(self, layout: QVBoxLayout) -> None:
        files_group = QGroupBox("Supporting files (optional)")
        files_layout = QVBoxLayout(files_group)
        self.file_list = QListWidget()
        self.file_list.setMaximumHeight(96)
        files_layout.addWidget(self.file_list)
        file_buttons = QHBoxLayout()
        browse = QPushButton("Browse...")
        browse.clicked.connect(self.browse_files)
        remove = QPushButton("Remove Selected")
        remove.clicked.connect(self.remove_files)
        file_buttons.addWidget(browse)
        file_buttons.addWidget(remove)
        file_buttons.addStretch(1)
        files_layout.addLayout(file_buttons)
        layout.addWidget(files_group)

    def add_history_and_buttons(
        self, layout: QVBoxLayout, history: str, note: str, save_text: str, employee_id: str,
    ) -> None:
        layout.addWidget(QLabel("Change history (newest first)"))
        self.history = QPlainTextEdit()
        self.history.setReadOnly(True)
        self.history.setMaximumHeight(150)
        self.history.setPlainText(history)
        layout.addWidget(self.history)
        layout.addWidget(QLabel(note))
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
        )
        self.save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setText(save_text)
        self.save_button.setEnabled(bool(employee_id))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.setMinimumWidth(600)

    @staticmethod
    def history_lines(lines: list[PurchaseOrderLineItem], history: list, describe) -> list[str]:
        entries = []
        multiple = len(lines) > 1
        for line, item in history:
            when = datetime.fromisoformat(item.changed_at).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            part = f"{line.part_number} Rev {line.revision}  |  " if multiple else ""
            entries.append(f"{when}  |  {part}{item.employee_name or item.employee_id}  |  {describe(item)}")
            if item.documents:
                entries.append(f"    Files: {', '.join(item.documents)}")
        return entries

    def browse_files(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileNames(self, "Add Supporting Files")
        self.add_files([Path(path) for path in chosen])

    def add_files(self, paths: list[Path]) -> None:
        known = {path.resolve() for path in self.supporting_files}
        for path in paths:
            if not path.is_file():
                QMessageBox.warning(self, "Supporting Files", f"Select an existing file:\n{path}")
            elif path.resolve() not in known:
                self.supporting_files.append(path.resolve())
                known.add(path.resolve())
                self.file_list.addItem(path.name)

    def remove_files(self) -> None:
        rows = sorted((self.file_list.row(item) for item in self.file_list.selectedItems()), reverse=True)
        for row in rows:
            self.supporting_files.pop(row)
            self.file_list.takeItem(row)


class DueDateDialog(LineChangeDialog):
    def __init__(
        self, parent: QWidget, order: PurchaseOrder, lines: list[PurchaseOrderLineItem],
        history: list[tuple[PurchaseOrderLineItem, DueDateHistoryEntry]], employee_id: str, employee_name: str,
    ) -> None:
        super().__init__(parent, "Change Due Date")
        self.new_due_date = ""
        layout = QVBoxLayout(self)
        if len(lines) == 1:
            line = lines[0]
            summary = (
                f"PO {order.display_number}  |  {line.part_number} Rev {line.revision}"
                f"  |  Current due date: {line.due_date}"
            )
        else:
            summary = f"PO {order.display_number}  |  {len(lines)} lines selected"
        layout.addWidget(QLabel(summary))
        if len(lines) > 1:
            selected = QListWidget()
            selected.setMaximumHeight(120)
            for line in lines:
                selected.addItem(f"{line.part_number} Rev {line.revision}  |  Qty {line.quantity}"
                                 f"  |  Current due date: {line.due_date}")
            layout.addWidget(selected)

        actor = employee_name or employee_id
        layout.addWidget(QLabel(
            f"Employee: {actor}" if employee_id else "Sign in as an employee to change the due date."
        ))
        form = QFormLayout()
        self.date_field = DateField("", parent=self)
        form.addRow("New due date (YYYY-MM-DD)", self.date_field)
        layout.addLayout(form)
        self.add_files_group(layout)
        self.add_history_and_buttons(
            layout, self.format_history(lines, history),
            "Saving changes the PO only. Review affected travelers in Job Builder.",
            "Save Date Change", employee_id,
        )

    @staticmethod
    def format_history(
        lines: list[PurchaseOrderLineItem], history: list[tuple[PurchaseOrderLineItem, DueDateHistoryEntry]],
    ) -> str:
        if not history:
            return "No date changes recorded."
        return "\n".join(LineChangeDialog.history_lines(
            lines, history, lambda item: f"{item.old_date} -> {item.new_date}",
        ))

    def accept(self) -> None:
        value = self.date_field.text().strip()
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError
        except ValueError:
            QMessageBox.warning(self, "Change Due Date", "Enter a valid date in YYYY-MM-DD format.")
            self.date_field.setFocus()
            return
        if not self.save_button.isEnabled():
            return
        self.new_due_date = parsed.isoformat()
        super().accept()


class QuantityDialog(LineChangeDialog):
    """One new-quantity box per selected line; unit prices stay as they are."""

    def __init__(
        self, parent: QWidget, order: PurchaseOrder, lines: list[PurchaseOrderLineItem],
        history: list[tuple[PurchaseOrderLineItem, QuantityHistoryEntry]], employee_id: str, employee_name: str,
    ) -> None:
        super().__init__(parent, "Change Quantity")
        self.lines = lines
        self.new_quantities: dict[str, int] = {}
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            f"PO {order.display_number}  |  "
            + ("1 line selected" if len(lines) == 1 else f"{len(lines)} lines selected")
        ))
        actor = employee_name or employee_id
        layout.addWidget(QLabel(
            f"Employee: {actor}" if employee_id else "Sign in as an employee to change the quantity."
        ))
        form = QFormLayout()
        self.quantity_fields: dict[str, QLineEdit] = {}
        for line in lines:
            field = QLineEdit(str(line.quantity))
            field.setAccessibleName(f"New quantity for {line.part_number} Rev {line.revision}")
            form.addRow(f"{line.part_number} Rev {line.revision}  (now {line.quantity})", field)
            self.quantity_fields[line.entity_id] = field
        layout.addLayout(form)
        self.add_files_group(layout)
        self.add_history_and_buttons(
            layout, self.format_history(lines, history),
            "Saving changes the PO only and keeps each line's unit price.\n"
            "Review affected travelers in Job Builder and material plans in Material Planner.",
            "Save Quantity Change", employee_id,
        )

    @staticmethod
    def format_history(
        lines: list[PurchaseOrderLineItem], history: list[tuple[PurchaseOrderLineItem, QuantityHistoryEntry]],
    ) -> str:
        if not history:
            return "No quantity changes recorded."
        return "\n".join(LineChangeDialog.history_lines(
            lines, history, lambda item: f"Qty {item.old_quantity} -> {item.new_quantity}",
        ))

    def accept(self) -> None:
        quantities = {}
        for line in self.lines:
            field = self.quantity_fields[line.entity_id]
            try:
                quantity = positive_whole_number(field.text(), f"Quantity for {line.part_number} Rev {line.revision}")
            except ValueError as error:
                QMessageBox.warning(self, "Change Quantity", str(error))
                field.setFocus()
                return
            if quantity != line.quantity:
                quantities[line.entity_id] = quantity
        if not quantities:
            QMessageBox.warning(self, "Change Quantity", "Enter a different quantity for at least one line.")
            return
        if not self.save_button.isEnabled():
            return
        self.new_quantities = quantities
        super().accept()


def file_supporting_files(client: ApiClient, order_id: str, paths: list[Path], filed: list[str], what: str) -> None:
    """Copy supporting files into the PO folder, adding the stored names to ``filed``."""
    if not paths:
        return
    try:
        folder = purchase_order_folder(client, order_id)
        results = add_documents(folder, paths, folder)
    except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
        raise ValueError(f"{what} not changed. Check the supporting files:\n{error}") from error
    filed.extend(item.result.path.name for item in results if item.result)
    if any(item.result is None for item in results):
        raise ValueError(f"{what} not changed. Check the supporting files:\n" + describe_added(results, folder))


def list_customer_documents(client: ApiClient, po_id: str) -> DocumentList:
    if not po_id:
        return DocumentList([], "Drop or add the customer's PO PDF now; it will be copied into the order folder on Save.")
    try:
        with api_context(client):
            documents = customer_documents(current_document_root(), po_id)
    except (DocumentStoreError, DatabaseError, OSError):
        return DocumentList([], "Set up the document folder (Database > Document Folder...) to keep documents.")
    if documents:
        return DocumentList(documents, f"{len(documents)} document(s) in {documents[0].parent}")
    return DocumentList([], "No customer documents on file - drop the customer's PO PDF here.", True)


def purchase_order_folder(client: ApiClient, po_id: str) -> Path:
    with api_context(client):
        return ensure_purchase_order_folder_by_id(current_document_root(), po_id)


CUSTOMER_DOCUMENTS = DocumentSource(
    title="Customer Documents", noun="document", add_label="Add Documents...", save_first="Save the PO first.",
    listing=list_customer_documents, folder=purchase_order_folder,
    remove_question="Permanently delete these stored document copies from this PO?",
    remove_note=(
        "This cannot be undone and affects the shared document folder on all computers. "
        "Original source files are left untouched."
    ),
    misplaced="The selected document is no longer a file in this PO's folder.",
    pending=True,
    pending_message=(
        "{count} document(s) pending - copied into the order folder on Save. "
        "Keep the source files in place until saved."
    ),
)


def read_purchase_order(client: ApiClient, entity_id: str) -> PurchaseOrder:
    order = client.purchase_order(entity_id)
    if order is None:
        raise ValueError("This purchase order no longer exists. Open the PO list again.")
    return order


def description_key(line: PurchaseOrderLineItem) -> str:
    return line.part_build_id or unlinked_part_key(line.part_number, line.revision)


def unlinked_part_key(part_number: str, revision: str) -> str:
    return f"{part_number.strip().casefold()}\n{revision.strip().casefold()}"


def line_descriptions(client: ApiClient, order: PurchaseOrder) -> dict[str, str]:
    """Each line's part description, from its linked part build or, for older unlinked lines, a matching one."""
    if not order.line_items:
        return {}
    by_key: dict[str, str] = {}
    customer = order.customer.strip().casefold()
    for row in client.part_build_summaries(include_obsolete=True):
        description = row.get("description", "")
        by_key[row["id"]] = description
        if row["customer"].strip().casefold() == customer:
            by_key.setdefault(unlinked_part_key(row["part_number"], row["revision"]), description)
    keys = {description_key(line) for line in order.line_items}
    return {key: by_key[key] for key in keys if by_key.get(key)}


def save_order(client: ApiClient, draft: PurchaseOrder, baseline: PurchaseOrder | None) -> PurchaseOrder:
    if baseline:
        removed = {line.entity_id for line in baseline.line_items} - {line.entity_id for line in draft.line_items}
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
    return client.save_purchase_order(draft, as_new=baseline is None, baseline=baseline)


def check_save_requirements(
    client: ApiClient, draft: PurchaseOrder, baseline: PurchaseOrder | None,
) -> tuple[bool, list[PartBuild]]:
    customer = client.customer_by_name(draft.customer)
    registered = customer is not None and customer.is_customer
    old_lines: dict[str, PurchaseOrderLineItem] = {}
    if baseline is not None:
        current = read_purchase_order(client, baseline.entity_id)
        if current != baseline:
            raise ValueError("This PO has changed. Reopen it before saving.")
        old_lines = {line.entity_id: line for line in current.line_items}
        for line in draft.line_items:
            old_line = old_lines.get(line.entity_id)
            if old_line and old_line.due_date != line.due_date:
                raise ValueError("A saved due date differs from this copy. Reopen the PO and use Change Due Date.")

    cache: dict[str, PartBuild | None] = {}

    def load(entity_id: str) -> PartBuild | None:
        if entity_id not in cache:
            cache[entity_id] = client.part_build(entity_id)
        return cache[entity_id]

    obsolete: dict[tuple[str, str], PartBuild] = {}
    summaries: list[dict[str, str]] | None = None

    def check_build(build: PartBuild) -> None:
        for component, _quantity in build.component_requirements(load):
            if component.is_obsolete:
                obsolete[(component.entity_id, component.status_changed_at)] = component

    for line in draft.line_items:
        old_line = old_lines.get(line.entity_id)
        if baseline is not None and baseline.customer == draft.customer and old_line == line:
            continue
        if line.part_build_id:
            build = load(line.part_build_id)
            if build is None:
                raise ValueError("The linked part build no longer exists. Choose another part.")
            check_build(build)
            continue
        if summaries is None:
            summaries = client.part_build_summaries(include_obsolete=True)
        identity = tuple(value.strip().casefold() for value in (draft.customer, line.part_number, line.revision))
        matches = [
            row for row in summaries
            if row["status"] == "Obsolete"
            and tuple(row[key].strip().casefold() for key in ("customer", "part_number", "revision")) == identity
        ]
        for row in matches:
            build = load(row["id"])
            if build is None:
                raise ValueError("The matching obsolete part build no longer exists. Refresh and retry.")
            check_build(build)
    return registered, list(obsolete.values())


class PricePreviewTimer(RequestOwner, QTimer):
    """A pending price lookup must not block the page's next part selection."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setSingleShot(True)
        self.setInterval(250)


class PurchaseOrderBuilderPage(BuilderPage):
    session_key = "po_builder.purchase_order"

    def __init__(self, client: ApiClient | None = None, employee_id: str = "", employee_name: str = "") -> None:
        super().__init__(client)
        self.employee_id, self.employee_name = employee_id, employee_name
        self.po_store = RemotePurchaseOrderStore(client) if client is not None else None
        self.baseline: PurchaseOrder | None = None
        self.part_id = ""
        self.part_description = ""
        self.line_descriptions: dict[str, str] = {}
        self.purchase_order: PurchaseOrder | None = None
        self.picker: RecordPicker | None = None
        self.delete_action: QAction | None = None
        self.obsolete_part_approvals: set[tuple[str, str]] = set()
        self.actions: dict[str, QPushButton | QAction] = {}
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
        self.po_search = RefreshCombo(
            (lambda: client.purchase_order_summaries()) if client else None,
            self.set_po_search_choices, lambda error: self.notice.setText(f"PO search: {error}"),
            editable=True,
        )
        self.po_search.setMinimumWidth(130)
        self.po_search.lineEdit().setAccessibleName("Search saved PO by number or customer")
        self.po_search.lineEdit().setPlaceholderText("Find PO # or customer")
        self.po_search.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.po_search.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.po_search.activated.connect(self.select_po_search_result)
        toolbar.addWidget(self.po_search)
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
        self.customer = RefreshCombo(
            (lambda: client.customer_summaries(customers_only=True, active_only=True)) if client else None,
            self.set_customer_choices, lambda error: self.notice.setText(f"Customer lookup: {error}"),
            editable=True,
        )
        self.customer.setEnabled(client is not None)
        self.customer.setMinimumContentsLength(10)
        self.customer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.customer.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.customer.setAccessibleName("Customer")
        self.customer.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.customer.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.date_received = self.date_field("Date received")
        self.order_type = QComboBox()
        self.order_type.addItems(ORDER_TYPES)
        self.order_type.setAccessibleName("Order type")
        self.order_type.setEnabled(client is not None)
        self.blanket = RefreshCombo(
            (lambda: client.purchase_order_summaries()) if client else None,
            self.set_blanket_choices, lambda error: self.notice.setText(f"Parent Blanket lookup: {error}"),
            editable=True,
        )
        self.blanket.setAccessibleName("Parent Blanket")
        self.blanket.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.blanket.setMinimumContentsLength(12)
        self.blanket.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.blanket.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.blanket.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.blanket.setEnabled(client is not None)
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

        # Files dropped anywhere on the page become customer documents, as in the Tk builder.
        documents_strip = DocumentStrip(client, CUSTOMER_DOCUMENTS, drop_area=body)
        self.documents = documents_strip.panel
        self.documents.pending_added.connect(self.mark_dirty)
        layout.addWidget(documents_strip)

        add_line = QGroupBox("Add PO Line")
        add_layout = QGridLayout(add_line)
        add_layout.setContentsMargins(12, 18, 12, 12)
        add_layout.setHorizontalSpacing(12)
        add_layout.setVerticalSpacing(8)
        self.part_number = self.field("Part number")
        self.revision = self.field("Revision")
        self.revision.setReadOnly(True)
        self.quantity = self.field("Quantity")
        self.due_date = self.date_field("Due date")
        self.unit_price = self.field("Unit price")
        self.unit_price.setPlaceholderText("Quoted price")
        self.unit_price.setToolTip("Optional manual override. Leave blank to use the previewed quote or Blanket price.")
        self.part_completer = PartCompleter(
            self, self.part_number, self.customer.currentText, lambda key: load_active_part(self, key, self.stage),
        )
        self.part_customer = ""
        self.entry_fields = (self.part_number, self.revision, self.quantity, self.due_date, self.unit_price)
        self.part_number_label = QLabel("Part #")
        self.revision_label = QLabel("Rev")
        self.quantity_label = QLabel("Qty")
        self.due_date_label = QLabel("Due Date")
        self.unit_price_label = QLabel("Unit Price")
        add_layout.addWidget(self.unavailable_button("Load Part Build..."), 0, 0)
        add_layout.addWidget(self.part_number_label, 0, 1)
        add_layout.addWidget(self.part_number, 0, 2)
        add_layout.addWidget(self.revision_label, 0, 3)
        add_layout.addWidget(self.revision, 0, 4)
        add_layout.addWidget(self.quantity_label, 0, 5)
        add_layout.addWidget(self.quantity, 0, 6)
        self.part_build_label = ElidedLabel()
        add_layout.addWidget(self.part_build_label, 1, 0)
        add_layout.addWidget(self.due_date_label, 1, 1)
        add_layout.addWidget(self.due_date, 1, 2)
        add_layout.addWidget(self.unit_price_label, 1, 3)
        add_layout.addWidget(self.unit_price, 1, 4)
        entry_buttons = QHBoxLayout()
        entry_buttons.addWidget(self.unavailable_button("Add to PO"))
        entry_buttons.addWidget(self.unavailable_button("Clear Entry"))
        add_layout.addLayout(entry_buttons, 1, 5, 1, 2)
        self.unit_price_preview = hint("Select a saved part build to preview its price.")
        add_layout.addWidget(self.unit_price_preview, 2, 1, 1, 6)
        self.price_preview_timer = PricePreviewTimer(self)
        self.price_preview_timer.timeout.connect(self.refresh_price_preview)
        add_layout.setColumnStretch(2, 3)
        add_layout.setColumnStretch(4, 1)
        add_layout.setColumnStretch(6, 1)
        layout.addWidget(add_line)

        lines_group = QGroupBox("PO Lines")
        lines_layout = QVBoxLayout(lines_group)
        lines_layout.setContentsMargins(12, 18, 12, 12)
        self.lines = table(["Part #", "Revision", "Qty", "Unit Price", "Due Date", "Description"], multiple=True)
        self.line_columns = ColumnMemory(self.lines, "po_builder/lines", (140, 80, 70, 100, 110, 280))
        self.lines.itemSelectionChanged.connect(self.update_line_actions)
        self.lines.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.lines.customContextMenuRequested.connect(self.line_menu_at)
        lines_layout.addWidget(self.lines)
        self.line_menu = QMenu("Line Actions", self)
        self.line_menu.setToolTipsVisible(True)
        self.line_menu.aboutToShow.connect(self.refresh_line_icons)
        for glyph, name, detail in LINE_ACTIONS:
            action = self.line_menu.addAction(name)
            action.setData(glyph)
            action.setToolTip(detail)
            action.setEnabled(False)
            self.actions[name] = action
        self.refresh_line_icons()
        actions_row = QHBoxLayout()
        self.line_menu_button = menu_button(self.line_menu)
        self.line_menu_button.setEnabled(client is not None)
        actions_row.addWidget(self.line_menu_button)
        menu_hint = hint("Right-click a line for the same actions.")
        menu_hint.setWordWrap(False)
        actions_row.addWidget(menu_hint)
        actions_row.addStretch(1)
        lines_layout.addLayout(actions_row)
        layout.addWidget(lines_group, 1)
        self.setWidget(body)

        if client is not None:
            self.actions["New PO"].clicked.connect(self.new)
            self.actions["New PO"].setToolTip("")
            self.actions["Documents..."].clicked.connect(self.open_documents)
            self.actions["Documents..."].setEnabled(True)
            self.actions["Documents..."].setToolTip("Open this PO's document folder.")
            for field in (self.po_number, self.date_received):
                field.textChanged.connect(self.mark_dirty)
            self.customer.currentTextChanged.connect(self.customer_changed)
            self.order_type.currentTextChanged.connect(self.order_type_changed)
            self.blanket.currentTextChanged.connect(self.blanket_changed)
            self.part_number.textEdited.connect(self.unlink_part)
            self.part_number.textEdited.connect(self.revision.clear)
            self.revision.textEdited.connect(self.unlink_part)
            self.editor_actions = {
                "Save": self.save, "Add to PO": self.add_line,
                "Load Part Build...": lambda: pick_active_part(self, self.customer.currentText(), self.stage),
                "Remove": self.remove, "Edit Unit Price...": self.edit_price,
                "Change Quantity...": self.change_quantity,
                "Change Due Date...": self.reschedule, "Cancel / Review Line...": self.cancel_line,
                "Clear Entry": self.clear_entry,
            }
            for name, action in self.editor_actions.items():
                control = self.actions[name]
                if isinstance(control, QAction):
                    control.triggered.connect(lambda checked=False, fn=action: fn())
                else:
                    control.clicked.connect(lambda checked=False, fn=action: fn())
                    control.setToolTip("")
            for field in self.entry_fields:
                field.textChanged.connect(self.update_line_actions)
            self.customer.currentTextChanged.connect(self.schedule_price_preview)
            self.part_number.textChanged.connect(self.schedule_price_preview)
            self.revision.textChanged.connect(self.schedule_price_preview)
            self.quantity.textChanged.connect(self.schedule_price_preview)
            self.load_newest()

    def update_line_actions(self) -> None:
        action = self.actions.get("Cancel / Review Line...")
        if action is not None:
            action.setEnabled(
                self.client is not None and not self.is_new and not self.dirty and not self.entry_pending()
                and not self.documents.pending and len(self.lines.selectionModel().selectedRows()) == 1
                and self.purchase_order is not None and self.purchase_order.order_type != "Blanket"
                and not self.busy
            )
        self.update_entry_actions()

    def select_lines(self, line_ids: set[str]) -> None:
        selection = QItemSelection()
        model = self.lines.model()
        for row, line in enumerate(self.purchase_order.line_items):
            if line.entity_id in line_ids:
                selection.select(model.index(row, 0), model.index(row, model.columnCount() - 1))
        self.lines.selectionModel().select(
            selection, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
        )

    def update_entry_actions(self) -> None:
        action = self.actions.get("Add to PO")
        if action is not None:
            action.setEnabled(self.client is not None and bool(self.part_id) and not self.busy)

    def mark_dirty(self) -> None:
        super().mark_dirty()
        self.update_line_actions()

    def customer_changed(self, text: str) -> None:
        if self.part_id and self.part_customer and text.strip().casefold() != self.part_customer.casefold():
            self.unlink_part()
        self.mark_dirty()

    def order_type_changed(self, order_type: str) -> None:
        is_release = order_type == "Release"
        if (
            is_release and self.purchase_order is not None
            and self.purchase_order.order_type != "Release"
        ):
            with QSignalBlocker(self.blanket), QSignalBlocker(self.blanket.lineEdit()):
                self.blanket.setCurrentIndex(-1)
                self.blanket.setEditText("")
        self.blanket_label.setVisible(is_release)
        self.blanket.setVisible(is_release)
        self.blanket.setEnabled(self.client is not None and is_release)
        self.mark_dirty()

    def blanket_changed(self, _text: str) -> None:
        if self.order_type.currentText() == "Release" and self.blanket.currentText() == self.blanket.itemText(
            self.blanket.currentIndex()
        ):
            customer = self.blanket.currentData(Qt.ItemDataRole.UserRole + 1)
            if customer and self.customer.currentText().strip().casefold() != str(customer).casefold():
                self.customer.setCurrentText(str(customer))
        self.mark_dirty()

    def set_customer_choices(self, rows: list[dict[str, str]]) -> None:
        current = self.customer.currentText()
        with QSignalBlocker(self.customer), QSignalBlocker(self.customer.lineEdit()):
            self.customer.clear()
            for row in rows:
                self.customer.addItem(row["name"], row["id"])
            self.customer.setCurrentIndex(self.customer.findText(current, Qt.MatchFlag.MatchFixedString))
            self.customer.setEditText(current)

    def set_po_search_choices(self, rows: list[dict[str, str]]) -> None:
        current = self.po_search.currentText()
        with QSignalBlocker(self.po_search), QSignalBlocker(self.po_search.lineEdit()):
            self.po_search.clear()
            for row in rows:
                label = (
                    f"{row['display_number']} | {row['customer']} | {row['date_received']} "
                    f"[{row['id'][:8]}]"
                )
                self.po_search.addItem(label, row["id"])
            self.po_search.setCurrentIndex(-1)
            self.po_search.setEditText(current)

    def select_po_search_result(self, index: int) -> None:
        entity_id = self.po_search.itemData(index)
        if entity_id:
            self.po_search.setCurrentText("")
            self.load_purchase_order(str(entity_id))

    def set_blanket_choices(self, rows: list[dict[str, str]]) -> None:
        current_text = self.blanket.currentText()
        current_index = self.blanket.currentIndex()
        current_id = (
            self.blanket.currentData()
            if current_index >= 0 and current_text == self.blanket.itemText(current_index) else None
        )
        with QSignalBlocker(self.blanket), QSignalBlocker(self.blanket.lineEdit()):
            self.blanket.clear()
            found = False
            for row in rows:
                if row["order_type"] != "Blanket" or (
                    self.purchase_order is not None and row["id"] == self.purchase_order.entity_id
                ):
                    continue
                label = f"{row['display_number']} | {row['customer']} [{row['id'][:8]}]"
                self.blanket.addItem(label, row["id"])
                self.blanket.setItemData(self.blanket.count() - 1, row["customer"], Qt.ItemDataRole.UserRole + 1)
                found = found or row["id"] == current_id
            if current_id and not found and self.purchase_order is not None:
                label = (
                    f"{self.purchase_order.blanket_po_number or current_id} | "
                    f"{self.purchase_order.customer} [{str(current_id)[:8]}]"
                )
                self.blanket.addItem(label, current_id)
                self.blanket.setItemData(
                    self.blanket.count() - 1, self.purchase_order.customer, Qt.ItemDataRole.UserRole + 1,
                )
            index = self.blanket.findData(current_id)
            if index >= 0:
                self.blanket.setCurrentIndex(index)
            else:
                self.blanket.setCurrentIndex(-1)
                self.blanket.setEditText(current_text)

    def selected_blanket_id(self) -> str:
        if self.order_type.currentText() != "Release":
            return ""
        index = self.blanket.currentIndex()
        if index < 0 or self.blanket.currentText() != self.blanket.itemText(index):
            return ""
        entity_id = self.blanket.currentData()
        return str(entity_id) if entity_id else ""

    def schedule_price_preview(self, *_args) -> None:
        self.price_preview_timer.start()

    def refresh_price_preview(self) -> None:
        client = self.client
        part = self.part_number.text().strip()
        if not self.part_id or not part:
            self.unit_price_preview.setText("Select a saved part build to preview its price.")
            return
        customer = self.customer.currentText().strip()
        if not customer:
            self.unit_price_preview.setText("Choose a customer to preview a price.")
            return
        quantity: int | None = None
        quantity_text = self.quantity.text().strip()
        if quantity_text:
            try:
                quantity = positive_whole_number(quantity_text, "Quantity")
            except ValueError:
                self.unit_price_preview.setText("Enter a valid quantity to preview quoted pricing.")
                return
        blanket_id = self.selected_blanket_id()
        if not blanket_id and quantity is None:
            self.unit_price_preview.setText("Enter a quantity to preview quoted pricing.")
            return
        if client is None:
            return
        revision = self.revision.text().strip()
        context = (self.part_id, customer, part, revision, quantity_text, blanket_id)
        if self.busy or self.price_preview_timer.busy:
            self.price_preview_timer.start()
            return
        self.unit_price_preview.setText("Looking up price...")

        def is_current() -> bool:
            return context == (
                self.part_id, self.customer.currentText().strip(), self.part_number.text().strip(),
                self.revision.text().strip(), self.quantity.text().strip(), self.selected_blanket_id(),
            )

        def loaded(price: float | None) -> None:
            if not is_current():
                return
            self.unit_price_preview.setText(
                f"Price preview: ${price:,.2f} per unit."
                if price is not None else "No matching price found; the unit price will be blank unless entered."
            )

        def failed(error: Exception) -> None:
            if is_current():
                self.unit_price_preview.setText(f"Price lookup failed: {error}")

        self.price_preview_timer.launch(
            lambda: lookup_entry_unit_price(client, blanket_id, customer, part, revision, quantity),
            loaded, failed,
        )

    def refresh_line_icons(self) -> None:
        palette = self.lines.palette()
        color = palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Text)
        disabled = palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
        for action in self.line_menu.actions():
            action.setIcon(qtawesome.icon(action.data(), color=color, color_disabled=disabled))

    def line_menu_at(self, position: QPoint) -> None:
        if not self.line_menu_button.isEnabled():
            return
        row = self.lines.rowAt(position.y())
        if row >= 0 and not self.lines.selectionModel().isRowSelected(row, QModelIndex()):
            self.lines.selectRow(row)
        self.line_menu.popup(self.lines.viewport().mapToGlobal(position))

    def open_documents(self) -> None:
        if self.client is None or self.busy:
            return
        if not self.documents.key:
            QMessageBox.information(self, "PO Documents", "Save the PO first.")
            return
        client, key, panel = self.client, self.documents.key, self.documents

        def opened(folder: Path) -> None:
            open_local_or_alert(self, "PO Documents", folder, "the PO folder")
            panel.refresh()

        self.run(lambda: purchase_order_folder(client, key), opened)

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("PO Builder", self)
        self.delete_action = menu.addAction("Delete PO...")
        self.delete_action.setToolTip("Permanently delete this saved PO and records created from its lines.")
        self.delete_action.triggered.connect(self.delete_po)
        self.update_delete_action()
        return menu

    def update_delete_action(self) -> None:
        if self.delete_action is not None:
            self.delete_action.setEnabled(
                self.client is not None and not self.is_new and self.baseline is not None and not self.busy
            )

    def run(self, action, finished, failed=None) -> None:
        if self.client is None:
            return
        if self.delete_action is not None:
            self.delete_action.setEnabled(False)

        def completed(result) -> None:
            self.update_delete_action()
            finished(result)

        def request_failed(error: Exception) -> None:
            self.update_delete_action()
            (failed or self.failed)(error)

        self.launch(action, completed, request_failed, freeze=True)

    def delete_po(self) -> None:
        client, baseline = self.client, self.baseline
        if client is None or self.busy:
            return
        if self.is_new or baseline is None:
            QMessageBox.information(self, "Delete PO", "Open a saved PO first.")
            return

        key = baseline.entity_id

        def check():
            blockers, version = client.purchase_order_deletion_references(key)
            current = client.purchase_order(key)
            if current is None:
                raise ValueError("This PO no longer exists.")
            if current != baseline:
                raise ValueError("This PO has changed. Reopen it before deleting.")
            return blockers, version, current

        def checked(result) -> None:
            blockers, version, stored = result
            if blockers:
                self.delete_failed(ValueError(
                    f"{stored.display_number or '(unnumbered PO)'} is used by:\n\n" + "\n".join(blockers)
                    + "\n\nThose records must keep their PO. To fix a typo'd PO #, correct the number and Save instead."
                ))
                return

            title = "Permanently Delete PO"
            label = stored.display_number or "(unnumbered PO)"
            lines = len(stored.line_items)
            warning = (
                f"Delete {label} for {stored.customer} ({lines} line{'s' if lines != 1 else ''})?\n\n"
                "Also removed: the jobs/travelers made from its lines, their shop-board cards and history, "
                "schedule comments and closed-line marks.\n"
                "A recovery snapshot is created first. Document files and folders are NOT deleted.\n"
                + ("Unsaved changes on this screen will be discarded.\n"
                   if self.dirty or self.entry_pending() or self.documents.pending else "")
            )
            if not self.employee_id.strip():
                self.delete_failed(ValueError("Sign in as an employee before continuing."))
                return
            employee_name = self.employee_name or self.employee_id
            reason, ok = QInputDialog.getText(
                self, title, f"{warning}\nEmployee: {employee_name}\nEnter the reason:",
            )
            if not ok:
                self.update_delete_action()
                return
            typed, ok = QInputDialog.getText(
                self, title, f"{warning}\nType DELETE to confirm:",
            )
            if not ok:
                self.update_delete_action()
                return
            action = OrderAction(self.employee_id, employee_name, reason, typed)
            try:
                action.validate("DELETE")
            except ValueError as error:
                self.delete_failed(error)
                return

            self.notice.setText("Deleting purchase order...")
            if self.delete_action is not None:
                self.delete_action.setEnabled(False)
            self.launch(
                lambda: client.delete_purchase_order(key, version, action),
                lambda result: self.purchase_order_deleted(label, result),
                self.delete_failed,
                freeze=True,
            )

        self.notice.setText("Checking PO references before deletion...")
        if self.delete_action is not None:
            self.delete_action.setEnabled(False)
        self.launch(check, checked, self.delete_failed, freeze=True)

    def delete_failed(self, error: Exception) -> None:
        self.notice.setText(str(error))
        QMessageBox.critical(self, "Delete PO", str(error))
        self.update_delete_action()

    def purchase_order_deleted(self, label: str, result: tuple[str, str | None]) -> None:
        snapshot, folder = result
        self.show_purchase_order(PurchaseOrder(), new=True)
        self.notice.setText(f"Deleted PO {label}.")
        self.changed.emit()
        kept = f"\n\nIts document folder was kept:\n{folder}" if folder else ""
        QMessageBox.information(
            self, "PO Deleted", f"{label} was deleted.\n\nRecovery snapshot:\n{snapshot}{kept}",
        )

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
            ), **PO_CUSTOMER_FILTER)
            if picker.exec() and picker.selected_id:
                parent = next(row for row in blankets if row["id"] == picker.selected_id)
                self.show_purchase_order(PurchaseOrder(
                    order_type=kind, customer=parent["customer"], po_number=parent["po_number"],
                    blanket_order_id=parent["id"], blanket_po_number=parent["po_number"],
                ), new=True)

        self.run(lambda: self.client.purchase_order_summaries(exclude_fully_closed=True), pick)

    def entry_pending(self) -> bool:
        return any(field.text().strip() for field in self.entry_fields)

    def has_unsaved_changes(self) -> bool:
        return self.dirty or self.entry_pending() or bool(self.documents.pending)

    def session_title(self) -> str:
        return f"PO - {self.po_number.text().strip() or 'new PO'}"

    def session_draft(self) -> dict:
        if self.purchase_order is None:
            raise ValueError("There is no purchase order to recover.")
        return {
            "entity_id": None if self.is_new else self.purchase_order.entity_id,
            "purchase_order": jsonable(self.purchase_order),
            "baseline": jsonable(self.baseline),
            "fields": {
                "po_number": self.po_number.text(), "customer": self.customer.currentText(),
                "date_received": self.date_received.text(), "order_type": self.order_type.currentText(),
                "blanket": self.blanket.currentText(), "blanket_id": self.selected_blanket_id(),
                "part_number": self.part_number.text(), "revision": self.revision.text(),
                "line_quantity": self.quantity.text(), "line_due_date": self.due_date.text(),
                "line_unit_price": self.unit_price.text(),
            },
            "staged_part_build_id": self.part_id, "staged_part_customer": self.part_customer,
            "staged_part_description": self.part_description, "line_descriptions": dict(self.line_descriptions),
            "part_build_label": self.part_build_label.text(),
            "pending_customer_files": [str(path) for path in self.documents.pending],
        }

    def session_restore(self, draft: dict) -> None:
        if self.busy or self.documents.busy:
            raise RuntimeError("Wait for PO Builder to finish before restoring the draft.")
        if "baseline" not in draft:
            raise ValueError("This draft does not contain the original PO needed for safe conflict checks.")

        def order_from_dict(data: dict) -> PurchaseOrder:
            values = dict(data)
            lines = [PurchaseOrderLineItem(**line) for line in values.pop("line_items")]
            return PurchaseOrder(**values, line_items=lines)

        order = order_from_dict(draft["purchase_order"])
        baseline = order_from_dict(draft["baseline"]) if draft["baseline"] is not None else None
        if draft["entity_id"] != (baseline.entity_id if baseline else None):
            raise ValueError("The PO draft has inconsistent original record identifiers.")
        if baseline is not None and order.entity_id != baseline.entity_id:
            raise ValueError("The PO draft has inconsistent record identifiers.")
        fields = draft["fields"]
        if fields["order_type"] not in ORDER_TYPES:
            raise ValueError("The PO draft has an unknown order type.")
        self.show_purchase_order(
            order, new=baseline is None,
            descriptions={str(key): str(value) for key, value in draft.get("line_descriptions", {}).items()},
        )
        self.baseline = baseline
        self.po_number.setText(fields["po_number"])
        self.customer.setCurrentText(fields["customer"])
        self.date_received.setText(fields["date_received"])
        self.order_type.setCurrentText(fields["order_type"])
        blanket_id = fields["blanket_id"]
        if blanket_id and self.blanket.findData(blanket_id) < 0:
            self.blanket.addItem(fields["blanket"], blanket_id)
        if blanket_id:
            self.blanket.setCurrentIndex(self.blanket.findData(blanket_id))
        else:
            self.blanket.setEditText(fields["blanket"])
        for field, key in (
            (self.part_number, "part_number"), (self.revision, "revision"),
            (self.quantity, "line_quantity"), (self.due_date, "line_due_date"),
            (self.unit_price, "line_unit_price"),
        ):
            field.setText(fields[key])
        self.part_id = draft["staged_part_build_id"]
        self.part_customer = draft["staged_part_customer"]
        self.part_description = draft.get("staged_part_description", "")
        self.part_build_label.setText(draft["part_build_label"])
        self.documents.pending = [Path(path) for path in draft["pending_customer_files"]]
        self.documents.render()
        self.obsolete_part_approvals.clear()
        self.mark_dirty()
        self.notice.setText("Recovered draft - check it, then Save.")

    def confirm_close(self) -> bool:
        if not self.dirty and (self.entry_pending() or self.documents.pending):
            title = "Unadded PO Line" if self.entry_pending() else "Unsaved Changes"
            return not self.busy and confirm_discard(self, title)
        return super().confirm_close()

    def save(self) -> None:
        if self.entry_pending():
            self.notice.setText("Use Add to PO or Clear Entry before saving.")
            return
        if self.client is None or self.purchase_order is None:
            return
        draft = deepcopy(self.purchase_order)
        draft.customer, draft.po_number = self.customer.currentText().strip(), self.po_number.text().strip()
        draft.order_type = self.order_type.currentText()
        draft.blanket_order_id = self.selected_blanket_id()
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
        if not self.confirm_release_suffix(draft, baseline):
            return

        def preflighted(result: tuple[bool, list[PartBuild]]) -> None:
            registered, obsolete = result
            if not registered and QMessageBox.question(
                self, "Save PO",
                f'"{draft.customer}" is not marked as a Customer in Contact Registry. '
                "Register it as a customer to keep customer choices, addresses and terms consistent.\n\n"
                "Save anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                self.notice.setText("Save cancelled.")
                return
            for build in obsolete:
                key = (build.entity_id, build.status_changed_at)
                if key in self.obsolete_part_approvals:
                    continue
                if QMessageBox.question(
                    self, "Obsolete Part",
                    f"{build.part_number} Rev {build.revision or '-'} is OBSOLETE.\n\n"
                    f"{build.status_reason or 'No reason recorded.'}\n\n"
                    "Use this obsolete part for new work anyway? It will remain obsolete.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                ) != QMessageBox.StandardButton.Yes:
                    self.notice.setText("Save cancelled; the obsolete part was not approved.")
                    return
                self.obsolete_part_approvals.add(key)

            def save_and_plan():
                order = save_order(self.client, draft, baseline)
                if baseline is None:
                    return order, None, ""
                try:
                    with api_context(self.client):
                        root = current_document_root()
                        target = purchase_order_target(root, order)
                        move = planned_move(root, PURCHASE_ORDER, order.entity_id, target)
                    return order, (root, target, move), ""
                except DocumentRootNotConfigured:
                    return order, None, ""
                except (DocumentRootUnavailable, DocumentStoreError, DatabaseError, OSError, ValueError) as error:
                    return order, None, str(error)

            def saved(result):
                order, folder_plan, folder_error = result
                held = list(self.documents.pending)
                self.show_purchase_order(order)
                self.notice.setText(f"Saved PO {order.display_number}.")
                self.documents.file_pending(held)
                self.changed.emit()
                if folder_error:
                    message = f"PO saved, but its folder could not be checked for a move:\n{folder_error}"
                    self.notice.setText(message)
                    QMessageBox.warning(self, "Save PO", message)
                elif folder_plan is not None:
                    root, target, move = folder_plan
                    if move is not None:
                        self.offer_folder_move(order, root, target, move)

            self.run(save_and_plan, saved)

        self.notice.setText("Checking PO save requirements...")
        self.run(lambda: check_save_requirements(self.client, draft, baseline), preflighted)

    def confirm_release_suffix(self, draft: PurchaseOrder, baseline: PurchaseOrder | None) -> bool:
        if draft.order_type != "Release":
            return True
        typed = draft.po_number.strip()
        base = without_typed_release_suffix(typed)
        if base is None or (baseline is not None and baseline.po_number.strip() == typed):
            return True
        answer = QMessageBox.question(
            self, "Save Release",
            f'The Customer PO # "{typed}" ends in a release reference. Open ERP adds the release reference '
            "(like -R04) to every release automatically, so type only the customer's PO number.\n\n"
            f'Yes: save the Customer PO # as "{base}" (recommended)\n'
            f'No: keep "{typed}" because the customer\'s PO number really ends that way\n'
            "Cancel: go back without saving",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Yes:
            draft.po_number = base
            self.po_number.setText(base)
        return True

    def offer_folder_move(self, order: PurchaseOrder, root: Path, target, move: tuple[Path, Path]) -> None:
        current, destination = move
        if QMessageBox.question(
            self, "Save PO",
            "This record's folder no longer matches its details.\n\n"
            f"Rename\n{current}\nto\n{destination}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        client = self.client
        if client is None:
            return

        def moved(_folder: Path) -> None:
            self.documents.refresh()
            self.notice.setText(f"Saved PO {order.display_number} and moved its document folder.")

        def move_failed(error: Exception) -> None:
            message = f"PO saved, but its folder was not moved:\n{error}"
            self.notice.setText(message)
            QMessageBox.warning(self, "Save PO", message)

        def move_folder() -> Path:
            with api_context(client):
                return move_record_folder(root, PURCHASE_ORDER, order.entity_id, target)

        self.documents.queue_folder_move(move_folder, moved, move_failed)

    def unlink_part(self, *_args) -> None:
        self.part_id = ""
        self.part_customer = ""
        self.part_description = ""
        self.unit_price.clear()
        self.part_build_label.setText("")
        self.part_build_label.setToolTip("")
        self.update_entry_actions()
        self.unit_price_preview.setText("Select a saved part build to preview its price.")

    def stage(self, part: PartBuild) -> None:
        customer = self.customer.currentText().strip()
        if customer and part.customer and customer.casefold() != part.customer.casefold():
            self.notice.setText("Choose a part for this customer.")
            return
        if not customer:
            self.customer.setCurrentText(part.customer)
        self.part_id = part.entity_id
        self.part_customer = part.customer
        self.part_description = part.description
        self.part_number.setText(part.part_number)
        self.revision.setText(part.revision)
        self.unit_price.clear()
        self.part_build_label.setText("Part build linked")
        self.part_build_label.setToolTip(f"{part.part_number} Rev {part.revision}  |  {part.description}")
        self.notice.setText(f"Loaded {part.part_number} Rev {part.revision}  |  {part.description}")
        self.update_entry_actions()
        self.schedule_price_preview()

    def clear_entry(self) -> None:
        self.price_preview_timer.stop()
        self.unlink_part()
        for field in (self.part_number, self.revision, self.quantity, self.due_date, self.unit_price):
            field.clear()

    def add_line(self) -> None:
        part, rev = self.part_number.text().strip(), self.revision.text().strip()
        customer = self.customer.currentText().strip()
        try:
            if not part or not customer:
                raise ValueError("Enter a customer and part number.")
            if not self.part_id:
                raise ValueError("Select a saved part build before adding a PO line.")
            qty = positive_whole_number(self.quantity.text(), "Quantity")
            due = date.fromisoformat(self.due_date.text().strip()).isoformat()
            price = optional_unit_price(self.unit_price.text())
        except ValueError as error:
            self.failed(error)
            return
        parent_id = self.selected_blanket_id()
        if self.order_type.currentText() == "Release" and not parent_id:
            self.failed(ValueError("Select a saved parent Blanket before adding a Release line."))
            return
        client = self.client
        if client is None:
            return

        def lookup():
            build = client.part_build(self.part_id)
            if build is None:
                raise ValueError("The selected part build no longer exists. Choose another part.")
            if build.is_obsolete:
                raise ValueError("The selected part build is obsolete. Choose an active saved part build.")
            if (build.part_number.casefold(), build.revision.casefold()) != (part.casefold(), rev.casefold()):
                raise ValueError("The selected part build no longer matches this line. Choose it again.")
            if build.customer and build.customer.casefold() != customer.casefold():
                raise ValueError("The selected part build belongs to a different customer.")
            return lookup_entry_unit_price(client, parent_id, customer, part, rev, qty)

        def add(unit_price):
            self.purchase_order.add_line_item(part, rev, qty, due, self.part_id, unit_price)
            self.line_descriptions[self.part_id] = self.part_description
            self.clear_entry()
            self.render_lines()
            self.mark_dirty()

        if price is None:
            self.run(lookup, add)
        else:
            self.run(lookup, lambda _preview_price: add(price))

    def selected(self):
        rows = self.lines.selectionModel().selectedRows()
        if len(rows) != 1:
            self.notice.setText("Select one PO line.")
            return None
        return self.purchase_order.line_items[rows[0].row()]

    def cancel_line(self) -> None:
        if self.client is None or self.po_store is None or self.busy:
            return
        order_id = self.baseline.entity_id if self.baseline is not None else ""
        if not order_id or self.is_new or self.dirty or self.entry_pending() or self.documents.pending:
            self.notice.setText("Save the PO and select a line first.")
            return
        line = self.selected()
        if line is None:
            return

        client, store, baseline = self.client, self.po_store, self.baseline
        title = "Cancel / Review PO Line"

        def check():
            _blockers, version = client.purchase_order_deletion_references(order_id)
            stored = client.purchase_order(order_id)
            if stored is None or stored != baseline or line not in stored.line_items:
                raise ValueError("The PO changed. Reopen it before cancelling.")
            if stored.order_type == "Blanket":
                raise ValueError("Cancel individual release lines, not the blanket commitment.")
            history = [event for event in store.action_history(order_id) if event.line_id == line.entity_id]
            return stored, version, history[0] if history else None

        def checked(result) -> None:
            stored, version, latest = result
            if latest is not None and latest.action == "cancelled":
                QMessageBox.information(
                    self, title, f"{latest.cancelled_quantity} cancelled by "
                    f"{latest.employee_name or latest.employee_id} on {latest.changed_at}.\n\n"
                    f"Reason: {latest.reason}",
                )
                self.update_line_actions()
                return

            warning = f"PO {stored.display_number} | {line.part_number} Rev {line.revision}\n"
            if latest is not None:
                warning += (
                    "Finalize cancellation only after reviewing work, material and billing.\n"
                    f"Review: {', '.join(latest.review_reasons)}\n"
                    f"Requested by {latest.employee_name or latest.employee_id}: {latest.reason}"
                )
            else:
                warning += (
                    "Stop work and cancel the remaining unshipped, unbilled quantity. "
                    "Existing work, material plans or billing will require a second review."
                )
            warning += "\nThe original order, travelers and invoices will be kept."

            if not self.employee_id.strip():
                self.cancel_failed(ValueError("Sign in as an employee before continuing."))
                return
            files: list[Path] = []
            if QMessageBox.question(
                self, title, f"{warning}\n\nAttach supporting files?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                chosen, _filter = QFileDialog.getOpenFileNames(self, "Add Supporting Files")
                files = [Path(path) for path in chosen]

            employee_name = self.employee_name or self.employee_id
            reason, ok = QInputDialog.getText(
                self, title, f"{warning}\n\nEmployee: {employee_name}\nEnter the reason:",
            )
            if not ok:
                self.update_line_actions()
                return
            typed, ok = QInputDialog.getText(self, title, f"{warning}\n\nType CANCEL to confirm:")
            if not ok:
                self.update_line_actions()
                return
            action = OrderAction(self.employee_id, employee_name, reason, typed)
            try:
                action.validate("CANCEL")
            except ValueError as error:
                self.cancel_failed(error)
                return

            filed_documents: list[str] = []

            def record():
                if files:
                    try:
                        folder = purchase_order_folder(client, order_id)
                        results = add_documents(folder, files, folder)
                    except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
                        raise ValueError(f"Cancellation not recorded. Check the supporting files:\n{error}") from error
                    filed_documents.extend(item.result.path.name for item in results if item.result)
                    failures = [item for item in results if item.result is None]
                    if failures:
                        raise ValueError(
                            "Cancellation not recorded. Check the supporting files:\n"
                            + describe_added(results, folder)
                        )
                return store.cancel_line(
                    order_id, line.entity_id, version, action, finalize=latest is not None,
                    documents=filed_documents,
                )

            self.notice.setText("Recording PO line cancellation...")
            action_control = self.actions["Cancel / Review Line..."]
            action_control.setEnabled(False)
            self.launch(
                record, self.cancellation_recorded,
                lambda error: self.cancel_failed(error, filed_documents), freeze=True,
            )

        self.notice.setText("Checking PO line history...")
        self.actions["Cancel / Review Line..."].setEnabled(False)
        self.launch(check, checked, self.cancel_failed, freeze=True)

    def cancellation_recorded(self, result: OrderActionEntry) -> None:
        self.documents.refresh()
        self.changed.emit()
        self.notice.setText(
            f"Cancellation hold: {', '.join(result.review_reasons)}."
            if result.action == "cancellation_pending"
            else f"Cancelled remaining quantity: {result.cancelled_quantity}."
        )
        QMessageBox.information(self, "Cancel / Review PO Line", self.notice.text())
        self.update_line_actions()

    def cancel_failed(self, error: Exception, filed_documents: list[str] | None = None) -> None:
        message = str(error)
        if filed_documents:
            message += "\nSupporting files already filed remain in PO Documents."
            self.documents.refresh()
        self.notice.setText(f"PO Builder: {message}")
        QMessageBox.critical(self, "Cancel / Review PO Line", message)
        self.update_line_actions()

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
        baseline = self.baseline
        current_order = self.purchase_order
        if (
            self.client is None or self.po_store is None or baseline is None or current_order is None
            or self.dirty or self.is_new or self.entry_pending() or self.documents.pending
        ):
            self.notice.setText("Save the PO and pending edits first.")
            return
        rows = self.lines.selectionModel().selectedRows()
        if not rows:
            self.notice.setText("Select one or more lines to reschedule.")
            return
        order = deepcopy(current_order)
        selected_ids = {order.line_items[row.row()].entity_id for row in rows}
        lines = [line for line in order.line_items if line.entity_id in selected_ids]
        order_id, baseline, client, store = order.entity_id, deepcopy(baseline), self.client, self.po_store

        def load_history() -> list[tuple[PurchaseOrderLineItem, DueDateHistoryEntry]]:
            current = client.purchase_order(order_id)
            if current is None or current != baseline:
                raise ValueError("The PO changed. Reopen it before changing due dates.")
            history = [
                (line, entry)
                for line in lines
                for entry in store.date_history(order_id, line.entity_id)
            ]
            return sorted(history, key=lambda item: item[1].changed_at, reverse=True)

        def open_dialog(history: list[tuple[PurchaseOrderLineItem, DueDateHistoryEntry]]) -> None:
            dialog = DueDateDialog(
                self, order, lines, history, self.employee_id, self.employee_name,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            due = dialog.new_due_date
            changed_lines = [line for line in lines if line.due_date != due]
            already_due = [line for line in lines if line.due_date == due]
            if not changed_lines:
                QMessageBox.information(self, "Change Due Date", "All selected lines already have that due date.")
                return

            try:
                for line in changed_lines:
                    DueDateChange(line.due_date, due, self.employee_id, self.employee_name, []).validate()
            except ValueError as error:
                QMessageBox.warning(self, "Change Due Date", str(error))
                return

            filed_documents: list[str] = []

            def update_dates() -> list[str]:
                file_supporting_files(client, order_id, dialog.supporting_files, filed_documents, "Date")
                changes = [
                    (line.entity_id, DueDateChange(
                        line.due_date, due, self.employee_id, self.employee_name, filed_documents,
                    ))
                    for line in changed_lines
                ]
                return client.change_purchase_order_dates(order_id, changes)

            def updated(skipped_line_ids: list[str]) -> None:
                skipped = set(skipped_line_ids)
                changed = [line for line in changed_lines if line.entity_id not in skipped]
                unchanged = [
                    (line, "cancelled or on cancellation hold")
                    for line in changed_lines if line.entity_id in skipped
                ]
                unchanged.extend((line, f"already due {due}") for line in already_due)
                changed_ids = {line.entity_id for line in changed}
                for line in self.purchase_order.line_items:
                    if line.entity_id in changed_ids:
                        line.due_date = due
                self.baseline = deepcopy(self.purchase_order)
                self.render_lines()
                self.select_lines(selected_ids)
                self.documents.refresh()
                self.changed.emit()
                message = f"Changed {len(changed)} of {len(lines)} lines to {due}."
                self.notice.setText(message)
                if unchanged:
                    message += "\n\nNot changed:\n" + "\n".join(
                        f"{line.part_number} Rev {line.revision} - {reason}" for line, reason in unchanged
                    )
                    QMessageBox.information(self, "Change Due Date", message)
                self.update_delete_action()
                self.update_line_actions()

            self.notice.setText("Updating PO due dates...")
            if self.delete_action is not None:
                self.delete_action.setEnabled(False)
            self.launch(update_dates, updated, lambda error: self.line_change_failed(
                "Change Due Date", error, filed_documents), freeze=True)

        self.notice.setText("Loading due date history...")
        self.run(load_history, open_dialog)

    def line_change_failed(self, title: str, error: Exception, filed_documents: list[str]) -> None:
        message = str(error)
        if filed_documents:
            message += "\nSupporting files already filed remain in PO Documents."
            self.documents.refresh()
        self.notice.setText(f"PO Builder: {message}")
        QMessageBox.critical(self, title, message)
        self.update_delete_action()
        self.update_line_actions()

    def change_quantity(self) -> None:
        baseline = self.baseline
        current_order = self.purchase_order
        if (
            self.client is None or self.po_store is None or baseline is None or current_order is None
            or self.dirty or self.is_new or self.entry_pending() or self.documents.pending
        ):
            self.notice.setText("Save the PO and pending edits first.")
            return
        rows = self.lines.selectionModel().selectedRows()
        if not rows:
            self.notice.setText("Select one or more lines to change.")
            return
        order = deepcopy(current_order)
        selected_ids = {order.line_items[row.row()].entity_id for row in rows}
        lines = [line for line in order.line_items if line.entity_id in selected_ids]
        order_id, baseline, client, store = order.entity_id, deepcopy(baseline), self.client, self.po_store

        def load_history() -> list[tuple[PurchaseOrderLineItem, QuantityHistoryEntry]]:
            current = client.purchase_order(order_id)
            if current is None or current != baseline:
                raise ValueError("The PO changed. Reopen it before changing quantities.")
            history = [
                (line, entry)
                for line in lines
                for entry in store.quantity_history(order_id, line.entity_id)
            ]
            return sorted(history, key=lambda item: item[1].changed_at, reverse=True)

        def open_dialog(history: list[tuple[PurchaseOrderLineItem, QuantityHistoryEntry]]) -> None:
            dialog = QuantityDialog(self, order, lines, history, self.employee_id, self.employee_name)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            quantities = dialog.new_quantities
            changed_lines = [line for line in lines if line.entity_id in quantities]

            def change(line: PurchaseOrderLineItem, documents: list[str]) -> QuantityChange:
                return QuantityChange(
                    line.quantity, quantities[line.entity_id], self.employee_id, self.employee_name, documents,
                )

            try:
                for line in changed_lines:
                    change(line, []).validate()
            except ValueError as error:
                QMessageBox.warning(self, "Change Quantity", str(error))
                return

            filed_documents: list[str] = []

            def update_quantities() -> None:
                file_supporting_files(client, order_id, dialog.supporting_files, filed_documents, "Quantity")
                client.change_purchase_order_quantities(
                    order_id, [(line.entity_id, change(line, filed_documents)) for line in changed_lines],
                )

            def updated(_result: None) -> None:
                for line in self.purchase_order.line_items:
                    if line.entity_id in quantities:
                        line.quantity = quantities[line.entity_id]
                self.baseline = deepcopy(self.purchase_order)
                self.render_lines()
                self.select_lines(selected_ids)
                self.documents.refresh()
                self.changed.emit()
                self.notice.setText(
                    ("Changed the quantity of 1 line." if len(changed_lines) == 1
                     else f"Changed the quantity of {len(changed_lines)} lines.")
                    + " Review affected travelers in Job Builder."
                )
                self.update_delete_action()
                self.update_line_actions()

            self.notice.setText("Updating PO quantities...")
            if self.delete_action is not None:
                self.delete_action.setEnabled(False)
            self.launch(update_quantities, updated, lambda error: self.line_change_failed(
                "Change Quantity", error, filed_documents), freeze=True)

        self.notice.setText("Loading quantity history...")
        self.run(load_history, open_dialog)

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
        ), **PO_CUSTOMER_FILTER)
        if self.picker.exec() == QDialog.DialogCode.Accepted and self.picker.selected_id is not None:
            self.load_purchase_order(self.picker.selected_id)

    def load_purchase_order(self, entity_id: str) -> None:
        if self.client is None or not self.confirm_close():
            return
        client = self.client
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading purchase order...")

        def read():
            order = read_purchase_order(client, entity_id)
            return order, line_descriptions(client, order)

        self.run(read, lambda result: self.show_purchase_order(result[0], descriptions=result[1]))

    def show_purchase_order(
        self, order: PurchaseOrder, *, new: bool = False, descriptions: dict[str, str] | None = None,
    ) -> None:
        """``descriptions`` replaces the line descriptions shown; a new PO starts without any."""
        if descriptions is not None or new:
            self.line_descriptions = dict(descriptions or {})
        self.purchase_order = order
        self.baseline = None if new else deepcopy(order)
        self.clear_entry()
        with QSignalBlocker(self.po_number), QSignalBlocker(self.customer), QSignalBlocker(
            self.customer.lineEdit()
        ), QSignalBlocker(self.date_received), QSignalBlocker(self.order_type), QSignalBlocker(self.blanket), (
            QSignalBlocker(self.blanket.lineEdit())
        ):
            self.po_number.setText(order.po_number)
            self.customer.setCurrentText(order.customer)
            self.date_received.setText(order.date_received)
            self.order_type.setCurrentText(order.order_type)
        is_release = order.order_type == "Release"
        locked_release = is_release and order.release_number > 0
        self.blanket_label.setVisible(is_release)
        self.blanket.setVisible(is_release)
        if is_release and order.blanket_order_id:
            index = self.blanket.findData(order.blanket_order_id)
            if index < 0:
                self.blanket.addItem(
                    f"{order.blanket_po_number or order.blanket_order_id} | "
                    f"{order.customer} [{order.blanket_order_id[:8]}]",
                    order.blanket_order_id,
                )
                index = self.blanket.count() - 1
                self.blanket.setItemData(index, order.customer, Qt.ItemDataRole.UserRole + 1)
            self.blanket.setCurrentIndex(index)
        else:
            self.blanket.setCurrentIndex(-1)
            self.blanket.setEditText("")
        self.render_lines()
        self.file_label.setText("(unsaved PO)" if new else f"{order.display_number} [{order.entity_id[:8]}]")
        self.documents.set_record("" if new else order.entity_id)
        self.notice.setText(order.order_type)
        self.is_new, self.dirty = new, False
        self.update_delete_action()
        if self.client:
            for field in (self.po_number, self.date_received, *self.entry_fields):
                field.setReadOnly(False)
            self.customer.lineEdit().setReadOnly(is_release)
            self.order_type.setEnabled(not locked_release)
            self.blanket.setEnabled(is_release and not locked_release)
            for name in self.editor_actions:
                self.actions[name].setEnabled(True)
            self.actions["Open..."].setEnabled(True)
            self.actions["New PO"].setEnabled(True)
        self.update_line_actions()
        self.update_entry_actions()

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
                self.line_descriptions.get(description_key(line), ""),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.lines.setItem(row, column, item)

    def failed(self, error: Exception) -> None:
        self.actions["Open..."].setEnabled(self.client is not None)
        self.actions["New PO"].setEnabled(self.client is not None)
        self.notice.setText(f"PO Builder: {error}")
        self.update_delete_action()
        self.update_line_actions()

    @staticmethod
    def hint(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("hint")
        label.setWordWrap(True)
        return label

    def field(self, name: str) -> QLineEdit:
        field = QLineEdit()
        field.setAccessibleName(name)
        field.setAcceptDrops(False)
        field.setReadOnly(True)
        field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field.setEnabled(self.client is not None)
        return field

    def date_field(self, name: str) -> DateField:
        field = DateField(parent=self)
        field.setAccessibleName(name)
        field.setAcceptDrops(False)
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
