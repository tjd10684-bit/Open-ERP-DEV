"""The setup administrator's hand-off to the optional Linux updater. No shell access from the API."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import time
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator

from . import backup_status
from .compatibility import release_key

logger = logging.getLogger(__name__)
_JOB = "open-erp-update"
_STATUS = Path("/var/lib/open-erp-update/status.json")
_PAUSED = Path("/run/open-erp-update/paused")
Version = Annotated[str, Field(pattern=r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$")]
Commit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class ServerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    state: Literal["unconfigured", "idle", "checking", "current", "ready", "manual", "installing", "installed", "failed"]
    message: str = Field(min_length=1, max_length=500)
    installed: Version | None = None
    available: Version | None = None
    commit: Commit | None = None
    updated_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_offer(self) -> ServerUpdate:
        if self.state == "ready":
            current, target = release_key(self.installed), release_key(self.available)
            if not self.commit or not self.updated_at or not current or not target or target <= current:
                raise ValueError("The server update does not identify a newer verified release.")
        return self


class UpdateApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Version
    commit: Commit
    confirm_pause: StrictBool = False


def _pending(name: str) -> os.stat_result | None:
    try:
        return backup_status.request_file(name).lstat()
    except FileNotFoundError:
        return None


def ensure_login_open() -> None:
    """Called under the session-insertion lock. The root marker survives the API restart."""
    try:
        # A worker cannot accept a signal older than two minutes. A crashed or missing
        # worker must not lock everyone out indefinitely.
        preparing, pending = _pending("preparing-update"), _pending(_JOB)
        if ((preparing and time() - preparing.st_mtime <= 120)
                or (pending and pending.st_size and time() - pending.st_mtime <= 120) or _PAUSED.exists()):
            raise HTTPException(503, "Open ERP is updating. Sign in again after the server restarts.")
    except OSError as error:
        logger.exception("Could not check server update marker")
        raise HTTPException(503, "Could not check whether the server is updating.") from error


def _service_state() -> str | None:
    if backup_status.watcher_active(_JOB):
        service = backup_status.unit_properties(f"{_JOB}.service")
        if service.get("LoadState") == "loaded":
            return service.get("ActiveState")
    return None


def current() -> ServerUpdate:
    service = _service_state()
    if service is None:
        return ServerUpdate(state="unconfigured", message="Enable Server Updates on the Linux server first.")
    pending = _pending(_JOB)
    if pending:
        if service in ("inactive", "failed") and time() - pending.st_mtime > 120:
            return ServerUpdate(state="failed", message="Update request expired. Check the Linux update service.")
        if pending.st_size:
            return ServerUpdate(state="installing", message="The server update was requested.")
        return ServerUpdate(state="checking", message="Checking the published release on the server...")
    try:
        result = ServerUpdate.model_validate_json(_STATUS.read_bytes())
    except FileNotFoundError:
        result = ServerUpdate(state="idle", message="Check for a compatible Open ERP release.")
    if service == "failed" and result.state != "failed":
        return ServerUpdate(state="failed", message="Update service failed. Check the open-erp-update service log.")
    if result.state == "installing" and not _PAUSED.exists():
        return ServerUpdate(state="failed", message="Update interrupted. Check the open-erp-update service log.")
    if result.state == "ready" and result.updated_at is not None:
        if not timedelta() <= datetime.now(timezone.utc) - result.updated_at <= timedelta(minutes=30):
            return ServerUpdate(state="idle", installed=result.installed, message="Check again before installing.")
        jobs = backup_status.current()
        if jobs.local.state not in ("verified", "missed") or jobs.offsite.state in (
                "running", "retrying", "queued", "unavailable"):
            return ServerUpdate(state="manual", installed=result.installed, available=result.available,
                                updated_at=result.updated_at, message="A monitored paired backup must be available "
                                "and idle. Check Backup Status, then refresh.")
    return result


def check() -> None:
    service = _service_state()
    if service is None:
        raise HTTPException(409, "Enable Server Updates on the Linux server first.")
    if service not in ("inactive", "failed"):
        raise HTTPException(409, "The server update service is busy. Refresh Server Health.")
    try:
        backup_status.request_file(_JOB).touch(mode=0o600, exist_ok=False)
    except FileExistsError as error:
        raise HTTPException(409, "A server update request is already pending.") from error


@contextmanager
def prepare_install(approval: UpdateApproval) -> Iterator[None]:
    if not approval.confirm_pause:
        raise HTTPException(409, "Confirm the server interruption before installing.")
    offer = current()
    if offer.state == "manual":
        raise HTTPException(409, offer.message)
    if offer.state != "ready" or (offer.available, offer.commit) != (approval.version, approval.commit):
        raise HTTPException(409, "The reviewed release changed or expired. Check for updates again.")
    # Close admission before counting sessions. Only publish the complete signal after the
    # administrator check, audit and sign-out have committed. Never overwrite another request.
    staging = backup_status.request_file("preparing-update")
    staging.touch(mode=0o600, exist_ok=False)
    try:
        staging.write_text(f"{offer.available} {offer.commit}", encoding="ascii")
        yield
        try:
            os.link(staging, backup_status.request_file(_JOB))
        except OSError as error:
            logger.exception("Could not signal the server update service")
            raise HTTPException(503, "Update not queued. Sign in again and check Server Health.") from error
    finally:
        staging.unlink(missing_ok=True)
