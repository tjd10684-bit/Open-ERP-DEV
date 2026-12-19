"""Qt Quality Builder: open saved inspection jobs, inspect parts and generate the reports.

Job Info opens a saved job (Load Job, Choose PO / Inspection or a traveler scan) and the Inspection Plan
tab shows its plan read-only. New jobs use an existing plan; results stay in the shared workbook.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
import logging
import os
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton,
    QScrollArea, QSizePolicy, QTabWidget, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteJobReviewStore
from inspection_front_end.document_folders import find_inspection_job, inspection_line_id, link_from_job
from inspection_front_end.modules.characteristic_images import image_label
from inspection_front_end.modules.excel_storage import (
    TWO_GAUGE_MEASUREMENT_TYPE, Characteristic, Document, ExcelStorageError, InspectionPlan, InspectionWorkbook,
    file_signature, load_workbook_data, save_workbook_data,
)
from inspection_front_end.stores import active
from inspection_front_end.traveler_jobs import sync_traveler_inspection
from job_traveler import po_review
from job_traveler.scanning import traveler_id_from_scan
from master_front_end import __version__, module_registry
from material_certificates.labels import certificate_id_from_scan
from material_certificates.persistence import Certificate
from part_builder.folders import part_build_target
from qms_common.document_store import DocumentRootNotConfigured, current_document_root
from qms_common.documents import open_file
from qms_common.measurement_modules.host import start_measurement_modules
from qms_common.number_input import positive_whole_number
from qms_common.record_folders import PART_BUILD, locate_record_folder

from .editing import button, edit_fields
from .flow_layout import flow_row
from .quality_drawing import DrawingError, DrawingWindow, plan_pdf_path
from .quality_inspection import InspectionPanel
from .quality_results import ResultsPanel, format_number
from .requests import Request, api_context
from .ribbon import NOT_MIGRATED, unavailable_action
from .widgets import PageLayout, RecordPicker, SortItem, hint, tree

logger = logging.getLogger(__name__)

CONNECTED_NOTICE = (
    "Open an inspection or create one from a saved plan. Job details, certificates and measurements "
    "are saved in the inspection workbook."
)
NO_WORKSPACE = (
    "No workspace connected. Load Job opens a saved inspection workbook; PO lines and traveler scans need a "
    "workspace."
)
SCAN_HINT = "Scan a traveler QR, then press Enter or Use Traveler."
OPENED = "Opened the existing inspection job; measurements preserved."
NOT_PREPARED = (
    "No saved inspection was found for this {source}. Create it from the saved inspection plan?"
)
CUSTOMER_MISMATCH = "The linked build's customer differs from the PO. Correct the build link first."
CHANGE_PLAN = "Changing the inspection plan will clear the current plan and job information. Continue?"
PO_PROMPT = (
    "Choose a PO line to open its inspection or prepare a new one. Uncheck the filter to show closed lines."
)
PO_COLUMNS = (
    ("PO", "po"), ("Customer", "customer"), ("Part", "part"), ("Rev", "revision"), ("Qty", "quantity"),
    ("Line", "line"), ("Status", "status"),
)
PLAN_HINT = "Read-only. Balloon editing, PDF scanning and balloon locations stay in the Tk client for now."
IN_PROCESS_HINT = "In Process inspection is not migrated to the Qt client yet. Use the Tk client for in-process checks."
PLAN_COLUMNS = (
    ("number", "#", 45), ("nominal", "Nominal", 80), ("plus_tol", "+ Tol", 75), ("minus_tol", "- Tol", 75),
    ("type", "Type", 90), ("description", "Description", 240), ("units", "Units", 60),
    ("inspection_method", "Inspection Method", 150), ("indicator_method", "Indicator Method", 130),
    ("indicator_reversed", "Reverse Ind.", 85), ("image_label", "Image", 140),
)
# Shown only while the plan has a two-gauge balloon, as in Tk, so the usual table still fits.
TWO_GAUGE_COLUMNS = ("indicator_method", "indicator_reversed")
CHARACTERISTIC_ROLE = Qt.ItemDataRole.UserRole + 1

Found = tuple[Path, InspectionWorkbook]


# -- background lookups (run inside api_context on a worker thread) ----------------------------


def read_job(path: Path) -> InspectionWorkbook:
    try:
        return load_workbook_data(path)
    except (BadZipFile, ParseError) as error:
        raise ExcelStorageError(f"Cannot read inspection workbook {path}:\n{error}") from error


def part_folder(build) -> Path | None:
    """The part revision folder, found without creating anything (Tk creates it before preparing a job)."""
    root = current_document_root()
    folder = locate_record_folder(root, PART_BUILD, build.entity_id)
    if folder is not None:
        return folder
    target = root / part_build_target(root, build)
    return target if target.is_dir() else None


def inspection_for_line(order_id: str, line_id: str) -> Found | None:
    """The saved inspection for a PO line, or None when an open line has none yet."""
    stores = active()
    order, line = stores.production.load_line(order_id, line_id)
    build = po_review.build_for_line(line, store=stores.part_builds)
    if build.customer.strip().casefold() != order.customer.strip().casefold():
        raise ValueError(CUSTOMER_MISMATCH)
    folder = part_folder(build)
    existing = (
        find_inspection_job(folder, line.part_number, line.revision, order.display_number, line.entity_id)
        if folder is not None else None
    )
    if existing is None:
        if line.entity_id in stores.purchase_orders.closed_line_ids():
            raise ValueError("No saved inspection was found for this closed PO line.")
        return None
    identity = (line.part_number.strip().casefold(), line.revision.strip().casefold())
    matching = [
        item for item in order.line_items
        if (item.part_number.strip().casefold(), item.revision.strip().casefold()) == identity
    ]
    if len(matching) > 1 and not inspection_line_id(existing):
        raise ValueError(
            f"Several PO lines share this part and revision, and the inspection has no "
            f"PO-line link:\n{existing}\nUse Load Job to review the file before choosing a line."
        )
    return existing, read_job(existing)


def inspection_for_traveler(scan: str) -> Found | None:
    """The saved inspection behind a scanned traveler, or None when its job has none yet."""
    stores = active()
    production = stores.production
    traveler_id = traveler_id_from_scan(scan)
    job, _traveler = production.require_current(traveler_id)
    root_job = production.top_level_job(job.entity_id)
    if root_job is None or not root_job.purchase_order_line_item_id:
        raise ValueError("This traveler is not linked to an assembly PO line.")
    version = production.source_version(root_job.purchase_order_id, root_job.purchase_order_line_item_id)
    po, line = production.load_line(root_job.purchase_order_id, root_job.purchase_order_line_item_id)
    if line.entity_id in stores.purchase_orders.closed_line_ids():
        raise ValueError("This PO line is closed. Reopen it before starting a new inspection job.")
    build = (
        stores.part_builds.load(job.part_build_id) if job.parent_job_id
        else po_review.build_for_line(line, store=stores.part_builds)
    )
    if build is None:
        raise ValueError("The part build for this traveler is no longer available.")
    if build.customer.strip() and build.customer.strip().casefold() != po.customer.strip().casefold():
        raise ValueError(CUSTOMER_MISMATCH)
    folder = part_folder(build)
    existing = (
        find_inspection_job(
            folder, job.part_number, job.revision, po.display_number,
            job.purchase_order_line_item_id or job.entity_id, allow_legacy=not job.parent_job_id,
        )
        if folder is not None else None
    )
    if existing is None:
        return None
    production.require_current(traveler_id)
    if production.source_version(po.entity_id, line.entity_id) != version:
        raise ValueError("The PO or traveler changed. Scan again to review the latest data.")
    return existing, read_job(existing)


def prepare_inspection(client: ApiClient, order_id: str, line_id: str, scan: str = "") -> Found:
    stores = active()
    if scan:
        job, traveler = stores.production.require_current(traveler_id_from_scan(scan))
        root = stores.production.top_level_job(job.entity_id)
        if not root:
            raise ValueError("This traveler has no top-level job.")
        order_id, line_id = root.purchase_order_id, root.purchase_order_line_item_id
    else:
        review = RemoteJobReviewStore(client).review_line(order_id, line_id)
        if not review.tree or review.changes:
            raise ValueError("Review the build and traveler in Job Builder before preparing an inspection.")
        job, traveler = review.job or review.tree.job, review.traveler or review.tree.traveler
    if line_id in stores.purchase_orders.closed_line_ids():
        raise ValueError("Reopen the closed PO line before creating an inspection.")
    path, note = sync_traveler_inspection(job, traveler)
    if not path:
        raise ValueError(note)
    return path, read_job(path)


def start_measurement_helpers() -> None:
    try:
        start_measurement_modules(__version__)
    except Exception:  # noqa: BLE001 - device modules must never stop Quality Builder from opening.
        logger.exception("Could not start measurement modules")


# -- small widgets ------------------------------------------------------------------------------


def read_only(name: str) -> QLineEdit:
    field = QLineEdit()
    field.setReadOnly(True)
    field.setAccessibleName(name)
    field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    return field


def field_row(field: QWidget, *buttons: QWidget) -> QWidget:
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(field, 1)
    for button in buttons:
        layout.addWidget(button)
    return row


def form() -> QFormLayout:
    layout = QFormLayout()
    layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    return layout


# -- Job Info -----------------------------------------------------------------------------------


class JobInfoPanel(QWidget):
    """Open or prepare a job and update its workbook without replacing recorded measurements."""

    busy_changed = Signal(bool)

    def __init__(self, client: ApiClient | None = None, default_inspector: str = "") -> None:
        super().__init__()
        self.client = client
        self.default_inspector = default_inspector
        self.current_job_path: Path | None = None
        self.request: Request | None = None
        self.loaded: Callable[[Path, InspectionWorkbook], None] | None = None
        self.cleared: Callable[[], None] | None = None
        self.before_write: Callable[[], bool] = lambda: True
        # Tk also asks before replacing a plan that New Job left on view.
        self.plan_shown: Callable[[], bool] = lambda: False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)

        fields = form()
        self.scan = QLineEdit()
        self.scan.setAccessibleName("Scan Traveler")
        self.scan.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.scan.returnPressed.connect(self.scan_traveler)
        self.use_traveler = QPushButton("Use Traveler")
        self.use_traveler.clicked.connect(self.scan_traveler)
        fields.addRow("Scan Traveler:", field_row(self.scan, self.use_traveler))
        self.scan_status = hint(SCAN_HINT)
        self.scan_status.setAccessibleName("Traveler scan status")
        fields.addRow("", self.scan_status)
        self.po_number = read_only("PO Number")
        self.choose_po = QPushButton("Choose PO / Inspection...")
        self.choose_po.clicked.connect(self.choose_po_inspection)
        fields.addRow("PO Number:", field_row(self.po_number, self.choose_po))
        self.quantity = read_only("Quantity")
        fields.addRow("Quantity:", self.quantity)
        self.inspector = read_only("Inspector")
        fields.addRow("Inspector:", self.inspector)
        self.inspection_date = read_only("Inspection Date")
        fields.addRow("Inspection Date:", self.inspection_date)
        self.cert_number = read_only("Material Cert Number")
        fields.addRow("Material Cert Number:", self.cert_number)
        self.cert_path = read_only("Material Certificate")
        self.open_cert = QPushButton("Open")
        self.open_cert.clicked.connect(self.open_certificate)
        self.choose_cert = button("Choose from Registry...", self.pick_certificate)
        fields.addRow("Material Certificate:", field_row(self.cert_path, self.open_cert, self.choose_cert))
        self.tag = QLineEdit()
        self.tag.setAccessibleName("Scan Material Tag")
        self.tag.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.tag.returnPressed.connect(self.use_tag)
        self.use_tag_button = button("Use Tag", self.use_tag)
        fields.addRow("Scan Material Tag:", field_row(self.tag, self.use_tag_button))
        layout.addLayout(fields)

        self.new_button = QPushButton("New Job")
        self.new_button.clicked.connect(self.new_job)
        self.create_button = button("Create Job", self.choose_po_inspection)
        self.edit_button = button("Edit Job...", self.edit_job)
        self.load_button = QPushButton("Load Job")
        self.load_button.clicked.connect(self.load_job)
        layout.addWidget(flow_row(self.new_button, self.create_button, self.load_button, self.edit_button))
        self.status = hint("")
        self.status.setAccessibleName("Job status")
        layout.addWidget(self.status)
        layout.addStretch()
        self.clear_fields()

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def _set_busy(self, busy: bool, status: str = "") -> None:
        workspace = self.client is not None
        for widget in (self.scan, self.use_traveler, self.choose_po, self.create_button):
            widget.setEnabled(workspace and not busy)
        for widget in (self.choose_cert, self.use_tag_button, self.tag, self.edit_button):
            widget.setEnabled(workspace and not busy and self.current_job_path is not None)
        self.new_button.setEnabled(not busy)
        self.load_button.setEnabled(not busy)
        self.status.setText(status)
        self.busy_changed.emit(busy)

    def _start(self, title: str, working: str, action: Callable[[], object],
               finished: Callable[[object], None], failed: Callable[[Exception], None] | None = None) -> None:
        client = self.client

        def run():
            with api_context(client):
                return action()

        def report(error: Exception) -> None:
            self._set_busy(False)
            if failed is not None:
                failed(error)
            else:
                QMessageBox.critical(self, title, str(error))

        def done(result) -> None:
            self._set_busy(False)
            finished(result)

        self._set_busy(True, working)
        self.request = Request(self, run, done, report)

    # -- fields ---------------------------------------------------------------------------

    def clear_fields(self) -> None:
        self.current_job_path = None
        for field in (self.po_number, self.quantity, self.cert_number, self.cert_path):
            field.clear()
        self.inspector.setText(self.default_inspector)
        self.inspection_date.clear()
        self.scan.clear()
        self.tag.clear()
        self._set_busy(False)
        self.scan_status.setText(SCAN_HINT)
        self.open_cert.setEnabled(False)

    def _show(self, path: Path, inspection: InspectionWorkbook) -> None:
        batch = inspection.batch
        self._header = self._job_header(inspection)
        # A job with no inspector gets the signed-in employee, and the Inspection tab's copy of the batch
        # matches so measurements are stamped with what this form shows.
        if not batch.inspector.strip():
            batch.inspector = self.default_inspector
        self.current_job_path = path
        self.po_number.setText(batch.po_number)
        self.quantity.setText(str(batch.expected_quantity))
        self.inspector.setText(batch.inspector)
        self.inspection_date.setText(batch.inspection_date)
        self.cert_number.setText(batch.material_certificate)
        document = next(
            (item for item in inspection.documents if item.document_type == "Material Certificate"), None,
        )
        self.cert_path.setText(
            os.path.normpath(path.parent / document.relative_path) if document and document.relative_path else ""
        )
        self.open_cert.setEnabled(bool(self.cert_path.text()))
        self.tag.clear()
        self._set_busy(False)

    @staticmethod
    def _job_header(workbook: InspectionWorkbook) -> tuple:
        batch = workbook.batch
        return (
            batch.batch_id, batch.part_number, batch.revision, batch.po_number, batch.expected_quantity,
            batch.inspector, batch.inspection_date, batch.material_certificate,
            tuple(doc.document_id for doc in workbook.documents if doc.document_type == "Material Certificate"),
        )

    def edit_job(self) -> None:
        values = edit_fields(self, "Save Job Details", {
            "Inspector": self.inspector.text(), "Inspection date (YYYY-MM-DD)": self.inspection_date.text(),
            "Quantity": self.quantity.text(),
        })
        if values:
            self.save_details(*values)

    def pick_certificate(self) -> None:
        def pick(records: list[Certificate]) -> None:
            rows = [
                {"id": record.entity_id, "number": record.cert_number, "supplier": record.supplier,
                 "heat": record.heat_number} for record in records
            ]
            picker = RecordPicker(self, rows, title="Material Certificates", columns=(
                ("Cert #", "number"), ("Supplier", "supplier"), ("Heat / Lot", "heat"),
            ))
            if picker.exec() and picker.selected_id:
                self.attach_certificate(picker.selected_id)

        self._start("Material Certificates", "Loading certificates...",
                    lambda: active().certificates.list_records(available_only=True), pick)

    def use_tag(self) -> None:
        try:
            key = certificate_id_from_scan(self.tag.text())
        except ValueError as error:
            QMessageBox.warning(self, "Scan Material Tag", str(error))
            return
        self.attach_certificate(key)

    def attach_certificate(self, key: str) -> None:
        def confirm(record):
            if QMessageBox.question(
                self, "Material Certificate",
                f"Save certificate {record.cert_number} ({record.supplier}, heat {record.heat_number}) "
                f"on inspection {self.po_number.text()}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                self.save_details(self.inspector.text(), self.inspection_date.text(), self.quantity.text(), record)

        self._start("Material Certificate", "Checking certificate...", lambda: active().certificates.load(key), confirm)

    def save_details(
        self, inspector: str, inspection_date: str, quantity: str, certificate: Certificate | None = None,
    ) -> None:
        path = self.current_job_path
        if self.client is None or self.busy or not path or not self.before_write():
            return
        expected = self._header

        def write():
            signature = file_signature(path)
            workbook = read_job(path)
            batch = workbook.batch
            if self._job_header(workbook) != expected:
                raise ValueError("The job changed. Reload it before saving.")
            count = positive_whole_number(quantity, "Quantity")
            if count < len(workbook.parts):
                raise ValueError("Quantity cannot be below the number of recorded parts.")
            batch.expected_quantity = count
            batch.inspector = inspector
            batch.inspection_date = date.fromisoformat(inspection_date).isoformat() if inspection_date else ""
            if certificate:
                store = active().certificates
                record = store.load(certificate.entity_id)
                store.require_available(record)
                if record.updated_at != certificate.updated_at:
                    raise ValueError("The certificate changed. Select it again.")
                pdf = store.pdf(record)
                batch.material_certificate = record.cert_number
                workbook.documents = [d for d in workbook.documents if d.document_type != "Material Certificate"]
                workbook.documents.append(Document(
                    record.entity_id, batch.batch_id, "Material Certificate", pdf.name,
                    link_from_job(path.parent, pdf), "Registered material certificate",
                ))
            if signature is None or signature != file_signature(path):
                raise ValueError("The workbook changed during the edit. Reload it before saving.")
            save_workbook_data(path, workbook)
            return workbook

        def saved(workbook):
            self._show(path, workbook)
            if self.loaded:
                self.loaded(path, workbook)
            self.status.setText("Job saved.")

        self._start("Save Job", "Saving job...", write, saved)

    def _open(self, path: Path, inspection: InspectionWorkbook) -> None:
        self._show(path, inspection)
        if self.loaded is not None:
            self.loaded(path, inspection)
        QMessageBox.information(
            self, "Job Loaded",
            f"Loaded:\n{path.name}\n\nJob information and the inspection plan are now available for review.",
        )

    def _confirm_change(self) -> bool:
        if self.current_job_path is None and not self.plan_shown():
            return True
        return QMessageBox.question(
            self, "Change Inspection Plan", CHANGE_PLAN,
        ) == QMessageBox.StandardButton.Yes

    # -- actions --------------------------------------------------------------------------

    def new_job(self) -> None:
        if self.busy:
            return
        if self.current_job_path is not None and QMessageBox.question(
            self, "New Job", "Clear the current job information and start a new job?",
        ) != QMessageBox.StandardButton.Yes:
            return
        self.clear_fields()
        if self.cleared is not None:
            self.cleared()

    def load_job(self) -> None:
        if self.busy:
            return
        start = ""
        with api_context(self.client):
            try:
                start = str(current_document_root())
            except DocumentRootNotConfigured:
                pass
            except (RuntimeError, OSError) as error:
                QMessageBox.critical(self, "Load Job Error", str(error))
                return
        path, _filter = QFileDialog.getOpenFileName(
            self, "Select Existing PO Inspection", start, "Excel Inspection Workbooks (*.xlsx)",
        )
        if not path:
            return
        try:
            inspection = read_job(Path(path))
        except (ExcelStorageError, OSError, ValueError) as error:
            QMessageBox.critical(self, "Load Job Error", str(error))
            return
        self._open(Path(path), inspection)

    def choose_po_inspection(self) -> None:
        if self.busy or self.client is None:
            return
        self._start(
            "Choose PO / Inspection", "Loading purchase order lines...",
            lambda: list(active().production.line_summaries(None)), self._pick_po_line,
        )

    def _pick_po_line(self, lines: list[dict]) -> None:
        records = [
            {
                "id": line["line_id"], "po": line["display_number"], "customer": line["customer"],
                "part": line["part_number"], "revision": line["revision"], "quantity": line["quantity"],
                "line": line["position"], "status": "Closed" if line["closed"] else "Open",
            }
            for line in lines
        ]
        orders = {line["line_id"]: line["order_id"] for line in lines}
        picker = RecordPicker(
            self, records, title="Choose PO / Inspection", columns=PO_COLUMNS, action="Open / Prepare",
            prompt=PO_PROMPT, filter_toggle=("Hide closed lines", lambda record: record["status"] != "Closed"),
        )
        if picker.exec() != QDialog.DialogCode.Accepted or picker.selected_id is None:
            return
        line_id = picker.selected_id
        order_id = orders[line_id]
        self._start(
            "Choose PO / Inspection", "Finding the saved inspection...",
            lambda: inspection_for_line(order_id, line_id),
            lambda found: self._line_found(found, order_id, line_id),
        )

    def _line_found(self, found: Found | None, order_id: str, line_id: str) -> None:
        if found is None:
            self.prepare(order_id, line_id)
            return
        if self._confirm_change():
            self._open(*found)

    def prepare(self, order_id: str, line_id: str, scan: str = "") -> None:
        client = self.client
        if client is None:
            return
        source = "traveler" if scan else "PO line"
        if QMessageBox.question(
            self, "Create Job", NOT_PREPARED.format(source=source),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes or not self._confirm_change():
            return
        self._start("Create Job", "Preparing inspection...",
                    lambda: prepare_inspection(client, order_id, line_id, scan),
                    lambda result: self._open(*result))

    def scan_traveler(self) -> None:
        if self.busy or self.client is None:
            return
        if self.current_job_path is not None:
            self._scan_failed(ValueError(
                "A saved inspection job is loaded. Use New Job before scanning another traveler."
            ))
            return
        text = self.scan.text()
        self._start(
            "Scan Traveler", "Reading the traveler...", lambda: inspection_for_traveler(text),
            lambda result: self._traveler_found(result, text), self._scan_failed,
        )

    def _scan_failed(self, error: Exception) -> None:
        self.scan_status.setText(str(error))
        QMessageBox.critical(self, "Scan Traveler", str(error))

    def _traveler_found(self, found: Found | None, scan: str) -> None:
        if found is None:
            self.scan_status.setText("No saved inspection found for this traveler.")
            self.prepare("", "", scan)
            return
        if not self._confirm_change():
            return
        self._open(*found)
        self.scan.clear()
        self.scan_status.setText(OPENED)

    def open_certificate(self) -> None:
        path = Path(self.cert_path.text())
        if not path.is_file():
            QMessageBox.critical(self, "Material Certificate", f"The material certificate could not be found:\n{path}")
            return
        try:
            open_file(path)
        except OSError as error:
            QMessageBox.critical(self, "Material Certificate", f"Could not open the material certificate:\n{error}")


# -- Inspection Plan ----------------------------------------------------------------------------


class PlanPanel(QWidget):
    """The loaded job's inspection plan, read-only, with its drawing."""

    def __init__(self) -> None:
        super().__init__()
        self.plan: InspectionPlan | None = None
        self.job_path: Path | None = None
        self.drawing_window: DrawingWindow | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        fields = form()
        self.fields: dict[str, QLineEdit] = {}
        for key, label in (
            ("part_number", "Part Number"), ("revision", "Revision"), ("customer", "Customer"),
            ("inspection_pdf", "Inspection PDF"),
        ):
            self.fields[key] = read_only(label)
            fields.addRow(f"{label}:", self.fields[key])
        layout.addLayout(fields)
        self.show_drawing_button = QPushButton("Show Drawing")
        self.show_drawing_button.clicked.connect(self.show_drawing)
        self.open_pdf_button = QPushButton("Open PDF")
        self.open_pdf_button.clicked.connect(self.open_pdf)
        layout.addWidget(flow_row(self.show_drawing_button, self.open_pdf_button))
        layout.addWidget(hint(PLAN_HINT))
        self.view = tree(PLAN_COLUMNS)
        self.view.setAccessibleName("Characteristics")
        self.view.setMinimumHeight(120)
        self.view.itemSelectionChanged.connect(self._sync_drawing)
        layout.addWidget(self.view, 1)
        self.status = QLabel("No inspection plan loaded.")
        self.status.setAccessibleName("Plan status")
        layout.addWidget(self.status)
        self.display_plan(None, None)

    def pdf_path(self) -> Path | None:
        return plan_pdf_path(self.plan, self.job_path)

    def _image_path(self, image: str) -> str:
        # Job workbooks store images relative to themselves, as the Inspection tab reads them.
        if image and not Path(image).is_absolute() and self.job_path:
            return str(self.job_path.parent / image)
        return image

    def display_plan(self, plan: InspectionPlan | None, job_path: Path | None) -> None:
        self.plan = plan
        self.job_path = job_path
        for key, field in self.fields.items():
            field.setText(getattr(plan, key) if plan else "")
        self.view.clear()
        characteristics = plan.characteristics if plan else []
        columns = tuple(key for key, _heading, _width in PLAN_COLUMNS)
        for index, characteristic in enumerate(characteristics):
            item = SortItem(self.view, columns, {
                "number": str(characteristic.balloon),
                "nominal": format_number(characteristic.nominal),
                "plus_tol": format_number(characteristic.plus_tolerance),
                "minus_tol": format_number(characteristic.minus_tolerance),
                "type": characteristic.measurement_type,
                "description": characteristic.description,
                "units": characteristic.units,
                "inspection_method": characteristic.inspection_method,
                "indicator_method": characteristic.indicator_method,
                "indicator_reversed": "Yes" if characteristic.indicator_reversed else "",
                "image_label": image_label(self._image_path(characteristic.image)),
            }, {
                "number": characteristic.balloon,
                "nominal": characteristic.nominal, "plus_tol": characteristic.plus_tolerance,
                "minus_tol": characteristic.minus_tolerance,
            })
            item.setData(0, CHARACTERISTIC_ROLE, index)
        self.view.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        two_gauge = any(item.measurement_type == TWO_GAUGE_MEASUREMENT_TYPE for item in characteristics)
        for key in TWO_GAUGE_COLUMNS:
            self.view.setColumnHidden(columns.index(key), not two_gauge)
        pdf = self.pdf_path()
        self.show_drawing_button.setEnabled(pdf is not None)
        self.open_pdf_button.setEnabled(pdf is not None)
        self.status.setText(
            f"{len(characteristics)} characteristic{'s' if len(characteristics) != 1 else ''}."
            if plan else "No inspection plan loaded."
        )
        self._sync_drawing()

    def selected_characteristic(self) -> Characteristic | None:
        items = self.view.selectedItems()
        if not items or self.plan is None:
            return None
        return self.plan.characteristics[items[0].data(0, CHARACTERISTIC_ROLE)]

    def _missing_pdf(self, title: str) -> Path | None:
        path = self.pdf_path()
        if path is None:
            QMessageBox.warning(self, title, "No inspection PDF is stored in the loaded inspection plan.")
            return None
        if not path.is_file():
            QMessageBox.critical(self, title, f"The inspection PDF could not be found:\n{path}")
            return None
        return path

    def open_pdf(self) -> None:
        path = self._missing_pdf("Inspection PDF")
        if path is None:
            return
        try:
            open_file(path)
        except OSError as error:
            QMessageBox.critical(self, "Inspection PDF", f"Could not open the inspection PDF:\n{error}")

    def show_drawing(self) -> None:
        if self._missing_pdf("Inspection Drawing") is None:
            return
        if self.drawing_window is None:
            plan = self.plan
            title = "Inspection Plan Drawing"
            if plan and plan.part_number:
                title += f" - {plan.part_number}" + (f" rev {plan.revision}" if plan.revision else "")
            window = DrawingWindow(self.window(), title)
            window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            window.destroyed.connect(self._drawing_closed)
            self.drawing_window = window
        self.drawing_window.showNormal()
        self._sync_drawing()
        self.drawing_window.raise_()

    def _drawing_closed(self) -> None:
        self.drawing_window = None

    def _sync_drawing(self) -> None:
        window = self.drawing_window
        if window is None:
            return
        path = self.pdf_path()
        if path is None:
            window.show_message("No inspection drawing for the loaded plan.")
            return
        try:
            window.show_pdf(path)
        except DrawingError as error:
            window.show_message(str(error))
            return
        window.highlight(self.selected_characteristic())


# -- the page -----------------------------------------------------------------------------------


def placeholder(text: str) -> QWidget:
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 12, 0, 0)
    layout.addWidget(hint(text))
    layout.addStretch()
    return widget


class QualityBuilderPage(QScrollArea):
    def __init__(self, client: ApiClient | None = None, default_inspector: str = "") -> None:
        super().__init__()
        self.client = client
        if client is not None:
            module_registry.set_api_client(client)
        start_measurement_helpers()
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)

        body = QWidget()
        layout = PageLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        self.notice = hint(CONNECTED_NOTICE if client is not None else NO_WORKSPACE)
        layout.addWidget(self.notice)

        self.job_info = JobInfoPanel(client, default_inspector)
        self.plan_view = PlanPanel()
        self.inspection = InspectionPanel()
        self.results = ResultsPanel(client)
        self.job_info.loaded = self._job_loaded
        self.job_info.before_write = self.inspection.confirm_close
        self.job_info.cleared = self._job_cleared
        self.job_info.plan_shown = lambda: self.plan_view.plan is not None
        self.inspection.plan_changed = self._plan_changed
        self.results.before_read = self.inspection.wait_for_saves

        self.tabs = QTabWidget()
        self.job_info.busy_changed.connect(self.tabs.setDisabled)
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self.job_info, "Job Info")
        self.tabs.addTab(self.plan_view, "Inspection Plan")
        in_process = self.tabs.addTab(placeholder(IN_PROCESS_HINT), "In Process")
        self.tabs.setTabToolTip(in_process, NOT_MIGRATED)
        self.inspection_scroll = QScrollArea()
        self.inspection_scroll.setWidgetResizable(True)
        self.inspection_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.inspection_scroll.setWidget(self.inspection)
        self.tabs.addTab(self.inspection_scroll, "Inspection")
        self.tabs.addTab(self.results, "Results")
        self.tabs.currentChanged.connect(self._tab_changed)
        layout.addWidget(self.tabs, 1)
        self.setWidget(body)

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Settings", self)
        unavailable_action(menu, "Stock Inspection Images...")
        menu.addAction("Measurement Devices...").triggered.connect(lambda: self.inspection.configure_devices(self))
        return menu

    @property
    def busy(self) -> bool:
        return self.job_info.busy or self.results.busy

    def confirm_close(self) -> bool:
        """Do not close until recorded measurements are safely written."""
        return self.inspection.confirm_close()

    def _job_loaded(self, path: Path, inspection: InspectionWorkbook) -> None:
        self.plan_view.display_plan(inspection.plan, path)
        self.inspection.set_job(inspection.plan, inspection.batch, path)
        self.results.set_job(path)

    def _job_cleared(self) -> None:
        # Like Tk, New Job keeps the plan on view and clears the job's inspection and results.
        self.inspection.clear_job()
        self.results.set_job(None)

    def _plan_changed(self) -> None:
        if self.inspection.plan is not None:
            self.plan_view.display_plan(self.inspection.plan, self.inspection.job_path)

    def _tab_changed(self, index: int) -> None:
        widget = self.tabs.widget(index)
        if widget is self.inspection_scroll:
            # Let the tab finish switching before the equipment review opens over it.
            QTimer.singleShot(0, self._start_inspection)
        elif widget is self.results:
            self.results.refresh()

    def _start_inspection(self) -> None:
        if self.tabs.currentWidget() is self.inspection_scroll:
            self.inspection.start_inspection()
