"""Customer contact documents: ordinary Word files, separate from database records."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from lxml.etree import XMLSyntaxError

from customer_registry.customer_model import Customer
from qms_common.document_store import (
    DocumentStoreError,
    FolderTag,
    ensure_folder,
    read_folder_tag,
    sanitize_component,
    write_folder_tag,
)

TEMPLATE_PATH = Path(__file__).resolve().parent / "assets" / "customer-contact-template.docx"
NOTES_NAME = "Customer Contact Notes.docx"
_RECORD_TYPE = "sales_customer"


def customer_notes_path(database_path: Path, customer: Customer) -> Path:
    """Find/create the customer's tagged folder beside the selected database.

    Tags keep renames and duplicate/sanitized customer names from opening another
    customer's notes. No absolute links or new database tables are needed.
    """
    if not database_path.is_file():
        raise DocumentStoreError(f"The selected database is unavailable: {database_path}")
    if not customer.entity_id or not customer.name.strip():
        raise DocumentStoreError("Select a saved customer with a name first.")
    root = ensure_folder(database_path.parent, "Sales")
    wanted = FolderTag(_RECORD_TYPE, customer.entity_id)
    matches = [
        folder for folder in root.iterdir()
        if folder.is_dir() and read_folder_tag(folder) == wanted
    ]
    if len(matches) > 1:
        raise DocumentStoreError(
            "More than one Sales folder is tagged for this customer. "
            "Resolve the duplicate folders before opening notes."
        )
    if matches:
        return matches[0] / NOTES_NAME
    name = sanitize_component(customer.name)
    for number in range(1, 1000):
        folder_name = name if number == 1 else f"{name} ({number})"
        folder = root / folder_name
        if folder.exists():
            # Never adopt somebody's existing, untagged documents.
            continue
        folder = ensure_folder(root, folder_name)
        write_folder_tag(folder, _RECORD_TYPE, customer.entity_id)
        return folder / NOTES_NAME
    raise DocumentStoreError(f"Could not find a free Sales folder for {customer.name}.")


def contact_document(customer: Customer) -> bytes:
    """Populate the bundled template only when creating a new document."""
    try:
        document = Document(str(TEMPLATE_PATH))
        replacements = {
            "{{CUSTOMER_NAME}}": customer.name,
            "{{CUSTOMER_REFERENCE}}": customer.customer_code,
            "{{CUSTOMER_ID}}": customer.entity_id,
        }
        for paragraph in document.paragraphs:
            for run in paragraph.runs:
                for token, value in replacements.items():
                    run.text = run.text.replace(token, value)
        contacts = document.tables[0]
        for contact in customer.contacts:
            if contact.inactive:
                continue
            cells = contacts.add_row().cells
            for cell, text in zip(cells, (
                contact.name, " / ".join(value for value in (contact.title, contact.role) if value),
                contact.email, contact.phone,
            )):
                cell.text = text
        if len(contacts.rows) == 1:
            contacts.add_row()
        output = BytesIO()
        document.save(output)
        return output.getvalue()
    except (PackageNotFoundError, BadZipFile, XMLSyntaxError, KeyError, IndexError) as error:
        raise DocumentStoreError(
            f"The customer contact template could not be read. Repair the Open ERP installation: {error}"
        ) from error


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
