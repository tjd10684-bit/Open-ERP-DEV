"""Invoice packets live under the customer's INVOICES/<year>/DOCUMENT PACKETS.

New packets have a folder per invoice and a numbered PDF for each subsequent save.
The original standard filename directly under DOCUMENT PACKETS remains discoverable.
"""

from os import stat_result
from pathlib import Path

from customer_registry.folders import customer_by_name, customer_folder_relative, ensure_invoices_folder
from qms_common.document_store import (
    DOCUMENT_PACKETS_FOLDER, ensure_folder, invoices_folder, list_documents, sanitize_component, to_absolute,
)

from .invoice_model import Invoice


def packet_filename(invoice: Invoice) -> str:
    return f"{sanitize_component(invoice.invoice_number)} DOCUMENTS.pdf"


def packet_folder_name(invoice: Invoice) -> str:
    # A deleted invoice's number can be issued again. Keep its versions with the original ID.
    return f"{sanitize_component(invoice.invoice_number)} - {sanitize_component(invoice.entity_id)}"


def ensure_packet_folder(root: Path, invoice: Invoice) -> Path:
    folder = ensure_invoices_folder(root, invoice.customer, invoice.date)
    relative = folder.relative_to(root) / DOCUMENT_PACKETS_FOLDER / packet_folder_name(invoice)
    return ensure_folder(root, relative.as_posix())


def _version_number(path: Path) -> int:
    # Break timestamp ties in save order: legacy, unnumbered, -02, -03, ...
    if path.parent.name == DOCUMENT_PACKETS_FOLDER:
        return 0
    suffix = path.stem.rpartition("-")[2]
    return int(suffix) if suffix.isdecimal() else 1


def saved_packets(root: Path, invoice: Invoice) -> list[tuple[Path, stat_result]]:
    """List this invoice's packets newest first, including years before a date correction."""
    customer = customer_folder_relative(root, customer_by_name(invoice.customer))
    invoices = invoices_folder(customer, invoice.date).parent
    base = to_absolute(root, invoices)
    if not base.is_dir():
        return []
    versions = []
    for year in base.iterdir():
        if len(year.name) != 4 or not year.name.isdigit() or not year.is_dir():
            continue
        packets = invoices / year.name / DOCUMENT_PACKETS_FOLDER
        legacy = to_absolute(root, packets / packet_filename(invoice))
        folder = to_absolute(root, packets / packet_folder_name(invoice))
        for path in [legacy, *list_documents(folder, recursive=False)]:
            if path.suffix.lower() == ".pdf" and not path.is_symlink() and path.is_file():
                versions.append((path, path.stat()))
    versions.sort(key=lambda item: (item[1].st_mtime_ns, _version_number(item[0])), reverse=True)
    return versions
