"""Order folders: ``<customer>/ORDERS/<year>/PO x``; a Release lives under its Blanket."""

from __future__ import annotations

from datetime import date
from pathlib import Path, PurePosixPath

from customer_registry.folders import (
    customer_by_name,
    customer_folder_relative,
    ensure_customer_folder,
)
from qms_common.document_store import DocumentStoreError, list_documents, order_folder, release_folder
from qms_common.record_folders import (
    PURCHASE_ORDER,
    ensure_record_folder,
    locate_record_folder,
    relative_folder,
)

from .persistence import PurchaseOrderStore
from .po_model import PurchaseOrder


def _received(purchase_order: PurchaseOrder) -> str:
    return purchase_order.date_received.strip() or date.today().isoformat()


def _release_due(purchase_order: PurchaseOrder) -> str:
    dates = sorted(line.due_date.strip() for line in purchase_order.line_items if line.due_date.strip())
    if not dates:
        raise DocumentStoreError("Add a line with a due date before opening the Release folder.")
    return dates[0]


def _blanket(purchase_order: PurchaseOrder) -> PurchaseOrder | None:
    if purchase_order.order_type != "Release" or not purchase_order.blanket_order_id:
        return None
    return PurchaseOrderStore.load(purchase_order.blanket_order_id)


def _own_order_path(customer: PurePosixPath, purchase_order: PurchaseOrder) -> PurePosixPath:
    if not purchase_order.po_number.strip():
        raise DocumentStoreError("Enter a PO # before opening the order folder.")
    return order_folder(customer, _received(purchase_order), purchase_order.po_number)


def purchase_order_target(root: Path, purchase_order: PurchaseOrder) -> PurePosixPath:
    """Where this order's folder belongs; creates nothing."""
    blanket = _blanket(purchase_order)
    if blanket is not None:
        return release_folder(_current_or_target(root, blanket), _release_due(purchase_order), purchase_order.release_number)
    customer = customer_folder_relative(root, customer_by_name(purchase_order.customer))
    path = _own_order_path(customer, purchase_order)
    if purchase_order.order_type == "Release":
        return release_folder(path, _release_due(purchase_order), purchase_order.release_number)
    return path


def _current_or_target(root: Path, purchase_order: PurchaseOrder) -> PurePosixPath:
    existing = locate_record_folder(root, PURCHASE_ORDER, purchase_order.entity_id)
    if existing is not None:
        return relative_folder(root, existing)
    return purchase_order_target(root, purchase_order)


def ensure_purchase_order_folder(root: Path, purchase_order: PurchaseOrder) -> Path:
    if locate_record_folder(root, PURCHASE_ORDER, purchase_order.entity_id) is not None:
        return ensure_record_folder(root, PURCHASE_ORDER, purchase_order.entity_id, PurePosixPath())
    blanket = _blanket(purchase_order)
    if blanket is not None:
        parent = relative_folder(root, ensure_purchase_order_folder(root, blanket))
        default = release_folder(parent, _release_due(purchase_order), purchase_order.release_number)
    else:
        customer = relative_folder(
            root, ensure_customer_folder(root, customer_by_name(purchase_order.customer))
        )
        default = _own_order_path(customer, purchase_order)
        if purchase_order.order_type == "Release":
            default = release_folder(default, _release_due(purchase_order), purchase_order.release_number)
    return ensure_record_folder(root, PURCHASE_ORDER, purchase_order.entity_id, default)


def customer_documents(root: Path, purchase_order_id: str) -> list[Path] | None:
    """Files stored directly in the order's folder (not in Release or other subfolders), or
    None when its folder has not been created yet. Creates nothing."""
    folder = locate_record_folder(root, PURCHASE_ORDER, purchase_order_id) if purchase_order_id else None
    if folder is None:
        return None
    return list_documents(folder, recursive=False)


def ensure_purchase_order_folder_by_id(root: Path, purchase_order_id: str) -> Path:
    purchase_order = PurchaseOrderStore.load(purchase_order_id) if purchase_order_id else None
    if purchase_order is None:
        raise DocumentStoreError("This purchase order is not saved in the database.")
    return ensure_purchase_order_folder(root, purchase_order)
