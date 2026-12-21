"""Destination and confirmation helpers for generated convenience copies (Qt port of qms_common.generated_files)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from html import escape
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from qms_common.database import DatabaseError
from qms_common.document_store import (
    PATH_LIMIT, DocumentStoreError, copy_into_folder, current_document_root, sanitize_component,
)
from qms_common.documents import downloads_folder, open_file

from .widgets import colors_for

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


def _ask(parent: QWidget, title: str, text: str) -> bool:
    return QMessageBox.question(parent, title, text, YES | NO, NO) == YES


def _documents_folder() -> Path:
    documents = Path.home() / "Documents"
    return documents if documents.is_dir() else Path.home()


def generated_destination(
    parent: QWidget, title: str, resolve: Callable[[Path], Path], filename: str,
    *, extension: str, filter: str,
) -> tuple[Path, bool] | None:
    """Choose the ERP output automatically, with an explicit Save As fallback.

    Call inside ``api_context(client)`` so the document root is the signed-in workspace's.
    """
    result = resolve_destination(resolve, filename, extension)
    return choose_destination(parent, title, result, extension=extension, filter=filter)


def resolve_destination(
    resolve: Callable[[Path], Path], filename: str, extension: str,
) -> tuple[Path, str]:
    """Resolve the workspace path, leaving any Save As prompt to the GUI thread."""
    stem = filename.removesuffix(extension)
    safe_filename = sanitize_component(stem, limit=len(stem)) + extension
    try:
        root = current_document_root().resolve()
        folder = resolve(root).resolve()
        if not folder.is_relative_to(root):
            raise DocumentStoreError("The generated document folder is outside the ERP document folder.")
        target = folder / safe_filename
        if len(str(target)) > PATH_LIMIT:
            raise DocumentStoreError(
                "The generated document path exceeds the Windows path limit. Choose a shorter location."
            )
        return target, ""
    except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
        return _documents_folder() / safe_filename, str(error) or type(error).__name__


def choose_destination(
    parent: QWidget, title: str, result: tuple[Path, str], *, extension: str, filter: str,
) -> tuple[Path, bool] | None:
    target, error = result
    if not error:
        return target, True
    if not _ask(
        parent, title,
        f"The ERP document folder could not be used:\n{error}\n\n"
        "Choose another location instead? This will not create an ERP copy.",
    ):
        return None
    destination, _filter = QFileDialog.getSaveFileName(
        parent, title, str(target), filter,
        options=QFileDialog.Option.DontConfirmOverwrite,
    )
    if not destination:
        return None
    path = Path(destination)
    return (path if path.suffix else path.with_suffix(extension)), False


def confirm_generated_replacement(parent: QWidget, title: str, paths: Sequence[Path]) -> bool:
    existing = [path for path in paths if path.exists()]
    return not existing or _ask(
        parent, title, "Replace the existing generated document(s)?\n\n" + "\n".join(path.name for path in existing),
    )


def complete_generated_files(
    parent: QWidget, title: str, paths: Sequence[Path], *, downloads_subfolder: str,
    erp_message: str, details: str = "", open_output: bool = False,
) -> tuple[Path, ...] | None:
    """Verify convenience copies before reporting success; retain saved originals on failure."""
    if not paths:
        raise ValueError("At least one generated document is required.")
    try:
        folder = downloads_folder() / downloads_subfolder
        folder.mkdir(parents=True, exist_ok=True)
        copies = tuple(copy_into_folder(path, folder).path for path in paths)
    except (DocumentStoreError, OSError) as error:
        QMessageBox.critical(
            parent, f"{title} - Downloads Copy Failed",
            "The generated documents were saved to:\n" + "\n".join(str(path) for path in paths)
            + f"\n\nThe Downloads copy failed:\n{error}\n\n"
            "Saved originals remain available. Downloads may be incomplete or out of date.",
        )
        return None
    names = "\n".join(path.name for path in copies) if len(copies) > 1 else ""
    GeneratedFilesDialog(
        parent, title, copies[0] if len(copies) == 1 else folder, folder=folder,
        erp_message=erp_message, details="\n\n".join(text for text in (names, details) if text),
    ).show()
    if open_output:
        try:
            open_file(copies[0])
        except OSError as error:
            QMessageBox.critical(
                parent, title, f"The documents were saved, but the PDF could not be opened:\n{copies[0]}\n\n{error}",
            )
    return copies


class GeneratedFilesDialog(QDialog):
    """A keyboard-accessible link to the user's Downloads copy; modeless like the Tk window."""

    def __init__(
        self, parent: QWidget, title: str, download_path: Path, *, folder: Path, erp_message: str, details: str = "",
    ) -> None:
        super().__init__(parent)
        self.folder = folder
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        message = QLabel(erp_message)
        message.setWordWrap(True)
        layout.addWidget(message)
        layout.addSpacing(6)
        layout.addWidget(QLabel("Your copy (click to open its folder):"))
        self.link = QLabel(
            f'<a href="open" style="color: {colors_for(parent)["charge"]};">{escape(str(download_path))}</a>'
        )
        self.link.setWordWrap(True)
        self.link.setTextInteractionFlags(
            Qt.TextInteractionFlag.LinksAccessibleByMouse | Qt.TextInteractionFlag.LinksAccessibleByKeyboard
        )
        self.link.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.link.linkActivated.connect(lambda _href: self.open_folder())
        layout.addWidget(self.link)
        if details:
            extra = QLabel(details)
            extra.setWordWrap(True)
            layout.addSpacing(8)
            layout.addWidget(extra)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        layout.addSpacing(8)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignHCenter)
        self.setMinimumWidth(480)

    def open_folder(self) -> None:
        try:
            open_file(self.folder)
        except OSError as error:
            QMessageBox.critical(
                self, self.windowTitle(),
                f"The files were saved, but their folder could not be opened:\n{self.folder}\n\n{error}",
            )
