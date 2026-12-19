"""API-backed customer browsing for Sales.

The current Sales document workflow is tied to a local database-adjacent folder. It
has no workspace-aware API file contract, so this page deliberately never maps that
folder to the Qt client's filesystem.
"""

from __future__ import annotations

from erp_api.client import ApiClient, RemoteCustomerStore
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from .requests import Request, api_context


class SalesPage(QWidget):
    """Browse customers through the selected workspace's API."""

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.store = RemoteCustomerStore(client) if client is not None else None
        self.request: Request | None = None
        self._customers: list[dict[str, str]] = []
        layout = QVBoxLayout(self)
        title = QLabel("Sales")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        layout.addWidget(QLabel("Customer contact and engineering notes"))
        toolbar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search customers...")
        self.inactive = QCheckBox("Show inactive")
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
        layout.addWidget(self.table, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.document_notice = QLabel(
            "Customer folders and DOCX actions are unavailable here. The existing document "
            "workflow is local to the database host and has no workspace-aware API contract; "
            "the Qt PC's filesystem is not assumed to be the selected workspace."
        )
        self.document_notice.setWordWrap(True)
        layout.addWidget(self.document_notice)
        self.open_button.setEnabled(False)
        self.copy_button.setEnabled(False)
        self.refresh_button.clicked.connect(self.refresh)
        self.inactive.toggled.connect(self.refresh)
        self.search.textChanged.connect(self._render)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.refresh()

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def refresh(self) -> None:
        if self.store is None:
            self.status.setText("Connect to a workspace to browse customers.")
            return
        if self.busy:
            return
        client = self.client
        active_only = not self.inactive.isChecked()
        self.status.setText("Loading customers...")

        def loaded(rows: list[dict[str, str]]) -> None:
            self._customers = rows
            self._render()
            self.status.setText(f"{len(rows)} customer record(s) loaded from the workspace API.")

        self.request = Request(
            self,
            lambda: self._list_customers(client, active_only),
            loaded,
            lambda error: self.status.setText(f"Could not load customers: {error}"),
        )

    @staticmethod
    def _list_customers(client: ApiClient, active_only: bool) -> list[dict[str, str]]:
        with api_context(client):
            return RemoteCustomerStore(client).list_summaries(
                customers_only=True, active_only=active_only,
            )

    def _render(self, *_args) -> None:
        needle = self.search.text().strip().casefold()
        rows = [row for row in self._customers if needle in " ".join(
            str(row.get(key, "")) for key in ("name", "customer_code", "city", "status")
        ).casefold()]
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, key in enumerate(("name", "customer_code", "city", "status")):
                item = QTableWidgetItem(str(row.get(key, "")))
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, row.get("id", ""))
                self.table.setItem(index, column, item)
        self._selection_changed()

    def _selection_changed(self) -> None:
        # Neither action is safe without an API contract that locates documents on
        # the workspace host and performs exclusive, identity-checked file access.
        self.open_button.setEnabled(False)
        self.copy_button.setEnabled(False)
