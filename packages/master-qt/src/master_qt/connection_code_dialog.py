"""Connection codes in the Qt client: add a shop server on a new PC, and show an administrator the code to send.

The checks themselves live in erp_api.connection_code so every client shares them.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)
from reportlab.graphics.barcode.qrencoder import QRCode, QRErrorCorrectLevel

from erp_api.connection_code import ConnectionCheckFailed, ConnectionCode, fetch_authority, parse_connection_code
from master_front_end.workspace_connection import ServerProfiles

from .requests import RequestOwner
from .widgets import hint, set_notice

STEPS = ("Read the code", "Reach the server", "Check the certificate against the code", "Save it on this PC")
MARKS = {"waiting": "○", "working": "▶", "done": "✓", "failed": "✗"}
LONG_CODE = str(ConnectionCode("https://192.168.100.100:8443", "0" * 64))
QR_MODULE_PIXELS = 5
QR_QUIET_MODULES = 4  # The white border a camera needs around the code.


def qr_pixmap(text: str) -> QPixmap:
    """The text as a QR code for the Open ERP phone app's camera."""
    qr = QRCode(None, QRErrorCorrectLevel.M)
    qr.addData(text)
    qr.make()
    count = qr.getModuleCount()
    size = (count + 2 * QR_QUIET_MODULES) * QR_MODULE_PIXELS
    image = QImage(size, size, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    painter = QPainter(image)
    try:
        for row in range(count):
            for column in range(count):
                if qr.isDark(row, column):
                    painter.fillRect(
                        (column + QR_QUIET_MODULES) * QR_MODULE_PIXELS, (row + QR_QUIET_MODULES) * QR_MODULE_PIXELS,
                        QR_MODULE_PIXELS, QR_MODULE_PIXELS, QColor("black"),
                    )
    finally:
        painter.end()
    return QPixmap.fromImage(image)


def show_whole_code(box: QLineEdit, code: str) -> None:
    """Widen the box to fit the whole code, so a code cut short while copying is easy to spot."""
    box.ensurePolished()
    box.setMinimumWidth(box.fontMetrics().horizontalAdvance(code) + 16)


class ConnectionCodeDialog(RequestOwner, QDialog):
    """Check the code an administrator sent and save the server's certificate authority on this PC.

    ``server`` is the server's address once its certificate is saved, even if the dialog is then cancelled.
    Cancelling during the check discards its result.
    """

    def __init__(self, parent: QWidget | None, profiles: ServerProfiles) -> None:
        super().__init__(parent)
        self.profiles = profiles
        self.server: str | None = None
        self._closed = False
        self.setWindowTitle("Add a Server With a Connection Code")
        layout = QVBoxLayout(self)
        layout.addWidget(hint(
            "Paste the connection code your administrator sent. It tells Open ERP where the shop server is and "
            "how to recognize it; it isn't a password. Outside the shop, start Tailscale first."
        ))
        self.code = QLineEdit()
        self.code.setAccessibleName("Connection code")
        self.code.setPlaceholderText("open-erp://...")
        self.code.textEdited.connect(lambda _text: self._show(()))
        layout.addWidget(self.code)
        show_whole_code(self.code, LONG_CODE)
        checklist = QVBoxLayout()
        checklist.setSpacing(4)
        self.steps: list[QLabel] = []
        for _ in STEPS:
            label = QLabel()
            label.setTextFormat(Qt.TextFormat.PlainText)
            self.steps.append(label)
            checklist.addWidget(label)
        layout.addLayout(checklist)
        self.status = hint()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        layout.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.check_button = QPushButton("Check Code")
        self.check_button.setDefault(True)
        self.check_button.clicked.connect(self.check)
        buttons.addWidget(self.check_button)
        self.continue_button = QPushButton("Continue to Sign In")
        self.continue_button.clicked.connect(self.accept)
        self.continue_button.hide()
        buttons.addWidget(self.continue_button)
        cancel = QPushButton("Cancel")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        self._show(())
        self.code.setFocus()

    def _show(self, states: tuple[str, ...], message: str = "", *, warning: bool = False) -> None:
        for label, text, state in zip(self.steps, STEPS, (*states, *("waiting",) * len(STEPS))):
            label.setText(f"{MARKS[state]}  {text}")
        set_notice(self.status, message, warning=warning)

    def check(self) -> None:
        if self.busy or self.server is not None:
            return
        try:
            code = parse_connection_code(self.code.text())
        except ValueError as error:
            self._show(("failed",), str(error), warning=True)
            return
        self._show(("done", "working"), f"Checking {code.server}...")
        self.check_button.setEnabled(False)
        self.launch(lambda: fetch_authority(code), lambda authority: self._checked(code, authority), self._failed)

    def _checked(self, code: ConnectionCode, authority: str) -> None:
        if self._closed:
            return
        self.check_button.setEnabled(True)
        try:
            self.profiles.trust(code.server, authority)
        except (RuntimeError, ValueError) as error:
            self._show(("done", "done", "done", "failed"), str(error), warning=True)
            return
        self.server = code.server
        self._show(("done",) * len(STEPS),
                   f"This PC now recognizes {code.server}. Continue, then sign in with the username and password "
                   "from your administrator.")
        self.code.setReadOnly(True)
        self.check_button.hide()
        self.continue_button.show()
        self.continue_button.setDefault(True)
        self.continue_button.setFocus()

    def _failed(self, error: Exception) -> None:
        if self._closed:
            return
        self.check_button.setEnabled(True)
        certificate = isinstance(error, ConnectionCheckFailed) and error.step == "certificate"
        self._show(("done", "done", "failed") if certificate else ("done", "failed"), str(error), warning=True)

    def reject(self) -> None:
        self._closed = True
        super().reject()


class ShareConnectionCodePanel(QWidget):
    """Only a freshly checked server code can be copied from Server Access."""

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.addWidget(hint(
            "Check this server's connection code before sending it to someone setting up a new PC. "
            "On the Private Server tab they choose Connection Code... and paste it, then sign in "
            "with their own username and password. The Open ERP phone app scans the QR code instead."
        ))
        self.code = QPlainTextEdit()
        self.code.setReadOnly(True)
        self.code.setAccessibleName("Connection code")
        self.code.setMaximumHeight(100)
        self.qr = QLabel()
        self.qr.setAccessibleName("Connection code QR")
        top = QHBoxLayout()
        top.addWidget(self.code, 1, Qt.AlignmentFlag.AlignTop)
        top.addWidget(self.qr, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(top)
        row = QHBoxLayout()
        self.check_button = QPushButton("Check Connection Code", objectName="primaryAction")
        row.addWidget(self.check_button)
        self.copy_button = QPushButton("Copy")
        self.copy_button.clicked.connect(self.copy)
        row.addWidget(self.copy_button)
        self.status = hint()
        row.addWidget(self.status, 1)
        layout.addLayout(row)
        layout.addWidget(hint(
            "The code isn't secret and works for every PC: it holds only this server's address and the "
            "fingerprint of its certificate. People outside the shop also need Tailscale running and signed in "
            "to the shop's account."
        ))
        layout.addStretch(1)
        self.show_code(None)

    def show_code(self, code: ConnectionCode | None) -> None:
        self.code.setPlainText(str(code) if code else "")
        self.qr.setPixmap(qr_pixmap(str(code)) if code else QPixmap())
        self.qr.setVisible(code is not None)
        self.copy_button.setEnabled(code is not None)
        self.status.clear()

    def copy(self) -> None:
        QApplication.clipboard().setText(self.code.toPlainText())
        set_notice(self.status, "Copied. Paste it into an email or message.")
