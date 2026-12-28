"""Qt Material Library backed by the connected workspace API."""

from __future__ import annotations

from collections.abc import Iterable
import tempfile
from dataclasses import asdict, replace
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QMenu, QMessageBox, QPushButton, QScrollArea, QTableWidget, QTableWidgetItem, QTextEdit, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, ApiError, RemoteCertificateStore, RemoteCustomerStore
from material_certificates.labels import copy_label_to_downloads, material_tag_lines
from material_certificates.persistence import Certificate, ClassAction
from material_certificates.search import registry_columns, search_certificates
from qms_common.document_store import DocumentStoreError
from qms_common.documents import open_file

from . import opened_files
from .editing import SupplierCombo, button, registry_combo, registry_search
from .flow_layout import flow_row, labelled
from .generated_files import GeneratedFilesDialog
from .requests import RequestOwner, api_context
from .widgets import ElidedLabel, hint, tree, warning_label


_METADATA_FIELDS = (
    ("cert_number", "Cert Number"), ("supplier", "Supplier"), ("material", "Material / Spec"),
    ("material_tag", "Material Tag Line"), ("heat_number", "Heat / Lot"),
)


def certificate_copy(client: ApiClient, record: Certificate) -> Path:
    """A copy of a registered certificate's PDF to open, downloaded through the API; refused if the
    PDF has changed since it was registered."""
    copy = opened_files.read_only_copy(client, record.file_path)
    if copy.sha256 != record.sha256:
        opened_files.remove_copy(copy.local.parent)
        raise DocumentStoreError(f"Certificate PDF has changed since registration:\n{record.file_path}")
    return copy.local


def _choices(combo: QComboBox, names: Iterable[str], selected: str = "", *, placeholder: str = "") -> None:
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem(placeholder, "")
        for name in names:
            combo.addItem(name, name)
        if not placeholder and selected and combo.findData(selected) < 0:
            # Keep a recovered draft visible if another user changed the list.
            combo.addItem(selected, selected)
        combo.setCurrentIndex(max(0, combo.findData(selected)))


class MaterialBrowser(QWidget):
    """The same ranked list and dependent class filters for the library and job picker."""

    def __init__(self) -> None:
        super().__init__()
        self.records: dict[str, Certificate] = {}
        self.classes: dict[str, list[str]] = {}
        self.body = QVBoxLayout(self)
        self.search = registry_search("Search all certificate fields")
        self.class_filter = registry_combo("Filter by class", 16)
        self.subclass_filter = registry_combo("Filter by subclass")
        _choices(self.class_filter, (), placeholder="All classes")
        _choices(self.subclass_filter, (), placeholder="All subclasses")
        self.body.addWidget(flow_row(
            labelled(QLabel("Search"), self.search), labelled(QLabel("Class"), self.class_filter),
            labelled(QLabel("Subclass"), self.subclass_filter),
        ))
        self.search.textChanged.connect(self._search_changed)
        self.class_filter.currentIndexChanged.connect(self._filter_class_changed)
        self.subclass_filter.currentIndexChanged.connect(self._populate)
        self.filter_message = ""
        self.match_hint = hint()
        self.match_hint.hide()
        self.body.addWidget(self.match_hint)
        self.content = QHBoxLayout()
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["Certificate #", "Supplier", "Class", "Subclass", "Material / Spec", "Heat / Lot", "Status", "PDF"]
        )
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.table.setColumnWidth(2, 145)
        self.table.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.content.addWidget(self.table, 3)
        self.body.addLayout(self.content, 1)

    def set_records(self, classes: dict[str, list[str]], records: list[Certificate]) -> None:
        self.classes = classes
        self.records = {record.entity_id: record for record in records}
        _choices(self.class_filter, self.classes, self.class_filter.currentData(), placeholder="All classes")
        self._set_subclasses(self.subclass_filter.currentData())
        self._populate()

    def _set_subclasses(self, selected: str = "") -> None:
        _choices(self.subclass_filter, self.classes.get(self.class_filter.currentData(), ()),
                 selected, placeholder="All subclasses")
        self.subclass_filter.setEnabled(self.subclass_filter.count() > 1)

    def _filter_class_changed(self) -> None:
        self._set_subclasses()
        self._populate()

    def _search_changed(self) -> None:
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self._populate()

    def _populate(self) -> None:
        records, suggested = search_certificates(
            self.records.values(), self.search.text(),
            self.class_filter.currentData(), self.subclass_filter.currentData(),
        )
        self.filter_message = "No direct matches. Showing close suggestions only." if suggested else ""
        if not records and self.records:
            self.filter_message = "No certificates match these filters."
        with QSignalBlocker(self.table):
            self.table.setSortingEnabled(False)
            self.table.setRowCount(0)
            self.table.setRowCount(len(records))
            for row, record in enumerate(records):
                for column, value in enumerate(registry_columns(record)):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, record.entity_id)
                    self.table.setItem(row, column, item)
            self.table.setSortingEnabled(True)
        self.match_hint.setText(self.filter_message)
        self.match_hint.setVisible(bool(self.filter_message))

    def selected_id(self) -> str | None:
        rows = self.table.selectionModel().selectedRows()
        return rows[0].data(Qt.ItemDataRole.UserRole) if rows else None


class MaterialPicker(QDialog):
    def __init__(self, parent: QWidget | None, classes: dict[str, list[str]], records: list[Certificate]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Material Library")
        self.resize(820, 440)
        self.selected_id: str | None = None
        layout = QVBoxLayout(self)
        self.browser = MaterialBrowser()
        self.browser.body.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.browser, 1)
        table = self.browser.table
        table.verticalHeader().hide()
        table.hideColumn(6)  # All choices are available, registered certificates.
        table.hideColumn(7)
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(100)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        header.setSectionsMovable(True)
        self.browser.set_records(classes, records)
        buttons = QHBoxLayout()
        self.open_button = button("Open", self.open_selected)
        self.open_button.setDefault(True)
        self.open_button.setEnabled(False)
        buttons.addWidget(self.open_button)
        buttons.addWidget(button("Cancel", self.reject))
        layout.addLayout(buttons)
        table.selectionModel().selectionChanged.connect(
            lambda: self.open_button.setEnabled(self.browser.selected_id() is not None)
        )
        table.cellDoubleClicked.connect(self.open_selected)
        self.browser.search.setFocus()

    def open_selected(self) -> None:
        self.selected_id = self.browser.selected_id()
        if self.selected_id:
            self.accept()


class MaterialCertificatesPage(RequestOwner, MaterialBrowser):
    """Register, inspect, and edit material certificates without local database access."""

    session_key = "material_certificates.certificate"

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.store = RemoteCertificateStore(client) if client is not None else None
        self.current: Certificate | None = None
        self.source = ""
        # A new material line shares this registered certificate's PDF, which the server already holds.
        self.shared: Certificate | None = None
        self.separate_material = False
        title = QLabel("Material Library")
        title.setStyleSheet("font-size: 18px; font-weight: bold")
        self.body.insertWidget(0, title)
        self.new_button = QPushButton("New Certificate")
        self.new_button.clicked.connect(self.new_certificate)
        self.new_material_button = QPushButton("New Material Line...")
        self.new_material_button.clicked.connect(self.new_material_line)
        self.save_button = QPushButton("Save")
        self.save_button.setObjectName("primaryAction")
        self.save_button.setToolTip("Save a new certificate or update the selected certificate (Ctrl+S)")
        self.save_button.clicked.connect(self.save)
        QShortcut(QKeySequence.StandardKey.Save, self, self.save_button.click,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.pdf_button = QPushButton("Open PDF")
        self.pdf_button.clicked.connect(self.open_pdf)
        self.label_button = QPushButton("Material Label...")
        self.label_button.clicked.connect(self.material_label)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.manage_action = QAction("Manage Classes...", self)
        self.manage_action.triggered.connect(self.manage_classes)
        self.body.insertWidget(self.body.indexOf(self.match_hint), flow_row(
            self.new_button, self.new_material_button, self.save_button,
            self.pdf_button, self.label_button, self.refresh_button,
        ))
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.open_pdf())
        form_widget = QWidget()
        self.form = QFormLayout(form_widget)
        self.form.setContentsMargins(2, 2, 2, 2)
        self.form.setVerticalSpacing(4)
        self.status = QLabel("")
        self.supplier = SupplierCombo(RemoteCustomerStore(client) if client else None, self.status.setText)
        self.material_class = registry_combo("Class")
        self.material_subclass = registry_combo("Subclass")
        self.material_class.currentIndexChanged.connect(self._class_changed)
        self.fields: dict[str, QLineEdit] = {}
        for key, label in _METADATA_FIELDS:
            if key == "supplier":
                self.fields[key] = self.supplier.lineEdit()
                self.form.addRow(label, self.supplier)
                self.form.addRow("Class", self.material_class)
                self.form.addRow("Subclass", self.material_subclass)
            else:
                self.fields[key] = QLineEdit()
                self.form.addRow(label, self.fields[key])
        self.notes = QTextEdit()
        self.notes.setMinimumHeight(44)
        self.notes.setMaximumHeight(86)
        self.form.addRow("Notes", self.notes)
        self.finished = QCheckBox("Used / Finished")
        self.finished.setToolTip("This material will no longer be available for new inspection attachments.")
        self.form.addRow(self.finished)
        self.pdf_label = ElidedLabel("No PDF selected")
        self.choose_pdf_button = QPushButton("Choose PDF...")
        self.choose_pdf_button.clicked.connect(self.choose_pdf)
        file_row = QHBoxLayout()
        file_row.addWidget(self.choose_pdf_button)
        file_row.addWidget(self.pdf_label, 1)
        self.form.addRow("PDF", file_row)
        self.separate = QCheckBox("Separate material / heat on this PDF")
        self.separate.toggled.connect(self._separate_toggled)
        self.form.addRow(self.separate)
        editor = QScrollArea()
        editor.setFrameShape(QScrollArea.Shape.NoFrame)
        editor.setWidgetResizable(True)
        editor.setWidget(form_widget)
        self.content.addWidget(editor, 2)
        self.status.setWordWrap(True)
        self.body.addWidget(self.status)
        self._set_connected(client is not None)
        if client is not None:
            self.refresh()
            self.supplier.refresh()

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Material Library", self)
        menu.addAction(self.manage_action)
        return menu

    @property
    def dirty(self) -> bool:
        if self.current is None:
            return any(field.text().strip() for field in self.fields.values()) or bool(
                self.notes.toPlainText().strip() or self.source or self.shared or self.finished.isChecked()
                or self.separate_material or self.material_class.currentText() or self.material_subclass.currentText()
            )
        return (
            any(field.text() != getattr(self.current, key) for key, field in self.fields.items())
            or self.material_class.currentText() != self.current.material_class
            or self.material_subclass.currentText() != self.current.material_subclass
            or self.notes.toPlainText() != self.current.notes or self.finished.isChecked() != self.current.is_finished
        )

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
            "shared_certificate": asdict(self.shared) if self.shared else None,
            "fields": {
                **{key: field.text() for key, field in self.fields.items()},
                "material_class": self.material_class.currentText(),
                "material_subclass": self.material_subclass.currentText(),
                "notes": self.notes.toPlainText(), "path": self.source,
                "is_finished": self.finished.isChecked(),
            },
        }

    def session_restore(self, draft: dict) -> None:
        if self.busy:
            raise RuntimeError("Wait for Material Library to finish before restoring the draft.")
        if "original_certificate" not in draft:
            raise ValueError("This draft does not contain the original certificate needed for safe conflict checks.")
        original = Certificate(**draft["original_certificate"]) if draft["original_certificate"] is not None else None
        if draft["entity_id"] != (original.entity_id if original else None):
            raise ValueError("The certificate draft has inconsistent record identifiers.")
        fields = draft["fields"]
        self.display(original)
        self._set_class(fields.get("material_class", ""), fields.get("material_subclass", ""))
        for key, field in self.fields.items():
            field.setText(fields[key])
        self.notes.setPlainText(fields["notes"])
        self.finished.setChecked(fields["is_finished"])
        self.source = fields["path"]
        shared = draft.get("shared_certificate")
        self.shared = Certificate(**shared) if shared and original is None else None
        if self.shared is not None:
            self.pdf_label.setText(PurePosixPath(self.shared.file_path).name)
        elif self.source and original is None:
            self.pdf_label.setText(Path(self.source).name)
        self.separate.setChecked(bool(draft["separate_material"]) and original is None)
        self.status.setText("Recovered draft - check it, then Save.")

    def _set_connected(self, connected: bool) -> None:
        self.connected = connected
        self._set_controls()

    def _set_controls(self) -> None:
        connected = self.connected and not self.busy
        for control in (
            self.new_button, self.new_material_button, self.save_button, self.refresh_button,
            self.manage_action, self.material_class, self.search, self.class_filter,
            self.table, self.supplier, *self.fields.values(), self.notes, self.finished,
        ):
            control.setEnabled(connected)
        self.material_subclass.setEnabled(connected and self.material_subclass.count() > 1)
        self.subclass_filter.setEnabled(connected and self.subclass_filter.count() > 1)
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

    def manage_classes(self) -> None:
        if self.store is None or self.busy:
            return
        dialog = MaterialClassesDialog(self, self.store, self.classes, self.dirty)
        dialog.exec()
        if dialog.changed:
            self.refresh()
        dialog.deleteLater()

    def _set_class(self, name: str, subclass: str) -> None:
        _choices(self.material_class, self.classes, name)
        _choices(self.material_subclass, self.classes.get(name, ()), subclass)
        self.material_subclass.setEnabled(not self.busy and self.connected and self.material_subclass.count() > 1)

    def _class_changed(self) -> None:
        _choices(self.material_subclass, self.classes.get(self.material_class.currentText(), ()))
        self.material_subclass.setEnabled(self.material_subclass.count() > 1)

    def refresh(self) -> None:
        self._reload("")

    def _reload(self, message: str) -> None:
        if self.store is None:
            self.status.setText("Connect to a workspace to load certificates.")
            return
        store = self.store
        self._start(lambda: (store.class_choices(), store.list_records()), lambda result: self._loaded(result, message))

    def _loaded(self, result: tuple[dict[str, list[str]], list[Certificate]], message: str) -> None:
        classes, records = result
        self.set_records(classes, records)
        if self.current and not self.dirty:
            self.display(self.records.get(self.current.entity_id))
        else:
            self._set_class(self.material_class.currentText(), self.material_subclass.currentText())
        self._set_controls()
        self.status.setText(message or f"{len(records)} certificate record{'s' if len(records) != 1 else ''} loaded.")

    def _populate(self) -> None:
        super()._populate()
        self._select_current()

    def _selection_changed(self) -> None:
        key = self.selected_id()
        if not key:
            return
        record = self.records[key]
        if (self.current is not None and record.entity_id == self.current.entity_id
                and record.updated_at == self.current.updated_at):
            return
        if not self._confirm_discard():
            self._select_current()
            return
        self.display(record)

    def _select_current(self) -> None:
        message = self.filter_message
        current_id = self.current.entity_id if self.current else None
        with QSignalBlocker(self.table):
            for row in range(self.table.rowCount() if current_id else 0):
                if self.table.item(row, 0).data(Qt.ItemDataRole.UserRole) == current_id:
                    self.table.selectRow(row)
                    break
            else:
                self.table.clearSelection()
                self.table.setCurrentCell(-1, -1)
                if self.current:
                    message = f"{message} The open certificate is outside these filters.".strip()
        self.match_hint.setText(message)
        self.match_hint.setVisible(bool(message))

    def _confirm_discard(self) -> bool:
        if not self.dirty:
            return True
        return QMessageBox.warning(
            self, "Material Library", "Discard the unsaved certificate changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Discard

    def display(self, record: Certificate | None) -> None:
        self.current = record
        self._select_current()
        self.source = ""
        self.shared = None
        self.separate_material = False
        self.separate.blockSignals(True)
        self.separate.setChecked(False)
        self.separate.blockSignals(False)
        for key, field in self.fields.items():
            field.setText(getattr(record, key) if record is not None else "")
        self._set_class(record.material_class if record else "", record.material_subclass if record else "")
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
                return latest
            self._start(read_existing, self._prepare_material_line)
            return
        self.display(None)
        self.separate.setEnabled(True)
        self.separate.setChecked(True)
        self.separate_material = True
        self.choose_pdf_button.setEnabled(True)
        self.status.setText("Choose the existing certificate PDF and enter the separate material / heat details.")

    def _prepare_material_line(self, record: Certificate) -> None:
        self.display(None)
        self.fields["cert_number"].setText(record.cert_number)
        self.fields["supplier"].setText(record.supplier)
        self.shared = record
        self.pdf_label.setText(PurePosixPath(record.file_path).name)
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
            self.shared = None
            self.pdf_label.setText(Path(source).name)

    def _draft(self) -> Certificate:
        record = replace(self.current) if self.current else Certificate()
        record.material_class = self.material_class.currentText()
        record.material_subclass = self.material_subclass.currentText()
        for key, field in self.fields.items():
            setattr(record, key, field.text().strip())
        record.notes = self.notes.toPlainText().strip()
        record.is_finished = self.finished.isChecked()
        return record

    def save(self) -> None:
        if self.store is None or self.busy:
            return
        new = self.current is None
        if new and not self.source and self.shared is None:
            self.status.setText("Choose an existing PDF certificate.")
            return
        try:
            record = self._draft()
            if not record.cert_number:
                raise ValueError("Enter the supplier-issued certificate number.")
            if self.separate_material and not record.material:
                raise ValueError("Enter the Material / Spec for the separate material line.")
            if record.material_tag:
                material_tag_lines(record.material_tag)
        except ValueError as error:
            self.status.setText(str(error))
            return
        store, source, shared, separate = self.store, self.source, self.shared, self.separate_material

        def write() -> tuple[Certificate, str]:
            if new:
                certificate, reused = (
                    store.register_line(record, shared, separate_material=separate) if shared is not None
                    else store.register(record, Path(source), separate_material=separate)
                )
                if reused:
                    return certificate, "Existing certificate reused; its details were not changed."
                return certificate, "Certificate saved."
            store.save_metadata(record)
            return record, "Certificate details saved."

        def saved(result: tuple[Certificate, str]) -> None:
            certificate, message = result
            self.display(certificate)
            self._reload(message)

        self._start(write, saved)

    def open_pdf(self) -> None:
        if self.client is None or self.current is None or self.busy:
            return
        client, record = self.client, self.current
        def resolve():
            return certificate_copy(client, record)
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
        if self.client is None or self.current is None:
            self.status.setText("Select a saved certificate before generating a material label.")
            return
        client, record = self.client, Certificate(**asdict(self.current))

        def generate():
            # The API makes the label from the saved certificate, refusing it if that changed since.
            erp_path = client.generate_material_label(record)[0].path
            try:
                with tempfile.TemporaryDirectory(prefix="open-erp-material-label-") as folder:
                    local = Path(folder) / PurePosixPath(erp_path).name
                    client.download_file(erp_path, local)
                    download_path = copy_label_to_downloads(local)
            except (ApiError, OSError, RuntimeError, ValueError) as error:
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


class MaterialClassesDialog(RequestOwner, QDialog):
    def __init__(
        self, parent: QWidget, store: RemoteCertificateStore, choices: dict[str, list[str]], editing: bool,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.changed = False
        self.setWindowTitle("Manage Material Classes")
        self.resize(520, 430)
        layout = QVBoxLayout(self)
        layout.addWidget(hint(
            "You can add choices now. Save or discard your certificate changes before renaming or removing choices."
            if editing else "Changes apply immediately to the workspace. Renaming updates all linked certificates."
        ))
        self.view = tree((("name", "Class / Subclass", 440),), flat=False)
        self.view.header().setStretchLastSection(True)
        self.view.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        layout.addWidget(self.view, 1)
        self.error = warning_label()
        layout.addWidget(self.error)
        self.add_class = button("Add Class...", lambda: self._edit("add"))
        self.add_subclass = button("Add Subclass...", lambda: self._edit("add", subclass=True))
        self.rename = button("Rename...", lambda: self._edit("rename"))
        self.remove = button("Remove", lambda: self._edit("remove"))
        self.rename.setEnabled(not editing)
        self.remove.setEnabled(not editing)
        layout.addWidget(flow_row(
            self.add_class, self.add_subclass, self.rename, self.remove, button("Close", self.reject),
        ))
        self._populate(choices)

    def _populate(self, choices: dict[str, list[str]], select: str = "", parent: str = "") -> None:
        self.view.clear()
        for name, subclasses in choices.items():
            item = QTreeWidgetItem(self.view, [name])
            if name == select and not parent:
                self.view.setCurrentItem(item)
            for subclass in subclasses:
                child = QTreeWidgetItem(item, [subclass])
                if name == parent and subclass == select:
                    self.view.setCurrentItem(child)
        self.view.expandAll()

    def _edit(self, action: ClassAction, *, subclass: bool = False) -> None:
        item = self.view.currentItem()
        parent = name = new_name = ""
        if subclass or action != "add":
            if item is None:
                self.error.setText("Select a class or subclass first.")
                return
            if subclass:
                parent = (item.parent() or item).text(0)
            else:
                name = item.text(0)
                if item.parent():
                    parent = item.parent().text(0)
        if action == "remove":
            if QMessageBox.question(
                self, "Remove Choice", f"Remove {name}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        else:
            label = f"Subclass for {parent}" if parent else "Class"
            value, ok = QInputDialog.getText(self, f"{action.title()} {label}", f"{label} name:", text=name)
            if not ok:
                return
            value = value.strip()
            if not value:
                self.error.setText("Enter a name.")
                return
            if action == "add":
                name = value
            else:
                new_name = value

        def saved(choices: dict[str, list[str]]) -> None:
            self.changed = True
            self.error.clear()
            self._populate(choices, new_name or name, parent)

        self.launch(
            lambda: self.store.change_class(action, name, parent=parent, new_name=new_name),
            saved, lambda error: self.error.setText(str(error)), freeze=True,
        )

    def reject(self) -> None:
        if not self.busy:
            super().reject()
