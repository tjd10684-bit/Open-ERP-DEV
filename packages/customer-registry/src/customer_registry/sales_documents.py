"""Customer contact documents: ordinary Word files, separate from database records."""

from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from lxml.etree import XMLSyntaxError

from customer_registry.customer_model import Customer
from qms_common.document_store import (
    FOLDER_TAG_NAME,
    DocumentStoreError,
    FolderTag,
    ensure_folder,
    is_system_file,
    read_folder_tag,
    sanitize_component,
    write_folder_tag,
)

TEMPLATE_PATH = Path(__file__).resolve().parent / "assets" / "customer-contact-template.docx"
NOTES_NAME = "Customer Contact Notes.docx"
SALES_CUSTOMER = "sales_customer"
SALES_FOLDER = "Sales"


def sales_folder_tag(folder: Path) -> FolderTag | None:
    """An untagged folder is unrelated. A damaged or redirected tag needs attention."""
    marker = folder / FOLDER_TAG_NAME
    if folder.resolve() != folder.parent.resolve() / folder.name or marker.is_symlink():
        raise DocumentStoreError(f"Sales folder {folder.name} or its customer tag is redirected.")
    tag = read_folder_tag(folder)
    if tag is None and marker.exists():
        raise DocumentStoreError(f"The customer tag in Sales folder {folder.name} cannot be read.")
    return tag


def find_sales_folder(parent: Path, customer_id: str) -> Path | None:
    """Find the original tagged folder, even after a customer rename. Never adopt another folder by name."""
    root = parent / SALES_FOLDER
    if root.resolve() != parent.resolve() / SALES_FOLDER:
        raise DocumentStoreError("The Sales folder cannot be a redirected path.")
    if not root.exists():
        return None
    wanted = FolderTag(SALES_CUSTOMER, customer_id)
    matches = [folder for folder in root.iterdir() if folder.is_dir() and sales_folder_tag(folder) == wanted]
    if len(matches) > 1:
        raise DocumentStoreError(
            "More than one Sales folder is tagged for this customer. "
            "Resolve the duplicate folders before opening notes."
        )
    return matches[0] if matches else None


def ensure_sales_folder(
    parent: Path, customer: Customer, *, before_create: Callable[[Path], None] | None = None,
) -> Path:
    if not customer.entity_id or not customer.name.strip():
        raise DocumentStoreError("Select a saved customer with a name first.")
    existing = find_sales_folder(parent, customer.entity_id)
    if existing is not None:
        return existing
    root = parent / SALES_FOLDER
    name = sanitize_component(customer.name)
    taken = {child.name.casefold() for child in root.iterdir()} if root.exists() else set()
    for number in range(1, 1000):
        folder_name = name if number == 1 else f"{name} ({number})"
        folder = root / folder_name
        if folder_name.casefold() in taken or is_system_file(folder_name):
            continue
        if before_create is not None:
            before_create(folder)
        ensure_folder(parent, SALES_FOLDER)
        folder.mkdir()
        write_folder_tag(folder, SALES_CUSTOMER, customer.entity_id)
        return folder
    raise DocumentStoreError(f"Could not find a free Sales folder for {customer.name}.")


def contact_document(customer: Customer, *, template: Path = TEMPLATE_PATH) -> bytes:
    """Populate the bundled template only when creating a new document."""
    try:
        document = Document(str(template))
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
