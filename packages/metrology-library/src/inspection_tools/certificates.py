"""Managed, portable PDF certificates for immutable calibration history."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterator
from uuid import UUID, uuid4

from qms_common.document_store import (
    DocumentStoreError,
    copy_into_folder,
    current_document_root,
    ensure_folder,
    to_absolute,
    to_relative,
)
from qms_common.database import begin_write
from qms_common.documents import open_file

from . import db
from .models import CalibrationEvent


CALIBRATION_CERTIFICATES_FOLDER = PurePosixPath("400 QUALITY", "CALIBRATION CERTIFICATES")


def _document_root() -> Path:
    target = db.get_database_path()
    return current_document_root(database_path=target if isinstance(target, Path) else None)


def validate_certificate_pdf(path: str | Path) -> Path:
    """Require a readable, nonempty, unencrypted PDF, not just a PDF extension."""
    source = Path(path).expanduser()
    if not source.is_file():
        raise DocumentStoreError(f"The certificate file does not exist: {source}")
    if source.suffix.lower() != ".pdf":
        raise DocumentStoreError("Calibration certificates must be PDF files.")
    try:
        import fitz

        with fitz.open(source) as document:
            if not document.is_pdf or document.needs_pass or document.page_count < 1:
                raise ValueError("The certificate must be a nonempty, unencrypted PDF.")
            for page in document:
                page.get_text()
    except ImportError as error:
        raise DocumentStoreError("PDF certificate validation requires PyMuPDF.") from error
    except Exception as error:
        raise DocumentStoreError(f"Unable to read PDF certificate {source}: {error}") from error
    return source


@contextmanager
def _managed_certificate(
    source: str | Path, root: Path, tool_id: UUID, event_id: UUID
) -> Iterator[str]:
    validate_certificate_pdf(source)
    folder = ensure_folder(root, CALIBRATION_CERTIFICATES_FOLDER / str(tool_id))
    result = copy_into_folder(source, folder, f"{event_id}-{uuid4().hex}.pdf")
    try:
        # Validate the published bytes too, in case the source changed during copying.
        validate_certificate_pdf(result.path)
        relative = to_relative(root, result.path)
        if relative is None:
            raise DocumentStoreError("The certificate copy is outside the document folder.")
        yield relative
    except BaseException:
        if not result.reused:
            result.path.unlink(missing_ok=True)
        raise


def record_calibration_event(
    tool_id: UUID, values: dict[str, object], certificate_source: str | Path | None = None
) -> CalibrationEvent:
    """Commit a calibration and optional PDF together; failures never save a partial event."""
    root = _document_root() if certificate_source else None
    # The connection exits (including commit) before the copy context, allowing cleanup
    # even when SQLite rejects the commit.
    with ExitStack() as copies:
        with db.open_connection() as connection:
            begin_write(connection)
            if db.get_tool(connection, tool_id) is None:
                raise db.DatabaseError("The inspection tool no longer exists.")
            event = db.add_calibration_event(connection, tool_id, values)
            if certificate_source:
                link = copies.enter_context(
                    _managed_certificate(certificate_source, root, tool_id, event.id)
                )
                event = db.set_calibration_certificate(connection, event.id, link)
        return event


def attach_calibration_certificate(event_id: UUID, source: str | Path) -> CalibrationEvent:
    """Attach a first PDF to an existing event; never replace prior evidence."""
    root = _document_root()
    with ExitStack() as copies:
        with db.open_connection() as connection:
            begin_write(connection)
            event = db.get_calibration_event(connection, event_id)
            if event is None:
                raise db.DatabaseError("The calibration event no longer exists.")
            if event.certificate_path:
                raise db.DatabaseError("This calibration event already has a certificate.")
            link = copies.enter_context(_managed_certificate(source, root, event.tool_id, event.id))
            event = db.set_calibration_certificate(connection, event.id, link)
        return event


def resolve_calibration_certificate(event: CalibrationEvent) -> Path:
    if not event.certificate_path:
        raise DocumentStoreError("This calibration event has no attached PDF certificate.")
    root = _document_root()
    path = to_absolute(root, event.certificate_path)
    return validate_certificate_pdf(path)


def open_calibration_certificate(event: CalibrationEvent) -> None:
    open_file(resolve_calibration_certificate(event))
