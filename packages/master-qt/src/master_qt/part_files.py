"""Manufacturing drawings for Part Builder."""

from __future__ import annotations

from pathlib import PurePosixPath

from erp_api.client import ApiClient, ApiError, FileEntry
from qms_common.document_store import DRAWINGS_FOLDER
from qms_common.record_folders import PART_BUILD

from .document_panel import RECYCLED, DocumentSource

DRAWINGS = DocumentSource(
    title="Manufacturing Drawings", noun="drawing", add_label="Add Drawings...",
    save_first="Save the part build first.", record_type=PART_BUILD, subfolder=DRAWINGS_FOLDER,
    unsaved="Save the part build, then drop or add the clean manufacturing drawing(s).",
    empty="No manufacturing drawing on file - drop the clean drawing(s) here.",
    remove_question="Remove these drawings from this part revision?",
    remove_note=f"{RECYCLED} Original source files and Inspection Plan working copies are left untouched.",
)


def copy_drawings(client: ApiClient, build_id: str, drawings: list[FileEntry]) -> str:
    """The build is already saved. Report partial copies without losing the new build."""
    lines = []
    failed = False
    for drawing in drawings:
        try:
            saved = client.copy_part_drawing(build_id, drawing)
        except ApiError as error:
            lines.append(f"Not added: {drawing.name}: {error}")
            failed = True
        else:
            name = PurePosixPath(saved.path).name
            lines.append(f"Added: {name}" if saved.changed else f"Already there: {name}")
    return "\n".join(lines) if failed else ""
