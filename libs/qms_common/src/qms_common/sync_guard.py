"""Guards against opening an out-of-date synced copy of the database.

A database on Google Drive (or any synced folder) can be overwritten when one computer opens and
saves a copy that Drive has not finished updating: the older copy is uploaded over the newer work.

Each time a session changes the database, Open ERP records a *save stamp* (a counter, the time
and the computer's name) in ``suite_metadata`` and in a small sidecar file next to the database.
The small file usually arrives through Drive long before the large database does, so at the
next start-up a database whose own stamp is older than the sidecar (or a backup manifest) is
known to be out of date. A second sidecar marks the database as open on a computer, so another
computer can warn before both work on it at once.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import platform
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .database import SAVE_STAMP_KEY as STAMP_KEY, connect_existing, open_connection

logger = logging.getLogger(__name__)

STAMP_SUFFIX = ".open-erp-stamp.json"
IN_USE_SUFFIX = ".open-erp-in-use.json"
_SNAPSHOT_NAME = re.compile(r"^\d{8}-\d{6}")
_BACKUPS_CHECKED = 10


@dataclass(frozen=True)
class SaveStamp:
    counter: int
    saved_at: str
    machine: str
    user: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {"counter": self.counter, "saved_at": self.saved_at, "machine": self.machine, "user": self.user},
            ensure_ascii=False,
        )

    @property
    def saved_text(self) -> str:
        return local_time_text(self.saved_at)


@dataclass(frozen=True)
class InUseMarker:
    machine: str
    user: str
    since: str
    pid: int

    @property
    def since_text(self) -> str:
        return local_time_text(self.since)


def machine_name() -> str:
    return platform.node() or os.environ.get("COMPUTERNAME", "") or "this computer"


def _user_name() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - a missing user name must never block start-up
        return ""


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_time_text(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value or "an unknown time"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%m/%d/%Y %I:%M %p")


def same_machine(name: str) -> bool:
    return name.strip().casefold() == machine_name().strip().casefold()


def stamp_path(database_path: Path) -> Path:
    return database_path.with_name(database_path.stem + STAMP_SUFFIX)


def in_use_path(database_path: Path) -> Path:
    return database_path.with_name(database_path.stem + IN_USE_SUFFIX)


def parse_stamp(value: object) -> SaveStamp | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    try:
        counter = int(value["counter"])
    except (KeyError, TypeError, ValueError):
        return None
    return SaveStamp(counter, str(value.get("saved_at", "")), str(value.get("machine", "")), str(value.get("user", "")))


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text + "\n", encoding="utf-8")
    os.replace(temporary, path)


def database_stamp(database_path: Path) -> SaveStamp | None:
    """The stamp stored inside the database itself (read-only)."""
    try:
        connection = connect_existing(database_path, mode="ro")
    except (OSError, sqlite3.Error, RuntimeError):
        return None
    try:
        row = connection.execute("SELECT value FROM suite_metadata WHERE key=?", (STAMP_KEY,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    return parse_stamp(row[0]) if row else None


def sidecar_stamp(database_path: Path) -> SaveStamp | None:
    return parse_stamp(_read_json(stamp_path(database_path)))


def backup_stamp(database_path: Path) -> SaveStamp | None:
    """Newest stamp recorded in the most recent recovery snapshot manifests."""
    folder = database_path.parent / f"{database_path.stem}_backups"
    try:
        names = sorted((entry.name for entry in os.scandir(folder) if entry.is_dir() and _SNAPSHOT_NAME.match(entry.name)), reverse=True)
    except OSError:
        return None
    stamps = []
    for name in names[:_BACKUPS_CHECKED]:
        manifest = _read_json(folder / name / "manifest.json")
        if isinstance(manifest, dict):
            stamp = parse_stamp(manifest.get(STAMP_KEY))
            if stamp is not None:
                stamps.append(stamp)
    return max(stamps, key=lambda stamp: stamp.counter, default=None)


@dataclass(frozen=True)
class StaleCopy:
    """This computer's copy is older than work saved elsewhere."""

    newer: SaveStamp
    current: SaveStamp | None


def check_stale(database_path: Path) -> StaleCopy | None:
    """Return the newer stamp when this copy is behind; None when it is current or unknown."""
    database_path = Path(database_path)
    elsewhere = [stamp for stamp in (sidecar_stamp(database_path), backup_stamp(database_path)) if stamp is not None]
    if not elsewhere:
        return None
    newest = max(elsewhere, key=lambda stamp: stamp.counter)
    current = database_stamp(database_path)
    if current is None or newest.counter > current.counter:
        return StaleCopy(newest, current)
    return None


def read_in_use(database_path: Path) -> InUseMarker | None:
    value = _read_json(in_use_path(Path(database_path)))
    if not isinstance(value, dict) or not value.get("machine"):
        return None
    try:
        pid = int(value.get("pid", 0))
    except (TypeError, ValueError):
        pid = 0
    return InUseMarker(str(value["machine"]), str(value.get("user", "")), str(value.get("since", "")), pid)


def open_elsewhere(database_path: Path) -> InUseMarker | None:
    """The in-use marker left by another computer, if any."""
    marker = read_in_use(database_path)
    return marker if marker is not None and not same_machine(marker.machine) else None


def _fingerprint(database_path: Path) -> tuple[object, ...] | None:
    try:
        status = os.stat(database_path)
        with open(database_path, "rb") as handle:
            header = handle.read(28)
    except OSError:
        return None
    return status.st_size, status.st_mtime_ns, header[24:28]


def write_stamp(database_path: Path) -> SaveStamp:
    """Record a new save stamp in the database, then in the sidecar file."""
    database_path = Path(database_path)
    known = [stamp for stamp in (database_stamp(database_path), sidecar_stamp(database_path), backup_stamp(database_path)) if stamp]
    stamp = SaveStamp(max((s.counter for s in known), default=0) + 1, _now_utc(), machine_name(), _user_name())
    with open_connection(database_path) as connection:
        connection.execute(
            "INSERT INTO suite_metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (STAMP_KEY, stamp.to_json()),
        )
    try:
        _write_json(stamp_path(database_path), stamp.to_json())
    except OSError:
        logger.exception("Could not write the save stamp file beside %s", database_path)
    return stamp


class SyncSession:
    """Tracks whether this session changed the database and stamps it when it did."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        self.baseline = _fingerprint(self.database_path)

    def changed(self) -> bool:
        return _fingerprint(self.database_path) != self.baseline

    def stamp(self) -> SaveStamp:
        stamp = write_stamp(self.database_path)
        self.baseline = _fingerprint(self.database_path)
        return stamp

    def stamp_if_changed(self) -> SaveStamp | None:
        return self.stamp() if self.changed() else None

    def mark_in_use(self) -> None:
        marker = {"machine": machine_name(), "user": _user_name(), "since": _now_utc(), "pid": os.getpid()}
        try:
            _write_json(in_use_path(self.database_path), json.dumps(marker, ensure_ascii=False))
        except OSError:
            logger.exception("Could not write the in-use marker beside %s", self.database_path)

    def clear_in_use(self) -> None:
        marker = read_in_use(self.database_path)
        if marker is None or not same_machine(marker.machine) or marker.pid not in (0, os.getpid()):
            return
        try:
            in_use_path(self.database_path).unlink()
        except OSError:
            logger.exception("Could not remove the in-use marker beside %s", self.database_path)


_session: SyncSession | None = None


def begin_session(database_path: Path, *, adopt: bool = False) -> SyncSession:
    """Start guarding ``database_path``; ``adopt`` stamps it now as the newest copy."""
    global _session
    session = SyncSession(database_path)
    if adopt:
        session.stamp()
    session.mark_in_use()
    _session = session
    return session


def stamp_if_changed() -> SaveStamp | None:
    """Stamp the guarded database when it changed; never raises (closing must not fail)."""
    if _session is None:
        return None
    try:
        return _session.stamp_if_changed()
    except Exception:  # noqa: BLE001
        logger.exception("Could not record the save stamp")
        return None


def end_session() -> None:
    """Stamp any last change, then remove this computer's in-use marker."""
    global _session
    stamp_if_changed()
    session, _session = _session, None
    if session is not None:
        session.clear_in_use()
