"""Open a local file or folder in the system's default app, and tell the user when that fails."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox, QWidget

from qms_common.documents import open_file


def open_local(path: Path | str) -> bool:
    """Open `path` through the desktop shell. False when the system refuses it."""
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def open_local_or_alert(parent: QWidget, title: str, path: Path | str, what: str = "the folder") -> bool:
    if open_local(path):
        return True
    QMessageBox.critical(parent, title, f"Could not open {what}:\n{path}")
    return False


def open_document(parent: QWidget, title: str, path: Path | str, what: str = "the file") -> bool:
    """Open a document, or show the OS error. Missing files raise OSError, so callers need no pre-check."""
    try:
        open_file(Path(path))
    except OSError as error:
        QMessageBox.critical(parent, title, f"Could not open {what}:\n{error}")
        return False
    return True
