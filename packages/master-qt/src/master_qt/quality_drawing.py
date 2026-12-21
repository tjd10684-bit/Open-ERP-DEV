"""The inspection drawing: a PDF page fitted to a window with the current balloon outlined.

PyMuPDF is used only inside ``PdfDocument``; another PDF engine can replace that class without
changing the viewer. Balloon locations are stored the way PyMuPDF reports text: points on the
unrotated page, top-left origin.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QPointF, QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .app_settings import app_settings
from .widgets import hint

HIGHLIGHT = "#ff8c00"
BACKGROUND = "#3a3a3a"
MAX_ZOOM = 6.0
MAX_PIXELS = 7000
GEOMETRY_KEY = "quality/drawing_window"
DRAWING_HINT = "Mouse wheel zooms, drag to pan, Fit shows the whole sheet."

Box = tuple[float, float, float, float]


class DrawingError(RuntimeError):
    """Raised when a drawing PDF cannot be opened or shown."""


def balloon_location(source) -> tuple[int, Box] | None:
    """Return (page, (x0, y0, x1, y1)) from a characteristic, or None when no location was recorded.

    Page numbers start at 1 (same rule as the Tk drawing view).
    """
    def get(name: str) -> float:
        try:
            return float(getattr(source, name, None) or 0)
        except (TypeError, ValueError):
            return 0.0

    width, height = get("pdf_width"), get("pdf_height")
    if width <= 0 or height <= 0:
        return None
    x, y = get("pdf_x"), get("pdf_y")
    return max(1, int(get("pdf_page"))), (x, y, x + width, y + height)


def plan_pdf_path(plan, job_path: Path | None) -> Path | None:
    """The plan's inspection PDF; a relative path is read beside the job workbook."""
    if not plan or not plan.inspection_pdf:
        return None
    pdf_path = Path(plan.inspection_pdf)
    if not pdf_path.is_absolute() and job_path:
        pdf_path = Path(job_path).parent / pdf_path
    return pdf_path


class PdfDocument:
    """The PDF engine boundary: page sizes, rendering and stored-box mapping for one open file."""

    def __init__(self, path: Path) -> None:
        try:
            import fitz

            self._document = fitz.open(path)
        except Exception as error:  # noqa: BLE001 - PyMuPDF raises several error types.
            raise DrawingError(f"Could not open the drawing:\n{path}\n\n{error}") from error

    def close(self) -> None:
        self._document.close()

    @property
    def page_count(self) -> int:
        return len(self._document)

    def page_size(self, page: int) -> tuple[float, float]:
        """The displayed (rotated) page size in points."""
        rect = self._document[page - 1].rect
        return rect.width, rect.height

    def render(self, page: int, scale: float) -> QImage:
        import fitz

        pixmap = self._document[page - 1].get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        image = QImage(pixmap.samples, pixmap.width, pixmap.height, pixmap.stride, QImage.Format.Format_RGB888)
        return image.copy()  # detach from PyMuPDF's buffer

    def displayed_box(self, page: int, box: Box) -> Box:
        """Map a stored (unrotated) box onto the displayed page."""
        import fitz

        shown = fitz.Rect(box) * self._document[page - 1].rotation_matrix
        shown.normalize()
        return shown.x0, shown.y0, shown.x1, shown.y1

    def stored_box(self, page: int, box: Box) -> Box:
        """Map a displayed-page selection back to the stored, unrotated coordinates."""
        import fitz

        stored = fitz.Rect(box) * self._document[page - 1].derotation_matrix
        stored.normalize()
        return stored.x0, stored.y0, stored.x1, stored.y1


class DrawingCanvas(QWidget):
    """A page scaled to fit with an optional highlight box; the wheel zooms at the pointer, dragging pans."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.document: PdfDocument | None = None
        self.path: Path | None = None
        self.page_number = 1
        self.box: Box | None = None
        self.label = ""
        self.zoom = 1.0
        self.text = ""
        self._scale = 1.0
        self._origin = QPointF()
        self._image: QImage | None = None
        self._render_key: tuple | None = None
        self._drag: QPointF | None = None
        self.setMinimumSize(200, 150)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setAccessibleName("Inspection drawing")
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(120)
        self._resize_timer.timeout.connect(lambda: self.render(recentre=self.zoom == 1.0))

    def open(self, path: Path) -> None:
        path = Path(path)
        if self.document is not None and self.path == path:
            return
        document = PdfDocument(path)
        self.close_document()
        self.document, self.path = document, path
        self.page_number, self.box, self.label, self.text = 1, None, "", ""

    def close_document(self) -> None:
        if self.document is not None:
            self.document.close()
        self.document, self.path = None, None
        self._image, self._render_key = None, None
        self.update()

    @property
    def page_count(self) -> int:
        return self.document.page_count if self.document is not None else 0

    def show_page(self, page: int = 1, box: Box | None = None, label: str = "") -> None:
        if self.document is None:
            return
        self.page_number = min(max(1, page), self.page_count)
        self.box, self.label = box, label
        self.zoom = 1.0
        self.render(recentre=True)

    def message(self, text: str) -> None:
        self.close_document()
        self.text = text
        self.update()

    def fit(self) -> None:
        self.zoom = 1.0
        self.render(recentre=True)

    def _fit_scale(self) -> float:
        width, height = self.document.page_size(self.page_number)
        return min((max(self.width(), 50) - 16) / width, (max(self.height(), 50) - 16) / height)

    def _scale_for(self, zoom: float) -> float:
        return min(self._fit_scale() * zoom, MAX_PIXELS / max(self.document.page_size(self.page_number)))

    def render(self, recentre: bool = False) -> None:
        if self.document is None:
            return
        scale = self._scale_for(self.zoom)
        key = (self.page_number, round(scale, 4))
        if key != self._render_key:
            self._image = self.document.render(self.page_number, scale)
            self._render_key = key
        if recentre:
            width, height = self.document.page_size(self.page_number)
            self._origin = QPointF((self.width() - width * scale) / 2, (self.height() - height * scale) / 2)
        self._scale = scale
        self.update()

    def highlight_rect(self) -> QRectF | None:
        """The outlined balloon in widget coordinates (before padding), or None."""
        if self.document is None or self.box is None:
            return None
        x0, y0, x1, y1 = self.document.displayed_box(self.page_number, self.box)
        return QRectF(
            self._origin.x() + x0 * self._scale, self._origin.y() + y0 * self._scale,
            (x1 - x0) * self._scale, (y1 - y0) * self._scale,
        )

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(BACKGROUND))
        if self._image is not None and self.document is not None:
            painter.drawImage(self._origin, self._image)
            box = self.highlight_rect()
            if box is not None:
                pad = 4
                outline = box.adjusted(-pad, -pad, pad, pad)
                painter.setPen(QPen(QColor(HIGHLIGHT), 3))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(outline)
                if self.label:
                    font = QFont(self.font())
                    font.setPointSize(10)
                    font.setBold(True)
                    painter.setFont(font)
                    metrics = QFontMetricsF(font)
                    tag = QRectF(
                        outline.left(), outline.top() - 3 - metrics.height(),
                        metrics.horizontalAdvance(self.label) + 4, metrics.height(),
                    )
                    painter.fillRect(tag, QColor(HIGHLIGHT))
                    painter.setPen(QColor("black"))
                    painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, self.label)
        elif self.text:
            painter.setPen(QColor("#dddddd"))
            painter.drawText(self.rect().adjusted(12, 12, -12, -12), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                             self.text)
        painter.end()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.document is not None:
            self._resize_timer.start()

    def wheelEvent(self, event) -> None:
        if self.document is None or not event.angleDelta().y():
            return
        old = self._scale
        self.zoom = min(max(self.zoom * (1.25 if event.angleDelta().y() > 0 else 0.8), 1.0), MAX_ZOOM)
        if self.zoom == 1.0:
            self.render(recentre=True)
            return
        new = self._scale_for(self.zoom)
        point = event.position()
        self._origin = point - (point - self._origin) * (new / old)
        self.render()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag = event.position()

    def mouseMoveEvent(self, event) -> None:
        if self._drag is None or self.document is None:
            return
        self._origin += event.position() - self._drag
        self._drag = event.position()
        self.update()

    def mouseReleaseEvent(self, _event) -> None:
        self._drag = None


class DrawingWindow(QWidget):
    """A separate window that follows the inspection; its size and place are remembered on this PC.

    It opens without taking focus, so gauge input keeps going to the measurement field.
    """

    def __init__(self, parent: QWidget | None, title: str = "Inspection Drawing",
                 settings: QSettings | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.settings = settings if settings is not None else app_settings()
        self.resize(900, 650)
        saved = self.settings.value(GEOMETRY_KEY)
        if isinstance(saved, QByteArray):
            self.restoreGeometry(saved)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        bar = QHBoxLayout()
        fit = QPushButton("Fit")
        fit.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bar.addWidget(fit)
        self.previous = QPushButton("< Page")
        self.previous.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bar.addWidget(self.previous)
        self.page_label = QLabel("")
        bar.addWidget(self.page_label)
        self.next = QPushButton("Page >")
        self.next.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bar.addWidget(self.next)
        self.status = QLabel("")
        self.status.setAccessibleName("Drawing status")
        bar.addSpacing(16)
        bar.addWidget(self.status, 1)
        layout.addLayout(bar)
        self.view = DrawingCanvas()
        layout.addWidget(self.view, 1)
        layout.addWidget(hint(DRAWING_HINT))
        fit.clicked.connect(self.view.fit)
        self.previous.clicked.connect(lambda: self.turn(-1))
        self.next.clicked.connect(lambda: self.turn(1))

    def turn(self, step: int) -> None:
        page = self.view.page_number + step
        if self.view.document is None or not 1 <= page <= self.view.page_count:
            return
        self.view.show_page(page)
        self._refresh_pages()

    def _refresh_pages(self) -> None:
        count = self.view.page_count
        self.page_label.setText(f"Page {self.view.page_number} of {count}" if count else "")
        self.previous.setEnabled(count > 1)
        self.next.setEnabled(count > 1)

    def show_pdf(self, path: Path) -> None:
        """Open ``path`` (raises DrawingError) unless it is already shown."""
        self.view.open(path)
        self._refresh_pages()

    def show_message(self, text: str) -> None:
        self.view.message(text)
        self.status.setText("")
        self._refresh_pages()

    def highlight(self, characteristic) -> None:
        """Box ``characteristic`` (or just keep the page when it is None)."""
        if self.view.document is None:
            return
        if characteristic is None:
            self.view.show_page(self.view.page_number)
            self.status.setText("")
        else:
            label = f"Balloon {characteristic.balloon}"
            location = balloon_location(characteristic)
            if location is None:
                self.view.show_page(self.view.page_number)
                self.status.setText(f"{label}: no location stored. Set one in Inspection Plan > Set Location...")
            else:
                page, box = location
                self.view.show_page(page, box, label)
                self.status.setText(f"{label}: {characteristic.description or ''}".rstrip(": "))
        self._refresh_pages()

    def closeEvent(self, event) -> None:
        self.settings.setValue(GEOMETRY_KEY, self.saveGeometry())
        self.view.close_document()
        super().closeEvent(event)
