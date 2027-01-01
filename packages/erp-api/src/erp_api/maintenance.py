"""Backup and update operations on the API host. Clients never supply filesystem paths."""

import logging
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Lock
from uuid import uuid4

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictBool

from qms_common import sync_guard
from qms_common.backup_policy import (
    BackupPolicy, backups_enabled, get_backup_policy, prune_mirrors, prune_snapshots, save_backup_policy,
)
from qms_common.database import DatabaseError, begin_write, create_recovery_snapshot, get_database_target, open_connection
from qms_common.database_targets import PostgreSQLTarget
from qms_common.postgresql_backup import PostgreSQLBackupError, create_postgresql_snapshot

from . import accounts, audit, auth, backup_status, server_updates
from .recovery import missing_known_module_exports, restore_database_from_exports

logger = logging.getLogger(__name__)
_SNAPSHOT_ID = r"[0-9]{8}-[0-9]{6}-[0-9]{6}"
_maintenance_lock = Lock()


class Retention(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    keep_all_hours: int
    keep_daily_days: int
    keep_weekly_weeks: int
    keep_monthly: bool

    @classmethod
    def from_policy(cls, policy: BackupPolicy):
        return cls(**{key: getattr(policy, key) for key in cls.model_fields})


class SnapshotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    automatic: bool


class RestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot_id: str


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination: backup_status.Destination
    expected_attempt: AwareDatetime | None
    confirm_pause: StrictBool = False


@contextmanager
def _maintenance(operation: str = "Backup"):
    # A cleanup must not prune exports in the middle of a restore.
    with _maintenance_lock:
        try:
            yield
        except PostgreSQLBackupError as error:
            logger.exception("PostgreSQL backup failed")
            raise HTTPException(503, "PostgreSQL backup failed. Check pg_dump and the host backup folder.") from error
        except (OSError, DatabaseError, sqlite3.Error, ValueError, subprocess.TimeoutExpired) as error:
            logger.exception("%s maintenance failed", operation)
            raise HTTPException(503, f"{operation} operation failed. Check the API host log for details.") from error


def _folder(database: Path | PostgreSQLTarget) -> Path:
    if isinstance(database, PostgreSQLTarget):
        raise HTTPException(409, "Manage PostgreSQL retention and restoration on the server.")
    folder = database.parent / f"{database.stem}_backups"
    if folder.resolve() != folder:
        raise HTTPException(409, "The backup folder must be beside the database.")
    return folder


def _is_snapshot(path: Path) -> bool:
    return bool(re.fullmatch(_SNAPSHOT_ID, path.name) and path.is_dir() and path.resolve() == path)


def register_server_jobs(router: APIRouter) -> None:
    @router.get("/v1/server-updates")
    def server_update() -> server_updates.ServerUpdate:
        with _maintenance("Server update"):
            return server_updates.current()

    @router.post("/v1/server-updates/check", status_code=202)
    def check_server_update() -> dict[str, str]:
        with _maintenance("Server update"):
            server_updates.check()
        return {"state": "checking"}

    @router.post("/v1/server-updates/install", status_code=202)
    def install_server_update(body: server_updates.UpdateApproval, request: Request) -> dict[str, str]:
        with _maintenance("Server update"), server_updates.prepare_install(body), auth.account_errors():
            accounts.approve_server_update(request.state.user_session.session_id, body.version)
        return {"state": "queued", "version": body.version}

    @router.get("/v1/backups/status")
    def status() -> backup_status.BackupStatus:
        with _maintenance():
            return backup_status.current()

    @router.post("/v1/backups/retry", status_code=202)
    def retry(body: RetryRequest, request: Request) -> dict[str, str]:
        if body.destination == "local" and not body.confirm_pause:
            raise HTTPException(409, "Confirm the interruption to all Open ERP users before retrying.")
        with _maintenance():
            job = backup_status.current().job(body.destination)
            if not job.can_retry or body.expected_attempt != job.last_attempt:
                raise HTTPException(409, "This backup cannot be retried now. Refresh Backup Status.")
            # Commit the authorized request before signalling systemd: the local job stops this API.
            record = audit.setup_before_commit(request, "setup.backup_retry.request", body.destination)
            if record is None:
                raise HTTPException(403, "An administrator session is required.")
            with open_connection() as connection:
                begin_write(connection)
                record(connection)
            try:
                backup_status.queue(body.destination)
            except FileExistsError as error:
                raise HTTPException(409, "A retry is already queued. Refresh Backup Status.") from error
        return {"destination": body.destination, "state": "queued"}


def register_backup_setup(app: FastAPI | APIRouter) -> None:
    @app.get("/v1/backups/policy")
    def policy() -> Retention | None:
        with _maintenance():
            target = get_database_target()
            if isinstance(target, PostgreSQLTarget):
                return None
            return Retention.from_policy(get_backup_policy(target, strict=True))

    @app.put("/v1/backups/policy")
    def save_policy(body: Retention, request: Request, cleanup: bool = False) -> dict:
        with _maintenance():
            target = get_database_target()
            folder = _folder(target)
            # Mirror destinations are configured on the host, not by a remote desktop.
            updated = replace(get_backup_policy(target, strict=True), **body.model_dump())
            saved = save_backup_policy(
                updated, target, before_commit=audit.setup_before_commit(
                    request, "setup.backup_policy.update", "backup_policy",
                ),
            )
            removed = 0
            if cleanup:
                removed = prune_snapshots(folder, saved)
                prune_mirrors(saved)
            return {"policy": Retention.from_policy(saved), "removed": removed}

    @app.post("/v1/backups/snapshots")
    def snapshot(body: SnapshotRequest, request: Request) -> dict:
        with _maintenance():
            target = get_database_target()
            publication = partial(audit.snapshot_publication, request, target)
            if isinstance(target, PostgreSQLTarget):
                # Scheduled PostgreSQL backups are managed by the server administrator.
                name = None if body.automatic else create_postgresql_snapshot(target, publication=publication).name
            else:
                if body.automatic:
                    sync_guard.stamp_if_changed()
                    if not backups_enabled(target):
                        return {"snapshot": None}
                _folder(target)
                name = create_recovery_snapshot(target, publication=publication).name
            return {"snapshot": name}


def register(app: FastAPI) -> None:
    register_backup_setup(app)

    @app.get("/v1/backups/snapshots")
    def snapshots() -> list[str]:
        with _maintenance():
            folder = _folder(get_database_target())
            if not folder.exists():
                return []
            return sorted((p.name for p in folder.iterdir() if _is_snapshot(p)), reverse=True)

    @app.post("/v1/backups/restore")
    def restore(body: RestoreRequest) -> dict:
        with _maintenance():
            target = get_database_target()
            folder = _folder(target)
            if not re.fullmatch(_SNAPSHOT_ID, body.snapshot_id):
                raise HTTPException(422, "Invalid snapshot identifier.")
            source = folder / body.snapshot_id
            if not _is_snapshot(source):
                raise HTTPException(404, "Recovery snapshot not found.")
            if any(item.resolve() != item for item in source.iterdir()):
                raise HTTPException(409, "Recovery snapshot contains linked files.")
            missing = missing_known_module_exports(source)
            destination = target.with_name(f"restored-{source.name}-{uuid4().hex}.sqlite3")
            restored = restore_database_from_exports(destination, source)
            return {"database": restored.name, "missing_exports": missing}
