"""Record folders: one app-managed folder per customer, part revision, order, job or employee.

Folder links live in one shared ``record_folders`` table instead of a column on each module's
table, so a module that saves whole rows from a stale copy of a record can never clear a link.
Each folder is also tagged with a hidden ``.open-erp-id`` file, so a folder that was moved or
renamed in Explorer is found again and its link is repaired.

Links are root-relative (``100 CUSTOMERS/ACME - Acme Corp/...``) and resolve on every computer.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from . import desktop_api
from .database import Connection, open_connection, schema_setup
from .document_store import (
    DocumentStoreError,
    ensure_folder,
    find_tagged_folder,
    read_folder_tag,
    resolve_link,
    to_relative,
    write_folder_tag,
)

CUSTOMER = "customer"
PART_BUILD = "part_build"
PURCHASE_ORDER = "purchase_order"
JOB = "job"
EMPLOYEE = "employee"

_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS record_folders (
    record_type TEXT NOT NULL,
    record_id TEXT NOT NULL,
    folder_path TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (record_type, record_id)
)
"""


@schema_setup
def ensure_schema(connection: Connection) -> None:
    connection.execute(_TABLE_SQL)


def get_record_folder(
    record_type: str, record_id: str, *, connection: Connection | None = None
) -> str | None:
    """The stored root-relative folder link for a record, or None."""
    if connection is None:
        client = desktop_api.current()
        if client is not None:
            return client._get("/v1/documents/folder", {
                "record_type": record_type, "record_id": record_id,
            })["link"]
        with open_connection() as owned:
            return get_record_folder(record_type, record_id, connection=owned)
    ensure_schema(connection)
    row = connection.execute(
        "SELECT folder_path FROM record_folders WHERE record_type = ? AND record_id = ?",
        (record_type, record_id),
    ).fetchone()
    return row[0] if row is not None else None


def set_record_folder(
    record_type: str, record_id: str, link: str, *, connection: Connection | None = None
) -> None:
    if connection is None:
        client = desktop_api.current()
        if client is not None:
            client._put("/v1/documents/folder", {
                "record_type": record_type, "record_id": record_id, "link": link,
            })
            return
        with open_connection() as owned:
            set_record_folder(record_type, record_id, link, connection=owned)
        return
    ensure_schema(connection)
    connection.execute(
        """
        INSERT INTO record_folders (record_type, record_id, folder_path, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(record_type, record_id) DO UPDATE SET
            folder_path = excluded.folder_path, updated_at = excluded.updated_at
        """,
        (record_type, record_id, link, datetime.now(timezone.utc).isoformat()),
    )


def _link_for(root: Path, folder: Path) -> str:
    relative = to_relative(root, folder)
    if relative is None:
        raise DocumentStoreError(f"{folder} is outside the document folder {root}.")
    return relative


def locate_record_folder(root: str | Path, record_type: str, record_id: str) -> Path | None:
    """Find an existing record folder without creating anything.

    Uses the stored link first, then searches the root for the folder's tag (it may have been
    moved or renamed outside the app) and repairs the stored link when found.
    """
    base = Path(root)
    link = get_record_folder(record_type, record_id)
    if not link:
        # Never created: skip the (slow) whole-tree search.
        return None
    candidate = resolve_link(link, base)
    if candidate.is_dir():
        tag = read_folder_tag(candidate)
        if tag is None:
            write_folder_tag(candidate, record_type, record_id)
            return candidate
        if (tag.record_type, tag.record_id) == (record_type, record_id):
            return candidate
    found = find_tagged_folder(base, record_type, record_id)
    if found is not None:
        set_record_folder(record_type, record_id, _link_for(base, found))
    return found


def _numbered(relative: PurePosixPath) -> Iterable[PurePosixPath]:
    yield relative
    for number in range(2, 1000):
        yield relative.with_name(f"{relative.name} ({number})")


def ensure_record_folder(
    root: str | Path,
    record_type: str,
    record_id: str,
    default: str | PurePosixPath,
    *,
    subfolders: Iterable[str] = (),
) -> Path:
    """The record's folder, created at ``default`` (root-relative) on first use.

    An existing untagged folder at ``default`` is adopted; one tagged for another record is
    skipped in favour of ``default (2)``, ``default (3)``... Standard ``subfolders`` are created
    every time so missing ones are restored.
    """
    if not record_id:
        raise DocumentStoreError("Save the record before opening its folder.")
    base = Path(root)
    folder = locate_record_folder(base, record_type, record_id)
    if folder is None:
        for relative in _numbered(PurePosixPath(default)):
            candidate = ensure_folder(base, relative)
            tag = read_folder_tag(candidate)
            if tag is None:
                write_folder_tag(candidate, record_type, record_id)
                folder = candidate
                break
            if (tag.record_type, tag.record_id) == (record_type, record_id):
                folder = candidate
                break
        else:
            raise DocumentStoreError(f"Could not find a free folder name for {default}.")
        set_record_folder(record_type, record_id, _link_for(base, folder))
    for name in subfolders:
        ensure_folder(base, PurePosixPath(_link_for(base, folder)) / name)
    return folder


def relative_folder(root: str | Path, folder: str | Path) -> PurePosixPath:
    """Root-relative path of a folder inside the root, for building child folder paths."""
    return PurePosixPath(_link_for(Path(root), Path(folder)))


def planned_move(
    root: str | Path, record_type: str, record_id: str, target: str | PurePosixPath
) -> tuple[Path, Path] | None:
    """(current, new) when the record's existing folder is not at ``target``; else None.

    Returns None when the folder has not been created yet - it will simply be created at the
    new location on first use - or when another folder already holds the ``target`` name (for
    example a duplicate record's), because a move never overwrites; offering it would only fail.
    """
    base = Path(root)
    current = locate_record_folder(base, record_type, record_id)
    if current is None:
        return None
    destination = resolve_link(str(PurePosixPath(target)), base)
    if os.path.normcase(str(current)) == os.path.normcase(str(destination)) or destination.exists():
        return None
    return current, destination


RENAME_ATTEMPTS = 5
RENAME_RETRY_SECONDS = 0.2


def rename_folder(current: Path, destination: Path) -> None:
    """Rename, retrying briefly: antivirus, indexing or a sync client can hold a file open for a moment."""
    for attempt in range(1, RENAME_ATTEMPTS + 1):
        if os.path.lexists(destination) and current != destination:
            raise FileExistsError(f"A folder already exists at {destination}; nothing was moved.")
        try:
            current.rename(destination)
            return
        except PermissionError:
            if attempt == RENAME_ATTEMPTS:
                raise
            time.sleep(RENAME_RETRY_SECONDS)


def move_record_folder(
    root: str | Path, record_type: str, record_id: str, target: str | PurePosixPath
) -> Path:
    """Move/rename the record's folder to ``target`` and update every link below it.

    Never overwrites: fails if something already exists at the target.
    """
    base = Path(root)
    current = locate_record_folder(base, record_type, record_id)
    if current is None:
        raise DocumentStoreError("This record does not have a folder yet.")
    destination = ensure_folder(base, PurePosixPath(target).parent) / PurePosixPath(target).name
    if destination.exists() and os.path.normcase(str(destination)) != os.path.normcase(str(current)):
        raise DocumentStoreError(f"A folder already exists at {destination}; nothing was moved.")
    old_link = _link_for(base, current)
    try:
        rename_folder(current, destination)
    except OSError as error:
        raise DocumentStoreError(f"Could not move {current} to {destination}: {error}") from error
    new_link = _link_for(base, destination)
    client = desktop_api.current()
    if client is not None:
        client._put("/v1/documents/move", {
            "record_type": record_type, "record_id": record_id, "old_link": old_link, "link": new_link,
        })
    else:
        move_folder_links(record_type, record_id, old_link, new_link)
    return destination


def move_folder_links(
    record_type: str, record_id: str, old_link: str, new_link: str, *, connection: Connection | None = None,
) -> None:
    """Update the moved record and its descendants in one database transaction."""
    with open_connection() if connection is None else nullcontext(connection) as connection:
        ensure_schema(connection)
        set_record_folder(record_type, record_id, new_link, connection=connection)
        prefix = old_link + "/"
        rows = connection.execute(
            "SELECT record_type, record_id, folder_path FROM record_folders "
            "WHERE substr(folder_path, 1, ?) = ?",
            (len(prefix), prefix),
        ).fetchall()
        for row in rows:
            set_record_folder(
                row[0], row[1], new_link + "/" + row[2][len(prefix):], connection=connection
            )


__all__ = [
    "CUSTOMER",
    "JOB",
    "PART_BUILD",
    "PURCHASE_ORDER",
    "ensure_record_folder",
    "ensure_schema",
    "get_record_folder",
    "locate_record_folder",
    "move_folder_links",
    "move_record_folder",
    "planned_move",
    "relative_folder",
    "rename_folder",
    "set_record_folder",
]
