"""Read the paired jobs' completion records. Only systemd runs the backup commands."""

import logging
import os
import stat
import subprocess
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictBool

from qms_common.database import WORKSPACE_ID_KEY, DatabaseError, get_database_target, open_connection
from qms_common.database_targets import PostgreSQLTarget

logger = logging.getLogger(__name__)

Destination = Literal["local", "offsite"]
JobState = Literal["disabled", "verified", "failed", "missed", "running", "queued", "retrying", "unavailable"]
_JOBS = {"local": "open-erp-backup", "offsite": "open-erp-offsite"}
_RECORDS = Path("/var/lib/open-erp-backup-status")
_REQUESTS = Path("/run/open-erp-retry")


class BackupJob(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    state: JobState
    last_attempt: AwareDatetime | None = None
    last_verified: AwareDatetime | None = None
    can_retry: StrictBool = False

    @property
    def needs_attention(self) -> bool:
        return self.state in ("failed", "missed", "retrying", "unavailable")


class BackupStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    local: BackupJob
    offsite: BackupJob

    @property
    def needs_attention(self) -> bool:
        return self.local.needs_attention or self.offsite.needs_attention

    def job(self, destination: Destination) -> BackupJob:
        return self.local if destination == "local" else self.offsite


def unit_properties(name: str) -> dict[str, str]:
    # Ask for only public unit properties, never the environment, command line or journal.
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", "--property=LoadState,ActiveState,SubState,Job,DropInPaths,Unit", name],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2,
    )
    properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if result.returncode and properties.get("LoadState") != "not-found":
        raise OSError(f"Could not read {name}.")
    return properties


def request_file(name: str) -> Path:
    return _REQUESTS / name


def watcher_active(name: str) -> bool:
    if not _REQUESTS.is_dir():
        return False
    watcher = unit_properties(f"open-erp-retry@{name.removeprefix('open-erp-')}.path")
    return (watcher.get("LoadState") == "loaded" and watcher.get("ActiveState") == "active"
            and watcher.get("Unit") == f"{name}.service")


def _stamp(path: Path) -> datetime | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_mtime > datetime.now().timestamp() + 1:
        raise OSError("Invalid backup status file or timestamp.")
    return datetime.fromtimestamp(info.st_mtime).astimezone()


def _job(workspace: str, destination: Destination, due: datetime) -> BackupJob:
    name = _JOBS[destination]
    unit = f"{name}.service"
    try:
        service = unit_properties(unit)
        folder = f"/etc/systemd/system/{unit}.d"
        installed = service.get("DropInPaths", "").split()
        if (service.get("LoadState") != "loaded" or f"{folder}/backup-status.conf" not in installed
                or (destination == "local" and f"{folder}/workspace-backup.conf" not in installed)):
            raise OSError(f"Missing monitored service or drop-in for {unit}.")
        attempt = _stamp(_RECORDS / f"{workspace}.{name}.attempt")
        verified = _stamp(_RECORDS / f"{workspace}.{name}.verified")
        active = service.get("ActiveState")
        signal = None
        state: JobState
        if service.get("SubState") == "auto-restart":
            state = "retrying"
        elif active in ("activating", "active", "deactivating", "reloading"):
            state = "running"
        elif active not in ("failed", "inactive"):
            raise OSError(f"Unknown state for {unit}.")
        elif service.get("Job") not in (None, "", "0"):
            state = "queued"
        elif (signal := _stamp(request_file(name))) is not None:
            state = "queued"
        elif active == "failed" or (attempt is not None and (verified is None or attempt > verified)):
            state = "failed"
        elif attempt is None or attempt < due:
            state = "missed"
        else:
            state = "verified"
        allowed = False
        if state in ("failed", "missed") or signal is not None:
            watching = watcher_active(name)
            # A path signal should promptly turn into a systemd job, even if the job then waits.
            if signal is not None and (not watching or datetime.now().astimezone() - signal > timedelta(minutes=2)):
                state = "unavailable"
            allowed = watching and state in ("failed", "missed")
        return BackupJob(state=state, last_attempt=attempt, last_verified=verified, can_retry=allowed)
    except (OSError, OverflowError, ValueError, subprocess.TimeoutExpired):
        logger.exception("Cannot read backup status for %s", unit)
        return BackupJob(state="unavailable")


def current() -> BackupStatus:
    disabled = BackupJob(state="disabled")
    workspace = os.environ.get("OPEN_ERP_MONITOR_WORKSPACE")
    offsite = os.environ.get("OPEN_ERP_MONITOR_OFFSITE", "0")
    if workspace is None and offsite == "0":
        return BackupStatus(local=disabled, offsite=disabled)
    target = get_database_target()
    if (not workspace or str(UUID(workspace)) != workspace or offsite not in ("0", "1")
            or not isinstance(target, PostgreSQLTarget) or target.id != os.environ.get("OPEN_ERP_BACKUP_CONNECTION")):
        raise DatabaseError("Check the server's backup monitoring configuration and selected database.")
    with open_connection() as connection:
        row = connection.execute("SELECT value FROM suite_metadata WHERE key = ?", (WORKSPACE_ID_KEY,)).fetchone()
    if not row or row[0] != workspace:
        raise DatabaseError("Backup monitoring belongs to a different workspace.")

    # The kit's 02:30 server-local timer has two hours' grace. Use the server's calendar
    # (including the offset on the due date), not the desktop clock or a rolling 24 hours.
    now = datetime.now()
    day = now.date() if now.time() >= time(4, 30) else now.date() - timedelta(days=1)
    due = datetime.combine(day, time(2, 30)).astimezone()
    local = _job(workspace, "local", due)
    # A copy started before the latest local verification cannot cover that recovery point.
    # Keep today's grace period when the local job finished before 04:30.
    if local.last_verified and local.last_verified.date() == day:
        due = max(due, local.last_verified)
    remote = _job(workspace, "offsite", due) if offsite == "1" else disabled
    if any(job.state in ("queued", "running", "retrying", "unavailable") for job in (local, remote)):
        local = local.model_copy(update={"can_retry": False})
        remote = remote.model_copy(update={"can_retry": False})
    return BackupStatus(local=local, offsite=remote)


def queue(destination: Destination) -> None:
    # A private, empty, exclusive signal. No client-supplied command, path or credentials.
    request_file(_JOBS[destination]).touch(mode=0o600, exist_ok=False)
