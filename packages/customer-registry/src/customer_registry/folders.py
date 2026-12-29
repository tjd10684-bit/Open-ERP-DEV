"""Customer folders in the app-managed document folder (``100 CUSTOMERS/CODE - Name``)."""

from __future__ import annotations

from datetime import date
from pathlib import Path, PurePosixPath

from qms_common.document_records import customers
from qms_common.document_store import (
    DocumentStoreError,
    current_document_root,
    customer_folder,
    ensure_folder,
    invoices_folder,
    quotes_folder,
    resolve_link,
)
from qms_common.documents import folder_entries
from qms_common.record_folders import (
    CUSTOMER,
    ensure_record_folder,
    get_record_folder,
    locate_record_folder,
    relative_folder,
)

from .customer_model import Customer


def default_customer_folder(customer: Customer) -> PurePosixPath:
    if not customer.customer_code.strip():
        raise DocumentStoreError(
            f"Give {customer.name or 'this contact'} a Contact Code in Contact Registry "
            "before creating its folders."
        )
    return customer_folder(customer.customer_code, customer.name)


def customer_document_count(customer_id: str) -> int | None:
    """Loose files directly in the customer's existing folder, or None before it exists.

    Read-only: unlike ``ensure_customer_folder`` this never creates or searches for a folder.
    Part, quote and invoice files live in subfolders and are not counted.
    """
    link = get_record_folder(CUSTOMER, customer_id)
    if not link:
        return None
    folder = resolve_link(link, current_document_root())
    if not folder.is_dir():
        return None
    return sum(1 for entry in folder_entries(folder) if not entry.is_folder)


def customer_by_name(name: str) -> Customer:
    """The registered customer behind a module's free-text customer field."""
    if not name.strip():
        raise DocumentStoreError("Choose a customer before opening folders.")
    customer = customers().find_by_name(name)
    if customer is None:
        raise DocumentStoreError(
            f"'{name.strip()}' is not in Contact Registry. Add it there, with a Contact Code, "
            "before creating its folders."
        )
    return customer


def ensure_customer_folder(root: Path, customer: Customer) -> Path:
    return ensure_record_folder(root, CUSTOMER, customer.entity_id, default_customer_folder(customer))


def ensure_customer_folder_by_id(root: Path, customer_id: str) -> Path:
    saved = customers().load(customer_id)
    if saved is None:
        raise DocumentStoreError("This contact is no longer in the database.")
    return ensure_customer_folder(root, saved)


def customer_folder_relative(root: Path, customer: Customer) -> PurePosixPath:
    """Where the customer's folder is now, or will be created; creates nothing."""
    existing = locate_record_folder(root, CUSTOMER, customer.entity_id)
    if existing is not None:
        return relative_folder(root, existing)
    return default_customer_folder(customer)


def ensure_quotes_folder(root: Path, customer_name: str, year: int | str | date) -> Path:
    """``<customer>/QUOTES/<year>``, creating the customer folder on first use."""
    folder = ensure_customer_folder(root, customer_by_name(customer_name))
    return ensure_folder(root, quotes_folder(relative_folder(root, folder), year))


def ensure_invoices_folder(root: Path, customer_name: str, year: int | str | date) -> Path:
    """``<customer>/INVOICES/<year>``, creating the customer folder on first use."""
    folder = ensure_customer_folder(root, customer_by_name(customer_name))
    return ensure_folder(root, invoices_folder(relative_folder(root, folder), year))
