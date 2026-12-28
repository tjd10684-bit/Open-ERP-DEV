"""Qt Quality Builder: open saved inspection jobs, inspect parts and generate the reports.

Job Info opens a saved job (Load Job, Choose PO / Inspection or a traveler scan) and the Inspection Plan
tab shows its plan read-only. New jobs use an existing plan; results stay in the shared workbook, which
the Open ERP server keeps: this PC reads and saves jobs through the API (see job_store).
"""

from __future__ import annotations

from collections.abc import Callable
import copy
from dataclasses import astuple
from datetime import date, datetime
import logging
from pathlib import Path, PurePosixPath
import posixpath
from uuid import UUID

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QStyle,
    QTabWidget, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, InspectionJob
from inspection_front_end.modules.excel_storage import Document, InspectionWorkbook
from inspection_front_end.stores import active
from master_front_end import __version__, module_registry
from material_certificates.labels import certificate_id_from_scan
from material_certificates.persistence import Certificate
from qms_common.document_store import DocumentStoreError, is_root_relative
from qms_common.inspection_documents import ProductionCounts
from qms_common.measurement_modules.host import start_measurement_modules
from qms_common.number_input import positive_whole_number

from . import job_store, opened_files
from .date_field import DateField
from .editing import button, edit_fields
from .flow_layout import columns, flow_row
from .material_certificates import MaterialPicker, certificate_copy
from .opening import open_document
from .production_counts import CountDialog, StockAndScrap
from .quality_in_process import InProcessPanel
from .quality_inspection import InspectionPanel
from .quality_plan import PlanPanel, show_stock_image_manager
from .quality_results import ResultsPanel
from .requests import RequestOwner, api_context
from .phone_tag import PhoneTag
from .widgets import PO_CUSTOMER_FILTER, ElidedLabel, PageLayout, RecordPicker, hint

logger = logging.getLogger(__name__)

CONNECTED_NOTICE = (
    "Open an inspection or create one from a saved plan. Job details, certificates and measurements "
    "are saved in the inspection workbook."
)
NO_WORKSPACE = (
    "No workspace connected. Inspection jobs are kept on the Open ERP server, so connect to a workspace "
    "to open one."
)
SCAN_HINT = "Scan a traveler QR, then press Enter or Use Traveler."
OPENED = "Opened the existing inspection job; measurements preserved."
NOT_PREPARED = (
    "No saved inspection was found for this {source}. Create it now?\n\n"
    "If QC has not saved the inspection plan yet, the job is created to wait for it."
)
WAITING_FOR_PLAN = (
    "This job has no inspection plan yet. Material, counts and job details can be recorded now; "
    "parts can be measured once QC saves the inspection plan."
)
CHANGE_PLAN = "Changing the inspection plan will clear the current plan and job information. Continue?"
PO_PROMPT = (
    "Choose a PO line to open its inspection or prepare a new one. Uncheck the filter to show closed lines."
)
PO_COLUMNS = (
    ("PO", "po"), ("Customer", "customer"), ("Part", "part"), ("Rev", "revision"), ("Qty", "quantity"),
    ("Line", "line"), ("Status", "status"),
)


def document_key(job_key: str, link: str) -> str:
    """A document linked from a job, as its path in the document folder; an older absolute link as is."""
    if not is_root_relative(link):
        return link
    return posixpath.normpath(posixpath.join(posixpath.dirname(job_key), link.replace("\\", "/")))


def is_library_id(document_id: str) -> bool:
    """Whether a job's certificate is a Material Library entry, rather than a PDF copied beside an older job."""
    try:
        return str(UUID(document_id)) == document_id.lower()
    except ValueError:
        return False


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


def short(field: QLineEdit, characters: int) -> QLineEdit:
    """Size a field for a short value (a quantity, cert number or date) instead of the whole column."""
    field.setMaximumWidth(field.fontMetrics().horizontalAdvance("0" * characters) + 40)
    return field


def group(title: str) -> tuple[QGroupBox, QFormLayout]:
    box = QGroupBox(title)
    fields = form()
    box.setLayout(fields)
    return box, fields


class JobBrowser(RequestOwner, QDialog):
    """Load Job's file picker: the folders and job workbooks in the server's document folder."""

    def __init__(self, parent: QWidget, client: ApiClient, folder: str = "") -> None:
        super().__init__(parent)
        self.client = client
        self.folder = ""
        self.selected: str | None = None
        self.setWindowTitle("Select Existing PO Inspection")
        self.resize(560, 420)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.up_button = QPushButton("Up")
        self.up_button.clicked.connect(lambda: self.show_folder(posixpath.dirname(self.folder)))
        self.location = ElidedLabel()
        self.location.setAccessibleName("Folder")
        top.addWidget(self.up_button)
        top.addWidget(self.location, 1)
        layout.addLayout(top)
        self.entries = QListWidget()
        self.entries.setAccessibleName("Folders and inspection jobs")
        self.entries.itemActivated.connect(self._choose)
        self.entries.currentItemChanged.connect(self._update_buttons)
        layout.addWidget(self.entries, 1)
        self.status = hint("")
        layout.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel)
        self.open_button = buttons.button(QDialogButtonBox.StandardButton.Open)
        buttons.accepted.connect(lambda: self._choose(self.entries.currentItem()))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.show_folder(folder)

    def show_folder(self, folder: str) -> None:
        if self.busy:
            return
        client = self.client
        self.entries.clear()
        self.up_button.setEnabled(False)
        self.status.setText("Loading...")
        self.launch(lambda: client.list_files(folder), lambda entries: self._listed(folder, entries), self._failed)

    def _listed(self, folder: str, entries: list) -> None:
        self.folder = folder
        self.location.setText(folder or "Document folder")
        style = self.style()
        for entry in entries:
            if not entry.is_folder and (not entry.name.lower().endswith(".xlsx") or entry.name.startswith("~$")):
                continue
            icon = style.standardIcon(
                QStyle.StandardPixmap.SP_DirIcon if entry.is_folder else QStyle.StandardPixmap.SP_FileIcon
            )
            item = QListWidgetItem(icon, entry.name)
            item.setData(Qt.ItemDataRole.UserRole, (entry.path, entry.is_folder))
            self.entries.addItem(item)
        self.up_button.setEnabled(bool(folder))
        self.status.setText("" if self.entries.count() else "No folders or inspection workbooks here.")
        self._update_buttons()

    def _failed(self, error: Exception) -> None:
        self.up_button.setEnabled(bool(self.folder))
        self.status.setText(str(error))
        self._update_buttons()

    def _update_buttons(self, *_args) -> None:
        self.open_button.setEnabled(not self.busy and self.entries.currentItem() is not None)

    def _choose(self, item: QListWidgetItem | None) -> None:
        if item is None or self.busy:
            return
        path, is_folder = item.data(Qt.ItemDataRole.UserRole)
        if is_folder:
            self.show_folder(path)
            return
        self.selected = path
        self.accept()


# -- Job Info -----------------------------------------------------------------------------------


class JobInfoPanel(RequestOwner, QWidget):
    """Open or prepare a job and update its workbook without replacing recorded measurements."""

    busy_changed = Signal(bool)
    counts_saved = Signal(object, object, object, object)

    def __init__(self, client: ApiClient | None = None, default_inspector: str = "") -> None:
        super().__init__()
        self.client = client
        self.default_inspector = default_inspector
        self.current_job_path: str | None = None
        self.certificate_id = ""
        self._browse_folder = ""
        self.loaded: Callable[[InspectionJob], None] | None = None
        self.cleared: Callable[[], None] | None = None
        self.before_write: Callable[[], bool] = lambda: True
        self.before_save: Callable[[], bool] = lambda: True
        self.before_count: Callable[[], bool] = lambda: True
        self.before_change: Callable[[], bool] = lambda: True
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
        layout.addLayout(fields)

        # The job on the left and its material on the right; they stack only on a narrow window.
        job, job_fields = group("Job")
        self.po_number = read_only("PO Number")
        self.choose_po = QPushButton("Choose PO / Inspection...")
        self.choose_po.clicked.connect(self.choose_po_inspection)
        job_fields.addRow("PO Number:", field_row(self.po_number, self.choose_po))
        self.quantity = short(read_only("Quantity"), 8)
        job_fields.addRow("Quantity:", self.quantity)
        self.inspector = read_only("Inspector")
        job_fields.addRow("Inspector:", self.inspector)
        # Picking or typing a date saves it to the loaded job, through Edit Job's checks.
        self.inspection_date = short(DateField(), 12)
        self.inspection_date.setAccessibleName("Inspection Date")
        self.inspection_date.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.inspection_date.chosen.connect(self.change_inspection_date)
        self.inspection_date.editingFinished.connect(self.change_inspection_date)
        job_fields.addRow("Inspection Date:", self.inspection_date)

        material, material_fields = group("Material")
        self.tag = QLineEdit()
        self.tag.setAccessibleName("Scan Material Tag")
        self.tag.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.tag.returnPressed.connect(self.use_tag)
        self.use_tag_button = button("Use Tag", self.use_tag)
        material_fields.addRow("Scan Material Tag:", field_row(self.tag, self.use_tag_button))
        self.phone_tag = PhoneTag(client)
        self.phone_tag.scanned.connect(self.offer_phone_tag)
        self.phone_tag.relevant.connect(lambda shown: material_fields.setRowVisible(self.phone_tag, shown))
        material_fields.addRow("", self.phone_tag)
        material_fields.setRowVisible(self.phone_tag, False)
        self.cert_number = short(read_only("Material Cert Number"), 18)
        material_fields.addRow("Cert Number:", self.cert_number)
        self.cert_path = read_only("Material Certificate")
        self.open_cert = QPushButton("Open")
        self.open_cert.clicked.connect(self.open_certificate)
        material_fields.addRow("Certificate:", field_row(self.cert_path, self.open_cert))
        self.choose_cert = button("Choose from Library...", self.pick_certificate)
        material_fields.addRow("", flow_row(self.choose_cert))

        self.new_button = QPushButton("New Job")
        self.new_button.clicked.connect(self.new_job)
        self.save_button = button("Save Job", self.save_job)
        self.save_button.setToolTip(
            "Results and job details already save as you enter them. Save Job writes anything still waiting "
            "and checks the job file matches this screen."
        )
        self.edit_button = button("Edit Job...", self.edit_job)
        self.load_button = QPushButton("Load Job")
        self.load_button.clicked.connect(self.load_job)
        self.status = hint("")
        self.status.setAccessibleName("Job status")
        actions = flow_row(self.new_button, self.save_button, self.load_button, self.edit_button, self.status)

        self.material_snapshot = QGroupBox("Material Snapshot")
        grid = QGridLayout(self.material_snapshot)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(1, 2)
        grid.setColumnStretch(3, 1)
        self.open_snapshot_cert = button("Open Cert PDF", self.open_certificate)
        self.material_values: dict[str, ElidedLabel] = {}
        for key, label, row, column in (
            ("supplier", "Supplier", 0, 0), ("heat_number", "Heat / Lot", 0, 2),
            ("material_class", "Class", 1, 0), ("material_subclass", "Subclass", 1, 2),
            ("material_tag", "Material Tag Line", 2, 0),
        ):
            grid.addWidget(QLabel(f"{label}:"), row, column)
            value = ElidedLabel()
            value.setAccessibleName(label)
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            if key == "material_tag":
                grid.addWidget(field_row(value, self.open_snapshot_cert), row, 1, 1, 3)
            else:
                grid.addWidget(value, row, column + 1)
            self.material_values[key] = value
        self.material_spec = QPlainTextEdit()
        self.material_spec.setAccessibleName("Material / Spec")
        self.material_spec.setReadOnly(True)
        self.material_spec.setFixedHeight(self.material_spec.fontMetrics().lineSpacing() * 2 + 14)
        grid.addWidget(QLabel("Material / Spec:"), 3, 0)
        grid.addWidget(self.material_spec, 3, 1, 1, 3)

        self.production = StockAndScrap(client, self.edit_counts)
        layout.addWidget(columns(job, material))
        layout.addWidget(columns(self.production, self.material_snapshot))
        layout.addWidget(actions)
        layout.addStretch()
        self.clear_fields()

    def _set_busy(self, busy: bool, status: str = "") -> None:
        workspace = self.client is not None
        for widget in (self.scan, self.use_traveler, self.choose_po):
            widget.setEnabled(workspace and not busy)
        for widget in (self.choose_cert, self.use_tag_button, self.tag, self.edit_button, self.save_button,
                       self.inspection_date, self.production.cut_button, self.production.finish_button):
            widget.setEnabled(workspace and not busy and self.current_job_path is not None)
        self.new_button.setEnabled(not busy)
        self.load_button.setEnabled(workspace and not busy)
        self.status.setText(status)
        self.busy_changed.emit(busy)

    def _start(self, title: str, working: str, action: Callable[[], object],
               finished: Callable[[object], None], failed: Callable[[Exception], None] | None = None) -> None:
        if self.busy:
            return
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
        self.launch(run, done, report)

    # -- fields ---------------------------------------------------------------------------

    def clear_fields(self) -> None:
        self.current_job_path = None
        self.certificate_id = ""
        for field in (self.po_number, self.quantity, self.cert_number, self.cert_path):
            field.clear()
        self.inspector.setText(self.default_inspector)
        self.inspection_date.clear()
        self.scan.clear()
        self.tag.clear()
        self._show_material(None)
        self.phone_tag.set_job(None, "")
        self.production.set_job(None, None)
        self._set_busy(False)
        self.scan_status.setText(SCAN_HINT)

    def _show_material(self, document: Document | None) -> None:
        for control in (self.open_cert, self.open_snapshot_cert):
            control.setEnabled(bool(self.cert_path.text()))
        # A legacy link has no snapshot. Never present today's library entry as historical data.
        for key, value in self.material_values.items():
            value.setText(getattr(document, key) if document else "")
        self.material_spec.setPlainText(document.material if document else "")

    def _show(self, job: InspectionJob) -> None:
        key, inspection = job.path, job.workbook
        batch = inspection.batch
        self._header = self._job_header(inspection)
        # A job with no inspector gets the signed-in employee, and the Inspection tab's copy of the batch
        # matches so measurements are stamped with what this form shows.
        if not batch.inspector.strip():
            batch.inspector = self.default_inspector
        self.current_job_path = key
        self._browse_folder = posixpath.dirname(key)
        self.po_number.setText(batch.po_number)
        self.quantity.setText(str(batch.expected_quantity))
        self.inspector.setText(batch.inspector)
        self.inspection_date.setText(batch.inspection_date)
        self.cert_number.setText(batch.material_certificate)
        document = next(
            (item for item in inspection.documents if item.document_type == "Material Certificate"), None,
        )
        self.certificate_id = document.document_id if document else ""
        self.cert_path.setText(
            document_key(key, document.relative_path) if document and document.relative_path else ""
        )
        self._show_material(document)
        self.tag.clear()
        self.phone_tag.set_job(job.line_id, self.certificate_id)
        self.production.set_job(key, inspection, job.line_id)
        self._set_busy(False)

    @staticmethod
    def _job_header(workbook: InspectionWorkbook) -> tuple:
        batch = workbook.batch
        return (
            batch.batch_id, batch.part_number, batch.revision, batch.po_number, batch.expected_quantity,
            batch.inspector, batch.inspection_date, batch.material_certificate,
            tuple(astuple(doc) for doc in workbook.documents if doc.document_type == "Material Certificate"),
            workbook.plan.customer,
        )

    @classmethod
    def _job_for_edit(
        cls, client: ApiClient, key: str, header: tuple, counts: ProductionCounts,
    ) -> InspectionJob:
        job = job_store.read(client, key)
        if cls._job_header(job.workbook) != header or job.workbook.batch.counts != counts:
            raise ValueError("The job changed. Reload it before saving.")
        return job

    def edit_counts(self, finish: bool) -> None:
        key, client = self.current_job_path, self.client
        if client is None or key is None or self.busy:
            return
        expected, previous = self._header, self.production.counts
        dialog = CountDialog(self, PurePosixPath(key).stem, previous, finish=finish)
        accepted = dialog.exec()
        counts = dialog.result
        dialog.deleteLater()
        if not accepted or counts == previous or not self.before_count():
            return
        line_id = self.production.line_id

        def write():
            job = self._job_for_edit(client, key, expected, previous)
            return job.sha256, client.save_inspection_counts(key, counts, job.sha256, line_id)

        def saved(versions) -> None:
            self.production.update_counts(counts)
            self.counts_saved.emit(key, counts, *versions)
            self.status.setText("Counts saved.")

        self._start("Stock and Scrap", "Saving counts...", write, saved)

    def edit_job(self) -> None:
        values = edit_fields(
            self, "Save Job Details", {
                "Inspector": self.inspector.text(), "Inspection date": self.inspection_date.text(),
                "Quantity": self.quantity.text(),
            }, date_fields={"Inspection date"},
        )
        if values:
            self.save_details(*values)

    def save_job(self) -> None:
        """Peace of mind: results already save as they are recorded, so finish any write still waiting and
        check the job file on disk matches this screen."""
        key, client = self.current_job_path, self.client
        if client is None or key is None or self.busy or not self.before_save():
            return
        if self.inspection_date.iso_text() != self._header[6]:
            self.change_inspection_date()
            return
        expected, counts = self._header, self.production.counts
        self._start(
            "Save Job", "Saving job...", lambda: self._job_for_edit(client, key, expected, counts),
            lambda _result: self.status.setText(
                f"Job saved {datetime.now():%H:%M}. Everything is in {PurePosixPath(key).name}."
            ),
        )

    def change_inspection_date(self) -> None:
        if self.current_job_path is None or self.busy:
            return
        saved = self._header[6]  # the loaded job's inspection date (see _job_header)
        value = self.inspection_date.iso_text()
        if value == saved:
            return
        if value and not self.inspection_date.date().isValid():
            self.inspection_date.setText(saved)
            self.status.setText("Enter the inspection date as YYYY-MM-DD.")
            return
        self.save_details(self.inspector.text(), value, self.quantity.text())
        if not self.busy:  # The save did not start (no workspace or unsaved work declined).
            self.inspection_date.setText(saved)

    def pick_certificate(self) -> None:
        def load():
            store = active().certificates
            return store.class_choices(), store.list_records(available_only=True)

        def pick(result: tuple[dict[str, list[str]], list[Certificate]]) -> None:
            picker = MaterialPicker(self, *result)
            if picker.exec() and picker.selected_id:
                self.attach_certificate(picker.selected_id)
            picker.deleteLater()

        self._start("Material Library", "Loading certificates...", load, pick)

    def offer_phone_tag(self, scan: str) -> None:
        # Fill the field as a desktop scan would, unless the operator has already typed a tag.
        if not self.tag.text().strip():
            self.tag.setText(scan)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # A phone may have scanned the tag while another tab was open.
        self.phone_tag.refresh()

    def use_tag(self) -> None:
        try:
            key = certificate_id_from_scan(self.tag.text())
        except ValueError as error:
            QMessageBox.warning(self, "Scan Material Tag", str(error))
            return
        self.attach_certificate(key)

    def attach_certificate(self, key: str) -> None:
        def confirm(record: Certificate):
            action = "Replace the saved material" if self.cert_number.text() else "Save this material"
            spec = self.fontMetrics().elidedText(" ".join(record.material.split()), Qt.TextElideMode.ElideRight, 440)
            if QMessageBox.question(
                self, "Material Certificate",
                f"{action} on inspection {self.po_number.text()}?\n\n"
                f"Certificate: {record.cert_number}\nSupplier: {record.supplier}\n"
                f"Heat / Lot: {record.heat_number}\nMaterial / Spec: {spec}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                self.save_details(self.inspector.text(), self.inspection_date.text(), self.quantity.text(), record)

        self._start("Material Certificate", "Checking certificate...", lambda: active().certificates.load(key), confirm)

    def save_details(
        self, inspector: str, inspection_date: str, quantity: str, certificate: Certificate | None = None,
    ) -> None:
        key, client = self.current_job_path, self.client
        if client is None or self.busy or not key or not self.before_write():
            return
        expected, original_counts = self._header, self.production.counts

        def write():
            job = self._job_for_edit(client, key, expected, original_counts)
            workbook = job.workbook
            batch = workbook.batch
            count = positive_whole_number(quantity, "Quantity")
            # An overrun (more parts inspected than ordered) must not block saving other details.
            if count != batch.expected_quantity and count < len(workbook.parts):
                raise ValueError("Quantity cannot be below the number of recorded parts.")
            batch.expected_quantity = count
            batch.inspector = inspector
            batch.inspection_date = date.fromisoformat(inspection_date).isoformat() if inspection_date else ""
            # The server checks a chosen certificate and its PDF, names it on the job and tells Material Recall.
            saved = job_store.save(client, key, workbook, job.sha256, certificate=certificate)
            return job_store.read(client, key), saved.note

        def saved(result):
            job, note = result
            self._show(job)
            if self.loaded:
                self.loaded(job)
            self.status.setText(note or "Job saved.")

        def failed(error: Exception) -> None:
            self.inspection_date.setText(expected[6])  # Show the date the job still has.
            QMessageBox.critical(self, "Save Job", str(error))

        self._start("Save Job", "Saving job...", write, saved, failed)

    def _open(self, job: InspectionJob, *, scan_status: str = "") -> None:
        if not self.before_change():
            return
        self._show(job)
        if self.loaded is not None:
            self.loaded(job)
        if scan_status:
            self.scan.clear()
            self.scan_status.setText(scan_status)
        waiting = not job.workbook.plan.characteristics
        if waiting:
            self.status.setText(WAITING_FOR_PLAN)
        QMessageBox.information(
            self, "Job Loaded",
            f"Loaded:\n{PurePosixPath(job.path).name}\n\n" + (
                WAITING_FOR_PLAN if waiting
                else "Job information and the inspection plan are now available for review."
            ),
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
        if not self.before_change():
            return
        self.clear_fields()
        if self.cleared is not None:
            self.cleared()

    def load_job(self) -> None:
        if self.busy or self.client is None:
            return
        browser = JobBrowser(self, self.client, self._browse_folder)
        accepted = browser.exec() == QDialog.DialogCode.Accepted
        key = browser.selected
        browser.deleteLater()
        if accepted and key:
            self._browse_folder = posixpath.dirname(key)
            self.open_path(key)

    def open_path(self, key: str) -> None:
        """Load the job at ``key`` in the document folder, as Load Job does with the one picked."""
        client = self.client
        if self.busy or client is None:
            return
        self._start("Load Job Error", "Opening the job...", lambda: job_store.open_job(client, key), self._open)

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
            **PO_CUSTOMER_FILTER,
        )
        if picker.exec() != QDialog.DialogCode.Accepted or picker.selected_id is None:
            return
        line_id = picker.selected_id
        order_id = orders[line_id]
        client = self.client
        self._start(
            "Choose PO / Inspection", "Finding the saved inspection...",
            lambda: client.find_inspection_job(po_id=order_id, line_id=line_id),
            lambda found: self._line_found(found, order_id, line_id),
        )

    def _line_found(self, found: InspectionJob | None, order_id: str, line_id: str) -> None:
        if found is None:
            self.prepare(order_id, line_id)
            return
        if self._confirm_change():
            self._open(found)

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
        scan_status = "Inspection ready for this traveler." if scan else ""
        self._start(
            "Create Job", "Preparing inspection...",
            lambda: client.prepare_inspection_job(po_id=order_id, line_id=line_id, scan=scan),
            lambda job: self._open(job, scan_status=scan_status),
        )

    def scan_traveler(self) -> None:
        client = self.client
        if self.busy or client is None:
            return
        if self.current_job_path is not None:
            self._scan_failed(ValueError(
                "A saved inspection job is loaded. Use New Job before scanning another traveler."
            ))
            return
        text = self.scan.text()
        self._start(
            "Scan Traveler", "Reading the traveler...", lambda: client.find_inspection_job(scan=text),
            lambda result: self._traveler_found(result, text), self._scan_failed,
        )

    def _scan_failed(self, error: Exception) -> None:
        self.scan_status.setText(str(error))
        QMessageBox.critical(self, "Scan Traveler", str(error))

    def _traveler_found(self, found: InspectionJob | None, scan: str) -> None:
        if found is None:
            self.scan_status.setText("No saved inspection found for this traveler.")
            self.prepare("", "", scan)
            return
        if not self._confirm_change():
            return
        self._open(found, scan_status=OPENED)

    def open_certificate(self) -> None:
        link, certificate_id, client = self.cert_path.text(), self.certificate_id, self.client
        if not link or client is None:
            return

        def fetch() -> Path:
            if is_library_id(certificate_id):
                return certificate_copy(client, active().certificates.load(certificate_id))
            if is_root_relative(link):
                return opened_files.read_only_copy(client, link).local
            # An older job may name a certificate outside the document folder.
            if not Path(link).is_file():
                raise DocumentStoreError(f"The material certificate could not be found:\n{link}")
            return Path(link)

        self._start(
            "Material Certificate", "Opening the certificate...", fetch,
            lambda path: open_document(self, "Material Certificate", path, "the material certificate"),
        )


# -- the page -----------------------------------------------------------------------------------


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
        self.plan_view = PlanPanel(client)
        self.in_process = InProcessPanel(lambda: self.plan_view.get_current_plan())
        self.inspection = InspectionPanel()
        self.inspection.client = self.in_process.inspection.client = client
        self.results = ResultsPanel(client)
        self.job_info.loaded = self._job_loaded
        self.job_info.before_write = self.inspection.confirm_close
        self.job_info.before_save = self.inspection.confirm_workbook_saved
        self.job_info.before_count = self.inspection.confirm_workbook_saved
        self.job_info.before_change = self._before_job_change
        self.job_info.cleared = self._job_cleared
        self.job_info.plan_shown = (
            lambda: self.plan_view.plan is not None or self.plan_view.has_unsaved_changes()
        )
        self.plan_view.confirm_replace = self._confirm_plan_replaced
        self.plan_view.plan_replaced = self._plan_replaced
        self.plan_view.jobs_filled = self._jobs_filled
        self.inspection.plan_changed = self._plan_changed
        self.results.before_read = self.inspection.wait_for_saves
        for inspection in (self.inspection, self.in_process.inspection):
            self.job_info.counts_saved.connect(inspection.production_counts_saved)
            inspection.restore_context = self._prepare_inspection_recovery
            inspection.restore_finished = self._inspection_recovered

        self.tabs = QTabWidget()
        self.job_info.busy_changed.connect(self.tabs.setDisabled)
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self.job_info, "Job Info")
        self.tabs.addTab(self.plan_view, "Inspection Plan")
        self.tabs.addTab(self.in_process, "In Process")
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
        menu.addAction("Stock Inspection Images...").triggered.connect(
            lambda: show_stock_image_manager(self, self.client)
        )
        menu.addAction("Measurement Devices...").triggered.connect(lambda: self.inspection.configure_devices(self))
        return menu

    @property
    def busy(self) -> bool:
        return self.job_info.busy or self.results.busy or self.plan_view.busy

    def confirm_close(self, *, check_plan: bool = True) -> bool:
        """Do not close until recorded measurements are safely written."""
        if self.plan_view.busy:
            QMessageBox.information(
                self, "Inspection Plan", "Wait for the part selection to finish before closing Quality Builder.",
            )
            return False
        if check_plan and self.plan_view.has_unsaved_changes() and QMessageBox.question(
            self, "Inspection Plan", "Discard the unsaved inspection plan changes?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return False
        return self.inspection.confirm_close() and self.in_process.inspection.confirm_close()

    def _job_loaded(self, job: InspectionJob) -> None:
        inspection, local = job.workbook, job_store.local_path(self.client, job.path)
        self.plan_view.display_plan(inspection.plan, local or Path(job.path))
        self.inspection.set_job(inspection.plan, inspection.batch, job.path, local_path=local, version=job.sha256)
        self.in_process.set_job(inspection.plan, inspection.batch, job.path, local_path=local, version=job.sha256)
        self.results.set_job(job.path, inspection)

    def _before_job_change(self) -> bool:
        return self.inspection.confirm_close() and self.in_process.inspection.confirm_close()

    def _prepare_inspection_recovery(
        self, panel: InspectionPanel, key: str | None, job: InspectionJob | None,
    ) -> None:
        if self.busy:
            raise RuntimeError("Wait for Quality Builder to finish before opening an inspection draft.")
        current = self.job_info.current_job_path
        if current is not None:
            if key != current:
                raise ValueError("Close the current inspection job before opening this draft.")
            return
        other = self.in_process.inspection if panel is self.inspection else self.inspection
        if other.has_unsaved_changes() or self.plan_view.has_unsaved_changes():
            raise ValueError("Save the other Quality Builder work before opening this draft.")
        if key is not None:
            if job is None:
                raise ValueError("The inspection job is unavailable.")
            snapshot = copy.deepcopy(job)
            self.job_info._show(snapshot)
            self._job_loaded(snapshot)

    def _inspection_recovered(self, panel: InspectionPanel) -> None:
        if panel is self.in_process.inspection:
            self.in_process.restored()
            self.tabs.setCurrentWidget(self.in_process)
        else:
            self.tabs.setCurrentWidget(self.inspection_scroll)

    def _job_cleared(self) -> None:
        # Like Tk, New Job keeps the plan on view and clears the job's inspection and results.
        self.inspection.clear_job()
        self.in_process.clear_job()
        self.results.set_job(None, None)

    def _plan_changed(self) -> None:
        if self.inspection.plan is not None and not self.plan_view.has_unsaved_changes():
            key = self.inspection.job_path
            local = self.inspection.local_job_path or (Path(key) if key else None)
            self.plan_view.display_plan(self.inspection.plan, local)

    def _confirm_plan_replaced(self) -> bool:
        if self.job_info.current_job_path is None:
            return True
        if QMessageBox.question(
            self, "Change Inspection Plan",
            "Changing the inspection plan will clear the current job information. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return False
        return self.confirm_close(check_plan=False)

    def _plan_replaced(self) -> None:
        if self.job_info.current_job_path is not None:
            self.job_info.clear_fields()
            self._job_cleared()

    def _jobs_filled(self, paths: list[Path]) -> None:
        """Reload the open job when QC's newly saved plan was just added to it, so it can be measured."""
        current = self.job_info.current_job_path
        local = job_store.local_path(self.client, current)
        if local is None or all(path.resolve() != local.resolve() for path in paths):
            return
        try:
            job = job_store.read(self.client, current)
        except RuntimeError as error:
            self.job_info.status.setText(f"The saved inspection plan was added to this job. Reload it: {error}")
            return
        self.job_info._show(job)
        self._job_loaded(job)
        self.job_info.status.setText("The saved inspection plan was added to this job. Parts can now be measured.")

    def _tab_changed(self, index: int) -> None:
        widget = self.tabs.widget(index)
        if widget is self.inspection_scroll:
            # Let the tab finish switching before the equipment review opens over it.
            QTimer.singleShot(0, self._start_inspection)
        elif widget is self.in_process:
            QTimer.singleShot(0, self._start_in_process)
        elif widget is self.results:
            self.results.refresh()

    def _start_inspection(self) -> None:
        if self.tabs.currentWidget() is self.inspection_scroll:
            self.inspection.start_inspection()

    def _start_in_process(self) -> None:
        if self.tabs.currentWidget() is self.in_process:
            self.in_process.start_inspection()
