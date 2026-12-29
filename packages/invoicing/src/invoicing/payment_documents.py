"""Filing customer payment documents."""

from pathlib import Path

from qms_common.document_store import (
    copy_into_folder, current_document_root, ensure_folder, make_link, payments_folder, resolve_link, to_relative,
)


def check_payment_document(source: Path) -> None:
    if source.suffix.lower() not in {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}:
        raise ValueError("Select a PDF or image for the payment document.")


def file_payment_document(link: str, paid_date: str, invoice_number: str) -> str:
    """Copy outside documents without moving or overwriting the user's original."""
    link = link.strip()
    if not link:
        return ""
    root = current_document_root()
    source = resolve_link(link, root)
    if not source.is_file():
        raise ValueError(f"The payment document cannot be found:\n{source}")
    check_payment_document(source)
    if to_relative(root, source) is not None:
        return make_link(source, root)
    folder = ensure_folder(root, payments_folder(paid_date))
    name = f"{paid_date} - {invoice_number} - {source.name}"
    return make_link(copy_into_folder(source, folder, name).path, root)
