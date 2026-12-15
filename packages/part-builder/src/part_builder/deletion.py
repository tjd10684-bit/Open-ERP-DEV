"""Conservative Part Build deletion checks and recovery snapshots."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from qms_common.database import (
    Connection, begin_write, create_recovery_snapshot, get_database_target, open_connection, table_columns,
    table_names,
)
from qms_common.database_targets import PostgreSQLTarget
from qms_common.document_cleanup import ensure_schema as ensure_cleanup_schema
from qms_common.document_store import (
    DocumentRootNotConfigured, DocumentStoreError, current_document_root, resolve_link,
)
from qms_common.postgresql_backup import PostgreSQLBackupError, create_postgresql_snapshot
from qms_common.record_folders import PART_BUILD, get_record_folder, ensure_schema as ensure_folder_schema

from .folder_cleanup import record_deleted_folder
from .part_model import PartBuild
from .persistence import PartBuildStore, ensure_schema
from .reference_checks import database_references, inspection_references


_REFERENCE_TABLES = {
    "quotes", "jobs", "job_travelers", "crystal_ball_parts", "material_plan_lines",
    "quote_line_items", "purchase_order_line_items", "purchase_orders", "invoice_line_items", "invoices",
}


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


def _build_in_transaction(connection: Connection, entity_id: str) -> PartBuild:
    build = PartBuildStore.load(entity_id, connection=connection, prepare=False)
    if build is None:
        raise ValueError("This part build no longer exists.")
    return build


def deletion_check(entity_id: str) -> tuple[list[str], str]:
    """Return blockers and the edit version the user must confirm."""
    with open_connection() as connection:
        ensure_schema(connection)
        ensure_folder_schema(connection)
        build = _build_in_transaction(connection, entity_id)
        blockers = database_references(connection, build)
        if not blockers:
            blockers = inspection_references(document_folder(build))
        return blockers, build.loaded_version or ""


def references(entity_id: str) -> list[str]:
    """Records that must be removed or changed first (empty = deletable)."""
    return deletion_check(entity_id)[0]


def _tables_to_lock(connection: Connection, tables: set[str]) -> list[str]:
    locked = set(tables & _REFERENCE_TABLES)
    for table in tables:
        columns = table_columns(connection, table)
        if "part_build_id" in columns or "assembly_pricing_json" in columns:
            locked.add(table)
    locked.update(("part_builds", "part_build_expenses"))
    return sorted(locked & tables)


def delete_unused(entity_id: str, expected_version: str | None = None) -> Path:
    """Back up and recheck under a write lock; never delete document files."""
    target = get_database_target()
    initial_build = PartBuildStore.load(entity_id)
    if initial_build is None:
        raise ValueError("This part build no longer exists.")
    if expected_version is not None and initial_build.loaded_version != expected_version:
        raise ValueError("This part changed on another computer. Reopen it and try again.")
    folder = document_folder(initial_build)
    root = current_document_root() if folder is not None else None
    with open_connection(target) as connection:
        ensure_schema(connection)
        ensure_folder_schema(connection)
        ensure_cleanup_schema(connection)
        connection.commit()
        if isinstance(target, PostgreSQLTarget):
            try:
                connection.execute("SET LOCAL lock_timeout = '5s'")
                begin_write(connection)
                tables = table_names(connection)
                locked = ", ".join(
                    '"' + table.replace('"', '""') + '"'
                    for table in _tables_to_lock(connection, tables)
                )
                if locked:
                    connection.execute(f"LOCK TABLE {locked} IN SHARE ROW EXCLUSIVE MODE")
            except sqlite3.Error as error:
                raise PostgreSQLBackupError(
                    f"Could not lock Part Build records for a recovery snapshot: {error}"
                ) from error
        else:
            begin_write(connection)

        build = _build_in_transaction(connection, entity_id)
        if expected_version is not None and build.loaded_version != expected_version:
            raise ValueError("This part changed on another computer. Reopen it and try again.")
        if expected_version is None and (
            initial_build.customer, initial_build.part_number, initial_build.revision
        ) != (build.customer, build.part_number, build.revision):
            raise ValueError("The part changed during deletion. Reopen it and try again.")
        used = database_references(connection, build) + inspection_references(folder)
        if used:
            raise ValueError("This part is used and cannot be deleted:\n\n" + "\n".join(used))
        snapshot = (
            create_postgresql_snapshot(target) if isinstance(target, PostgreSQLTarget)
            else create_recovery_snapshot(target)
        )
        if folder is not None and root is not None:
            record_deleted_folder(connection, root, folder, build)
        connection.execute("DELETE FROM part_builds WHERE id=?", (entity_id,))
        connection.execute(
            "DELETE FROM record_folders WHERE record_type=? AND record_id=?", (PART_BUILD, entity_id),
        )
    return snapshot
