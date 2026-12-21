"""Manufacturing drawings, the part folder and folder moves for Part Builder."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from erp_api.client import ApiClient
from part_builder.folders import (
    customer_drawings, ensure_part_build_folder_by_id, part_build_target,
)
from part_builder.part_model import PartBuild
from qms_common.database import DatabaseError
from qms_common.document_store import (
    DRAWINGS_FOLDER, DocumentStoreError, current_document_root,
)
from qms_common.documents import add_documents, describe_added
from qms_common.record_folders import PART_BUILD, move_record_folder, planned_move

from .document_panel import DocumentList, DocumentSource, file_documents
from .requests import api_context

NO_ROOT = "Set up the document folder (Database > Document Folder...) to keep drawings."


def list_drawings(client: ApiClient, build_id: str) -> DocumentList:
    if not build_id:
        return DocumentList([], "Save the part build, then drop or add the clean manufacturing drawing(s).")
    try:
        with api_context(client):
            drawings = customer_drawings(current_document_root(), build_id)
    except (DocumentStoreError, DatabaseError, OSError):
        return DocumentList([], NO_ROOT)
    if drawings:
        return DocumentList(drawings, f"{len(drawings)} clean drawing(s) in {drawings[0].parent}")
    return DocumentList([], "No manufacturing drawing on file - drop the clean drawing(s) here.", True)


def drawings_folder(client: ApiClient, build_id: str) -> Path:
    with api_context(client):
        return ensure_part_build_folder_by_id(current_document_root(), build_id) / DRAWINGS_FOLDER


DRAWINGS = DocumentSource(
    title="Manufacturing Drawings", noun="drawing", add_label="Add Drawings...",
    save_first="Save the part build first.", listing=list_drawings, folder=drawings_folder,
    remove_question="Permanently delete these stored drawing copies from this part revision?",
    remove_note=(
        "This cannot be undone and affects the shared document folder on all computers. "
        "Original source files and Inspection Plan working copies are left untouched."
    ),
    misplaced="The selected drawing is no longer a file in this part's DRAWINGS folder.",
)


def add_drawings(client: ApiClient, build_id: str, files: list[Path]) -> str:
    """Copy files into the DRAWINGS folder; the text lists any that were not added, else is empty."""
    return file_documents(client, DRAWINGS, build_id, files)[1]


def part_folder(client: ApiClient, build_id: str) -> Path:
    with api_context(client):
        return ensure_part_build_folder_by_id(current_document_root(), build_id)


def drawings_to_copy(client: ApiClient, source_id: str, candidate: PartBuild) -> list[Path]:
    """The original build's drawings, checked before saving so Save As never half-copies."""
    with api_context(client):
        root = current_document_root()
        drawings = customer_drawings(root, source_id) or []
        if not drawings:
            raise ValueError(
                "No manufacturing drawings are on file for the original build. "
                "Uncheck Copy manufacturing drawings to save without them."
            )
        part_build_target(root, candidate)
    return drawings


def copy_drawings(client: ApiClient, build_id: str, drawings: list[Path]) -> str:
    """Copy into the new build's folder; any failure is returned as text, never raised."""
    try:
        folder = part_folder(client, build_id)
        results = add_documents(folder, drawings, folder / DRAWINGS_FOLDER)
        if any(item.error for item in results):
            raise DocumentStoreError(describe_added(results, folder))
    except (RuntimeError, OSError, ValueError) as error:
        return str(error)
    return ""


def planned_folder_move(client: ApiClient, build: PartBuild) -> tuple[Path, PurePosixPath] | None:
    """Where the saved part's folder would move to, or None when there is nothing to offer."""
    try:
        with api_context(client):
            root = current_document_root()
            return planned_move(root, PART_BUILD, build.entity_id, part_build_target(root, build))
    except (DocumentStoreError, DatabaseError, ValueError, OSError):
        return None


def move_part_folder(client: ApiClient, build: PartBuild) -> Path:
    with api_context(client):
        root = current_document_root()
        return move_record_folder(root, PART_BUILD, build.entity_id, part_build_target(root, build))
