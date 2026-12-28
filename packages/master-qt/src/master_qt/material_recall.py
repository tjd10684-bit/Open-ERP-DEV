"""Material Recall: every job that used the material on one Material Library certificate."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QLabel, QLineEdit, QMessageBox, QWidget

from erp_api.client import ApiClient, RemoteCertificateStore
from material_certificates.labels import certificate_id_from_scan
from material_certificates.persistence import Certificate
from qms_common.document_store import current_document_root, to_absolute

from .editing import button
from .flow_layout import flow_row
from .material_certificates import MaterialPicker, certificate_copy
from .opening import open_document
from .requests import RequestOwner, api_context
from .widgets import PageLayout, SortItem, hint, tree

ROLE = Qt.ItemDataRole.UserRole
USE_COLUMNS = (
    ("sources", "Source", 170), ("po_number", "PO", 100), ("customer", "Customer", 150),
    ("part_number", "Part #", 120), ("revision", "Rev", 50), ("quantity", "Qty", 55), ("date", "Date", 95),
    ("detail", "Detail", 320),
)
ABOUT = (
    "Scan a material tag or choose a certificate to see every job that used its material: Quality Builder "
    "jobs, saw scans, and Material Planner lines (Planned). Jobs saved before Material Recall appear after "
    "Rebuild Index."
)
REBUILD = (
    "Rebuild Index reads every job workbook in the shared document folder and records the certificate each "
    "one names. It can take a few minutes.\n\nJobs saved in Quality Builder are recorded as they are saved, "
    "so this is needed once, and again after copying in older jobs. Rebuild now?"
)


def describe(record: Certificate) -> str:
    parts = [f"Certificate {record.cert_number}"]
    for label, value in (("Heat / Lot", record.heat_number), ("Supplier", record.supplier)):
        if value:
            parts.append(f"{label} {value}")
    if record.material:
        parts.append(" ".join(record.material.split()))
    if record.is_finished:
        parts.append("Used / Finished")
    return " · ".join(parts)


class MaterialRecallPanel(RequestOwner, QWidget):
    """Scan or choose a certificate, then open the jobs that used it."""

    def __init__(self, client: ApiClient | None, *, open_inspection: Callable[[Path], None] | None = None) -> None:
        super().__init__()
        self.client = client
        self.open_inspection = open_inspection
        self.store = RemoteCertificateStore(client) if client else None
        self.record: Certificate | None = None
        layout = PageLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(hint(ABOUT))
        self.scan = QLineEdit()
        self.scan.setPlaceholderText("Scan a material tag")
        self.scan.setClearButtonEnabled(True)
        self.scan.setMinimumWidth(220)
        self.scan.returnPressed.connect(self.use_scan)
        layout.addWidget(flow_row(
            QLabel("Material tag"), self.scan, button("Find", self.use_scan),
            button("Choose from Library...", self.choose),
        ))
        self.certificate = QLabel("Scan or choose a certificate.")
        self.certificate.setWordWrap(True)
        self.certificate.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.certificate)
        self.uses = tree(USE_COLUMNS)
        self.uses.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.uses.setMinimumHeight(140)
        self.uses.itemSelectionChanged.connect(self.update_buttons)
        self.uses.itemDoubleClicked.connect(lambda *_args: self.open_job())
        layout.addWidget(self.uses, 1)
        self.open_job_button = button("Open in Quality Builder", self.open_job)
        self.open_pdf_button = button("Open Certificate PDF", self.open_pdf)
        self.rebuild_button = button("Rebuild Index...", self.rebuild)
        layout.addWidget(flow_row(self.open_job_button, self.open_pdf_button, self.rebuild_button))
        self.status = hint()
        layout.addWidget(self.status)
        self.update_buttons()
        if client is None:
            self.status.setText("Connect to a workspace to recall material.")
            self.setEnabled(False)

    def _run(self, working: str, action: Callable[[], object], finished: Callable[[object], None]) -> None:
        client = self.client

        def run():
            with api_context(client):
                return action()

        def done(result) -> None:
            self.status.clear()
            self.status.setToolTip("")
            finished(result)
            self.update_buttons()

        def failed(error: Exception) -> None:
            self.status.setText(str(error))
            self.status.setToolTip("")
            self.update_buttons()

        if client is not None and self.launch(run, done, failed):
            self.status.setText(working)
            self.update_buttons()

    def update_buttons(self) -> None:
        idle = self.client is not None and not self.busy
        self.open_job_button.setEnabled(idle and self.open_inspection is not None and bool(self.selected_workbook()))
        self.open_pdf_button.setEnabled(idle and self.record is not None)
        self.rebuild_button.setEnabled(idle)

    def selected_workbook(self) -> str:
        items = self.uses.selectedItems()
        return (items[0].data(0, ROLE) or "") if items else ""

    # -- finding the certificate ---------------------------------------------------------------

    def use_scan(self) -> None:
        try:
            key = certificate_id_from_scan(self.scan.text())
        except ValueError as error:
            self.status.setText(str(error))
            self.scan.selectAll()
            return
        self.show_certificate(key)

    def choose(self) -> None:
        store = self.store

        def pick(result) -> None:
            picker = MaterialPicker(self, *result)
            picker.browser.table.showColumn(6)  # Used / Finished material still has jobs to recall.
            if picker.exec() and picker.selected_id:
                self.show_certificate(picker.selected_id)
            picker.deleteLater()

        self._run("Loading certificates...", lambda: (store.class_choices(), store.list_records()), pick)

    def show_certificate(self, key: str) -> None:
        client, store = self.client, self.store
        self._run(
            "Finding jobs...", lambda: (store.load(key), client.certificate_uses(key)), lambda result: self.show(*result),
        )

    def show(self, record: Certificate, uses: list[dict]) -> None:
        self.record = record
        self.scan.clear()
        self.certificate.setText(describe(record))
        self.uses.setSortingEnabled(False)
        self.uses.clear()
        columns = [name for name, _, _ in USE_COLUMNS]
        for use in uses:
            values = {name: str(use.get(name) or "") for name in columns}
            values["sources"] = ", ".join(use["sources"]) + (" (possible)" if use["possible"] else "")
            item = SortItem(self.uses, columns, values, {"quantity": use["quantity"] or 0})
            item.setData(0, ROLE, use["workbook_path"])
            for column in range(len(columns)):
                item.setToolTip(column, item.text(column))
        self.uses.setSortingEnabled(True)
        self.uses.sortByColumn(columns.index("date"), Qt.SortOrder.DescendingOrder)
        possible = sum(1 for use in uses if use["possible"])
        if uses:
            found = f"{len(uses)} job{'s' if len(uses) != 1 else ''} used this material"
            self.status.setText(found + (f" ({possible} possible)." if possible else "."))
        else:
            self.status.setText("No jobs have used this material yet. Jobs saved before Material Recall appear "
                                "after Rebuild Index.")

    # -- actions -------------------------------------------------------------------------------

    def open_job(self) -> None:
        relative = self.selected_workbook()
        if not relative or self.open_inspection is None or self.busy:
            return

        def resolve() -> Path:
            path = to_absolute(current_document_root(), relative)
            if not path.is_file():
                raise FileNotFoundError(f"This PC's document folder does not have the job workbook:\n{relative}")
            return path

        self._run("Opening the job...", resolve, self.open_inspection)

    def open_pdf(self) -> None:
        record, client = self.record, self.client
        if record is None or client is None or self.busy:
            return
        self._run(
            "Opening the certificate...", lambda: certificate_copy(client, record),
            lambda path: open_document(self, "Material Certificate", path, "the material certificate"),
        )

    def rebuild(self) -> None:
        if self.client is None or self.busy or QMessageBox.question(
            self, "Rebuild Index", REBUILD,
        ) != QMessageBox.StandardButton.Yes:
            return
        client, record = self.client, self.record

        def run():
            result = client.rebuild_inspection_certificates()
            return result, (client.certificate_uses(record.entity_id) if record is not None else None)

        def rebuilt(outcome) -> None:
            result, uses = outcome
            if uses is not None:
                self.show(record, uses)
            summary = (
                f"Rebuild read {result['workbooks']} job workbooks: {result['linked']} named a Material Library "
                f"certificate, {result['possible']} named a PDF shared by several material lines, and "
                f"{result['unmatched']} named a PDF that is not in the library."
            )
            if result["unreadable_count"]:
                summary += f" {result['unreadable_count']} could not be read; hover here for the list."
            self.status.setText(summary)
            self.status.setToolTip("\n".join(result["unreadable"]))

        self._run("Rebuilding the index... This can take a few minutes.", run, rebuilt)
