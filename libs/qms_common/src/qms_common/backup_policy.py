"""Configurable backup retention and 3-2-1 mirror copies for the SQLite database.

The policy lives in ``suite_metadata`` so it travels with the database to every PC. It is
read on every snapshot and written only from the master front end's Backup Settings dialog
(admin-only). All values have safe defaults so an untouched database behaves sensibly.

3-2-1 for a single-user SQLite app means three copies the app can actually reach:
  1. local  - ``<database>_backups`` beside the database (always on, not configurable);
  2. second - a folder on a *different* drive letter/share than the database;
  3. offsite - a folder not on this computer's local drives (network share or cloud sync).
Copies 2 and 3 are optional; an empty path disables that tier. A failed mirror copy is
logged and retried on the next snapshot - it never blocks a save.
"""

from __future__ import annotations

import logging
import re
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .database import Connection, DatabaseError, begin_write, open_connection

logger = logging.getLogger(__name__)

_POLICY_KEY = "backup_policy"
_SNAPSHOT_NAME = re.compile(r"^(\d{8})-(\d{6})-(\d{6})$")

# Defaults: every snapshot for 2 days, then daily for 2 weeks, weekly for 2 months,
# monthly forever. Named snapshots (anything not matching the timestamp pattern) are kept.
DEFAULT_KEEP_ALL_HOURS = 48
DEFAULT_KEEP_DAILY_DAYS = 14
DEFAULT_KEEP_WEEKLY_WEEKS = 8
DEFAULT_KEEP_MONTHLY = True


@dataclass
class BackupPolicy:
    """Retention tiers and optional mirror locations. All paths are strings ("" = off)."""

    enabled: bool = True
    keep_all_hours: int = DEFAULT_KEEP_ALL_HOURS
    keep_daily_days: int = DEFAULT_KEEP_DAILY_DAYS
    keep_weekly_weeks: int = DEFAULT_KEEP_WEEKLY_WEEKS
    keep_monthly: bool = DEFAULT_KEEP_MONTHLY
    second_location: str = ""   # copy 2: different drive than the database
    offsite_location: str = ""  # copy 3: not on a local fixed drive
    offsite_enabled: bool = True

    def mirror_locations(self) -> list[tuple[str, str]]:
        """Configured (label, path) mirror tiers in order: second drive, then offsite."""
        locations: list[tuple[str, str]] = []
        if self.second_location:
            locations.append(("second drive", self.second_location))
        if self.offsite_enabled and self.offsite_location:
            locations.append(("offsite", self.offsite_location))
        return locations


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def _sanitize(policy: BackupPolicy) -> BackupPolicy:
    """Keep values inside sane bounds so a bad edit cannot disable or explode backups."""
    return BackupPolicy(
        enabled=bool(policy.enabled),
        keep_all_hours=_clamp(policy.keep_all_hours, 1, 24 * 30),
        keep_daily_days=_clamp(policy.keep_daily_days, 1, 365),
        keep_weekly_weeks=_clamp(policy.keep_weekly_weeks, 1, 520),
        keep_monthly=bool(policy.keep_monthly),
        second_location=policy.second_location.strip(),
        offsite_location=policy.offsite_location.strip(),
        offsite_enabled=bool(policy.offsite_enabled),
    )


def get_backup_policy(database_path: str | Path | None = None, *, strict: bool = False) -> BackupPolicy:
    """The stored policy, with defaults on unreadable data only in non-strict mode."""
    try:
        with open_connection(database_path) as connection:
            row = connection.execute(
                "SELECT value FROM suite_metadata WHERE key = ?", (_POLICY_KEY,)
            ).fetchone()
    except (DatabaseError, OSError):
        if strict:
            raise
        return BackupPolicy()
    if not row:
        return BackupPolicy()
    try:
        import json

        data = json.loads(row[0])
        if not isinstance(data, dict):
            raise ValueError("Expected a backup policy object.")
        return _sanitize(BackupPolicy(**{k: v for k, v in data.items() if k in BackupPolicy.__dataclass_fields__}))
    except (ValueError, TypeError) as error:
        if strict:
            raise DatabaseError("The saved backup policy is invalid.") from error
        return BackupPolicy()


def backups_enabled(database_path: str | Path | None = None) -> bool:
    """Whether automatic snapshots are on for this database (default: on)."""
    return get_backup_policy(database_path).enabled


def save_backup_policy(
    policy: BackupPolicy, database_path: str | Path | None = None,
    *, before_commit: Callable[[Connection], None] | None = None,
) -> BackupPolicy:
    """Validate and persist the policy; returns the sanitized copy that was stored."""
    import json

    clean = _sanitize(policy)
    _validate_locations(clean, database_path)
    with open_connection(database_path) as connection:
        begin_write(connection)
        connection.execute(
            "INSERT INTO suite_metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_POLICY_KEY, json.dumps(clean.__dict__)),
        )
        if before_commit is not None:
            before_commit(connection)
    return clean


def _drive_anchor(path: Path) -> str:
    """Lowercase drive letter or UNC share that identifies which device a path lives on."""
    text = str(path)
    if text.startswith("\\\\"):
        parts = text.lstrip("\\").split("\\")
        return f"\\\\{parts[0]}\\{parts[1]}".lower() if len(parts) >= 2 else text.lower()
    return path.drive.lower()


def _is_local_fixed(path: Path) -> bool:
    """True when the path sits on one of this computer's local drives (not a network share)."""
    if str(path).startswith("\\\\"):
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            # DRIVE_REMOTE = 4; fixed (3) and removable (2) are both "on this computer".
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor))
            return drive_type != 4
        except (AttributeError, OSError):
            pass
    return True  # non-Windows or unknown: treat drive letters as local


def _validate_locations(policy: BackupPolicy, database_path: str | Path | None) -> None:
    """Reject mirror locations that defeat the purpose of a second/offsite copy."""
    if database_path is None:
        from .database import get_database_path

        database_path = get_database_path()
    db_anchor = _drive_anchor(Path(database_path).expanduser().resolve())
    if policy.second_location:
        second = Path(policy.second_location).expanduser()
        if _drive_anchor(second) == db_anchor:
            raise DatabaseError(
                "The second-drive backup must be on a different drive than the database."
            )
    if policy.offsite_enabled and policy.offsite_location:
        offsite = Path(policy.offsite_location).expanduser()
        if _is_local_fixed(offsite):
            raise DatabaseError(
                "The offsite backup must be off this computer: a network share or a "
                "cloud-synced folder (OneDrive, Google Drive), not a local drive."
            )


def _snapshot_time(folder: Path) -> datetime | None:
    """The creation time encoded in a timestamped snapshot folder name, else None."""
    match = _SNAPSHOT_NAME.match(folder.name)
    if not match:
        return None
    try:
        return datetime.strptime(folder.name, "%Y%m%d-%H%M%S-%f")
    except ValueError:
        return None


def snapshots_to_keep(folders: list[Path], policy: BackupPolicy, now: datetime | None = None) -> set[Path]:
    """Which snapshot folders survive the retention tiers. Named folders are always kept."""
    now = now or datetime.now()
    timed: list[tuple[datetime, Path]] = []
    keep: set[Path] = set()
    for folder in folders:
        stamp = _snapshot_time(folder)
        if stamp is None:
            keep.add(folder)  # named snapshots are exempt
        else:
            timed.append((stamp, folder))
    timed.sort(reverse=True)  # newest first

    all_cutoff = now - timedelta(hours=policy.keep_all_hours)
    daily_cutoff = now - timedelta(days=policy.keep_daily_days)
    weekly_cutoff = now - timedelta(weeks=policy.keep_weekly_weeks)

    seen_days: set[tuple[int, int, int]] = set()
    seen_weeks: set[tuple[int, int]] = set()
    seen_months: set[tuple[int, int]] = set()
    for stamp, folder in timed:
        if stamp >= all_cutoff:
            keep.add(folder)  # inside the keep-everything window
            continue
        day = (stamp.year, stamp.month, stamp.day)
        if stamp >= daily_cutoff:
            if day not in seen_days:
                seen_days.add(day)
                keep.add(folder)
            continue
        week = (stamp.isocalendar()[0], stamp.isocalendar()[1])
        if stamp >= weekly_cutoff:
            if week not in seen_weeks:
                seen_weeks.add(week)
                keep.add(folder)
            continue
        if policy.keep_monthly:
            month = (stamp.year, stamp.month)
            if month not in seen_months:
                seen_months.add(month)
                keep.add(folder)
    return keep


def prune_snapshots(backup_folder: Path, policy: BackupPolicy, now: datetime | None = None) -> int:
    """Delete snapshots the policy expires; returns how many folders were removed."""
    if not backup_folder.is_dir():
        return 0
    folders = [item for item in backup_folder.iterdir() if item.is_dir()]
    keep = snapshots_to_keep(folders, policy, now)
    removed = 0
    for folder in folders:
        if folder in keep:
            continue
        try:
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
        except OSError:
            logger.warning("Could not remove old backup %s", folder, exc_info=True)
    return removed


def mirror_snapshot(snapshot_dir: Path, policy: BackupPolicy) -> list[str]:
    """Copy a finished snapshot to each configured mirror; returns failure messages."""
    failures: list[str] = []
    for label, location in policy.mirror_locations():
        target_root = Path(location).expanduser()
        target = target_root / snapshot_dir.name
        try:
            target_root.mkdir(parents=True, exist_ok=True)
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(snapshot_dir, target)
        except OSError as error:
            logger.warning("Backup mirror to %s (%s) failed: %s", label, target_root, error)
            failures.append(f"{label}: {error}")
    return failures


def prune_mirrors(policy: BackupPolicy, now: datetime | None = None) -> None:
    """Apply the same retention to each configured mirror location."""
    for _label, location in policy.mirror_locations():
        try:
            prune_snapshots(Path(location).expanduser(), policy, now)
        except OSError:
            logger.warning("Could not prune backup mirror %s", location, exc_info=True)
