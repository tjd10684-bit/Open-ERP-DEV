"""Preview and enlarge the image assigned to an inspection characteristic (port of the Tk ImagePanel)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout, QWidget

from inspection_front_end.modules.characteristic_images import ImageError, render_image

from .widgets import hint

RESIZE_MS = 60


class ImageCanvas(QWidget):
    """Draws ``render_image`` output centred, or a message when there is no usable image."""

    def __init__(self, empty_message: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.empty_message = empty_message
        self.path = ""
        self.error: str | None = None
        self.pixmap: QPixmap | None = None
        self.clicked: Callable[[], None] | None = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.render)

    def render(self) -> None:
        self.timer.stop()
        self.pixmap = None
        self.error = None
        if self.path:
            try:
                image = QImage.fromData(render_image(self.path, max(1, self.width()), max(1, self.height())), "PPM")
                if image.isNull():
                    raise ImageError(f"Could not display image:\n{self.path}")
            except ImageError as error:
                self.error = str(error)
            else:
                self.pixmap = QPixmap.fromImage(image)
        self.setCursor(Qt.CursorShape.PointingHandCursor if self.pixmap and self.clicked else Qt.CursorShape.ArrowCursor)
        self.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.path:
            self.timer.start(RESIZE_MS)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        if self.pixmap is not None:
            x = (self.width() - self.pixmap.width()) // 2
            y = (self.height() - self.pixmap.height()) // 2
            painter.drawPixmap(x, y, self.pixmap)
            return
        painter.setPen(self.palette().windowText().color())
        painter.drawText(
            QRect(8, 0, max(1, self.width() - 16), self.height()),
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.error or self.empty_message,
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.clicked is not None:
            self.clicked()
        super().mousePressEvent(event)


class ImagePanel(QWidget):
    def __init__(
        self, *, enlarge: bool = True, on_close: Callable[[], None] | None = None,
        empty_message: str = "No image for this characteristic",
    ) -> None:
        super().__init__()
        self.enlarge = enlarge
        self.on_close = on_close
        self.viewer: ImageViewer | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.canvas = ImageCanvas(empty_message)
        self.canvas.setMinimumSize(240, 140)
        if enlarge:
            self.canvas.clicked = self.open_viewer
        self.hint = hint()
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.canvas, 1)
        layout.addWidget(self.hint)

    @property
    def path(self) -> str:
        return self.canvas.path

    @property
    def error(self) -> str | None:
        return self.canvas.error

    def show_image(self, path: str | Path, *, problem: str = "") -> bool:
        value = str(path) if path else ""
        if value != self.canvas.path and self.viewer is not None:
            self.viewer.close()
        self.canvas.path = value
        self.canvas.render()
        if problem:
            self.canvas.error = problem
        self.hint.setText("Click image to enlarge" if self.canvas.pixmap and self.enlarge else "")
        return bool(value) and self.canvas.error is None

    def open_viewer(self) -> None:
        if not self.canvas.path or self.canvas.error:
            return
        if self.viewer is not None:
            self.viewer.raise_()
            return
        self.viewer = ImageViewer(self.window(), self.canvas.path)
        self.viewer.finished.connect(self._viewer_closed)
        self.viewer.open()

    def _viewer_closed(self) -> None:
        self.viewer = None
        if self.on_close is not None:
            self.on_close()


class ImageViewer(QDialog):
    """Enlarged image; a click or Esc closes it."""

    def __init__(self, parent: QWidget, path: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Inspection Image - {Path(path).name}")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        screen = (parent.screen() if parent is not None else None) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        self.resize(int(area.width() * .8), int(area.height() * .8))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        self.view = ImagePanel(enlarge=False)
        self.view.canvas.clicked = self.close
        layout.addWidget(self.view, 1)
        footer = QLabel("Click image or press Esc to close")
        footer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(footer)
        self.view.show_image(path)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.view.canvas.render()
