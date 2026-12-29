"""Legacy desktop Sales files beside the SQLite database."""

from __future__ import annotations

from pathlib import Path

from customer_registry import sales_documents
from customer_registry.customer_model import Customer
from customer_registry.sales_documents import NOTES_NAME, TEMPLATE_PATH
from qms_common.document_store import DocumentStoreError


def customer_notes_path(database_path: Path, customer: Customer) -> Path:
    if not database_path.is_file():
        raise DocumentStoreError(f"The selected database is unavailable: {database_path}")
    return sales_documents.ensure_sales_folder(database_path.parent, customer) / NOTES_NAME


def contact_document(customer: Customer) -> bytes:
    return sales_documents.contact_document(customer, template=TEMPLATE_PATH)


def save_new_document(destination: Path, content: bytes) -> Path:
    """Exclusive creation: even an explicit Save As never replaces existing notes."""
    if destination.suffix.lower() != ".docx":
        raise DocumentStoreError("Choose a Word document filename ending in .docx.")
    stream = destination.open("xb")
    try:
        with stream:
            stream.write(content)
    except OSError:
        destination.unlink()
        raise
    return destination


def open_or_create_notes(path: Path, customer: Customer) -> Path:
    if path.exists():
        if not path.is_file():
            raise DocumentStoreError(f"The notes path is not a file: {path}")
        return path
    content = contact_document(customer)
    try:
        return save_new_document(path, content)
    except FileExistsError:
        if not path.is_file():
            raise DocumentStoreError(f"The notes path is not a file: {path}") from None
        return path


def save_notes_copy(source: Path, destination: Path, customer: Customer) -> Path:
    content = source.read_bytes() if source.exists() else contact_document(customer)
    return save_new_document(destination, content)
