"""Database > Company Profile: report branding and the application window icon, saved through the API."""

from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path

from PIL import Image
from PySide6.QtCore import QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QMouseEvent, QPainter, QPaintEvent, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QColorDialog, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGridLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSlider, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from master_front_end.application_icon import DEFAULT_ICON
from master_front_end.icon_crop_dialog import crop_application_icon, load_icon_source
from qms_common.company_profile import (
    APPLICATION_ICON_SIZE, CompanyProfile, logo_kind, read_logo_file, validate_application_icon,
)

from .requests import RequestOwner
from .user_guide import show_user_guide
from .widgets import hint

logger = logging.getLogger(__name__)
LOGO_HELP_TOPIC = "COMPANY LOGO: CHOOSING AN IMAGE"
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg);;All files (*.*)"
INTRO = (
    "Company details and logo are printed on quotes, invoices, job travelers and inspection reports. "
    "The optional application icon is separate. Saved in the database and shared by every computer."
)


def pixmap(image: Image.Image) -> QPixmap:
    output = BytesIO()
    image.save(output, format="PNG")
    result = QPixmap()
    result.loadFromData(output.getvalue(), "PNG")
    return result


def logo_preview(data: bytes) -> QPixmap:
    """The logo fitted on a white 220 x 90 card, as Tk previews it."""
    with Image.open(BytesIO(data)) as original:
        image = original.convert("RGBA")
        image.thumbnail((220, 90), Image.Resampling.LANCZOS)
        background = Image.new("RGBA", (220, 90), "white")
        background.alpha_composite(image, ((220 - image.width) // 2, (90 - image.height) // 2))
        return pixmap(background.convert("RGB"))


def application_icon(data: bytes = b"") -> QIcon:
    """The company's saved 256 px icon, or Open ERP's default; raises ValueError for an invalid icon."""
    validate_application_icon(data)
    if not data:
        return QIcon(str(DEFAULT_ICON))
    image = QPixmap()
    if not image.loadFromData(data, "PNG"):
        raise ValueError("The application icon is not a readable PNG image.")
    return QIcon(image)


def apply_window_icon(data: bytes = b"") -> bool:
    """Use the icon for every Qt window; fall back to the default icon when the saved one is unusable."""
    try:
        QApplication.setWindowIcon(application_icon(data))
    except (OSError, ValueError) as error:
        logger.warning("Could not apply the application window icon: %s", error)
        if data:
            apply_window_icon()
        return False
    return True


class CropView(QWidget):
    """The source image with a draggable square; reports the crop centre in source pixels."""

    moved = Signal(float, float)

    def __init__(self, source: Image.Image) -> None:
        super().__init__()
        self.setFixedSize(420, 320)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.source_size = source.size
        self.scale = min(400 / source.width, 300 / source.height)
        display = source.resize(
            (max(1, round(source.width * self.scale)), max(1, round(source.height * self.scale))),
            Image.Resampling.LANCZOS,
        )
        self.image = pixmap(display)
        self.offset = ((420 - display.width) / 2, (320 - display.height) / 2)
        self.box = (0, 0, 1, 1)
        self.drag_offset = (0.0, 0.0)

    def source_point(self, point: QPoint) -> tuple[float, float]:
        return (point.x() - self.offset[0]) / self.scale, (point.y() - self.offset[1]) / self.scale

    def set_box(self, box: tuple[int, int, int, int]) -> None:
        self.box = box
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        x, y = self.source_point(event.position().toPoint())
        left, top, right, bottom = self.box
        center = ((left + right) / 2, (top + bottom) / 2)
        # Grabbing the square keeps the grip point; clicking elsewhere centres the square there.
        self.drag_offset = (center[0] - x, center[1] - y) if left <= x <= right and top <= y <= bottom else (0.0, 0.0)
        self.mouseMoveEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        x, y = self.source_point(event.position().toPoint())
        self.moved.emit(x + self.drag_offset[0], y + self.drag_offset[1])

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#E0E0E0"))
        painter.drawPixmap(round(self.offset[0]), round(self.offset[1]), self.image)
        left, top, right, bottom = self.box
        square = QRectF(self.offset[0] + left * self.scale, self.offset[1] + top * self.scale,
                        (right - left) * self.scale, (bottom - top) * self.scale)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for color, width in (("white", 4), ("#1E63B5", 2)):
            painter.setPen(QPen(QColor(color), width))
            painter.drawRect(square)
        painter.end()


class IconCropDialog(QDialog):
    """Square application-icon crop; the report logo and the original file are never changed."""

    def __init__(self, parent: QWidget | None, data: bytes) -> None:
        super().__init__(parent)
        self.source = load_icon_source(data)
        self.result: bytes | None = None
        self.setWindowTitle("Crop Application Icon")
        self.center = (self.source.width / 2, self.source.height / 2)
        layout = QGridLayout(self)
        intro = QLabel(
            "Drag the square to choose the part of your logo to use. Adjust Crop size below.\n"
            "Only the application icon is cropped; your report logo and original file are unchanged."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro, 0, 0, 1, 2)
        self.view = CropView(self.source)
        self.view.moved.connect(self.move_crop)
        layout.addWidget(self.view, 1, 0)
        previews = QGroupBox("Actual icon sizes")
        previews.setMinimumWidth(previews.fontMetrics().horizontalAdvance(previews.title()) + 40)
        preview_layout = QVBoxLayout(previews)
        self.previews: list[QLabel] = []
        for size in (16, 32, 64):
            preview_layout.addWidget(QLabel(f"{size} px"), 0, Qt.AlignmentFlag.AlignHCenter)
            label = QLabel()
            label.setFixedSize(size, size)
            preview_layout.addWidget(label, 0, Qt.AlignmentFlag.AlignHCenter)
            self.previews.append(label)
        preview_layout.addStretch(1)
        layout.addWidget(previews, 1, 1, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(QLabel("Crop size"), 2, 0)
        self.size = QSlider(Qt.Orientation.Horizontal)
        self.size.setAccessibleName("Crop size")
        self.size.setRange(10, 100)
        self.size.setValue(100)
        self.size.valueChanged.connect(self.draw)
        layout.addWidget(self.size, 3, 0)
        self.notice = hint()
        layout.addWidget(self.notice, 4, 0, 1, 2)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        center = QPushButton("Center crop")
        center.clicked.connect(self.center_crop)
        use = QPushButton("Use crop")
        use.setDefault(True)
        use.clicked.connect(self.use_crop)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        for control in (center, use, cancel):
            buttons.addWidget(control)
        layout.addLayout(buttons, 5, 0, 1, 2)
        self.draw()

    def crop_box(self) -> tuple[int, int, int, int]:
        side = max(1, round(min(self.source.size) * self.size.value() / 100))
        left = max(0, min(self.source.width - side, round(self.center[0] - side / 2)))
        top = max(0, min(self.source.height - side, round(self.center[1] - side / 2)))
        return left, top, left + side, top + side

    def move_crop(self, x: float, y: float) -> None:
        self.center = (x, y)
        self.draw()

    def center_crop(self) -> None:
        self.center = (self.source.width / 2, self.source.height / 2)
        self.size.setValue(100)
        self.draw()

    def draw(self) -> None:
        left, top, right, bottom = box = self.crop_box()
        self.center = ((left + right) / 2, (top + bottom) / 2)
        self.view.set_box(box)
        cropped = self.source.resize((64, 64), Image.Resampling.LANCZOS, box=box)
        for label, size in zip(self.previews, (16, 32, 64)):
            label.setPixmap(pixmap(cropped.resize((size, size), Image.Resampling.LANCZOS)))
        self.notice.setText(
            "Small crop: the icon may look soft. A cropped area of at least 256 x 256 pixels is recommended."
            if right - left < APPLICATION_ICON_SIZE else
            "Open ERP will create a 256 x 256 icon and resize it for each window."
        )

    def use_crop(self) -> None:
        try:
            self.result = crop_application_icon(self.source, self.crop_box())
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, "Application Icon", str(error))
            return
        self.accept()


class CompanyProfileDialog(RequestOwner, QDialog):
    def __init__(self, parent: QWidget, client: ApiClient, profile: CompanyProfile) -> None:
        super().__init__(parent)
        self.client = client
        self.logo = profile.logo
        self.icon_data = profile.application_icon
        self.saved = False
        self.setWindowTitle("Company Profile")
        self.resize(620, 680)
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        form = QFormLayout(body)
        form.addRow(hint(INTRO))
        self.name = QLineEdit(profile.name)
        form.addRow("Company Name", self.name)
        self.address = QPlainTextEdit(profile.address)
        self.address.setAccessibleName("Mailing Address")
        self.address.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.address.setFixedHeight(self.address.fontMetrics().lineSpacing() * 4 + 12)
        form.addRow("Mailing Address", self.address)
        self.phone = QLineEdit(profile.phone)
        form.addRow("Main Phone", self.phone)
        self.email = QLineEdit(profile.email)
        form.addRow("Email", self.email)

        self.logo_label = QLabel("Logo")
        logo_row = QWidget()
        logo_layout = QHBoxLayout(logo_row)
        logo_layout.setContentsMargins(0, 0, 0, 0)
        self.logo_preview = QLabel()
        self.logo_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.logo_status = QLabel()
        logo_text = QVBoxLayout()
        logo_text.addWidget(self.logo_preview)
        logo_text.addWidget(self.logo_status, 0, Qt.AlignmentFlag.AlignHCenter)
        logo_layout.addLayout(logo_text)
        logo_layout.addStretch(1)
        choose_logo = QPushButton("Choose...")
        choose_logo.clicked.connect(self.choose_logo)
        clear_logo = QPushButton("Clear")
        clear_logo.clicked.connect(self.clear_logo)
        logo_layout.addWidget(choose_logo, 0, Qt.AlignmentFlag.AlignTop)
        logo_layout.addWidget(clear_logo, 0, Qt.AlignmentFlag.AlignTop)
        for widget in (self.logo_label, logo_row):
            widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            widget.customContextMenuRequested.connect(
                lambda point, source=widget: self.logo_menu().exec(source.mapToGlobal(point))
            )
        logo_row.setToolTip("Right-click for help choosing a logo.")
        form.addRow(self.logo_label, logo_row)

        color_box = QWidget()
        color_layout = QVBoxLayout(color_box)
        color_layout.setContentsMargins(0, 0, 0, 0)
        self.color_sample = QLabel("Sample Report Header")
        self.color_sample.setObjectName("companyColorSample")
        color_layout.addWidget(self.color_sample)
        color_controls = QHBoxLayout()
        self.color_value = QLabel()
        color_controls.addWidget(self.color_value)
        color_controls.addStretch(1)
        choose_color = QPushButton("Choose...")
        choose_color.clicked.connect(self.choose_color)
        color_controls.addWidget(choose_color)
        color_layout.addLayout(color_controls)
        color_layout.addWidget(hint("Accent bars and table headers; inspection status colors stay unchanged."))
        form.addRow("Company Color", color_box)
        self.packing = QComboBox()
        self.packing.setAccessibleName("Packing labels")
        self.packing.addItems(("Color", "Monochrome"))
        self.packing.setCurrentText(profile.packing_label_mode)
        packing_box = QWidget()
        packing_layout = QVBoxLayout(packing_box)
        packing_layout.setContentsMargins(0, 0, 0, 0)
        packing_layout.addWidget(self.packing, 0, Qt.AlignmentFlag.AlignLeft)
        packing_layout.addWidget(hint("Monochrome uses black text and a grayscale logo. Shared by this database."))
        form.addRow("Packing labels", packing_box)

        icon_box = QWidget()
        icon_layout = QGridLayout(icon_box)
        icon_layout.setContentsMargins(0, 8, 0, 0)
        self.icon_preview = QLabel()
        self.icon_preview.setFixedSize(64, 64)
        self.icon_status = QLabel()
        icon_layout.addWidget(self.icon_preview, 0, 0, Qt.AlignmentFlag.AlignHCenter)
        icon_layout.addWidget(self.icon_status, 1, 0)
        icon_buttons = QVBoxLayout()
        self.use_logo_button = QPushButton("Use company logo...")
        self.use_logo_button.clicked.connect(self.use_logo_for_icon)
        choose_icon = QPushButton("Choose image...")
        choose_icon.clicked.connect(self.choose_icon)
        default_icon = QPushButton("Use default")
        default_icon.clicked.connect(self.clear_icon)
        for control in (self.use_logo_button, choose_icon, default_icon):
            icon_buttons.addWidget(control)
        icon_layout.addLayout(icon_buttons, 0, 1, 2, 1, Qt.AlignmentFlag.AlignTop)
        icon_layout.setColumnStretch(2, 1)
        icon_layout.addWidget(hint(
            "PNG/JPEG up to 5 MB. Crop and preview before saving; 256 pixels or larger is best.\n"
            "Shared by this database. Changes app windows and dialogs, not installed shortcuts or reports."
        ), 2, 0, 1, 3)
        form.addRow("Application icon", icon_box)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        outer.addWidget(self.buttons)
        self.set_color(profile.report_color)
        self.show_logo()
        self.show_icon()
        self.name.setFocus()

    def logo_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction("Help: Company Logo").triggered.connect(self.show_logo_help)
        return menu

    def show_logo_help(self) -> None:
        show_user_guide(self, LOGO_HELP_TOPIC)

    def show_logo(self) -> None:
        self.logo_preview.clear()
        if not self.logo:
            self.logo_status.setText("No logo")
        else:
            self.logo_status.setText(f"{logo_kind(self.logo)} image, {max(1, len(self.logo) // 1024)} KB")
            try:
                self.logo_preview.setPixmap(logo_preview(self.logo))
            except (OSError, ValueError) as error:
                self.logo_status.setText("Logo preview unavailable")
                QMessageBox.critical(self, "Company Logo", f"Could not preview the saved logo:\n{error}")
        self.use_logo_button.setEnabled(bool(self.logo))

    def show_icon(self) -> None:
        self.icon_status.setText("Custom icon" if self.icon_data else "Default Open ERP icon")
        self.icon_preview.setPixmap(application_icon(self.icon_data).pixmap(64, 64) if self.icon_data else QPixmap())

    def set_logo_file(self, path: str | Path) -> bool:
        try:
            data = read_logo_file(path)
            logo_preview(data)
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, "Company Logo", str(error))
            return False
        self.logo = data
        self.show_logo()
        return True

    def choose_logo(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, "Choose Company Logo", "", IMAGE_FILTER)
        if path:
            self.set_logo_file(path)

    def clear_logo(self) -> None:
        self.logo = b""
        self.show_logo()

    def crop_icon(self, data: bytes) -> bool:
        try:
            dialog = IconCropDialog(self, data)
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, "Application Icon", str(error))
            return False
        accepted = dialog.exec() and dialog.result is not None
        result = dialog.result
        dialog.deleteLater()
        if not accepted:
            return False
        self.icon_data = result
        self.show_icon()
        return True

    def use_logo_for_icon(self) -> None:
        if self.logo:
            self.crop_icon(self.logo)

    def set_icon_file(self, path: str | Path) -> bool:
        try:
            data = read_logo_file(path)
        except ValueError as error:
            QMessageBox.critical(self, "Application Icon", str(error))
            return False
        return self.crop_icon(data)

    def choose_icon(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, "Choose Application Icon Image", "", IMAGE_FILTER)
        if path:
            self.set_icon_file(path)

    def clear_icon(self) -> None:
        self.icon_data = b""
        self.show_icon()

    def set_color(self, color: str) -> None:
        color = color.upper()
        self.color_value.setText(color)
        text = CompanyProfile(report_color=color).header_text_color
        self.color_sample.setStyleSheet(f"background: {color}; color: {text}; padding: 6px 8px;")

    def choose_color(self) -> None:
        chosen = QColorDialog.getColor(QColor(self.color_value.text()), self, "Company Color")
        if chosen.isValid():
            self.set_color(chosen.name())

    def profile(self) -> CompanyProfile:
        return CompanyProfile(
            name=self.name.text(), address=self.address.toPlainText(), phone=self.phone.text(),
            email=self.email.text(), logo=self.logo, report_color=self.color_value.text(),
            packing_label_mode=self.packing.currentText(), application_icon=self.icon_data,
        )

    def accept(self) -> None:
        if self.busy:
            return
        profile = self.profile()

        def saved(_result: None) -> None:
            self.saved = True
            if not apply_window_icon(profile.application_icon):
                QMessageBox.warning(
                    self, "Company Profile", "The profile was saved, but its window icon could not be applied. "
                    "Check the application log and try reopening Open ERP.",
                )
            QDialog.accept(self)

        def failed(error: Exception) -> None:
            QMessageBox.critical(self, "Company Profile", f"Could not save the company profile:\n{error}")

        self.launch(lambda: self.client.save_company_profile(profile), saved, failed, freeze=True)

    def reject(self) -> None:
        if not self.busy:
            super().reject()
