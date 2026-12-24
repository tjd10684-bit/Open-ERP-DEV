"""Editable inspection-plan authoring for the Qt Quality Builder."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from inspection_front_end.document_folders import (
    ballooned_copy_target,
    drawings_folder,
    file_inspection_pdf,
    inspection_plan_folder,
    is_clean_drawing,
    make_ballooned_copy,
)
from inspection_front_end.modules.characteristic_images import (
    IMAGE_EXTENSIONS,
    ImageError,
    custom_image_folder,
    image_files,
    image_label,
    prepare_plan_images,
    render_image,
    stock_image_folder,
    suggested_images,
    upload_image,
)
from inspection_front_end.modules.excel_storage import (
    ATTRIBUTE_MEASUREMENT_TYPES,
    TWO_GAUGE_MEASUREMENT_TYPE,
    VALID_MEASUREMENT_TYPES,
    VISUAL_MEASUREMENT_TYPE,
    Characteristic,
    InspectionPlan,
    file_signature,
    load_plan_workbook,
    save_plan_workbook,
)
from inspection_front_end.modules.general_inspection import get_inspection_filename
from inspection_front_end.modules.lookup_lists import load_inspection_method_options
from inspection_front_end.modules.pdf_scanner import (
    CalloutScan, PdfScanError, ProposedDimension, ocr_callout, scan_callout, scan_pdf,
)
from inspection_front_end.stores import active
from inspection_front_end.traveler_jobs import fill_waiting_jobs
from part_builder.folders import ensure_part_build_folder
from qms_common.document_store import (
    DRAWINGS_FOLDER,
    DocumentRootNotConfigured,
    DocumentStoreError,
    current_document_root,
    ensure_folder,
    list_documents,
)
from qms_common.number_input import positive_whole_number, whole_number
from qms_common.session_core import jsonable

from .quality_drawing import (
    DrawingCanvas,
    DrawingError,
    DrawingWindow,
    balloon_location,
    plan_pdf_path,
)
from .editing import RefreshCombo, ValidatedDialog
from .flow_layout import flow_row
from .formatting import parse_number
from .opening import open_document
from .part_search import PartPicker
from .quality_dimension import DimensionEditor
from .quality_image import ImagePanel
from .quality_results import format_number
from .requests import RequestOwner, api_context
from .symbol_picker import SymbolButton
from .toggle_switch import ToggleSwitch
from .widgets import DrawerBox, SortItem, hint, menu_button, tree

PLAN_COLUMNS = (
    ("number", "#", 48),
    ("nominal", "Nominal", 85),
    ("plus_tol", "+ Tol", 75),
    ("minus_tol", "- Tol", 75),
    ("type", "Type", 90),
    ("description", "Description", 230),
    ("units", "Units", 65),
    ("inspection_method", "Inspection Method", 150),
    ("indicator_method", "Indicator Method", 130),
    ("indicator_reversed", "Reverse Ind.", 85),
    ("image_label", "Image", 140),
)
TWO_GAUGE_COLUMNS = ("indicator_method", "indicator_reversed")
METHOD_FIELDS = ("inspection_method", "indicator_method")
CHARACTERISTIC_ROLE = Qt.ItemDataRole.UserRole + 1
IMAGE_FILTER = "Images (" + " ".join(f"*{suffix}" for suffix in sorted(IMAGE_EXTENSIONS)) + ")"
STOCK_IMAGE = "Select Stock Image..."
CUSTOM_IMAGE = "Select Custom Image..."
UPLOAD_IMAGE = "Upload Custom Image..."
IMAGE_CHOICES = (STOCK_IMAGE, CUSTOM_IMAGE, UPLOAD_IMAGE)


class MethodCombo(RefreshCombo):
    """Offer current Metrology categories without replacing a typed or historical method."""

    def __init__(self, label: str) -> None:
        super().__init__(load_inspection_method_options, self._choices, self._lookup_failed, editable=True)
        self.setAccessibleName(label)
        self.setCompleter(None)
        self.lineEdit().setPlaceholderText("Optional")

    def _choices(self, methods: list[str]) -> None:
        text = self.currentText()
        with QSignalBlocker(self), QSignalBlocker(self.lineEdit()):
            self.clear()
            self.addItems(methods)
            self.setCurrentIndex(self.findText(text))
            self.setEditText(text)

    def _lookup_failed(self, message: str) -> None:
        self._choices([])
        QMessageBox.critical(self.parentWidget(), "Inspection Methods", message)


class MethodDelegate(QStyledItemDelegate):
    def createEditor(self, parent, option, index):
        editor = MethodCombo(PLAN_COLUMNS[index.column()][1])
        editor.setParent(parent)
        editor.setMinimumContentsLength(0)
        editor.setStyleSheet("QComboBox, QLineEdit { padding: 0; border: none; }")

        def selected():
            self.commitData.emit(editor)
            self.closeEditor.emit(editor)

        editor.activated.connect(selected)
        editor.showPopup()
        return editor

    def setEditorData(self, editor, index) -> None:
        editor.setEditText(index.data())

    def setModelData(self, editor, model, index) -> None:
        characteristic = index.siblingAtColumn(0).data(CHARACTERISTIC_ROLE)
        method = editor.currentText().strip()
        setattr(characteristic, PLAN_COLUMNS[index.column()][0], method)
        model.setData(index, method)


class CalloutReviewDialog(QDialog):
    def __init__(self, parent: QWidget, scan: CalloutScan) -> None:
        super().__init__(parent)
        self.setWindowTitle("Review Scanned Callout")
        self.setMinimumWidth(490)
        layout = QVBoxLayout(self)
        preview = QLabel()
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        picture = QPixmap()
        if not picture.loadFromData(scan.preview, "PNG"):
            raise PdfScanError("Could not display the scanned area for review.")
        preview.setPixmap(picture.scaled(460, 180, Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation))
        layout.addWidget(preview)
        self.source = QLabel("Tesseract OCR" if scan.used_ocr else "Selectable PDF text")
        layout.addWidget(self.source)
        entry = QHBoxLayout()
        self.text = QLineEdit(scan.text)
        self.text.setAccessibleName("Scanned callout")
        entry.addWidget(self.text, 1)
        entry.addWidget(SymbolButton(self.text))
        layout.addLayout(entry)
        layout.addWidget(hint(
            "Check digits, decimal points, signs and letter case against the drawing. "
            "Use Callout replaces the drawing callout and updates its limits in the editor."
        ))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.use = buttons.addButton("Use Callout", QDialogButtonBox.ButtonRole.AcceptRole)
        self.use.setAutoDefault(False)
        self.text.textChanged.connect(lambda text: self.use.setEnabled(bool(text.strip())))
        if not scan.used_ocr:
            retry = buttons.addButton("Try OCR", QDialogButtonBox.ButtonRole.ActionRole)
            retry.setToolTip("Read the pixels instead if the PDF text is incomplete.")
            retry.setAutoDefault(False)
            retry.clicked.connect(lambda: self._read_pixels(scan.preview))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _read_pixels(self, preview: bytes) -> None:
        try:
            text = ocr_callout(preview)
        except PdfScanError as error:
            QMessageBox.warning(self, "Scan Callout", str(error))
            return
        self.text.setText(text)
        self.source.setText("Tesseract OCR")


class CharacteristicDialog(ValidatedDialog):
    def __init__(self, parent: PlanPanel, characteristic: Characteristic | None = None) -> None:
        super().__init__(parent, "Edit Characteristic" if characteristic else "Add Characteristic")
        self.panel = parent
        self.resize(650, min(650, self.screen().availableGeometry().height() - 56))
        self.characteristic = copy.deepcopy(characteristic) if characteristic else Characteristic(1)
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        sections = QVBoxLayout(body)
        sections.setContentsMargins(0, 0, 4, 0)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self.fields: dict[str, QLineEdit] = {}
        info = QGroupBox("Characteristic")
        grid = QGridLayout(info)
        balloon = QLineEdit(str(self.characteristic.balloon))
        balloon.setAccessibleName("Balloon")
        self.fields["balloon"] = balloon
        grid.addWidget(QLabel("Balloon #"), 0, 0)
        grid.addWidget(balloon, 0, 1)
        self.measurement_type = QComboBox()
        self.measurement_type.setAccessibleName("Measurement Type")
        self.measurement_type.addItems(VALID_MEASUREMENT_TYPES)
        self.measurement_type.setCurrentText(self.characteristic.measurement_type)
        grid.addWidget(QLabel("Measurement Type"), 0, 2)
        grid.addWidget(self.measurement_type, 0, 3, 1, 2)
        description = QLineEdit(self.characteristic.description)
        description.setAccessibleName("Description")
        self.fields["description"] = description
        grid.addWidget(QLabel("Description"), 1, 0)
        grid.addWidget(description, 1, 1, 1, 3)
        grid.addWidget(SymbolButton(description), 1, 4)
        grid.setColumnStretch(3, 2)
        grid.setColumnStretch(1, 1)
        sections.addWidget(info)

        self.dimension = DimensionEditor(self.characteristic)
        self.fields.update(self.dimension.fields)
        self.units = self.dimension.units
        sections.addWidget(self.dimension)
        self.methods = QWidget()
        form = QFormLayout(self.methods)
        form.setContentsMargins(0, 0, 0, 0)
        self.method = MethodCombo("Inspection Method")
        self.indicator = MethodCombo("Indicator Method")
        for key, combo in zip(METHOD_FIELDS, (self.method, self.indicator)):
            combo.setEditText(getattr(self.characteristic, key))
            self.fields[key] = combo.lineEdit()
            form.addRow(combo.accessibleName() + ":", combo)
        self.indicator_reversed = ToggleSwitch("Reverse indicator reading")
        self.indicator_reversed.setChecked(self.characteristic.indicator_reversed)
        self.formula = hint()
        form.addRow(self.indicator_reversed, self.formula)
        sections.addWidget(self.methods)
        self.optional = hint("Nominal and tolerances may be blank for this check.")
        sections.addWidget(self.optional)
        self.measurement_type.currentTextChanged.connect(self._show_methods)
        self.indicator_reversed.toggled.connect(self._show_methods)
        self._show_methods()

        images = QWidget()
        image_layout = QHBoxLayout(images)
        image_layout.setContentsMargins(0, 0, 0, 0)
        self.image = ImagePanel(empty_message="No image selected")
        self.image.canvas.setFixedSize(170, 100)
        image_layout.addWidget(self.image)
        choose = QMenu("Set Image...", self)
        for label in IMAGE_CHOICES:
            choose.addAction(label, lambda checked=False, choice=label: self._choose_image(choice))
        self.clear_image = QPushButton("Clear Image")
        self.clear_image.clicked.connect(lambda: self._show_image(""))
        image_layout.addWidget(flow_row(menu_button(choose), self.clear_image), 1)
        self.image_drawer = DrawerBox("Characteristic Image", images)
        sections.addWidget(self.image_drawer)
        self._show_image(self.characteristic.image)

        pdf = QWidget()
        coords = QGridLayout(pdf)
        coords.setContentsMargins(0, 0, 0, 0)
        locate = QPushButton("Set Location...")
        locate.clicked.connect(self._locate)
        self.scan_button = QPushButton("Scan Callout...")
        self.scan_button.setToolTip("Set a location around one callout, then read just that box using PDF text or OCR.")
        self.scan_button.clicked.connect(self._scan_callout)
        clear = QPushButton("Clear Location")
        clear.clicked.connect(lambda: self._set_location({}))
        coords.addWidget(flow_row(locate, self.scan_button, clear), 0, 0, 1, 5)
        self.pdf_drawer = DrawerBox("PDF Balloon Location", pdf)
        for col, key in enumerate(("page", "x", "y", "width", "height")):
            label = "PDF " + (key.upper() if len(key) == 1 else key.title())
            field = QLineEdit()
            field.setAccessibleName(label)
            self.fields[f"pdf_{key}"] = field
            field.textChanged.connect(self._location_summary)
            coords.addWidget(QLabel(label), 1, col)
            coords.addWidget(field, 2, col)
        self._set_location(vars(self.characteristic))
        sections.addWidget(self.pdf_drawer)
        sections.addStretch()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for button in body.findChildren(QPushButton):
            button.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Save).setDefault(True)

    def _show_methods(self) -> None:
        kind = self.measurement_type.currentText()
        two = kind == TWO_GAUGE_MEASUREMENT_TYPE
        self.methods.setVisible(kind != VISUAL_MEASUREMENT_TYPE)
        form = self.methods.layout()
        form.labelForField(self.method).setText("Height Gauge Method:" if two else "Inspection Method:")
        form.setRowVisible(self.indicator, two)
        form.setRowVisible(self.formula, two)
        self.formula.setText("Result = Height − Indicator" if self.indicator_reversed.isChecked()
                             else "Result = Height + Indicator")
        self.optional.setVisible(kind in ATTRIBUTE_MEASUREMENT_TYPES)

    def _show_image(self, path: str) -> None:
        self.characteristic.image = path
        resolved = self.panel._resolve_image(path)
        self.image.show_image(resolved)
        self.image_drawer.set_summary(image_label(resolved))
        self.clear_image.setEnabled(bool(path))

    def _choose_image(self, choice: str) -> None:
        path = self.panel.choose_characteristic_image(
            self, choice, self.fields["inspection_method"].text(), self.fields["description"].text(),
        )
        if path:
            self._show_image(str(path))

    def _location_summary(self) -> None:
        try:
            location = balloon_location(self._location())
        except ValueError:
            self.scan_button.setEnabled(False)
            self.pdf_drawer.set_summary("Check coordinates")
        else:
            self.scan_button.setEnabled(location is not None)
            self.pdf_drawer.set_summary(f"Located on page {location[0]}" if location else "Not located")

    def _location(self) -> Characteristic:
        page = whole_number(self.fields["pdf_page"].text().strip() or "0", "PDF page")
        if page < 0:
            raise ValueError("PDF page cannot be negative.")
        coords = {
            key: parse_number(field.text(), field.accessibleName(), negative=key in ("pdf_x", "pdf_y"))
            for key, field in self.fields.items() if key.startswith("pdf_") and key != "pdf_page"
        }
        return replace(self.characteristic, pdf_page=page, **coords)

    def _set_location(self, values: dict) -> None:
        for key, field in self.fields.items():
            if key.startswith("pdf_"):
                field.setText(str(values[key]) if values.get(key) else "")
        self._location_summary()

    def _locate(self) -> None:
        path = self.panel._inspection_pdf_file("Set Location")
        if path is None:
            return
        try:
            dialog = LocationDialog(self, path, self.fields["balloon"].text(), self._location())
        except (DrawingError, ValueError) as error:
            self.error.setText(str(error))
            return
        if dialog.exec() and dialog.location_result is not None:
            self._set_location(dialog.location_result)
            self.error.clear()
        dialog.deleteLater()

    def _scan_callout(self) -> None:
        path = self.panel._inspection_pdf_file("Scan Callout")
        if path is None:
            return
        try:
            location = balloon_location(self._location())
            if location is None:
                raise ValueError("Set a balloon location before scanning.")
            scan = scan_callout(path, *location)
            review = CalloutReviewDialog(self, scan)
        except (PdfScanError, ValueError) as error:
            self.error.setText(str(error))
            return
        self.error.clear()
        if review.exec():
            self.dimension.callout.setText(review.text.text().strip())
            self.dimension.callout.setFocus()
        review.deleteLater()

    def session_draft(self) -> dict:
        return {
            "characteristic": jsonable(self.characteristic),
            "fields": {key: field.text() for key, field in self.fields.items()},
            "measurement_type": self.measurement_type.currentText(),
            "units": self.units.currentText(),
            "indicator_reversed": self.indicator_reversed.isChecked(),
            "drawing_callout": self.dimension.callout.text(),
            "manual_limits": self.dimension.manual.isChecked(),
            "image_expanded": self.image_drawer.expanded,
            "pdf_expanded": self.pdf_drawer.expanded,
        }

    def session_restore(self, draft: dict) -> None:
        fields = draft["fields"]
        if (not isinstance(fields, dict) or set(fields) != set(self.fields)
                or not all(isinstance(value, str) for value in fields.values())
                or draft["measurement_type"] not in VALID_MEASUREMENT_TYPES
                or not isinstance(draft["units"], str)
                or not isinstance(draft["indicator_reversed"], bool)
                or not isinstance(draft.get("drawing_callout", ""), str)
                or not all(isinstance(draft.get(key, False), bool)
                           for key in ("manual_limits", "image_expanded", "pdf_expanded"))):
            raise ValueError("The recovered balloon editor has invalid fields.")
        characteristic = Characteristic(**draft["characteristic"])
        self.characteristic = characteristic
        self.dimension.restore(characteristic, draft.get("drawing_callout", ""), draft.get("manual_limits", False))
        self._show_image(characteristic.image)
        self.image_drawer.set_expanded(draft.get("image_expanded", False), animate=False)
        self.pdf_drawer.set_expanded(draft.get("pdf_expanded", False), animate=False)
        for key, value in fields.items():
            if not self.fields[key].isReadOnly():
                self.fields[key].setText(value)
        self.measurement_type.setCurrentText(draft["measurement_type"])
        if self.units.isEnabled():
            self.units.setCurrentText(draft["units"])
        self.indicator_reversed.setChecked(draft["indicator_reversed"])

    def value(self) -> Characteristic:
        kind = self.measurement_type.currentText()

        balloon = positive_whole_number(self.fields["balloon"].text(), "Balloon number")
        nominal, plus, minus = self.dimension.values(kind)
        try:
            updated = self._location()
        except ValueError:
            self.pdf_drawer.set_expanded(True)
            raise
        for key in ("description", "inspection_method", "indicator_method"):
            setattr(updated, key, self.fields[key].text().strip())
        updated.units = self.units.currentText().strip()
        updated.balloon = balloon
        updated.measurement_type = kind
        updated.nominal = nominal
        updated.plus_tolerance = plus
        updated.minus_tolerance = minus
        updated.drawing_callout = self.dimension.callout.text().strip()
        updated.manual_limits = self.dimension.manual.isChecked()
        updated.indicator_reversed = self.indicator_reversed.isChecked()
        return updated


class LocationCanvas(DrawingCanvas):
    def __init__(self) -> None:
        super().__init__()
        self._selection_start: QPointF | None = None
        self._selection_end: QPointF | None = None
        self.result: dict[str, float | int] | None = None

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.document is not None:
            self._selection_start = event.position()
            self._selection_end = event.position()
            self.update()
            return
        if event.button() == Qt.MouseButton.RightButton and self.document is not None:
            self._drag = event.position()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._selection_start is not None:
            self._selection_end = event.position()
            self.update()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._selection_start is None:
            super().mouseReleaseEvent(event)
            return
        start, end = self._selection_start, event.position()
        self._selection_start = self._selection_end = None
        left, right = sorted((start.x(), end.x()))
        top, bottom = sorted((start.y(), end.y()))
        if right - left < 4 or bottom - top < 4 or self.document is None:
            self.update()
            return
        shown = (
            max(0.0, (left - self._origin.x()) / self._scale),
            max(0.0, (top - self._origin.y()) / self._scale),
            max(0.0, (right - self._origin.x()) / self._scale),
            max(0.0, (bottom - self._origin.y()) / self._scale),
        )
        page_width, page_height = self.document.page_size(self.page_number)
        shown = (
            min(shown[0], page_width), min(shown[1], page_height),
            min(shown[2], page_width), min(shown[3], page_height),
        )
        if shown[2] <= shown[0] or shown[3] <= shown[1]:
            self.update()
            return
        x0, y0, x1, y1 = self.document.stored_box(self.page_number, shown)
        self.result = {
            "pdf_page": self.page_number,
            "pdf_x": x0,
            "pdf_y": y0,
            "pdf_width": x1 - x0,
            "pdf_height": y1 - y0,
        }
        self.box = (x0, y0, x1, y1)
        self.label = "Selected location"
        self.render()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._selection_start is None or self._selection_end is None:
            return
        painter = QPainter(self)
        painter.setPen(QPen(QColor("#00aaff"), 2, Qt.PenStyle.DashLine))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(QRectF(self._selection_start, self._selection_end).normalized())
        painter.end()


class LocationDialog(QDialog):
    def __init__(self, parent: QWidget, path: Path, label: str, current) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Set Location - Balloon {label}")
        self.resize(900, 680)
        self.location_result = None
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.previous = QPushButton("< Page")
        self.next = QPushButton("Page >")
        self.page = QLabel("")
        controls.addWidget(self.previous)
        controls.addWidget(self.page)
        controls.addWidget(self.next)
        controls.addStretch(1)
        controls.addWidget(QLabel("Drag around the feature to set its location."))
        layout.addLayout(controls)
        self.canvas = LocationCanvas()
        layout.addWidget(self.canvas, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        )
        self.clear_button = QPushButton("Clear Location")
        buttons.addButton(self.clear_button, QDialogButtonBox.ButtonRole.ResetRole)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        self.clear_button.clicked.connect(self._clear)
        layout.addWidget(buttons)
        self.previous.clicked.connect(lambda: self._turn(-1))
        self.next.clicked.connect(lambda: self._turn(1))
        self.canvas.open(path)
        location = balloon_location(current)
        if location:
            page, box = location
            self.canvas.result = {
                "pdf_page": page,
                "pdf_x": box[0],
                "pdf_y": box[1],
                "pdf_width": box[2] - box[0],
                "pdf_height": box[3] - box[1],
            }
            self.canvas.show_page(page, box, f"Balloon {label}")
        else:
            self.canvas.show_page()
        self._refresh_pages()

    def _refresh_pages(self) -> None:
        count = self.canvas.page_count
        self.page.setText(f"Page {self.canvas.page_number} of {count}" if count else "")
        self.previous.setEnabled(self.canvas.page_number > 1)
        self.next.setEnabled(self.canvas.page_number < count)

    def _turn(self, step: int) -> None:
        self.canvas.result = None
        self.canvas.show_page(self.canvas.page_number + step)
        self._refresh_pages()

    def _accept(self) -> None:
        if self.canvas.result is None:
            QMessageBox.warning(self, "Set Location", "Drag around the feature before saving its location.")
            return
        self.location_result = self.canvas.result
        self.accept()

    def _clear(self) -> None:
        self.location_result = {
            "pdf_page": 0, "pdf_x": 0.0, "pdf_y": 0.0, "pdf_width": 0.0, "pdf_height": 0.0,
        }
        self.accept()

    def done(self, result: int) -> None:
        self.canvas.close_document()
        super().done(result)


class PlanPanel(RequestOwner, QWidget):
    """Create and reuse inspection plans, with drawing, balloon and image tools.

    Anything that reads or writes the document store runs as a request that freezes this panel, so a
    late result can never overwrite edits made while it was running.
    """

    session_key = "inspection_front_end.plan"

    def __init__(self, client=None) -> None:
        super().__init__()
        self.client = client
        self.plan: InspectionPlan | None = None
        self.job_path: Path | None = None
        self.current_folder: Path | None = None
        self.current_plan_file: Path | None = None
        self._plan_signature: tuple[Path, tuple[int, int] | None] | None = None
        self._recovered_target: tuple[Path | None, tuple[int, int] | None] | None = None
        self._recovered_source_job: Path | None = None
        self.pending_dimensions = []
        self._balloon_editor = None
        self._pending_balloon = None
        self.drawing_window: DrawingWindow | None = None
        self.confirm_replace = None
        self.plan_replaced = None
        # Called with the jobs a newly saved plan was added to, so the page can reload the open one.
        self.jobs_filled: Callable[[list[Path]], None] | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)

        self.part_button = QPushButton("Part Number")
        self.part_button.setAccessibleName("Select part")
        self.part_button.setToolTip("Start from a saved part build: fills the part number, revision, customer and drawing.")
        fields_layout = QFormLayout()
        fields_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.fields: dict[str, QLineEdit] = {}
        for key, label in (
            ("part_number", "Part Number"),
            ("revision", "Revision"),
            ("customer", "Customer"),
            ("inspection_pdf", "Inspection PDF"),
        ):
            field = QLineEdit()
            field.setAccessibleName(label)
            self.fields[key] = field
            fields_layout.addRow(self.part_button if key == "part_number" else f"{label}:", field)
        layout.addLayout(fields_layout)

        plan_menu = QMenu("Plan", self)
        plan_menu.addAction("New Plan", self.new_plan)
        plan_menu.addAction("Load Plan", self.load_plan)
        plan_menu.addAction("Save Plan", self.save_plan)
        plan_menu.addAction("Save Plan As...", self.save_plan_as)
        balloon_menu = QMenu("Balloons", self)
        balloon_menu.addAction("Add Balloon", self.add_characteristic)
        balloon_menu.addAction("Remove Balloon", self.remove_characteristic)
        balloon_menu.addAction("Refresh Balloons", self.refresh_balloon_table)
        balloon_menu.addSeparator()
        balloon_menu.addAction("Set Location...", self.set_balloon_location)
        balloon_menu.addAction("Set Image...", self.set_characteristic_image)
        balloon_menu.addAction("Clear Image", self.clear_characteristic_image)
        pdf_menu = QMenu("PDF", self)
        pdf_menu.addAction("Browse...", self.browse_pdf)
        self.show_drawing_action = pdf_menu.addAction("Show Drawing", self.show_drawing)
        self.open_pdf_action = pdf_menu.addAction("Open PDF", self.open_pdf)
        pdf_menu.addSeparator()
        pdf_menu.addAction("Scan PDF", self.scan_pdf_dimensions)
        pdf_menu.addAction("Review Extracted", self.review_extracted_balloons)
        layout.addWidget(flow_row(*(menu_button(menu) for menu in (plan_menu, balloon_menu, pdf_menu))))
        self.resume_balloon = QPushButton("Resume Balloon Draft...")
        self.resume_balloon.clicked.connect(self.resume_characteristic)
        self.resume_balloon.hide()
        self.discard_balloon = QPushButton("Discard Balloon Draft...")
        self.discard_balloon.clicked.connect(self.discard_characteristic_draft)
        self.discard_balloon.hide()
        layout.addWidget(flow_row(self.resume_balloon, self.discard_balloon))

        self.view = tree(PLAN_COLUMNS)
        self.view.setAccessibleName("Characteristics")
        self.view.setMinimumHeight(140)
        for column, (key, _, _) in enumerate(PLAN_COLUMNS):
            if key in METHOD_FIELDS:
                self.view.setItemDelegateForColumn(column, MethodDelegate(self.view))
        self.view.itemSelectionChanged.connect(self._sync_drawing)
        self.view.itemDoubleClicked.connect(self.edit_characteristic)
        layout.addWidget(self.view, 1)
        self.status = QLabel("No inspection plan loaded.")
        self.status.setAccessibleName("Plan status")
        layout.addWidget(self.status)

        self.part_button.clicked.connect(self.select_part)
        self.fields["inspection_pdf"].textChanged.connect(self._sync_drawing)
        self.display_plan(None, None)

    def _field_values(self) -> tuple[str, ...]:
        return tuple(self.fields[key].text() for key in ("part_number", "revision", "customer", "inspection_pdf"))

    def _characteristic_at(self, row: int) -> Characteristic:
        item = self.view.topLevelItem(row)
        characteristic = item.data(0, CHARACTERISTIC_ROLE)
        # A timeout draft can be taken before focus leaves an editable method cell.
        if item is self.view.currentItem():
            column = self.view.currentColumn()
            editor = self.view.itemWidget(item, column)
            if isinstance(editor, MethodCombo):
                return replace(characteristic, **{PLAN_COLUMNS[column][0]: editor.currentText()})
        return characteristic

    def _snapshot(self) -> tuple:
        rows = tuple(repr(self._characteristic_at(index)) for index in range(self.view.topLevelItemCount()))
        return self._field_values(), rows

    def has_unsaved_changes(self) -> bool:
        return (self._snapshot() != self._saved_snapshot or bool(self.pending_dimensions)
                or self._balloon_editor is not None or self._pending_balloon is not None)

    def session_title(self) -> str:
        part = self.fields["part_number"].text().strip() or "new plan"
        revision = self.fields["revision"].text().strip()
        return f"Inspection plan - {part}" + (f" rev {revision}" if revision else "")

    def session_draft(self) -> dict:
        if self.busy or any(dialog.isVisible() and (
            self._balloon_editor is None or dialog is not self._balloon_editor[0]
        ) for dialog in self.findChildren(QDialog)):
            raise RuntimeError("Close the inspection plan dialog and wait for its work to finish first.")
        target = self.current_plan_file
        if target is not None:
            if self._plan_signature is None or self._plan_signature[0] != target:
                raise ValueError("Reopen the inspection plan before creating a recovery draft.")
            signature = self._plan_signature[1]
        else:
            signature = None
        plan = self.get_current_plan()
        if self.job_path is not None:
            folder = self.job_path.parent
            if plan.inspection_pdf and not Path(plan.inspection_pdf).is_absolute():
                plan.inspection_pdf = str(folder / plan.inspection_pdf)
            for characteristic in plan.characteristics:
                if characteristic.image and not Path(characteristic.image).is_absolute():
                    characteristic.image = str(folder / characteristic.image)
        else:
            folder = self.current_folder
        balloon = copy.deepcopy(self._pending_balloon)
        if self._balloon_editor is not None:
            dialog, selected = self._balloon_editor
            matches = [item for item in plan.characteristics if selected is not None and item.balloon == selected.balloon]
            if selected is not None and len(matches) != 1:
                raise ValueError("The balloon being edited is not unique; close the editor before keeping a draft.")
            balloon = {
                "target": selected.balloon if selected is not None else None,
                "original": jsonable(matches[0]) if matches else None,
                "editor": dialog.session_draft(),
            }
            image = balloon["editor"]["characteristic"]["image"]
            if self.job_path is not None and image and not Path(image).is_absolute():
                balloon["editor"]["characteristic"]["image"] = str(self.job_path.parent / image)
        return {
            "plan": jsonable(plan),
            "fields": {key: field.text() for key, field in self.fields.items()},
            "current_folder": str(folder) if folder is not None else None,
            "current_plan_file": str(target) if target is not None else None,
            "source_job_path": str(self.job_path or self._recovered_source_job)
            if self.job_path is not None or self._recovered_source_job is not None else None,
            "original_signature": list(signature) if signature is not None else None,
            "pending_dimensions": jsonable(self.pending_dimensions),
            "balloon_editor": balloon,
        }

    def session_restore(self, draft: dict) -> None:
        if self.busy or any(dialog.isVisible() for dialog in self.findChildren(QDialog)):
            raise RuntimeError("Close the inspection plan dialog and wait for its work to finish first.")
        if self.job_path is not None:
            raise ValueError("Close the current inspection job before opening this plan draft.")
        values = dict(draft["plan"])
        characteristics = [Characteristic(**item) for item in values.pop("characteristics")]
        plan = InspectionPlan(**values, characteristics=characteristics)
        fields = draft["fields"]
        if set(fields) != set(self.fields) or not all(isinstance(value, str) for value in fields.values()):
            raise ValueError("The inspection plan draft has invalid fields.")
        dimensions = [ProposedDimension(**item) for item in draft["pending_dimensions"]]
        folder = Path(draft["current_folder"]) if draft["current_folder"] is not None else None
        target = Path(draft["current_plan_file"]) if draft["current_plan_file"] is not None else None
        source_job = Path(draft["source_job_path"]) if draft["source_job_path"] is not None else None
        signature = draft["original_signature"]
        if signature is not None:
            if not isinstance(signature, list) or len(signature) != 2 or not all(
                isinstance(value, int) for value in signature
            ):
                raise ValueError("The inspection plan draft has an invalid original file signature.")
            signature = tuple(signature)
        if target is None and signature is not None:
            raise ValueError("The inspection plan draft has inconsistent original file information.")
        balloon = draft.get("balloon_editor")
        if balloon is not None:
            if not isinstance(balloon, dict) or set(balloon) != {"target", "original", "editor"}:
                raise ValueError("The inspection plan draft has an invalid balloon editor.")
            number = balloon["target"]
            if number is not None and (
                not isinstance(number, int) or isinstance(number, bool)
            ):
                raise ValueError("The recovered balloon has an invalid target.")
            if number is not None:
                original = Characteristic(**balloon["original"])
                if original.balloon != number:
                    raise ValueError("The recovered balloon has inconsistent target information.")
            elif balloon["original"] is not None:
                raise ValueError("The recovered balloon has inconsistent target information.")
            editor = CharacteristicDialog(self)
            try:
                editor.session_restore(balloon["editor"])
            finally:
                editor.deleteLater()

        self.current_folder, self.current_plan_file = folder, target
        self.display_plan(plan, None)
        self._plan_signature = (target, signature) if target is not None else None
        self._recovered_target = (target, signature)
        self._recovered_source_job = source_job
        self.pending_dimensions = dimensions
        self._pending_balloon = copy.deepcopy(balloon)
        self.resume_balloon.setVisible(balloon is not None)
        self.discard_balloon.setVisible(balloon is not None)
        for key, value in fields.items():
            self.fields[key].setText(value)
        self._saved_snapshot = None
        self.status.setText(
            f"Recovered plan draft from {source_job} - open the job separately and check the plan before saving."
            if source_job is not None else "Recovered plan draft - check it before saving."
        )

    def _confirm_discard_plan(self, title: str) -> bool:
        return not self.has_unsaved_changes() or QMessageBox.question(
            self, title, "Discard the unsaved inspection plan changes?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _confirm_change(self, title: str) -> bool:
        """Ask before this plan is replaced; nothing is cleared until `_commit_change`."""
        if not self._confirm_discard_plan(title):
            return False
        return self.confirm_replace is None or self.confirm_replace()

    def _commit_change(self) -> None:
        """The replacement plan is in hand, so the job that went with the old one can be cleared."""
        if self.plan_replaced is not None:
            self.plan_replaced()

    def get_current_plan(self) -> InspectionPlan:
        plan = copy.deepcopy(self.plan) if self.plan is not None else InspectionPlan()
        plan.part_number = self.fields["part_number"].text().strip()
        plan.revision = self.fields["revision"].text().strip()
        plan.customer = self.fields["customer"].text().strip()
        plan.inspection_pdf = self.fields["inspection_pdf"].text().strip()
        plan.characteristics = sorted(
            [copy.deepcopy(self._characteristic_at(index)) for index in range(self.view.topLevelItemCount())],
            key=lambda item: item.balloon,
        )
        return plan

    def pdf_path(self) -> Path | None:
        path = plan_pdf_path(self.get_current_plan(), self.job_path)
        if path is not None and not path.is_absolute():
            folder = self.job_path.parent if self.job_path else self.current_folder
            return folder / path if folder else path
        return path

    def display_plan(self, plan: InspectionPlan | None, job_path: Path | None) -> None:
        self._pending_balloon = None
        self.resume_balloon.hide()
        self.discard_balloon.hide()
        self.plan = copy.deepcopy(plan) if plan is not None else None
        self.job_path = Path(job_path) if job_path is not None else None
        if self.job_path is not None:
            self.current_folder = None
            self.current_plan_file = None
        self._plan_signature = (
            (self.current_plan_file, file_signature(self.current_plan_file))
            if self.current_plan_file is not None else None
        )
        self._recovered_target = None
        self._recovered_source_job = None
        if self.plan and self.job_path and self.plan.inspection_pdf:
            pdf = Path(self.plan.inspection_pdf)
            if not pdf.is_absolute():
                self.plan.inspection_pdf = str(self.job_path.parent / pdf)
        for key, field in self.fields.items():
            field.setText(getattr(self.plan, key) if self.plan else "")
        self._render_characteristics()
        path = self.pdf_path()
        self.show_drawing_action.setEnabled(path is not None)
        self.open_pdf_action.setEnabled(path is not None)
        count = len(self.plan.characteristics) if self.plan else 0
        self.status.setText(
            f"{count} characteristic{'s' if count != 1 else ''}."
            if self.plan else "No inspection plan loaded."
        )
        self._saved_snapshot = self._snapshot()
        self._sync_drawing()

    def _render_characteristics(self) -> None:
        self.view.clear()
        characteristics = self.plan.characteristics if self.plan is not None else []
        columns = tuple(key for key, _heading, _width in PLAN_COLUMNS)
        signed = any((item.plus_tolerance or 0) < 0 or (item.minus_tolerance or 0) < 0 for item in characteristics)
        self.view.headerItem().setText(columns.index("plus_tol"), "Upper dev." if signed else "+ Tol")
        self.view.headerItem().setText(columns.index("minus_tol"), "Lower dev." if signed else "- Tol")
        for characteristic in characteristics:
            minus = characteristic.minus_tolerance
            if signed and minus:
                minus = -minus
            item = SortItem(self.view, columns, {
                "number": str(characteristic.balloon),
                "nominal": format_number(characteristic.nominal),
                "plus_tol": format_number(characteristic.plus_tolerance),
                "minus_tol": format_number(minus),
                "type": characteristic.measurement_type,
                "description": characteristic.description,
                "units": characteristic.units,
                "inspection_method": characteristic.inspection_method,
                "indicator_method": characteristic.indicator_method,
                "indicator_reversed": "Yes" if characteristic.indicator_reversed else "",
                "image_label": image_label(self._resolve_image(characteristic.image)),
            }, {
                "number": characteristic.balloon,
                "nominal": characteristic.nominal,
                "plus_tol": characteristic.plus_tolerance,
                "minus_tol": minus,
            })
            item.setData(0, CHARACTERISTIC_ROLE, characteristic)
            if characteristic.drawing_callout:
                for key in ("nominal", "plus_tol", "minus_tol"):
                    item.setToolTip(columns.index(key), characteristic.drawing_callout)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        two_gauge = any(item.measurement_type == TWO_GAUGE_MEASUREMENT_TYPE for item in characteristics)
        for key in TWO_GAUGE_COLUMNS:
            self.view.setColumnHidden(columns.index(key), not two_gauge)
        self.view.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.status.setText(
            f"{len(characteristics)} characteristic{'s' if len(characteristics) != 1 else ''}."
            if self.plan else "No inspection plan loaded."
        )

    def _resolve_image(self, image: str) -> str:
        if image and not Path(image).is_absolute() and self.job_path:
            return str(self.job_path.parent / image)
        return image

    def selected_characteristic(self) -> Characteristic | None:
        items = self.view.selectedItems()
        return items[0].data(0, CHARACTERISTIC_ROLE) if items else None

    def _sync_drawing(self) -> None:
        if self.drawing_window is None:
            return
        path = self.pdf_path()
        if path is None:
            self.drawing_window.show_message("No inspection drawing for the selected plan.")
            return
        try:
            self.drawing_window.show_pdf(path)
        except DrawingError as error:
            self.drawing_window.show_message(str(error))
            return
        self.drawing_window.highlight(self.selected_characteristic())

    def show_drawing(self) -> None:
        path = self._inspection_pdf_file("Inspection Drawing")
        if path is None:
            return
        if self.drawing_window is None:
            plan = self.get_current_plan()
            title = "Inspection Plan Drawing"
            if plan.part_number:
                title += f" - {plan.part_number}" + (f" rev {plan.revision}" if plan.revision else "")
            window = DrawingWindow(self.window(), title)
            window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            window.destroyed.connect(lambda: setattr(self, "drawing_window", None))
            self.drawing_window = window
        self.drawing_window.showNormal()
        self._sync_drawing()
        self.drawing_window.raise_()

    def open_pdf(self) -> None:
        path = self._inspection_pdf_file("Inspection PDF")
        if path is None:
            return
        open_document(self, "Inspection PDF", path, "the inspection PDF")

    def _inspection_pdf_file(self, title: str) -> Path | None:
        path = self.pdf_path()
        if path is None:
            QMessageBox.warning(self, title, "No inspection PDF is stored in this plan.")
            return None
        if not path.is_file():
            QMessageBox.critical(self, title, f"The inspection PDF could not be found:\n{path}")
            return None
        return path

    def browse_pdf(self) -> None:
        customer, part, revision = (self.fields[key].text() for key in ("customer", "part_number", "revision"))

        def find_folder() -> str:
            with api_context(self.client):
                return str(drawings_folder(customer, part, revision) or "")

        def choose(initial: str) -> None:
            path, _filter = QFileDialog.getOpenFileName(self, "Select Inspection PDF", initial, "PDF Files (*.pdf)")
            if path:
                self._pdf_selected(Path(path))

        self.launch(find_folder, choose, lambda error: self._failed("Customer Drawings", error), freeze=True)

    def _failed(self, title: str, error: Exception) -> None:
        QMessageBox.critical(self, title, str(error))

    def _pdf_selected(self, path: Path) -> None:
        part, revision = self.fields["part_number"].text(), self.fields["revision"].text()

        def inspect() -> tuple[Path, Path | None, bool]:
            with api_context(self.client):
                clean = is_clean_drawing(path)
            if not clean:
                return path, None, False
            target = ballooned_copy_target(path, part, revision)
            return path, target, target.exists()

        self.launch(inspect, self._pdf_inspected, lambda error: self._failed("Inspection PDF", error), freeze=True)

    def _pdf_inspected(self, result: tuple[Path, Path | None, bool]) -> None:
        path, target, exists = result
        if target is None:
            self._use_pdf(path)
            return
        if exists:
            choice = QMessageBox.question(
                self, "Inspection PDF",
                f"A ballooned copy already exists:\n{target}\n\nUse the existing copy?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if choice == QMessageBox.StandardButton.Cancel:
                return
            if choice == QMessageBox.StandardButton.Yes:
                self._use_pdf(target)
                return
        self.launch(
            lambda: make_ballooned_copy(path, target), self._use_pdf,
            lambda error: self._failed("Inspection PDF", error), freeze=True,
        )

    def _use_pdf(self, path: Path) -> None:
        self.fields["inspection_pdf"].setText(str(path))
        self._sync_drawing()

    def add_characteristic(self) -> None:
        if self._pending_balloon is not None:
            self.status.setText("Resume the recovered balloon draft before editing balloons.")
            return
        plan = self.get_current_plan()
        number = max((item.balloon for item in plan.characteristics), default=0) + 1
        self._edit_characteristic(CharacteristicDialog(self, Characteristic(number)), None)

    def edit_characteristic(self, item: SortItem | None = None, column: int = 0) -> None:
        if self._pending_balloon is not None:
            self.status.setText("Resume the recovered balloon draft before editing balloons.")
            return
        if item is not None and PLAN_COLUMNS[column][0] in METHOD_FIELDS:
            self.view.editItem(item, column)
            return
        selected = self.selected_characteristic()
        if selected is None:
            return
        dialog = CharacteristicDialog(self, selected)
        if item is not None and PLAN_COLUMNS[column][0] == "image_label":
            dialog.image_drawer.set_expanded(True, animate=False)
        self._edit_characteristic(dialog, selected)

    def _edit_characteristic(self, dialog: CharacteristicDialog, selected: Characteristic | None) -> None:
        self._balloon_editor = (dialog, selected)
        try:
            if dialog.exec():
                if selected is None:
                    self._add_characteristics([dialog.result])
                else:
                    self._replace_characteristic(selected, dialog.result)
        finally:
            self._balloon_editor = None
            dialog.deleteLater()

    def resume_characteristic(self) -> None:
        pending = self._pending_balloon
        if pending is None:
            return
        selected = None
        if pending["target"] is not None:
            matches = [item for item in (self.plan.characteristics if self.plan else [])
                       if item.balloon == pending["target"]]
            if len(matches) != 1 or matches[0] != Characteristic(**pending["original"]):
                QMessageBox.warning(self, "Resume Balloon Draft", "The original balloon changed; the draft was kept.")
                return
            selected = matches[0]
        dialog = CharacteristicDialog(self, selected)
        dialog.session_restore(pending["editor"])
        self._pending_balloon = None
        self.resume_balloon.hide()
        self.discard_balloon.hide()
        self._edit_characteristic(dialog, selected)

    def discard_characteristic_draft(self) -> None:
        if self._pending_balloon is not None and QMessageBox.question(
            self, "Discard Balloon Draft", "Discard the recovered balloon editor?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self._pending_balloon = None
            self.resume_balloon.hide()
            self.discard_balloon.hide()

    def _replace_characteristic(self, old: Characteristic, new: Characteristic) -> None:
        if self.plan is None:
            return
        for index, item in enumerate(self.plan.characteristics):
            if item is old:
                self.plan.characteristics[index] = new
                break
        self._render_characteristics()
        self._sync_drawing()

    def _add_characteristics(self, characteristics) -> None:
        plan = self.get_current_plan()
        plan.characteristics.extend(copy.deepcopy(list(characteristics)))
        self.plan = plan
        self._render_characteristics()

    def remove_characteristic(self) -> None:
        items = self.view.selectedItems()
        if not items:
            QMessageBox.warning(self, "Remove Balloon", "Select one or more balloons to remove.")
            return
        if QMessageBox.question(
            self, "Remove Balloon", f"Remove {len(items)} selected balloon(s) from this plan?",
        ) != QMessageBox.StandardButton.Yes:
            return
        removed = {id(item.data(0, CHARACTERISTIC_ROLE)) for item in items}
        plan = self.plan or InspectionPlan()
        plan.characteristics = [item for item in plan.characteristics if id(item) not in removed]
        self.plan = plan
        self._render_characteristics()

    def scan_pdf_dimensions(self) -> None:
        path = self._inspection_pdf_file("PDF Scan")
        if path is None:
            return
        try:
            self.pending_dimensions = scan_pdf(path)
        except PdfScanError as error:
            QMessageBox.critical(self, "PDF Scan Error", str(error))
            return
        if not self.pending_dimensions:
            QMessageBox.information(self, "No Dimensions Found", "No simple dimensional callouts were found.")
            return
        self.review_extracted_balloons()

    def review_extracted_balloons(self) -> None:
        if not self.pending_dimensions:
            QMessageBox.information(self, "Extracted Balloons", "Scan an inspection PDF before reviewing.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Review Extracted Balloons")
        dialog.resize(850, 360)
        layout = QVBoxLayout(dialog)
        table = QTableWidget(len(self.pending_dimensions), 6)
        table.setHorizontalHeaderLabels(("Extracted Text", "Nominal", "+ Tol", "- Tol", "Units", "Description"))
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        for row, dimension in enumerate(self.pending_dimensions):
            for column, value in enumerate((
                dimension.text, format_number(dimension.nominal), format_number(dimension.plus_tolerance),
                format_number(dimension.minus_tolerance), dimension.units, dimension.description,
            )):
                table.setItem(row, column, QTableWidgetItem(str(value)))
        layout.addWidget(table)
        buttons = QHBoxLayout()
        add_selected = QPushButton("Add Selected")
        add_all = QPushButton("Add All")
        cancel = QPushButton("Cancel")
        buttons.addWidget(add_selected)
        buttons.addWidget(add_all)
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)

        def add_rows(rows) -> None:
            if not rows:
                QMessageBox.warning(dialog, "No Balloons Selected", "Select one or more extracted rows.")
                return
            self._add_proposed_dimensions(self.pending_dimensions[index] for index in rows)
            self.pending_dimensions = []
            dialog.accept()

        add_selected.clicked.connect(lambda: add_rows(sorted({item.row() for item in table.selectedItems()})))
        add_all.clicked.connect(lambda: add_rows(range(len(self.pending_dimensions))))
        cancel.clicked.connect(dialog.reject)
        dialog.exec()

    def _add_proposed_dimensions(self, dimensions) -> None:
        plan = self.get_current_plan()
        next_number = max((item.balloon for item in plan.characteristics), default=0) + 1
        for offset, proposed in enumerate(dimensions):
            plan.characteristics.append(Characteristic(
                balloon=next_number + offset,
                nominal=proposed.nominal,
                plus_tolerance=proposed.plus_tolerance,
                minus_tolerance=proposed.minus_tolerance,
                measurement_type=proposed.measurement_type,
                description=proposed.description,
                units=proposed.units,
                inspection_method=proposed.inspection_method,
                pdf_page=proposed.page,
                pdf_x=proposed.x,
                pdf_y=proposed.y,
                pdf_width=proposed.width,
                pdf_height=proposed.height,
            ))
        self.plan = plan
        self._render_characteristics()

    def set_balloon_location(self) -> None:
        characteristic = self.selected_characteristic()
        if characteristic is None:
            QMessageBox.warning(self, "Set Location", "Select one balloon to set its drawing location.")
            return
        path = self._inspection_pdf_file("Set Location")
        if path is None:
            return
        dialog = LocationDialog(self, path, str(characteristic.balloon), characteristic)
        if dialog.exec() and dialog.location_result is not None:
            replacement = copy.deepcopy(characteristic)
            for key, value in dialog.location_result.items():
                setattr(replacement, key, value)
            self._replace_characteristic(characteristic, replacement)

    def _custom_image_folder(self) -> Path:
        if not self.fields["part_number"].text().strip():
            raise ValueError("Select or enter a part number before using custom images.")
        folder = self._plan_folder()
        if folder is None:
            raise ValueError("No inspection folder selected.")
        images = custom_image_folder(folder)
        with api_context(self.client):
            ensure_folder(folder, images.relative_to(folder).as_posix())
        self.current_folder = folder
        return images

    def set_characteristic_image(self) -> None:
        characteristic = self.selected_characteristic()
        if characteristic is None:
            QMessageBox.warning(self, "Inspection Image", "Select one balloon to assign an image.")
            return
        menu = QMessageBox(self)
        menu.setWindowTitle("Inspection Image")
        menu.setText(f"Choose an image for balloon {characteristic.balloon}.")
        choices = {menu.addButton(label, QMessageBox.ButtonRole.ActionRole): label for label in IMAGE_CHOICES}
        menu.addButton(QMessageBox.StandardButton.Cancel)
        menu.exec()
        choice = choices.get(menu.clickedButton())
        if not choice:
            return
        path = self.choose_characteristic_image(self, choice, characteristic.inspection_method, characteristic.description)
        if path is not None:
            self._replace_characteristic(characteristic, replace(characteristic, image=str(path)))

    def choose_characteristic_image(
        self, parent: QWidget, choice: str, method: str, description: str,
    ) -> Path | None:
        try:
            if choice == STOCK_IMAGE:
                with api_context(self.client):
                    folder = stock_image_folder()
                suggestions = suggested_images(folder, method, description)
                return self._choose_image(parent, folder, "Select Stock Image", suggestions[0] if suggestions else None)
            if choice == UPLOAD_IMAGE:
                source, _filter = QFileDialog.getOpenFileName(parent, "Upload Custom Image", "", IMAGE_FILTER)
                return upload_image(source, self._custom_image_folder()) if source else None
            if choice == CUSTOM_IMAGE:
                return self._choose_image(parent, self._custom_image_folder(), "Select Custom Image")
            raise ValueError("Unknown inspection image source.")
        except (DocumentStoreError, ImageError, OSError, ValueError) as error:
            QMessageBox.critical(parent, "Inspection Image", str(error))
            return None

    @staticmethod
    def _choose_image(parent: QWidget, folder: Path, title: str, suggested: Path | None = None) -> Path | None:
        if not folder.is_dir():
            raise ImageError(f"Image folder not found:\n{folder}")
        path, _filter = QFileDialog.getOpenFileName(
            parent, title, str(suggested.parent if suggested else folder),
            IMAGE_FILTER,
        )
        if not path:
            return None
        selected = Path(path).resolve()
        if not selected.is_relative_to(folder.resolve()):
            raise ImageError("Select an image from this folder; use Upload Custom Image for other files.")
        render_image(selected, 360, 240)
        return selected

    def clear_characteristic_image(self) -> None:
        characteristic = self.selected_characteristic()
        if characteristic is None:
            QMessageBox.warning(self, "Inspection Image", "Select one balloon to clear its image.")
            return
        self._replace_characteristic(characteristic, replace(characteristic, image=""))

    def _known_folder(self) -> Path | None:
        if self.current_plan_file is not None:
            return self.current_plan_file.parent
        return self.current_folder

    def _lookup_folder(self, customer: str, part_number: str, revision: str) -> Path | None:
        with api_context(self.client):
            return inspection_plan_folder(customer, part_number, revision)

    def _plan_folder(self) -> Path | None:
        folder = self._known_folder() or self._lookup_folder(
            self.fields["customer"].text(), self.fields["part_number"].text(), self.fields["revision"].text(),
        )
        if folder is not None:
            return folder
        selected = QFileDialog.getExistingDirectory(self, "Select Inspection Folder")
        return Path(selected) if selected else None

    def save_plan(self) -> None:
        if self._pending_balloon is not None:
            QMessageBox.warning(self, "Save Plan", "Resume or discard the recovered balloon draft before saving.")
            return
        plan = self.get_current_plan()
        if not plan.part_number:
            self._failed("Save Plan Error", ValueError("Enter a part number before saving the inspection plan."))
            return
        known = self._known_folder()
        self.launch(
            lambda: known or self._lookup_folder(plan.customer, plan.part_number, plan.revision),
            lambda folder: self._write_plan(plan, folder),
            lambda error: self._failed("Save Plan Error", error), freeze=True,
        )

    def save_plan_as(self) -> None:
        if self._pending_balloon is not None:
            QMessageBox.warning(self, "Save Plan", "Resume or discard the recovered balloon draft before saving.")
            return
        plan = self.get_current_plan()
        if not plan.part_number:
            self._failed("Save Plan Error", ValueError("Enter a part number before saving the inspection plan."))
            return
        folder = self._known_folder() or (self.job_path.parent if self.job_path is not None else None)
        selected, _filter = QFileDialog.getSaveFileName(
            self, "Save Inspection Plan As", str(folder or ""), "Excel Inspection Plans (*.xlsx)",
        )
        if not selected:
            return
        path = Path(selected)
        if not path.suffix:
            path = path.with_suffix(".xlsx")
        if path.suffix.casefold() != ".xlsx":
            self._failed("Save Plan Error", ValueError("Choose an .xlsx file for the inspection plan."))
            return
        if folder is not None:
            for characteristic in plan.characteristics:
                if characteristic.image and not Path(characteristic.image).is_absolute():
                    characteristic.image = str(folder / characteristic.image)
        self.launch(
            lambda: self._save_to(plan, path.parent, path, folder, save_as=True), self._plan_saved,
            lambda error: self._failed("Save Plan Error", error), freeze=True,
        )

    def _write_plan(self, plan: InspectionPlan, folder: Path | None) -> None:
        if folder is None:
            selected = QFileDialog.getExistingDirectory(self, "Select Inspection Folder")
            if not selected:
                self._failed("Save Plan Error", ValueError("No inspection folder selected; the plan was not saved."))
                return
            folder = Path(selected)
        current_file, current_folder = self.current_plan_file, self.current_folder
        self.launch(
            lambda: self._save_to(plan, folder, current_file, current_folder), self._plan_saved,
            lambda error: self._failed("Save Plan Error", error), freeze=True,
        )

    def _save_to(
        self, plan: InspectionPlan, folder: Path, current_file: Path | None, current_folder: Path | None,
        *, save_as: bool = False,
    ) -> tuple[Path, Path, InspectionPlan]:
        path = current_file or folder / get_inspection_filename(plan.revision)
        self._check_recovered_target(path, save_as=save_as)
        if path.is_file():
            previous = load_plan_workbook(path)
            plan.plan_created = previous.plan_created
            plan.plan_notes = previous.plan_notes
        pdf = plan.inspection_pdf.strip()
        if pdf:
            source = Path(pdf)
            if not source.is_absolute():
                if current_folder is None:
                    raise DocumentStoreError("Load a plan before using a relative Inspection PDF.")
                source = current_folder / source
            with api_context(self.client):
                plan.inspection_pdf = str(file_inspection_pdf(source, folder, plan.part_number, plan.revision))
        with api_context(self.client):
            prepared = prepare_plan_images(plan, folder)
        self._check_recovered_target(path, save_as=save_as)
        save_plan_workbook(path, prepared)
        # Only the part's own plan file is the one waiting jobs would look for.
        filled = (
            fill_waiting_jobs(folder, prepared) if path.name == get_inspection_filename(prepared.revision)
            else ([], [])
        )
        return folder, path, prepared, filled

    def _check_recovered_target(self, path: Path, *, save_as: bool) -> None:
        if save_as:
            if path.exists():
                raise ValueError("Choose a new file; Save Plan As cannot overwrite an existing plan.")
            return
        if self._recovered_target is not None:
            target, signature = self._recovered_target
            changed = file_signature(path) != signature if signature is not None else path.exists()
            if (target is not None and path != target) or changed:
                raise ValueError("The inspection plan changed or already exists. Use Save Plan As to keep the draft.")

    def _plan_saved(
        self, result: tuple[Path, Path, InspectionPlan, tuple[list[Path], list[str]]],
    ) -> None:
        folder, path, prepared, (filled, problems) = result
        # Keep the loaded job: display_plan forgets the plan file and folder whenever it is given a job.
        self.display_plan(prepared, self.job_path)
        self.current_folder = folder
        self.current_plan_file = path
        signature = file_signature(path)
        self._plan_signature = (path, signature) if signature is not None else None
        self._recovered_target = None
        if filled and self.jobs_filled is not None:
            self.jobs_filled(filled)
        message = f"Inspection Plan Saved\n\n{path}"
        if filled:
            message += f"\n\nAdded to {len(filled)} job(s) that were waiting for it:\n" + "\n".join(
                item.name for item in filled
            )
        if problems:
            message += "\n\nThese waiting jobs could not be updated; open them later to add the plan:\n" + "\n".join(
                problems
            )
        QMessageBox.information(self, "Saved", message)

    def load_plan(self) -> None:
        start = str(self.current_folder or "")
        path, _filter = QFileDialog.getOpenFileName(
            self, "Select Inspection Plan", start, "Excel Inspection Plans (*.xlsx)",
        )
        if not path:
            return
        selected = Path(path)
        replacing = self.current_plan_file is None or selected.resolve() != self.current_plan_file.resolve()
        if not (self._confirm_change("Load Plan") if replacing else self._confirm_discard_plan("Load Plan")):
            return
        self.launch(
            lambda: load_plan_workbook(selected), lambda plan: self._plan_loaded(selected, plan, replacing),
            lambda error: self._failed("Load Plan Error", error), freeze=True,
        )

    def _plan_loaded(self, selected: Path, plan: InspectionPlan, replacing: bool) -> None:
        if replacing:
            self._commit_change()
        self.current_plan_file = selected
        self.current_folder = selected.parent
        self.display_plan(plan, None)
        if self._plan_signature is not None and self._plan_signature[1] is None:
            self._plan_signature = None

    def new_plan(self) -> None:
        if not self._confirm_change("New Plan"):
            return
        self._commit_change()
        self.current_folder = None
        self.current_plan_file = None
        self.pending_dimensions = []
        self.display_plan(InspectionPlan(), None)

    def refresh_balloon_table(self) -> None:
        selected = self.current_plan_file
        if selected is None or not self._confirm_discard_plan("Refresh Balloons"):
            return
        self.launch(
            lambda: load_plan_workbook(selected), lambda plan: self._plan_loaded(selected, plan, False),
            lambda error: self._failed("Refresh Balloons", error), freeze=True,
        )

    def select_part(self) -> None:
        def list_parts():
            with api_context(self.client):
                return active().part_builds.list_summaries()

        self.launch(list_parts, self._pick_part_build, lambda error: self._failed("Select Part", error), freeze=True)

    def _pick_part_build(self, summaries) -> None:
        build_id = PartPicker(
            self, summaries, title="Select Part Build", action="Select", customer=self.fields["customer"].text(),
        ).choose()
        if not build_id or not self._confirm_change("Change Inspection Plan"):
            return

        def load_part():
            try:
                with api_context(self.client):
                    build = active().part_builds.load(build_id)
                    if build is None:
                        raise DocumentStoreError("The selected part build no longer exists.")
                    folder = ensure_part_build_folder(current_document_root(), build)
                    filename = get_inspection_filename(build.revision)
                    candidates = (folder / filename, folder / "INSPECTION PLAN" / filename)
                    path = next((candidate for candidate in candidates if candidate.is_file()), None)
                    plan = load_plan_workbook(path) if path else InspectionPlan(
                        part_number=build.part_number, revision=build.revision, customer=build.customer,
                    )
                    if path and (
                        plan.part_number.strip().casefold(), plan.revision.strip().casefold(),
                        plan.customer.strip().casefold(),
                    ) != (
                        build.part_number.strip().casefold(), build.revision.strip().casefold(),
                        build.customer.strip().casefold(),
                    ):
                        raise DocumentStoreError(f"The inspection plan does not match the selected part:\n{path}")
                    drawings = [
                        item for item in list_documents(folder / DRAWINGS_FOLDER) if item.suffix.lower() == ".pdf"
                    ] if path is None else []
                return folder, path, filename, plan, drawings
            except (BadZipFile, ParseError) as error:
                raise DocumentStoreError(f"Could not read the selected inspection plan:\n{error}") from error

        self.launch(load_part, self._part_loaded, lambda error: self._failed("Select Part", error), freeze=True)

    def _part_loaded(self, result) -> None:
        folder, path, filename, plan, drawings = result
        self._commit_change()
        self.current_folder = path.parent if path else folder
        self.current_plan_file = path or folder / filename
        self.pending_dimensions = []
        self.display_plan(plan, None)
        if path is not None and self._plan_signature is not None and self._plan_signature[1] is None:
            self._plan_signature = None
        if path is None and drawings and QMessageBox.question(
            self, "Use Attached Drawing",
            "No saved inspection plan was found. Use an attached customer drawing to create this plan?",
        ) == QMessageBox.StandardButton.Yes:
            if len(drawings) == 1:
                self._pdf_selected(drawings[0])
            else:
                selected, _filter = QFileDialog.getOpenFileName(
                    self, "Choose Attached Customer Drawing", str(folder / DRAWINGS_FOLDER), "PDF Files (*.pdf)",
                )
                if selected:
                    self._pdf_selected(Path(selected))

class StockImageManager(QDialog):
    def __init__(self, parent: QWidget, folder: Path) -> None:
        super().__init__(parent)
        self.folder = folder.resolve()
        self.setWindowTitle("Stock Inspection Images")
        self.resize(760, 560)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Shared stock image library:\n{self.folder}"))
        controls = QHBoxLayout()
        self.upload_button = QPushButton("Upload Stock Image...")
        self.open_button = QPushButton("Open Library Folder")
        controls.addWidget(self.upload_button)
        controls.addWidget(self.open_button)
        controls.addStretch(1)
        layout.addLayout(controls)
        self.files = QListWidget()
        self.preview = QLabel("Select a stock image to preview.")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(280)
        layout.addWidget(self.files, 1)
        layout.addWidget(self.preview, 2)
        layout.addWidget(hint(
            "Uploads are copied into the shared library. Renaming, moving or deleting images can break plan links."
        ))
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        self.files.currentRowChanged.connect(self._preview)
        self.upload_button.clicked.connect(self.upload_image)
        self.open_button.clicked.connect(self.open_folder)
        self.refresh()

    def refresh(self, selected: Path | None = None) -> None:
        self.files.clear()
        for path in image_files(self.folder):
            self.files.addItem(str(path.relative_to(self.folder)))
        if selected is not None:
            target = str(selected.resolve())
            for index in range(self.files.count()):
                if (self.folder / self.files.item(index).text()).resolve() == Path(target):
                    self.files.setCurrentRow(index)
                    return

    def _selected_path(self) -> Path | None:
        item = self.files.currentItem()
        return self.folder / item.text() if item is not None else None

    def _preview(self, _row: int) -> None:
        path = self._selected_path()
        if path is None:
            self.preview.clear()
            self.preview.setText("Select a stock image to preview.")
            return
        try:
            from PySide6.QtGui import QPixmap

            pixmap = QPixmap()
            if not pixmap.loadFromData(render_image(path, 700, 420)):
                raise ImageError(f"Could not display image:\n{path}")
        except ImageError as error:
            self.preview.clear()
            self.preview.setText(str(error))
            return
        self.preview.setText("")
        self.preview.setPixmap(pixmap)

    def upload_image(self) -> None:
        source, _filter = QFileDialog.getOpenFileName(self, "Upload Stock Image", "", IMAGE_FILTER)
        if not source:
            return
        destination = QFileDialog.getExistingDirectory(
            self, "Choose a Folder in the Stock Image Library", str(self.folder),
        )
        if not destination:
            return
        try:
            target = Path(destination).resolve()
            if not target.is_relative_to(self.folder):
                raise ImageError("Choose the stock image library or a folder inside it.")
            uploaded = upload_image(source, target)
        except (DocumentStoreError, ImageError, OSError, ValueError) as error:
            QMessageBox.critical(self, "Upload Stock Image", str(error))
            return
        self.refresh(uploaded)

    def open_folder(self) -> None:
        open_document(self, "Stock Inspection Images", self.folder, "the library folder")


def show_stock_image_manager(parent: QWidget, client=None) -> None:
    try:
        with api_context(client):
            current_document_root()
            folder = stock_image_folder()
    except DocumentRootNotConfigured:
        QMessageBox.information(
            parent, "Stock Inspection Images",
            "Configure a shared document folder before managing stock inspection images.",
        )
        return
    except (DocumentStoreError, OSError, RuntimeError) as error:
        QMessageBox.critical(parent, "Stock Inspection Images", str(error))
        return
    StockImageManager(parent, folder).exec()
