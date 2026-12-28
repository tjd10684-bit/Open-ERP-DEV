"""Destination and confirmation helpers for generated convenience copies (Qt port of qms_common.generated_files).

``generate_documents`` is the API flow: the API makes and files the documents, and this PC keeps
copies. The older helpers below it make documents on this PC, for screens not moved to it yet.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from html import escape
from pathlib import Path, PurePosixPath
from typing import Any, Generic, TypeVar

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from erp_api.client import ApiClient, ApiError, DocumentExistsError, GeneratedFile, is_folder_problem
from qms_common.database import DatabaseError
from qms_common.document_store import (
    PATH_LIMIT, DocumentStoreError, copy_into_folder, current_document_root, sanitize_component,
)
from qms_common.documents import downloads_folder, open_file

from .widgets import colors_for

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
T = TypeVar("T")


def _ask(parent: QWidget, title: str, text: str) -> bool:
    return QMessageBox.question(parent, title, text, YES | NO, NO) == YES


def _documents_folder() -> Path:
    documents = Path.home() / "Documents"
    return documents if documents.is_dir() else Path.home()


@dataclass(frozen=True)
class Delivered(Generic[T]):
    """Generated documents: this PC's copies, where the ERP filed them (nothing when saved outside
    the ERP), and what ``after`` returned. ``download_error`` says why this PC has no copies."""

    local: tuple[Path, ...]
    filed: tuple[GeneratedFile, ...]
    extra: T
    temporary: Path | None = None
    download_error: str = ""

    @property
    def saved_to(self) -> tuple[str, ...]:
        return tuple(item.path for item in self.filed) if self.filed else tuple(str(path) for path in self.local)

    @property
    def location(self) -> str:
        return ("ERP copy saved: " if self.filed else "Saved outside ERP: ") + ", ".join(self.saved_to)


@dataclass(frozen=True)
class _Exists:
    paths: tuple[str, ...]


@dataclass(frozen=True)
class _FolderProblem:
    message: str


def generate_documents(
    page: QWidget, client: ApiClient, run: Callable[[Callable[[], Any], Callable[[Any], None]], None], *,
    title: str, replace_title: str, filename: str,
    file: Callable[[bool], Sequence[GeneratedFile]],
    outside: Callable[[Path], object] | None,
    after: Callable[[], T],
    finished: Callable[[Delivered[T]], None],
    failed: Callable[[Exception], None],
    cancelled: Callable[[], None],
    replace: bool = False,
) -> None:
    """Have the API make documents and file them in the ERP, then download this PC's copies.

    ``file(replace)`` asks the API to make and file them; ``run(action, done)`` runs ``action`` in
    the background and sends its failures to the screen. If they are already filed, the person is
    asked before replacing them. If the ERP folder cannot be used and ``outside`` is given, the
    person may choose a PDF on this PC instead, and ``outside(path)`` saves an unfiled copy there.
    ``after`` runs in the background once the documents are saved, such as recording a quote as
    sent. ``finished`` gets the result; the downloaded copies are removed once it returns, so it
    must copy any it keeps (``show_generated`` copies them to Downloads).
    """

    def make() -> Delivered[T] | _Exists | _FolderProblem:
        try:
            made = tuple(file(replace))
        except DocumentExistsError as error:
            return _Exists(error.paths)
        except ApiError as error:
            if outside is not None and is_folder_problem(error):
                return _FolderProblem(str(error))
            raise
        folder = Path(tempfile.mkdtemp(prefix="open-erp-generated-"))
        try:
            local: list[Path] = []
            problem = ""
            try:
                for index, item in enumerate(made):
                    target = folder / str(index) / PurePosixPath(item.path).name
                    target.parent.mkdir()
                    client.download_file(item.path, target)
                    local.append(target)
            except (ApiError, OSError) as error:
                problem = str(error) or type(error).__name__
            return Delivered(tuple(local), made, after(), folder, problem)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def save_outside(path: Path) -> Delivered[T]:
        outside(path)  # type: ignore[misc]
        return Delivered((path,), (), after())

    def done(result: Delivered[T] | _Exists | _FolderProblem) -> None:
        if isinstance(result, _Exists):
            names = "\n".join(PurePosixPath(path).name for path in result.paths)
            if _ask(page, replace_title, "Replace the existing generated document(s)?\n\n" + names):
                generate_documents(
                    page, client, run, title=title, replace_title=replace_title, filename=filename, file=file,
                    outside=outside, after=after, finished=finished, failed=failed, cancelled=cancelled,
                    replace=True,
                )
            else:
                cancelled()
            return
        if isinstance(result, _FolderProblem):
            path = _choose_outside(page, title, replace_title, result.message, filename)
            if isinstance(path, Exception):
                failed(path)
            elif path is None:
                cancelled()
            else:
                run(lambda: save_outside(path), done)
            return
        try:
            finished(result)
        finally:
            if result.temporary is not None:
                shutil.rmtree(result.temporary, ignore_errors=True)

    run(make, done)


def _choose_outside(
    page: QWidget, title: str, replace_title: str, message: str, filename: str,
) -> Path | Exception | None:
    """The PDF on this PC the person chooses when the ERP folder cannot be used; None if they stop."""
    if not _ask(
        page, title,
        f"The ERP document folder could not be used:\n{message}\n\n"
        "Choose another location instead? This will not create an ERP copy.",
    ):
        return None
    stem = filename.removesuffix(".pdf")
    destination, _filter = QFileDialog.getSaveFileName(
        page, title, str(_documents_folder() / f"{sanitize_component(stem, limit=len(stem))}.pdf"), "PDF (*.pdf)",
        options=QFileDialog.Option.DontConfirmOverwrite,
    )
    if not destination:
        return None
    path = Path(destination)
    path = path if path.suffix else path.with_suffix(".pdf")
    if path.suffix.lower() != ".pdf":
        return ValueError("Choose a PDF filename ending in .pdf.")
    if path.exists() and not _ask(page, replace_title, f"Replace the existing generated document(s)?\n\n{path.name}"):
        return None
    return path


def show_generated(
    parent: QWidget, title: str, delivered: Delivered[Any], *, downloads_subfolder: str, details: str = "",
    open_output: bool = False,
) -> bool:
    """Say where the documents were saved and give the person a Downloads copy; False if that copy failed."""
    if delivered.download_error:
        QMessageBox.critical(
            parent, f"{title} - Downloads Copy Failed",
            "The generated documents were saved to:\n" + "\n".join(delivered.saved_to)
            + f"\n\nThe Downloads copy failed:\n{delivered.download_error}\n\n"
            "Saved originals remain available. Downloads may be incomplete or out of date.",
        )
        return False
    return complete_generated_files(
        parent, title, delivered.local, downloads_subfolder=downloads_subfolder, erp_message=delivered.location,
        details=details, open_output=open_output, saved_to=delivered.saved_to,
    ) is not None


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
    erp_message: str, details: str = "", open_output: bool = False, saved_to: Sequence[str] | None = None,
) -> tuple[Path, ...] | None:
    """Verify convenience copies before reporting success; retain saved originals on failure.

    ``saved_to`` names where the originals are kept when ``paths`` are only temporary downloads.
    """
    if not paths:
        raise ValueError("At least one generated document is required.")
    try:
        folder = downloads_folder() / downloads_subfolder
        folder.mkdir(parents=True, exist_ok=True)
        copies = tuple(copy_into_folder(path, folder).path for path in paths)
    except (DocumentStoreError, OSError) as error:
        originals = saved_to if saved_to is not None else [str(path) for path in paths]
        QMessageBox.critical(
            parent, f"{title} - Downloads Copy Failed",
            "The generated documents were saved to:\n" + "\n".join(originals)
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
