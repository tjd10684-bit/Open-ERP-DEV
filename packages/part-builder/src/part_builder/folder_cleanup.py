"""Review-only discovery and explicitly confirmed cleanup of deleted part revision folders."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from uuid import uuid4

from qms_common import desktop_api
from qms_common.database import open_connection, begin_write, table_columns, table_exists, table_names
from qms_common.document_cleanup import ensure_schema
from qms_common.document_store import (
    CUSTOMERS_FOLDER, FOLDER_TAG_NAME, REVISION_SUBFOLDERS, ROOT_MARKER_NAME, DocumentStoreError, FolderTag,
    current_document_root, customer_folder, ensure_folder, file_sha256, is_system_file, part_folder,
    read_folder_tag, read_root_marker, resolve_link, revision_folder, sanitize_component, to_relative,
    write_folder_tag,
)
from qms_common.record_folders import (
    CUSTOMER, PART_BUILD, ensure_schema as ensure_folder_schema, rename_folder, set_record_folder,
)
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
    version: str = ""
    contents: tuple[str, ...] = ()
    size: int = 0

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


def _review(root: Path, candidate: CleanupCandidate) -> CleanupCandidate:
    """Bind the review to this revision and the whole tree, not just the displayed files."""
    folder = candidate.path
    digest = hashlib.sha256(json.dumps([
        candidate.root_id, folder.relative_to(root).as_posix(), candidate.part_id, candidate.deleted_at,
    ]).encode())
    contents: list[str] = []
    size = 0
    for directory, subfolders, files in os.walk(folder, onerror=_raise_walk_error):
        parent = Path(directory)
        subfolders.sort()
        for name in (*subfolders, *sorted(files)):
            path = parent / name
            _check_node(path)
            relative = path.relative_to(folder)
            info = path.stat()
            if stat.S_ISDIR(info.st_mode):
                version = "directory"
            elif stat.S_ISREG(info.st_mode):
                version = file_sha256(path)
                if not any(is_system_file(part) for part in relative.parts):
                    contents.append(relative.as_posix())
                    size += info.st_size
            else:
                raise DocumentStoreError(f"Cleanup cannot review this file:\n{path}")
            digest.update(json.dumps([relative.as_posix(), version]).encode())
    return replace(candidate, version=digest.hexdigest(), contents=tuple(sorted(contents, key=str.casefold)), size=size)


def _check_review(root: Path, candidate: CleanupCandidate) -> None:
    if not candidate.version or _review(root, candidate).version != candidate.version:
        raise DocumentStoreError("The folder changed since the scan. Refresh Folder Cleanup and review it again.")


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


def _cleanup_session(*, write: bool = False):
    return nullcontext() if desktop_api.current() is not None else cleanup_transaction(write=write)


@contextmanager
def cleanup_transaction(*, write: bool = False):
    with open_connection() as connection:
        ensure_schema(connection)
        ensure_folder_schema(connection)
        if write:
            connection.commit()
            begin_write(connection)
        yield connection


def cleanup_inventory(connection: sqlite3.Connection, root_id: str) -> dict:
    rows = connection.execute(
        "SELECT * FROM deleted_part_folders WHERE root_id=? AND cleaned_at=''", (root_id,),
    )
    return {
        "deleted": [dict(row) for row in rows],
        "live_ids": [row["id"] for row in connection.execute("SELECT id FROM part_builds")]
        if table_exists(connection, "part_builds") else [],
    }


def cleanup_protections(
    connection: sqlite3.Connection, root_id: str, part_id: str, part_number: str,
    revision: str, deleting: bool,
) -> dict:
    """Check database history; return links for resolution on the workstation."""
    tables = table_names(connection)
    if "part_builds" in tables and connection.execute(
        "SELECT 1 FROM part_builds WHERE id=?", (part_id,),
    ).fetchone():
        raise DocumentStoreError("This part exists again in the database; cleanup is blocked.")
    records = [dict(row) for row in connection.execute(
        "SELECT record_type, record_id, folder_path FROM record_folders"
    )]
    links = []
    # Also protect untagged/manual work and conventional folders not yet registered.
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
                    links.append((f"{table}.{column}", row["link"]))
    deleted = None
    if deleting:
        row = connection.execute(
            """SELECT * FROM deleted_part_folders
               WHERE root_id=? AND part_build_id=? AND cleaned_at=''""",
            (root_id, part_id),
        ).fetchone()
        if row is None:
            raise DocumentStoreError("Only recorded Open ERP part deletions can be cleaned up.")
        from .part_model import PartBuild

        original = PartBuild(
            entity_id=row["part_build_id"], customer=row["customer"],
            part_number=row["part_number"], revision=row["revision"],
        )
        if database_references(connection, original):
            raise DocumentStoreError("New database history refers to the deleted part; cleanup is blocked.")
        deleted = dict(row)
    return {"records": records, "links": links, "deleted": deleted}


def _check_candidate(
    connection: sqlite3.Connection | None, root: Path, candidate: CleanupCandidate, *, deleting: bool,
) -> None:
    if root_identity(root) != candidate.root_id:
        raise DocumentStoreError("This folder belongs to another document root.")
    folder = candidate.path
    _safe_folder(root, folder)
    for directory, _subfolders, _files in os.walk(folder, onerror=_raise_walk_error):
        tag = _tag(Path(directory))
        if tag is not None and not (
            Path(directory) == folder and tag.record_type == PART_BUILD and tag.record_id == candidate.part_id
        ):
            raise DocumentStoreError(f"Another tagged record is inside this folder:\n{directory}")
    request = {
        "root_id": candidate.root_id, "part_id": candidate.part_id, "part_number": folder.parent.name,
        "revision": folder.name.removeprefix(ORPHAN_PREFIX), "deleting": deleting,
    }
    if connection is None:
        protections = desktop_api.current()._request(
            "POST", "/v1/documents/cleanup/check", payload=request,
        )
        if protections.get("blocked"):
            raise DocumentStoreError(protections["blocked"])
    else:
        protections = cleanup_protections(connection, **request)
    for row in protections["records"]:
        linked = resolve_link(row["folder_path"], root).resolve()
        if row["record_type"] == PART_BUILD and row["record_id"] == candidate.part_id and linked == folder:
            continue
        if _is_within(linked, folder) or (row["record_type"] == PART_BUILD and _is_within(folder, linked)):
            raise DocumentStoreError(f"A record folder link protects this path:\n{linked}")
    for source, link in protections["links"]:
        if _is_within(resolve_link(link, root).resolve(), folder):
            raise DocumentStoreError(f"A document link in {source} protects this folder.")
    if deleting:
        row = protections["deleted"]
        if row is None or not candidate.eligible:
            raise DocumentStoreError("Only recorded Open ERP part deletions can be cleaned up.")
        if row["deleted_at"] != candidate.deleted_at or resolve_link(row["folder_path"], root) != candidate.path:
            raise DocumentStoreError("The recorded folder path changed. Refresh the cleanup list.")
        tag = _tag(candidate.path)
        if tag is None or tag.record_type != PART_BUILD or tag.record_id != candidate.part_id:
            raise DocumentStoreError("The deleted part's folder tag no longer matches.")
        if inspection_references(candidate.path):
            raise DocumentStoreError("Inspection workbooks now exist here; review this folder manually.")


def _inventory(connection: sqlite3.Connection | None, root_id: str) -> dict:
    if connection is None:
        return desktop_api.current()._get("/v1/documents/cleanup", {"root_id": root_id})
    return cleanup_inventory(connection, root_id)


def _orphan_part_id(root: Path, folder: Path, tag: FolderTag | None, live_ids: set[str]) -> str | None:
    """An orphan's ID, an empty ID for an untagged revision, or None outside the scan's scope."""
    if tag is not None:
        return tag.record_id if tag.record_type == PART_BUILD and tag.record_id not in live_ids else None
    parts = folder.relative_to(root).parts
    revision = folder.name.removeprefix(ORPHAN_PREFIX)
    if (len(parts) == 5 and parts[0] == CUSTOMERS_FOLDER and parts[2] == "PARTS"
            and (revision.startswith("REV ") or revision == "NO REV")):
        return ""
    return None


def scan(root: Path) -> list[CleanupCandidate]:
    """No renames or file deletion: discover known deletions and standard-layout orphans."""
    root = root.resolve()
    root_id = root_identity(root)
    candidates: dict[Path, CleanupCandidate] = {}
    with _cleanup_session() as connection:
        inventory = _inventory(connection, root_id)
        live_ids = set(inventory["live_ids"])
        for row in inventory["deleted"]:
            folder = resolve_link(row["folder_path"], root)
            if not folder.exists():
                continue
            candidate = CleanupCandidate(
                folder, root_id, row["part_build_id"], True,
                "Recorded Open ERP deletion", row["deleted_at"],
            )
            try:
                _check_candidate(connection, root, candidate, deleting=True)
                candidate = _review(root, candidate)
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
            part_id = _orphan_part_id(root, folder, tag, live_ids)
            if part_id is None:
                continue
            candidate = CleanupCandidate(folder, root_id, part_id, False, "No recorded deletion; manual review only")
            try:
                _check_candidate(connection, root, candidate, deleting=False)
            except DocumentStoreError:
                continue
            candidates[folder] = _review(root, candidate)
    return sorted(candidates.values(), key=lambda candidate: str(candidate.path).casefold())


def delete_folder(
    root: Path, candidate: CleanupCandidate, *, record: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    """Revalidate a specific confirmed target; never remove parent folders.

    ``record(connection)`` writes an audit entry in the same transaction, before anything is removed.
    """
    root = root.resolve()
    with _cleanup_session(write=True) as connection:
        _check_candidate(connection, root, candidate, deleting=True)
        if record is not None and connection is not None:
            record(connection)
        _check_review(root, candidate)
        shutil.rmtree(candidate.path)
        if connection is None:
            desktop_api.current()._put("/v1/documents/cleanup/deleted", {
                "root_id": candidate.root_id, "part_id": candidate.part_id, "deleted_at": candidate.deleted_at,
            })
        else:
            mark_cleaned(connection, candidate.root_id, candidate.part_id, candidate.deleted_at)


def mark_cleaned(connection: sqlite3.Connection, root_id: str, part_id: str, deleted_at: str) -> None:
    connection.execute(
        """UPDATE deleted_part_folders SET cleaned_at=?
           WHERE root_id=? AND part_build_id=? AND deleted_at=? AND cleaned_at=''""",
        (datetime.now(timezone.utc).isoformat(), root_id, part_id, deleted_at),
    )


def _check_orphan(connection: sqlite3.Connection | None, root: Path, candidate: CleanupCandidate) -> None:
    """The reviewed folder is still an orphan candidate: no live part, no recorded deletion."""
    _check_candidate(connection, root, candidate, deleting=False)
    inventory = _inventory(connection, candidate.root_id)
    part_id = _orphan_part_id(root, candidate.path, _tag(candidate.path), set(inventory["live_ids"]))
    if part_id != candidate.part_id or any(
        row["part_build_id"] == part_id or resolve_link(row["folder_path"], root) == candidate.path
        for row in inventory["deleted"]
    ):
        raise DocumentStoreError("This folder is not a current orphan candidate. Refresh Folder Cleanup.")


def rename_orphan(
    root: Path, candidate: CleanupCandidate, *, record: Callable[[sqlite3.Connection], None] | None = None,
) -> Path:
    """Prefix a reviewed orphan without overwriting or making it deletion-eligible; ``record`` as in
    ``delete_folder``."""
    if candidate.eligible or candidate.deleted_at:
        raise DocumentStoreError("Recorded deletions should be reviewed in the deletion list.")
    root = root.resolve()
    with _cleanup_session(write=True) as connection:
        _check_orphan(connection, root, candidate)
        if candidate.path.name.startswith(ORPHAN_PREFIX):
            _check_review(root, candidate)
            return candidate.path
        destination = candidate.path.with_name(ORPHAN_PREFIX + candidate.path.name)
        if os.path.lexists(destination):
            raise DocumentStoreError(f"Cannot rename: the destination already exists:\n{destination}")
        request = {
            "root_id": candidate.root_id, "part_id": candidate.part_id,
            "old_link": to_relative(root, candidate.path), "link": to_relative(root, destination),
        }
        if record is not None and connection is not None:
            record(connection)
        _check_review(root, candidate)
        candidate.path.rename(destination)
        if connection is None:
            desktop_api.current()._put("/v1/documents/cleanup/renamed", request)
        else:
            mark_renamed(connection, **request)
    return destination


def mark_renamed(connection: sqlite3.Connection, root_id: str, part_id: str, old_link: str, link: str) -> None:
    connection.execute(
        """UPDATE deleted_part_folders SET folder_path=?
           WHERE root_id=? AND folder_path=? AND cleaned_at=''""",
        (link, root_id, old_link),
    )
    connection.execute(
        """UPDATE record_folders SET folder_path=?
           WHERE record_type=? AND record_id=? AND folder_path=?""",
        (link, PART_BUILD, part_id, old_link),
    )


def _folder_customer(connection: sqlite3.Connection, root: Path, folder: Path) -> tuple[str, str]:
    """The ID and name of the Contact Registry entry whose folder this is."""
    customers = {
        row["id"]: row for row in connection.execute("SELECT id, name, customer_code FROM customers")
    } if table_exists(connection, "customers") else {}
    links = {
        row["record_id"]: resolve_link(row["folder_path"], root).resolve()
        for row in connection.execute(
            "SELECT record_id, folder_path FROM record_folders WHERE record_type=?", (CUSTOMER,),
        )
    }
    here = folder.resolve()
    tag = _tag(folder)
    if tag is not None:
        owners = [tag.record_id] if tag.record_type == CUSTOMER else []
    else:
        owners = [owner for owner, linked in links.items() if linked == here]
        if not owners:
            owners = [
                owner for owner, row in customers.items()
                if owner not in links and str(row["customer_code"] or "").strip()
                and customer_folder(row["customer_code"], row["name"]).name == folder.name
            ]
    if len(owners) != 1 or owners[0] not in customers:
        raise DocumentStoreError(
            f"No single Contact Registry entry owns the customer folder '{folder.name}'. "
            "Open that customer's folder from Contact Registry first, then try again."
        )
    owner = owners[0]
    if links.get(owner, here) != here:
        raise DocumentStoreError(
            f"{customers[owner]['name']}'s folder is now:\n{links[owner]}\n"
            "Move this part folder into it first, then try again."
        )
    return owner, str(customers[owner]["name"]).strip()


@contextmanager
def _rebuild_transaction():
    from .persistence import ensure_schema as ensure_part_schema

    # Keep filesystem undo actions armed until open_connection has committed the part, links and audit.
    with ExitStack() as undo:
        with open_connection() as connection:
            ensure_schema(connection)
            ensure_folder_schema(connection)
            ensure_part_schema(connection)
            connection.commit()
            begin_write(connection)
            yield connection, undo
        undo.pop_all()


def _remove_rebuild_tag(folder: Path, created: FolderTag) -> None:
    if _tag(folder) == created:
        (folder / FOLDER_TAG_NAME).unlink()


def rebuild_part(
    root: Path, candidate: CleanupCandidate, part_number: str, revision: str, *,
    record: Callable[[sqlite3.Connection], None] | None = None,
) -> tuple[str, Path]:
    """Save a blank part build for a reviewed orphan and link the folder to it; returns (part ID, folder).

    The part keeps a tagged folder's old ID; an untagged folder gets a new one. An ``ORPHANED - ``
    folder gets its old name back. The Part # and revision must name this folder, so the part's
    documents open here and not in a new ``REV x (2)``. ``record`` as in ``delete_folder``.
    """
    from .part_model import PartBuild
    from .persistence import PartBuildStore

    if candidate.eligible or candidate.deleted_at:
        raise DocumentStoreError("Recorded deletions should be reviewed in the deletion list.")
    if desktop_api.current() is not None:
        raise DocumentStoreError("Rebuild Part runs on the Open ERP host. Use Folder Cleanup in Open ERP.")
    root = root.resolve()
    with _rebuild_transaction() as (connection, undo):
        _check_orphan(connection, root, candidate)
        parts = candidate.path.relative_to(root).parts
        if len(parts) != 5 or parts[0] != CUSTOMERS_FOLDER or parts[2] != "PARTS":
            raise DocumentStoreError(
                f"Only folders laid out as {CUSTOMERS_FOLDER}/<customer>/PARTS/<part #>/<REV x> "
                "can be rebuilt as parts."
            )
        if not part_number.strip():
            raise DocumentStoreError("Enter the Part #.")
        customer_path = PurePosixPath(*parts[:2])
        expected = revision_folder(part_folder(customer_path, part_number), revision)
        if expected.parts != (*parts[:-1], parts[-1].removeprefix(ORPHAN_PREFIX)):
            raise DocumentStoreError(
                f"That Part # and revision belong in:\n{expected}\n"
                "Use the Part # and revision this folder was named from."
            )
        folder = root / expected
        if folder != candidate.path and os.path.lexists(folder):
            raise DocumentStoreError(f"Cannot rename: the destination already exists:\n{folder}")
        for name in REVISION_SUBFOLDERS:
            child = candidate.path / name
            if os.path.lexists(child) and not child.is_dir():
                raise DocumentStoreError(f"Rebuild needs a folder here, but a file already has that name:\n{child}")
        customer_folder_path = root / customer_path
        customer_id, customer = _folder_customer(connection, root, customer_folder_path)
        part_id = candidate.part_id or str(uuid4())
        try:
            PartBuildStore.save(
                PartBuild(entity_id=part_id, customer=customer, part_number=part_number, revision=revision),
                reject_duplicate_identity=True, connection=connection,
            )
        except ValueError as error:
            raise DocumentStoreError(str(error)) from error
        set_record_folder(CUSTOMER, customer_id, customer_path.as_posix(), connection=connection)
        set_record_folder(PART_BUILD, part_id, expected.as_posix(), connection=connection)
        if record is not None:
            record(connection)
        _check_review(root, candidate)
        if folder != candidate.path:
            rename_folder(candidate.path, folder)
            undo.callback(rename_folder, folder, candidate.path)
        for path, kind, key in ((folder, PART_BUILD, part_id), (customer_folder_path, CUSTOMER, customer_id)):
            previous = _tag(path)
            tag = write_folder_tag(path, kind, key)
            if previous is None:
                undo.callback(_remove_rebuild_tag, path, tag)
        for name in REVISION_SUBFOLDERS:
            if not (folder / name).is_dir():
                created = ensure_folder(root, expected / name)
                undo.callback(created.rmdir)
    return part_id, folder
