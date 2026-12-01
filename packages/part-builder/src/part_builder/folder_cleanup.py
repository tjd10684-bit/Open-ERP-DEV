"""Review-only discovery and explicitly confirmed cleanup of deleted part revision folders."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from qms_common.database import open_connection, begin_write, table_columns, table_exists, table_names
from qms_common.document_cleanup import ensure_schema
from qms_common.document_store import (
    CUSTOMERS_FOLDER, FOLDER_TAG_NAME, ROOT_MARKER_NAME, DocumentStoreError, FolderTag,
    current_document_root, read_folder_tag, read_root_marker, resolve_link,
    sanitize_component, to_relative, write_folder_tag,
)
from qms_common.record_folders import PART_BUILD, ensure_schema as ensure_folder_schema
from .reference_checks import database_references, inspection_references

ORPHAN_PREFIX = "ORPHANED - "

if TYPE_CHECKING:
    from .part_model import PartBuild


@dataclass(frozen=True)
class CleanupCandidate:
    path: Path
    root_id: str
    part_id: str = ""
    eligible: bool = False
    reason: str = ""
    deleted_at: str = ""

    @property
    def status(self) -> str:
        if self.eligible:
            return "Deleted part"
        return "Blocked / review only" if self.deleted_at else "ORPHANED / review only"


def root_identity(root: Path) -> str:
    current = current_document_root().resolve()
    if root.resolve() != current:
        raise DocumentStoreError("The document root changed. Reopen Folder Cleanup.")
    marker = read_root_marker(current)
    if marker is None:
        raise DocumentStoreError("The document root marker is missing or invalid.")
    return marker.root_id


def _is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _check_node(path: Path) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise DocumentStoreError(f"Cleanup does not follow symbolic links or junctions:\n{path}")


def _safe_folder(root: Path, folder: Path) -> None:
    base = root.resolve()
    if not _is_within(folder.absolute(), base) or folder.absolute() == base:
        raise DocumentStoreError(f"Cleanup cannot operate outside or on the document root:\n{folder}")
    relative = folder.absolute().relative_to(base)
    # Only a revision-level folder (or a deeper, relocated record) is a cleanup target.
    if len(relative.parts) < 5 or ".." in relative.parts:
        raise DocumentStoreError(f"Cleanup cannot remove a customer, PARTS, or part parent folder:\n{folder}")
    cursor = base
    for component in relative.parts:
        cursor = cursor / component
        _check_node(cursor)
    if not folder.is_dir():
        raise DocumentStoreError(f"This folder is no longer available:\n{folder}")
    for directory, subfolders, files in os.walk(folder, onerror=_raise_walk_error):
        parent = Path(directory)
        if ROOT_MARKER_NAME in files:
            raise DocumentStoreError(f"A document root is nested here; cleanup is blocked:\n{parent}")
        for name in (*subfolders, *files):
            _check_node(parent / name)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _tag(folder: Path) -> FolderTag | None:
    tag = read_folder_tag(folder)
    if tag is None and (folder / FOLDER_TAG_NAME).exists():
        raise DocumentStoreError(f"The folder tag is unreadable or invalid:\n{folder}")
    return tag


def record_deleted_folder(
    connection: sqlite3.Connection, root: Path, folder: Path, build: PartBuild,
) -> None:
    """Called in the same transaction as part deletion; external folders are never queued."""
    link = to_relative(root, folder)
    if link is None:
        return
    marker = read_root_marker(root)
    if marker is None:
        raise DocumentStoreError("Cannot record cleanup provenance without a document root marker.")
    _safe_folder(root, folder)
    write_folder_tag(folder, PART_BUILD, build.entity_id)
    ensure_schema(connection)
    connection.execute(
        """INSERT INTO deleted_part_folders
           (root_id, part_build_id, folder_path, customer, part_number, revision, deleted_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(root_id, part_build_id) DO UPDATE SET
               folder_path=excluded.folder_path, customer=excluded.customer,
               part_number=excluded.part_number, revision=excluded.revision,
               deleted_at=excluded.deleted_at, cleaned_at=''""",
        (marker.root_id, build.entity_id, link, build.customer, build.part_number,
         build.revision, datetime.now(timezone.utc).isoformat()),
    )


def _protect(connection: sqlite3.Connection, root: Path, folder: Path, part_id: str) -> None:
    tables = table_names(connection)
    live_ids = {
        row["id"] for row in connection.execute("SELECT id FROM part_builds")
    } if "part_builds" in tables else set()
    if part_id in live_ids:
        raise DocumentStoreError("This part exists again in the database; cleanup is blocked.")
    for directory, _subfolders, _files in os.walk(folder, onerror=_raise_walk_error):
        tag = _tag(Path(directory))
        if tag is not None and not (
            Path(directory) == folder and tag.record_type == PART_BUILD
            and tag.record_id == part_id and part_id not in live_ids
        ):
            raise DocumentStoreError(f"Another tagged record is inside this folder:\n{directory}")
    if "record_folders" in tables:
        for row in connection.execute("SELECT * FROM record_folders"):
            linked = resolve_link(row["folder_path"], root).resolve()
            if (row["record_type"] == PART_BUILD and row["record_id"] == part_id
                    and part_id not in live_ids and linked == folder):
                continue
            if _is_within(linked, folder) or (
                row["record_type"] == PART_BUILD and _is_within(folder, linked)
            ):
                raise DocumentStoreError(f"A record folder link protects this path:\n{linked}")
    # Also protect untagged/manual work and conventional folders not yet registered.
    revision = folder.name.removeprefix(ORPHAN_PREFIX)
    part_number = folder.parent.name
    for table in tables - {"deleted_part_folders", "document_cleanup_reminders", "record_folders"}:
        quoted = '"' + table.replace('"', '""') + '"'
        columns = table_columns(connection, table)
        if part_id and "part_build_id" in columns and connection.execute(
            f"SELECT 1 FROM {quoted} WHERE part_build_id=? LIMIT 1", (part_id,),
        ).fetchone():
            raise DocumentStoreError(f"A part ID reference in {table} protects this folder.")
        if {"part_number", "revision"}.issubset(columns):
            for row in connection.execute(f"SELECT part_number, revision FROM {quoted}"):
                if not str(row["part_number"] or "").strip():
                    continue
                value = str(row["revision"] or "").strip()
                expected_revision = sanitize_component(f"REV {value}") if value else "NO REV"
                if (sanitize_component(row["part_number"]).casefold() == part_number.casefold()
                        and expected_revision.casefold() == revision.casefold()):
                    raise DocumentStoreError(f"Part/revision history in {table} protects this folder.")
        for column in columns:
            if not column.endswith(("_path", "_link")):
                continue
            column_sql = '"' + column.replace('"', '""') + '"'
            for row in connection.execute(f"SELECT {column_sql} AS link FROM {quoted}"):
                if row["link"]:
                    if str(row["link"]).lower().startswith(("http://", "https://", "mailto:")):
                        continue
                    linked = resolve_link(row["link"], root).resolve()
                    if _is_within(linked, folder):
                        raise DocumentStoreError(f"A document link in {table}.{column} protects this folder.")


def _check_candidate(
    connection: sqlite3.Connection, root: Path, candidate: CleanupCandidate, *, deleting: bool,
) -> None:
    if root_identity(root) != candidate.root_id:
        raise DocumentStoreError("This folder belongs to another document root.")
    _safe_folder(root, candidate.path)
    _protect(connection, root, candidate.path, candidate.part_id)
    if deleting:
        row = connection.execute(
            """SELECT * FROM deleted_part_folders
               WHERE root_id=? AND part_build_id=? AND cleaned_at=''""",
            (candidate.root_id, candidate.part_id),
        ).fetchone()
        if row is None or not candidate.eligible:
            raise DocumentStoreError("Only recorded Open ERP part deletions can be cleaned up.")
        if resolve_link(row["folder_path"], root) != candidate.path:
            raise DocumentStoreError("The recorded folder path changed. Refresh the cleanup list.")
        tag = _tag(candidate.path)
        if tag is None or tag.record_type != PART_BUILD or tag.record_id != candidate.part_id:
            raise DocumentStoreError("The deleted part's folder tag no longer matches.")
        from .part_model import PartBuild

        original = PartBuild(
            entity_id=row["part_build_id"], customer=row["customer"],
            part_number=row["part_number"], revision=row["revision"],
        )
        if database_references(connection, original):
            raise DocumentStoreError("New database history refers to the deleted part; cleanup is blocked.")
        if inspection_references(candidate.path):
            raise DocumentStoreError("Inspection workbooks now exist here; review this folder manually.")


def scan(root: Path) -> list[CleanupCandidate]:
    """No renames or file deletion: discover known deletions and standard-layout orphans."""
    root = root.resolve()
    root_id = root_identity(root)
    candidates: dict[Path, CleanupCandidate] = {}
    with open_connection() as connection:
        ensure_schema(connection)
        ensure_folder_schema(connection)
        rows = connection.execute(
            "SELECT * FROM deleted_part_folders WHERE root_id=? AND cleaned_at=''", (root_id,),
        ).fetchall()
        live_ids = {
            row["id"] for row in connection.execute("SELECT id FROM part_builds")
        } if table_exists(connection, "part_builds") else set()
        for row in rows:
            folder = resolve_link(row["folder_path"], root)
            if not folder.exists():
                continue
            candidate = CleanupCandidate(
                folder, root_id, row["part_build_id"], True,
                "Recorded Open ERP deletion", row["deleted_at"],
            )
            try:
                _check_candidate(connection, root, candidate, deleting=True)
            except (OSError, DocumentStoreError) as error:
                candidate = CleanupCandidate(folder, root_id, candidate.part_id, False, str(error), candidate.deleted_at)
            candidates[folder] = candidate
        for directory, subfolders, files in os.walk(root, onerror=_raise_walk_error):
            folder = Path(directory)
            for name in list(subfolders):
                child = folder / name
                try:
                    _check_node(child)
                except DocumentStoreError:
                    subfolders.remove(name)
            if folder in candidates:
                continue
            tag = _tag(folder) if FOLDER_TAG_NAME in files else None
            relative = folder.relative_to(root)
            # Standard layout is customer/PARTS/part/revision below 100 CUSTOMERS.
            standard_revision = (
                len(relative.parts) == 5 and relative.parts[0] == CUSTOMERS_FOLDER
                and relative.parts[2] == "PARTS"
                and (folder.name.removeprefix(ORPHAN_PREFIX).startswith("REV ")
                     or folder.name.removeprefix(ORPHAN_PREFIX) == "NO REV")
            )
            if tag is not None:
                if tag.record_type != PART_BUILD or tag.record_id in live_ids:
                    continue
                part_id = tag.record_id
            elif standard_revision:
                part_id = ""
            else:
                continue
            candidate = CleanupCandidate(folder, root_id, part_id, False, "No recorded deletion; manual review only")
            try:
                _check_candidate(connection, root, candidate, deleting=False)
            except DocumentStoreError:
                continue
            candidates[folder] = candidate
    return sorted(candidates.values(), key=lambda candidate: str(candidate.path).casefold())


def delete_folder(root: Path, candidate: CleanupCandidate) -> None:
    """Revalidate a specific confirmed target; never remove parent folders."""
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        begin_write(connection)
        _check_candidate(connection, root.resolve(), candidate, deleting=True)
        shutil.rmtree(candidate.path)
        connection.execute(
            "UPDATE deleted_part_folders SET cleaned_at=? WHERE root_id=? AND part_build_id=?",
            (datetime.now(timezone.utc).isoformat(), candidate.root_id, candidate.part_id),
        )


def rename_orphan(root: Path, candidate: CleanupCandidate) -> Path:
    """Prefix a reviewed orphan without overwriting or making it deletion-eligible."""
    if candidate.eligible:
        raise DocumentStoreError("Recorded deletions should be reviewed in the deletion list.")
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        begin_write(connection)
        _check_candidate(connection, root.resolve(), candidate, deleting=False)
        if candidate.path.name.startswith(ORPHAN_PREFIX):
            return candidate.path
        destination = candidate.path.with_name(ORPHAN_PREFIX + candidate.path.name)
        if os.path.lexists(destination):
            raise DocumentStoreError(f"Cannot rename: the destination already exists:\n{destination}")
        candidate.path.rename(destination)
        connection.execute(
            """UPDATE deleted_part_folders SET folder_path=?
               WHERE root_id=? AND folder_path=? AND cleaned_at=''""",
            (to_relative(root, destination), candidate.root_id, to_relative(root, candidate.path)),
        )
        connection.execute(
            """UPDATE record_folders SET folder_path=?
               WHERE record_type=? AND record_id=? AND folder_path=?""",
            (to_relative(root, destination), PART_BUILD, candidate.part_id, to_relative(root, candidate.path)),
        )
    return destination
