"""Folder Cleanup on the API host: review and clean up retained part revision folders.

The host scans its own document folder with ``part_builder.folder_cleanup``'s rules: only recorded
Open ERP part deletions may be deleted, and older orphan candidates may only be flagged with the
``ORPHANED - `` prefix or rebuilt as a blank part that takes the folder back. Every change rechecks
the folder and the database history first. Clients send the folder's relative path and reviewed
version and never touch the folders themselves.

The monthly reminder belongs to the document folder (its root marker), so it is checked and
acknowledged here too. On a server, only the Admin role may use these routes, and each deletion,
rename or rebuild is audited as the signed-in person in the same transaction; if the audit record
cannot be written, the folder is not changed. The desktop's local API answers the same routes for
its one person.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from part_builder import folder_cleanup as cleanup
from qms_common.document_cleanup import acknowledge_reminder, reminder_due

from . import accounts, audit, auth, files
from .server_routes import ADMIN

# How many of a folder's files a review lists; the count and size cover them all.
CONTENTS_SHOWN = 100


class CleanupFolderOut(BaseModel):
    path: str
    part_id: str
    eligible: bool
    status: str
    reason: str
    deleted_at: str
    version: str
    file_count: int
    size: int
    contents: list[str]


class CleanupFoldersOut(BaseModel):
    folders: list[CleanupFolderOut]


class CleanupSelectionIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    part_id: str = Field(default="", max_length=128)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class CleanupDeleteIn(CleanupSelectionIn):
    part_id: str = Field(min_length=1, max_length=128)
    deleted_at: str = Field(min_length=1, max_length=64)


class CleanupPathOut(BaseModel):
    path: str


class CleanupRebuildIn(CleanupSelectionIn):
    part_number: str = Field(min_length=1, max_length=128)
    revision: str = Field(default="", max_length=64)


class CleanupRebuildOut(CleanupPathOut):
    part_id: str


class ReminderOut(BaseModel):
    due: bool


def _folder_out(root: Path, candidate: cleanup.CleanupCandidate) -> CleanupFolderOut:
    return CleanupFolderOut(
        path=files._relative(root, candidate.path), part_id=candidate.part_id, eligible=candidate.eligible,
        status=candidate.status, reason=candidate.reason, deleted_at=candidate.deleted_at,
        version=candidate.version, file_count=len(candidate.contents), size=candidate.size,
        contents=list(candidate.contents[:CONTENTS_SHOWN]),
    )


def _folder(root: Path, path: str) -> Path:
    """The folder ``path`` names, refusing housekeeping names and links that lead somewhere else."""
    parts, folder = files._locate(root, path)
    if not parts or folder != root.joinpath(*files._parts(path)):
        raise files._invalid("Choose a folder listed by Folder Cleanup.")
    return folder


def register(app: FastAPI, *, server: bool) -> None:
    def admin(request: Request) -> accounts.AccessRole | None:
        if not server:
            return None
        role = auth.require_role(request)
        if not role.allows(ADMIN):
            raise HTTPException(403, files._detail(
                "forbidden", "Only a role with Users & Permissions can clean up document folders on this server.",
            ))
        return role

    def recorder(
        request: Request, role: accounts.AccessRole | None, action: str, path: str,
    ) -> Callable[[sqlite3.Connection], None] | None:
        return None if role is None else audit.business_before_commit(request, role, action, [path])

    @app.get("/v1/files/cleanup")
    def cleanup_folders(request: Request) -> CleanupFoldersOut:
        """Deleted-part folders and orphan candidates, with what each holds. Nothing is changed."""
        admin(request)
        with files._file_errors():
            root = files._root()
            return CleanupFoldersOut(folders=[_folder_out(root, candidate) for candidate in cleanup.scan(root)])

    @app.post("/v1/files/cleanup/delete")
    def delete_cleanup_folder(body: CleanupDeleteIn, request: Request) -> CleanupPathOut:
        """Permanently delete a recorded deleted part's folder, after checking it again."""
        role = admin(request)
        with files._file_errors():
            root = files._root()
            candidate = cleanup.CleanupCandidate(
                _folder(root, body.path), cleanup.root_identity(root), body.part_id, True, deleted_at=body.deleted_at,
                version=body.version,
            )
            cleanup.delete_folder(root, candidate, record=recorder(request, role, "file.cleanup.delete", body.path))
        return CleanupPathOut(path=body.path)

    @app.post("/v1/files/cleanup/rename")
    def flag_orphan_folder(body: CleanupSelectionIn, request: Request) -> CleanupPathOut:
        """Add the ``ORPHANED - `` prefix to an orphan candidate; its contents are kept."""
        role = admin(request)
        with files._file_errors():
            root = files._root()
            candidate = cleanup.CleanupCandidate(
                _folder(root, body.path), cleanup.root_identity(root), body.part_id, version=body.version,
            )
            renamed = cleanup.rename_orphan(
                root, candidate, record=recorder(request, role, "file.cleanup.rename", body.path),
            )
            return CleanupPathOut(path=files._relative(root, renamed))

    @app.post("/v1/files/cleanup/rebuild")
    def rebuild_orphan_part(body: CleanupRebuildIn, request: Request) -> CleanupRebuildOut:
        """Save a blank part build for an orphan and link the folder back to it, under its old name."""
        role = admin(request)
        with files._file_errors():
            root = files._root()
            candidate = cleanup.CleanupCandidate(
                _folder(root, body.path), cleanup.root_identity(root), body.part_id, version=body.version,
            )
            part_id, folder = cleanup.rebuild_part(
                root, candidate, body.part_number, body.revision,
                record=recorder(request, role, "file.cleanup.rebuild", body.path),
            )
            return CleanupRebuildOut(path=files._relative(root, folder), part_id=part_id)

    @app.get("/v1/files/cleanup/reminder")
    def cleanup_reminder(request: Request) -> ReminderOut:
        """Whether this month's Folder Cleanup review of the document folder is still due."""
        admin(request)
        with files._file_errors():
            return ReminderOut(due=reminder_due(cleanup.root_identity(files._root())))

    @app.put("/v1/files/cleanup/reminder", status_code=204)
    def acknowledge_cleanup_reminder(request: Request) -> None:
        """Count this month's review as done, such as when the person opens or dismisses it."""
        admin(request)
        with files._file_errors():
            acknowledge_reminder(cleanup.root_identity(files._root()))
