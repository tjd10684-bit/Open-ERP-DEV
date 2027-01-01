"""Live company branding sample. Draw in letter-page points without creating a quote or PDF."""

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from qms_common.company_profile import CompanyProfile

from .widgets import hint

WIDTH, HEIGHT = 612, 792


def _font(size: int, bold: bool = False, italic: bool = False) -> QFont:
    font = QFont("Arial")
    font.setPixelSize(size)
    font.setBold(bold)
    font.setItalic(italic)
    return font


class QuoteSample(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setAccessibleName("Sample quote with current branding")
        self.profile = CompanyProfile()
        self.message = ""
        self.logo = QPixmap()

    def set_sample(self, profile: CompanyProfile, message: str) -> None:
        if profile.logo != self.profile.logo:
            self.logo = QPixmap()
            if profile.logo:
                self.logo.loadFromData(profile.logo)
        self.profile = profile
        self.message = message
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as pen:
            pen.fillRect(self.rect(), QColor("#171b21"))
            scale = min((self.width() - 24) / WIDTH, (self.height() - 24) / HEIGHT)
            if scale <= 0:
                return
            pen.translate((self.width() - WIDTH * scale) / 2, 12)
            pen.scale(scale, scale)
            pen.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            pen.fillRect(0, 0, WIDTH, HEIGHT, Qt.GlobalColor.white)
            pen.setClipRect(0, 0, WIDTH, HEIGHT)
            self.draw_quote(pen)

    def draw_quote(self, pen: QPainter) -> None:
        left, right, center = Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignRight, Qt.AlignmentFlag.AlignHCenter
        ink, accent = "#111111", self.profile.report_color

        def text(x, y, w, h, value, align=left, *, size=9, bold=False, italic=False, color=ink):
            pen.setFont(_font(size, bold, italic))
            pen.setPen(QColor(color))
            pen.drawText(QRectF(x, y, w, h), align | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap, value)

        # Quote Builder's letterhead uses the salesperson, not the company name or general email.
        text(43, 11, 526, 12, "Q-SAMPLE   pg 1/1", right, size=8)
        lines = ["Alex Morgan", *self.profile.address_lines, self.profile.phone.strip(),
                 "(555) 010-0125", "alex@example.com"]
        contact = "\n".join(line for line in lines if line)
        pen.setFont(_font(9))
        bounds = pen.boundingRect(QRectF(0, 0, 237, HEIGHT), center | Qt.TextFlag.TextWordWrap, contact)
        if bounds.height() > 300 or bounds.width() > 238:
            text(43, 100, 526, 60, "The contact details are too long for this sample. Try shorter lines.",
                 center, size=13, color="#9b2121")
            return
        height = max(12 * sum(bool(line) for line in lines), bounds.height(), 48)
        if not self.logo.isNull():
            fit = min(136.8 / self.logo.width(), 72 / self.logo.height())
            w, h = self.logo.width() * fit, self.logo.height() * fit
            height = max(height, h)
            pen.drawPixmap(QRectF(43, 42 + (height - h) / 2, w, h), self.logo, QRectF(self.logo.rect()))
        elif self.profile.logo:
            text(43, 42, 136, height, "Logo unavailable", center, color="#9b2121")
        text(187, 42, 237, height, contact, center)
        top = 42 + (height - 48) / 2
        text(425, top, 144, 22, "QUOTE", size=18, bold=True)
        text(425, top + 25, 144, 12, "Q-SAMPLE")
        text(425, top + 37, 144, 12, "Date requested: 12/31/2026")
        y = 48 + height
        pen.fillRect(QRectF(49, y, 514, 3), QColor(accent))
        y += 16
        for line in ("To:", "Sample Manufacturing", "Taylor Reed", "100 Mill Street", "Fairview, PA 16415"):
            text(49, y, 514, 12, line, bold=line == "To:")
            y += 12
        y += 22
        rows = (
            ("Part # - Rev", "Qty", "Price Each", "Ext Price"),
            ("FLANGE-104 - A", "25", "$12.50", "$312.50"),
            ("", "100", "$9.75", "$975.00"),
            ("SHAFT-260 - 0", "50", "$18.00", "$900.00"),
        )
        pen.fillRect(QRectF(43, y, 525.6, 20), QColor(accent))
        for index, row in enumerate(rows):
            x = 43
            for value, width, align in zip(row, (223.2, 72, 115.2, 115.2), (left, center, right, right)):
                pen.setPen(QPen(QColor("#b8b8b8"), 0.5))
                pen.drawRect(QRectF(x, y, width, 20))
                text(x + 5, y, width - 10, 20, value, align if index else center,
                     bold=not index, color=ink if index else self.profile.header_text_color)
                x += width
            y += 20
        pen.setFont(_font(11, italic=True))
        bounds = pen.boundingRect(QRectF(0, 0, 514, HEIGHT), center | Qt.TextFlag.TextWordWrap, self.message)
        if bounds.height() > 686 - y or bounds.width() > 515:
            text(49, y, 514, 710 - y, "The closing message is too long for this sample.",
                 center, size=12, color="#9b2121")
        else:
            text(49, y, 514, 710 - y, self.message, center, size=11, italic=True)
        text(43, 736, 526, 12, "Lead time: 3 weeks")
        text(43, 751, 526, 12, "Call or email for expedited delivery")


class QuotePreview(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("Live Quote Preview")
        self.setMinimumSize(340, 320)
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Live sample quote", objectName="panelTitle"))
        bar.addStretch()
        self.zoom = QComboBox()
        self.zoom.setAccessibleName("Preview scale")
        self.zoom.addItems(["Fit page", "Fit width", "150%"])
        bar.addWidget(self.zoom)
        bar.addWidget(QPushButton("Close", clicked=self.close))
        layout.addLayout(bar)
        self.page = QuoteSample()
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.page)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(hint("Sample salesperson, customer and prices. Approximate layout only. No PDF is generated."))
        self.zoom.currentIndexChanged.connect(self.set_zoom)
        self.zoom.setCurrentIndex(1)
        screen = parent.screen().availableGeometry()
        width = min(680, screen.width() // 2)
        self.resize(width, min(860, screen.height() - 64))
        self.move(screen.right() - width - 16, screen.top() + 12)

    def set_zoom(self) -> None:
        mode = self.zoom.currentIndex()
        self.page.setMinimumWidth(round(WIDTH * 1.5) + 24 if mode == 2 else 0)
        self.page.setMinimumHeight(round(HEIGHT * 1.5) + 24 if mode == 2 else 0)
        if mode == 1:
            self.page.setMinimumHeight(round((self.scroll.width() - 24) * HEIGHT / WIDTH) + 24)
        self.scroll.verticalScrollBar().setValue(0)
        self.scroll.horizontalScrollBar().setValue(0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.zoom.currentIndex() == 1:
            self.set_zoom()
