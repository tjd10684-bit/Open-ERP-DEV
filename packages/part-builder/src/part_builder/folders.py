"""Part revision folders: ``<customer>/PARTS/<part #>/REV x`` with the standard subfolders."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from customer_registry.folders import (
    customer_by_name,
    customer_folder_relative,
    ensure_customer_folder,
)
from qms_common.document_records import builds
from qms_common.document_store import (
    DRAWINGS_FOLDER,
    REVISION_SUBFOLDERS,
    DocumentStoreError,
    ensure_folder,
    list_documents,
    part_folder,
    revision_folder,
)
from qms_common.record_folders import (
    PART_BUILD,
    ensure_record_folder,
    locate_record_folder,
    relative_folder,
)

from .part_model import PartBuild


def _revision_path(customer: PurePosixPath, part_number: str, revision: str) -> PurePosixPath:
    if not part_number.strip():
        raise DocumentStoreError("Enter a Part # before opening the part folder.")
    return revision_folder(part_folder(customer, part_number), revision)


def part_build_target(root: Path, part_build: PartBuild) -> PurePosixPath:
    """Where this part revision's folder belongs; creates nothing."""
    customer = customer_by_name(part_build.customer)
    return _revision_path(
        customer_folder_relative(root, customer), part_build.part_number, part_build.revision
    )


def ensure_part_build_folder(root: Path, part_build: PartBuild) -> Path:
    if locate_record_folder(root, PART_BUILD, part_build.entity_id) is None:
        customer = ensure_customer_folder(root, customer_by_name(part_build.customer))
        default = _revision_path(
            relative_folder(root, customer), part_build.part_number, part_build.revision
        )
    else:
        default = PurePosixPath()
    return ensure_record_folder(
        root, PART_BUILD, part_build.entity_id, default, subfolders=REVISION_SUBFOLDERS
    )


def ensure_revision_folder(root: Path, customer_name: str, part_number: str, revision: str) -> Path:
    """A part revision folder for work with no saved part build behind it."""
    customer = ensure_customer_folder(root, customer_by_name(customer_name))
    relative = _revision_path(relative_folder(root, customer), part_number, revision)
    for name in REVISION_SUBFOLDERS:
        ensure_folder(root, relative / name)
    return ensure_folder(root, relative)

def ensure_part_build_folder_by_id(root: Path, part_build_id: str) -> Path:
    part_build = builds().load(part_build_id) if part_build_id else None
    if part_build is None:
        raise DocumentStoreError("This part build is not saved in the database.")
    return ensure_part_build_folder(root, part_build)


def customer_drawings(root: Path, part_build_id: str) -> list[Path] | None:
    """Files in the part build's DRAWINGS folder, or None when its folder has not been
    created yet. Creates nothing."""
    folder = locate_record_folder(root, PART_BUILD, part_build_id) if part_build_id else None
    if folder is None:
        return None
    drawings = folder / DRAWINGS_FOLDER
    return list_documents(drawings) if drawings.is_dir() else []
