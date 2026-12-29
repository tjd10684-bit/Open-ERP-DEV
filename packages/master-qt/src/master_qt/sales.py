"""Sales customers, their workspace files and Word notes exports."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from customer_registry.sales_documents import NOTES_NAME, SALES_CUSTOMER
from erp_api.client import ApiClient, RemoteCustomerStore

from .document_panel import DocumentFlyout, DocumentSource
from .opening import open_document
from .requests import RequestOwner
from .side_flyout import TAB_WIDTH
from .toggle_switch import ToggleSwitch

SALES_FILES = DocumentSource(
    title="Sales Files", noun="file", add_label="Add Files...", save_first="Select a customer first.",
    record_type=SALES_CUSTOMER, unsaved="Select a customer to see their Sales files.",
    empty="No Sales files yet. Drop files here or choose Add Files...", warn_empty=False,
    remove_question="Remove these files from this customer's Sales folder?",
)


class SalesPage(RequestOwner, QWidget):
    """Browse customers through the selected workspace's API."""

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.store = RemoteCustomerStore(client) if client is not None else None
        self._customers: list[dict[str, str]] = []
        layout = QVBoxLayout(self)
        title = QLabel("Sales")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        layout.addWidget(QLabel("Customer contact and engineering notes"))
        toolbar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search customers...")
        self.inactive = ToggleSwitch("Show inactive")
        self.refresh_button = QPushButton("Refresh")
        self.open_button = QPushButton("Open Customer Folder")
        self.copy_button = QPushButton("Save As Copy...")
        for control in (self.search, self.inactive, self.refresh_button, self.open_button, self.copy_button):
            toolbar.addWidget(control)
        layout.addLayout(toolbar)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(("Customer", "Code", "City", "Status"))
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        customers = QWidget()
        body = QHBoxLayout(customers)
        body.setContentsMargins(0, 0, TAB_WIDTH + 2, 0)
        body.addWidget(self.table)
        self.files = DocumentFlyout(customers, client, SALES_FILES)
        layout.addWidget(customers, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.document_notice = QLabel(
            "Open Customer Folder to work on Sales files. Send Back Changes before exporting notes. "
            "Save As Copy exports the saved notes or a new Word template. Add the copy to Sales Files to share it."
        )
        self.document_notice.setWordWrap(True)
        layout.addWidget(self.document_notice)
        self.open_button.clicked.connect(self.open_folder)
        self.copy_button.clicked.connect(self.save_copy)
        self.table.itemActivated.connect(self.open_folder)
        self.refresh_button.clicked.connect(self.refresh)
        self.inactive.toggled.connect(self.refresh)
        self.search.textChanged.connect(self._render)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self._selection_changed()
        self.refresh()

    def refresh(self) -> None:
        if self.store is None:
            self.status.setText("Connect to a workspace to browse customers.")
            return
        if self.busy:
            return
        store = self.store
        active_only = not self.inactive.isChecked()
        self.status.setText("Loading customers...")

        def loaded(rows: list[dict[str, str]]) -> None:
            self._customers = rows
            self._render()
            self.status.setText(f"{len(rows)} customer record(s) loaded from the workspace API.")

        self.launch(
            lambda: store.list_summaries(customers_only=True, active_only=active_only),
            loaded,
            lambda error: self.status.setText(f"Could not load customers: {error}"),
        )

    def _render(self, *_args) -> None:
        needle = self.search.text().strip().casefold()
        rows = [row for row in self._customers if needle in " ".join(
            str(row.get(key, "")) for key in ("name", "customer_code", "city", "status")
        ).casefold()]
        selected = self.files.panel.key
        with QSignalBlocker(self.table):
            self.table.clearSelection()
            self.table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                for column, key in enumerate(("name", "customer_code", "city", "status")):
                    item = QTableWidgetItem(str(row.get(key, "")))
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, row.get("id", ""))
                    self.table.setItem(index, column, item)
                if selected and row.get("id") == selected:
                    self.table.selectRow(index)
        self._selection_changed()

    def _selection_changed(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        item = self.table.item(rows[0].row(), 0) if rows else None
        key = item.data(Qt.ItemDataRole.UserRole) if item else ""
        enabled = self.client is not None and bool(key)
        self.open_button.setEnabled(enabled)
        self.copy_button.setEnabled(enabled)
        self.files.tab.setEnabled(enabled)
        if not enabled:
            self.files.set_expanded(False)
        self.files.set_record(key, item.text() if item else "")

    def open_folder(self) -> None:
        if self.files.panel.key:
            self.files.set_expanded(True)

    def save_copy(self) -> None:
        client, key = self.client, self.files.panel.key
        if client is None or not key or self.busy:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save As Copy", NOTES_NAME, "Word documents (*.docx)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not filename:
            return
        destination = Path(filename)

        def saved(_sha256: str) -> None:
            self.status.setText(f"Saved document: {destination}")
            open_document(self, "Sales", destination, "the saved Word copy")

        self.status.setText("Saving a copy of the customer notes...")
        self.launch(
            lambda: client.sales_notes_copy(key, destination), saved,
            lambda error: self.status.setText(f"Could not save a copy: {error}"), freeze=True,
        )
