"""Qt Material Certificates registry backed by the connected workspace API."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteCertificateStore
from material_certificates.labels import copy_label_to_downloads, material_tag_lines, save_material_label
from material_certificates.persistence import Certificate
from qms_common.documents import open_file

from .generated_files import GeneratedFilesDialog
from .requests import RequestOwner, api_context


_METADATA_FIELDS = (
    ("cert_number", "Cert Number"), ("supplier", "Supplier"), ("material", "Material / Spec"),
    ("material_tag", "Material Tag Line"), ("heat_number", "Heat / Lot"),
)


class MaterialCertificatesPage(RequestOwner, QWidget):
    """Register, inspect, and edit material certificates without local database access."""

    session_key = "material_certificates.certificate"

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.store = RemoteCertificateStore(client) if client is not None else None
        self.records: dict[str, Certificate] = {}
        self.current: Certificate | None = None
        self.source = ""
        self.separate_material = False
        layout = QVBoxLayout(self)
        title = QLabel("Material Certificates")
        title.setStyleSheet("font-size: 18px; font-weight: bold")
        layout.addWidget(title)
        actions = QHBoxLayout()
        self.new_button = QPushButton("New Certificate")
        self.new_button.clicked.connect(self.new_certificate)
        self.new_material_button = QPushButton("New Material Line...")
        self.new_material_button.clicked.connect(self.new_material_line)
        self.save_button = QPushButton("Save Metadata")
        self.save_button.clicked.connect(self.save_metadata)
        self.register_button = QPushButton("Register PDF")
        self.register_button.clicked.connect(self.register_pdf)
        self.pdf_button = QPushButton("Open PDF")
        self.pdf_button.clicked.connect(self.open_pdf)
        self.label_button = QPushButton("Material Label...")
        self.label_button.clicked.connect(self.material_label)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        for button in (
            self.new_button, self.new_material_button, self.save_button, self.register_button,
            self.pdf_button, self.label_button, self.refresh_button,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        content = QHBoxLayout()
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Certificate #", "Supplier", "Material / Spec", "Heat / Lot", "Status", "PDF"]
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.open_pdf())
        content.addWidget(self.table, 3)
        form_widget = QWidget()
        self.form = QFormLayout(form_widget)
        self.fields: dict[str, QLineEdit] = {}
        for key, label in _METADATA_FIELDS:
            field = QLineEdit()
            self.fields[key] = field
            self.form.addRow(label, field)
        self.notes = QTextEdit()
        self.notes.setFixedHeight(86)
        self.form.addRow("Notes", self.notes)
        self.finished = QCheckBox("Used / Finished — material is no longer available for new inspection attachments")
        self.form.addRow(self.finished)
        self.pdf_label = QLabel("No PDF selected")
        self.pdf_label.setWordWrap(True)
        self.choose_pdf_button = QPushButton("Choose PDF...")
        self.choose_pdf_button.clicked.connect(self.choose_pdf)
        file_row = QHBoxLayout()
        file_row.addWidget(self.choose_pdf_button)
        file_row.addWidget(self.pdf_label, 1)
        self.form.addRow("PDF", file_row)
        self.separate = QCheckBox("Create a separate material / heat record using an existing PDF")
        self.separate.toggled.connect(self._separate_toggled)
        self.form.addRow(self.separate)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.form.addRow(self.status)
        content.addWidget(form_widget, 2)
        layout.addLayout(content, 1)
        self._set_connected(client is not None)
        if client is not None:
            self.refresh()

    @property
    def dirty(self) -> bool:
        if self.current is None:
            return any(field.text().strip() for field in self.fields.values()) or bool(
                self.notes.toPlainText().strip() or self.source or self.finished.isChecked()
                or self.separate_material
            )
        return any(
            field.text() != getattr(self.current, key)
            for key, field in self.fields.items()
        ) or self.notes.toPlainText() != self.current.notes or self.finished.isChecked() != self.current.is_finished

    def has_unsaved_changes(self) -> bool:
        return self.dirty

    def session_title(self) -> str:
        number = self.fields["cert_number"].text().strip() or "new certificate"
        return f"Material certificate - {number}"

    def session_draft(self) -> dict:
        return {
            "entity_id": self.current.entity_id if self.current else None,
            "original_certificate": asdict(self.current) if self.current else None,
            "separate_material": self.separate_material,
            "fields": {
                **{key: field.text() for key, field in self.fields.items()},
                "notes": self.notes.toPlainText(), "path": self.source,
                "is_finished": self.finished.isChecked(),
            },
        }

    def session_restore(self, draft: dict) -> None:
        if self.busy:
            raise RuntimeError("Wait for Material Certificates to finish before restoring the draft.")
        if "original_certificate" not in draft:
            raise ValueError("This draft does not contain the original certificate needed for safe conflict checks.")
        original = Certificate(**draft["original_certificate"]) if draft["original_certificate"] is not None else None
        if draft["entity_id"] != (original.entity_id if original else None):
            raise ValueError("The certificate draft has inconsistent record identifiers.")
        fields = draft["fields"]
        self.display(original)
        for key, field in self.fields.items():
            field.setText(fields[key])
        self.notes.setPlainText(fields["notes"])
        self.finished.setChecked(fields["is_finished"])
        self.source = fields["path"]
        if self.source and original is None:
            self.pdf_label.setText(Path(self.source).name)
        self.separate.setChecked(bool(draft["separate_material"]) and original is None)
        self.status.setText("Recovered draft - check it, then Save.")

    def _set_connected(self, connected: bool) -> None:
        self.connected = connected
        self._set_controls()

    def _set_controls(self) -> None:
        connected = self.connected and not self.busy
        for button in (
            self.new_button, self.new_material_button, self.save_button, self.register_button,
            self.pdf_button, self.label_button, self.refresh_button, self.choose_pdf_button,
        ):
            button.setEnabled(connected)
        for field in (*self.fields.values(), self.notes, self.finished, self.separate):
            field.setEnabled(connected)
        self.save_button.setEnabled(connected and self.current is not None)
        self.register_button.setEnabled(connected and self.current is None)
        self.pdf_button.setEnabled(connected and self.current is not None)
        self.label_button.setEnabled(connected and self.current is not None)
        self.choose_pdf_button.setEnabled(connected and self.current is None)
        self.separate.setEnabled(connected and self.current is None)

    def _start(self, action, finished) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        def run():
            with api_context(client):
                return action()
        def done(result):
            self._set_controls()
            finished(result)
        def failed(error):
            self._set_controls()
            self.status.setText(str(error))
        self.launch(run, done, failed)
        self._set_controls()
        self.status.setText("Working...")

    def refresh(self) -> None:
        if self.store is None:
            self.status.setText("Connect to a workspace to load certificates.")
            return
        store = self.store
        self._start(lambda: store.list_records(), self._loaded)

    def _loaded(self, records: list[Certificate]) -> None:
        self.records = {record.entity_id: record for record in records}
        self.table.setRowCount(0)
        for record in records:
            row = self.table.rowCount()
            self.table.insertRow(row)
            values = (
                record.cert_number, record.supplier, record.material, record.heat_number,
                record.status, "Registered",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, record.entity_id)
                self.table.setItem(row, column, item)
        self.status.setText(f"{len(records)} certificate record{'s' if len(records) != 1 else ''} loaded.")

    def _selection_changed(self) -> None:
        row = self.table.currentRow()
        entity_id = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole) if row >= 0 else None
        record = self.records.get(str(entity_id)) if entity_id else None
        if record is None:
            return
        if self.current is not None and record.entity_id != self.current.entity_id and not self._confirm_discard():
            previous = next((index for index in range(self.table.rowCount())
                             if self.table.item(index, 0).data(Qt.ItemDataRole.UserRole)
                             == self.current.entity_id), -1)
            if previous >= 0:
                self.table.blockSignals(True)
                self.table.selectRow(previous)
                self.table.blockSignals(False)
            return
        self.display(record)

    def _confirm_discard(self) -> bool:
        if not self.dirty:
            return True
        return QMessageBox.warning(
            self, "Material Certificates", "Discard the unsaved certificate changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Discard

    def display(self, record: Certificate | None) -> None:
        self.current = record
        self.source = ""
        self.separate_material = False
        self.separate.blockSignals(True)
        self.separate.setChecked(False)
        self.separate.blockSignals(False)
        for key, field in self.fields.items():
            field.setText(getattr(record, key) if record is not None else "")
        self.notes.setPlainText(record.notes if record is not None else "")
        self.finished.setChecked(record.is_finished if record is not None else False)
        self.pdf_label.setText(record.file_path if record is not None else "No PDF selected")
        self._set_controls()
        self.status.setText(
            f"{record.status} | ID: {record.entity_id}" if record is not None
            else "Choose a PDF and enter its supplier-issued certificate number."
        )

    def new_certificate(self) -> None:
        if self.busy or not self._confirm_discard():
            return
        self.table.clearSelection()
        self.display(None)

    def new_material_line(self) -> None:
        if self.busy or not self._confirm_discard():
            return
        selected = self.current
        if selected is not None and self.store is not None:
            store = self.store

            def read_existing():
                latest = store.load(selected.entity_id)
                if latest.updated_at != selected.updated_at:
                    raise ValueError(
                        "This certificate changed on another computer. Refresh the registry before creating "
                        "another material line."
                    )
                return latest, store.pdf(latest)
            self._start(read_existing, self._prepare_material_line)
            return
        self.table.clearSelection()
        self.display(None)
        self.separate.setEnabled(True)
        self.separate.setChecked(True)
        self.separate_material = True
        self.choose_pdf_button.setEnabled(True)
        self.status.setText("Choose the existing certificate PDF and enter the separate material / heat details.")

    def _prepare_material_line(self, result) -> None:
        record, path = result
        self.table.clearSelection()
        self.display(None)
        self.fields["cert_number"].setText(record.cert_number)
        self.fields["supplier"].setText(record.supplier)
        self.source = str(path)
        self.pdf_label.setText(path.name)
        self.separate.setChecked(True)
        self.separate_material = True
        self.status.setText(
            "New material line sharing the selected PDF. Enter its Material / Spec, Heat / Lot and tag line; "
            "the existing line stays unchanged."
        )

    def _separate_toggled(self, checked: bool) -> None:
        self.separate_material = checked

    def choose_pdf(self) -> None:
        source, _filter = QFileDialog.getOpenFileName(self, "Register Material Certificate", "", "PDF files (*.pdf)")
        if source:
            self.source = source
            self.pdf_label.setText(Path(source).name)

    def _draft(self) -> Certificate:
        record = self.current or Certificate()
        for key, field in self.fields.items():
            setattr(record, key, field.text().strip())
        record.notes = self.notes.toPlainText().strip()
        record.is_finished = self.finished.isChecked()
        return record

    def register_pdf(self) -> None:
        if self.store is None or self.current is not None or self.busy:
            return
        if not self.source:
            self.status.setText("Choose an existing PDF certificate.")
            return
        try:
            record = self._draft()
            if not record.cert_number.strip():
                raise ValueError("Enter the supplier-issued certificate number before registering the PDF.")
            if self.separate_material and not record.material.strip():
                raise ValueError("Enter the Material / Spec for the separate material line.")
            if record.material_tag:
                material_tag_lines(record.material_tag)
        except ValueError as error:
            self.status.setText(str(error))
            return
        store, source, separate = self.store, Path(self.source), self.separate_material

        def register():
            saved, reused = store.register(record, source, separate_material=separate)
            return saved, reused
        self._start(register, self._registered)

    def _registered(self, result) -> None:
        record, reused = result
        self.current = record
        self._loaded_after(record, "Existing PDF linked to the selected material record." if reused
                           else "Certificate PDF registered.")

    def _loaded_after(self, record: Certificate, message: str) -> None:
        self._start(lambda: self.store.list_records(), lambda records: self._after_refresh(records, record, message))

    def _after_refresh(self, records: list[Certificate], record: Certificate, message: str) -> None:
        self._loaded(records)
        row = next((index for index in range(self.table.rowCount())
                    if self.table.item(index, 0).data(Qt.ItemDataRole.UserRole) == record.entity_id), -1)
        if row >= 0:
            self.table.selectRow(row)
        self.display(record)
        self.status.setText(message)

    def save_metadata(self) -> None:
        if self.store is None or self.current is None or self.busy:
            return
        record = Certificate(**asdict(self.current))
        for key, field in self.fields.items():
            setattr(record, key, field.text().strip())
        record.notes = self.notes.toPlainText().strip()
        record.is_finished = self.finished.isChecked()
        if not record.cert_number.strip():
            self.status.setText("Enter the supplier-issued certificate number.")
            return
        try:
            if record.material_tag:
                material_tag_lines(record.material_tag)
        except ValueError as error:
            self.status.setText(str(error))
            return
        store = self.store

        def save():
            store.save_metadata(record)
            return record
        self._start(save, lambda saved: self._saved(saved))

    def _saved(self, record: Certificate) -> None:
        self.current = record
        self._loaded_after(record, "Certificate metadata saved.")

    def open_pdf(self) -> None:
        if self.store is None or self.current is None or self.busy:
            return
        store, record = self.store, self.current
        def resolve():
            return store.pdf(record)
        def opened(path):
            try:
                open_file(path)
                self.status.setText("Opened the registered certificate PDF.")
            except OSError as error:
                self.status.setText(str(error))
        self._start(resolve, opened)

    def material_label(self) -> None:
        if self.busy:
            return
        if self.dirty:
            self.status.setText("Save your changes before generating a label from the selected record.")
            return
        if self.store is None or self.current is None:
            self.status.setText("Select a saved certificate before generating a material label.")
            return
        store, record = self.store, Certificate(**asdict(self.current))

        def generate():
            latest = store.load(record.entity_id)
            if latest.updated_at != record.updated_at:
                raise ValueError(
                    "This certificate changed on another computer. Refresh the registry before printing its label."
                )
            erp_path = save_material_label(latest)
            try:
                download_path = copy_label_to_downloads(erp_path)
            except (OSError, RuntimeError, ValueError) as error:
                return erp_path, None, str(error)
            return erp_path, download_path, ""

        self._start(generate, self._material_label_ready)

    def _material_label_ready(self, result) -> None:
        erp_path, download_path, error = result
        if error:
            QMessageBox.critical(
                self, "Material Label - Downloads Copy Failed",
                f"Your managed label was saved to:\n{erp_path}\n\n"
                f"The additional Downloads copy failed:\n{error}\n\n"
                "The managed label is still available; do not assume the Downloads copy is current.",
            )
            self.status.setText(f"ERP material label saved: {erp_path}")
            return
        self.status.setText(f"Material label saved beside its certificate: {erp_path}")
        GeneratedFilesDialog(
            self, "Material Label Generated", download_path, folder=download_path.parent,
            erp_message="ERP copy saved beside the material certificate.",
            details=(
                "Import the 300-DPI PNG into P-touch Editor and size it to 62 x 88 mm.\n"
                "Header, Mat: (12 pt, 2 lines), Supplier and Cert (10 pt), Heat / Lot (6 pt), "
                "then a full-width high-damage-tolerance QR.\n"
                "Brother QL-800 / DK-2251: select 62 mm continuous roll, 88 mm label length, "
                "and Actual Size / 100% (not Fit).\n"
                "The header prints in the company colour when packing labels use Color; everything else is black. "
                "Test one label and scan it before making a batch."
            ),
        ).show()

    def confirm_close(self) -> bool:
        if self.busy:
            self.status.setText("Wait for the workspace request to finish before closing.")
            return False
        return self._confirm_discard()
