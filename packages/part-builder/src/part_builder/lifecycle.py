"""Part retirement, new-work warnings and conservative permanent-deletion checks."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from qms_common.database import create_recovery_snapshot, open_connection, begin_write
from qms_common.document_cleanup import ensure_schema as ensure_cleanup_schema
from qms_common.document_store import (
    DocumentRootNotConfigured, DocumentStoreError, current_document_root, resolve_link,
)
from qms_common.record_folders import PART_BUILD, get_record_folder, ensure_schema as ensure_folder_schema

from .part_model import PartBuild
from .persistence import PartBuildStore, ensure_schema
from .reference_checks import database_references as _database_references
from .reference_checks import inspection_references as _inspection_references


def confirm_part_use(parent: tk.Misc, build: PartBuild, store=PartBuildStore) -> bool:
    """Recheck status even if a part was staged before another user retired it."""
    current = store.load(build.entity_id)
    if current is None:
        raise ValueError("The selected part build no longer exists. Choose another part.")
    approvals = getattr(parent, "_obsolete_part_approvals", set())
    for current, _quantity in current.component_requirements(store.load):
        key = (current.entity_id, current.status_changed_at)
        if not current.is_obsolete or key in approvals:
            continue
        if not messagebox.askyesno(
            "Obsolete Part",
            f"{current.part_number} Rev {current.revision or '-'} is OBSOLETE.\n\n"
            f"{current.status_reason or 'No reason recorded.'}\n\n"
            "Use this obsolete part for new work anyway? It will remain obsolete.",
            parent=parent,
        ):
            return False
        approvals.add(key)
    parent._obsolete_part_approvals = approvals
    return True


def confirm_part_id(parent: tk.Misc, entity_id: str, store=PartBuildStore) -> bool:
    build = store.load(entity_id)
    if build is None:
        raise ValueError("The linked part build no longer exists. Choose another part.")
    return confirm_part_use(parent, build, store)


def confirm_part_identity(
    parent: tk.Misc, customer: str, part_number: str, revision: str, store=PartBuildStore,
) -> bool:
    identity = tuple(value.strip().casefold() for value in (customer, part_number, revision))
    for record in store.list_summaries():
        if (
            tuple(record[key].strip().casefold() for key in ("customer", "part_number", "revision")) == identity
            and record["status"] == "Obsolete"
            and not confirm_part_id(parent, record["id"], store)
        ):
            return False
    return True


def document_folder(build: PartBuild) -> Path | None:
    """Resolve the registered or conventional revision folder without creating it."""
    from .folders import part_build_target

    link = get_record_folder(PART_BUILD, build.entity_id)
    try:
        root = current_document_root()
    except DocumentRootNotConfigured:
        if link:
            raise DocumentStoreError("The part has a folder link, but the document root is not configured.")
        return None
    if not link and not build.customer.strip():
        return None
    folder = resolve_link(link, root) if link else root.joinpath(*part_build_target(root, build).parts)
    if link and not folder.is_dir():
        raise DocumentStoreError(
            f"Cannot verify inspection history because the linked part folder is unavailable:\n{folder}\n"
            "Restore the folder/link before deleting, or mark the part Obsolete instead."
        )
    if not link:
        try:
            folder.stat()
        except FileNotFoundError:
            return None
    return folder


def references(entity_id: str) -> list[str]:
    build = PartBuildStore.load(entity_id)
    if build is None:
        raise ValueError("This part build no longer exists.")
    with open_connection() as connection:
        result = _database_references(connection, build)
    if result:
        return result
    return _inspection_references(document_folder(build))


def delete_unused(entity_id: str) -> Path:
    """Back up and recheck under a write lock; never delete document files."""
    build = PartBuildStore.load(entity_id)
    if build is None:
        raise ValueError("This part build no longer exists.")
    folder = document_folder(build)
    root = current_document_root() if folder is not None else None
    with open_connection() as connection:
        ensure_schema(connection)
        ensure_folder_schema(connection)
        ensure_cleanup_schema(connection)
        connection.commit()
        begin_write(connection)
        row = connection.execute("SELECT * FROM part_builds WHERE id=?", (entity_id,)).fetchone()
        if row is None:
            raise ValueError("This part build no longer exists.")
        if (build.customer, build.part_number, build.revision) != (
            row["customer"], row["part_number"], row["revision"],
        ):
            raise ValueError("The part changed during deletion. Reopen it and try again.")
        used = _database_references(connection, build) + _inspection_references(folder)
        if used:
            raise ValueError("This part is used and cannot be deleted:\n\n" + "\n".join(used))
        snapshot = create_recovery_snapshot()
        if folder is not None and root is not None:
            from .folder_cleanup import record_deleted_folder

            record_deleted_folder(connection, root, folder, build)
        connection.execute("DELETE FROM part_builds WHERE id=?", (entity_id,))
        connection.execute(
            "DELETE FROM record_folders WHERE record_type=? AND record_id=?", (PART_BUILD, entity_id),
        )
    return snapshot
