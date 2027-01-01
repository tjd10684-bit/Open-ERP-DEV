"""App-managed document storage: root discovery, folder rules, links and safe file operations.

Documents remain ordinary files under a per-database *document root*. The database stores
paths relative to that root, so links survive different drive letters on other computers.
Operations here create folders, copy files and write small hidden marker/tag files; they never
overwrite, rename or delete user documents. The one exception, ``move_to_recycle``, moves a
document into the root's hidden recycle folder, where it is kept for ``RECYCLE_DAYS``. See ADR 0020.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Iterable, Iterator

from . import desktop_api
from .database import (
    Connection,
    DOCUMENT_ROOT_ID_KEY,
    DOCUMENT_ROOT_NAME_KEY,
    RETIRED_SUFFIX,
    get_config_dir,
    get_database_target,
    open_connection,
    begin_write,
)
from .database_targets import PostgreSQLTarget

ROOT_MARKER_NAME = ".open-erp-root"
RETIRED_ROOT_MARKER = ".open-erp-root.retired"
FOLDER_TAG_NAME = ".open-erp-id"
MARKER_FORMAT = 1
RECYCLE_FOLDER_NAME = ".open-erp-recycle"
RECYCLE_RECORD_NAME = ".open-erp-recycle.json"
RECYCLE_DAYS = 90
# The largest file the document folder accepts through the API.
MAX_DOCUMENT_BYTES = 500 * 1024 * 1024

CUSTOMERS_FOLDER = "100 CUSTOMERS"
MATERIAL_CERTS_FOLDER = "200 MATERIAL CERTS"
FINANCE_FOLDER = "300 FINANCE"
PRODUCTION_FOLDER = "400 PRODUCTION"
DOCUMENT_PACKETS_FOLDER = "DOCUMENT PACKETS"
TEMPLATES_FOLDER = "800 TEMPLATES"
INBOX_FOLDER = "900 INBOX"
STANDARD_ROOT_FOLDERS = (
    CUSTOMERS_FOLDER,
    MATERIAL_CERTS_FOLDER,
    FINANCE_FOLDER,
    TEMPLATES_FOLDER,
    INBOX_FOLDER,
)

DRAWINGS_FOLDER = "DRAWINGS"
PROGRAMS_FOLDER = "PROGRAMS"
INSPECTION_PLAN_FOLDER = "INSPECTION PLAN"
JOBS_FOLDER = "JOBS"
REVISION_SUBFOLDERS = (DRAWINGS_FOLDER, PROGRAMS_FOLDER, INSPECTION_PLAN_FOLDER, JOBS_FOLDER)

# Classic Windows MAX_PATH includes the terminating null, leaving 259 usable characters.
# Explorer, Excel and many CAD tools still fail beyond it even when Python does not.
PATH_LIMIT = 259
PATH_WARNING_LENGTH = 240
COMPONENT_LIMIT = 64

_INVALID_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
_SYSTEM_FILE_NAMES = {
    "desktop.ini", "thumbs.db", ".ds_store", ROOT_MARKER_NAME, RETIRED_ROOT_MARKER, FOLDER_TAG_NAME,
    ".open-erp-inspection-images",
}
_SYSTEM_PREFIXES = (
    "~$", ".tmp.drive", ".open-erp-copy-", ".open-erp-tag-", ".open-erp-packet-", RECYCLE_FOLDER_NAME,
)
_FILE_ATTRIBUTE_HIDDEN = 0x2
_HASH_CHUNK = 1024 * 1024


class DocumentStoreError(RuntimeError):
    """A document storage operation could not be completed safely."""


class DocumentRootUnavailable(DocumentStoreError):
    """The document root could not be found on this computer."""


class DocumentRootNotConfigured(DocumentRootUnavailable):
    """This database has no document root yet."""


class DocumentRootAlreadyMarked(DocumentStoreError):
    """A chosen folder is already marked as a document root."""

    def __init__(self, message: str, marker: RootMarker) -> None:
        super().__init__(message)
        self.marker = marker


class DocumentRootUnmarked(DocumentStoreError):
    """A folder chosen to locate the root has no root marker."""


@dataclass(frozen=True)
class DocumentRootSetting:
    root_id: str
    name: str


@dataclass(frozen=True)
class RootMarker:
    root_id: str
    name: str
    created_at: str


@dataclass(frozen=True)
class FolderTag:
    record_type: str
    record_id: str


@dataclass(frozen=True)
class CopyResult:
    path: Path
    sha256: str
    reused: bool


# ---------------------------------------------------------------------------
# Hidden marker and tag files
# ---------------------------------------------------------------------------


def _hide(path: Path) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        attributes = ctypes.windll.kernel32.GetFileAttributesW(str(path))  # type: ignore[attr-defined]
        if attributes != -1 and attributes != 0xFFFFFFFF:
            ctypes.windll.kernel32.SetFileAttributesW(  # type: ignore[attr-defined]
                str(path), attributes | _FILE_ATTRIBUTE_HIDDEN
            )
    except (AttributeError, OSError):
        pass


def write_marker_once(path: Path, payload: dict[str, object]) -> None:
    """Write a hidden JSON file without ever replacing an existing one."""
    temp = path.parent / f".open-erp-tag-{uuid.uuid4().hex}.tmp"
    try:
        temp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        _hide(temp)
        rename_no_overwrite(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, object] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _root_marker(path: Path) -> RootMarker | None:
    data = _read_json(path)
    if data is None:
        return None
    root_id = data.get("root_id")
    if not isinstance(root_id, str) or not root_id:
        return None
    return RootMarker(
        root_id=root_id,
        name=str(data.get("name", "")),
        created_at=str(data.get("created_at", "")),
    )


def read_root_marker(folder: str | Path) -> RootMarker | None:
    root = Path(folder)
    marker = _root_marker(root / ROOT_MARKER_NAME)
    # A delayed sync can bring back the active marker. Retirement takes precedence.
    if marker is not None and (root / RETIRED_ROOT_MARKER).exists():
        return None
    return marker


_RETIRED_MESSAGE = "This document folder was retired. Switch to the server workspace instead."


def _require_active_root(root: Path) -> None:
    if (root / RETIRED_ROOT_MARKER).exists():
        raise DocumentRootUnavailable(_RETIRED_MESSAGE)


def is_document_root(folder: str | Path, root_id: str) -> bool:
    marker = read_root_marker(folder)
    return marker is not None and marker.root_id == root_id


def create_document_root(folder: str | Path, root_id: str) -> Path:
    """Create (or adopt) a folder as the document root identified by ``root_id``.

    Existing contents are left untouched. Standard top-level folders are created if missing.
    A folder already marked for a different root is rejected.
    """
    if not root_id or not root_id.strip():
        raise DocumentStoreError("A document root needs a root ID.")
    root = Path(folder).expanduser().resolve()
    _require_active_root(root)
    marker = read_root_marker(root) if root.is_dir() else None
    if marker is not None and marker.root_id != root_id:
        raise DocumentStoreError(
            f"{root} is already the document root for a different database ({marker.root_id})."
        )
    try:
        root.mkdir(parents=True, exist_ok=True)
        if marker is None:
            try:
                write_marker_once(
                    root / ROOT_MARKER_NAME,
                    {
                        "format": MARKER_FORMAT,
                        "root_id": root_id,
                        "name": root.name,
                        "created_at": datetime.now().isoformat(timespec="seconds"),
                    },
                )
            except FileExistsError:
                if not is_document_root(root, root_id):
                    raise DocumentStoreError(
                        f"{root} was marked as a different document root while it was being created."
                    ) from None
        for name in STANDARD_ROOT_FOLDERS:
            (root / name).mkdir(exist_ok=True)
    except OSError as error:
        raise DocumentStoreError(f"Could not create the document root {root}: {error}") from error
    return root


def read_folder_tag(folder: str | Path) -> FolderTag | None:
    data = _read_json(Path(folder) / FOLDER_TAG_NAME)
    if data is None:
        return None
    record_type = data.get("type")
    record_id = data.get("id")
    if not isinstance(record_type, str) or not isinstance(record_id, str) or not record_id:
        return None
    return FolderTag(record_type=record_type, record_id=record_id)


def write_folder_tag(folder: str | Path, record_type: str, record_id: str) -> FolderTag:
    """Tag a record folder so it can be found again after being moved or renamed."""
    if not record_type.strip() or not record_id.strip():
        raise DocumentStoreError("Folder tags need a record type and record ID.")
    path = Path(folder)
    if not path.is_dir():
        raise DocumentStoreError(f"Cannot tag a folder that does not exist: {path}")
    wanted = FolderTag(record_type=record_type, record_id=record_id)
    existing = read_folder_tag(path)
    if existing == wanted:
        return existing
    if existing is not None or (path / FOLDER_TAG_NAME).exists():
        raise DocumentStoreError(
            f"{path} already belongs to another record "
            f"({existing.record_type} {existing.record_id})." if existing else
            f"{path} has an unreadable folder tag; it was left unchanged."
        )
    try:
        write_marker_once(
            path / FOLDER_TAG_NAME,
            {"format": MARKER_FORMAT, "type": record_type, "id": record_id},
        )
    except FileExistsError:
        if read_folder_tag(path) != wanted:
            raise DocumentStoreError(f"{path} was tagged for another record concurrently.") from None
    except OSError as error:
        raise DocumentStoreError(f"Could not tag folder {path}: {error}") from error
    return wanted


def find_tagged_folder(
    root: str | Path, record_type: str, record_id: str, *, max_depth: int = 10
) -> Path | None:
    """Search below ``root`` for the folder tagged with this record."""
    wanted = FolderTag(record_type=record_type, record_id=record_id)
    base = Path(root)
    base_depth = len(base.parts)
    for directory, subdirectories, files in os.walk(base):
        current = Path(directory)
        if FOLDER_TAG_NAME in files and read_folder_tag(current) == wanted:
            return current
        if len(current.parts) - base_depth >= max_depth:
            subdirectories.clear()
        else:
            subdirectories[:] = [name for name in subdirectories if not is_system_file(name)]
    return None


# ---------------------------------------------------------------------------
# Locating the root on this computer
# ---------------------------------------------------------------------------


class DocumentRootRegistry:
    """Per-computer remembered root locations; never stored in the shared database."""

    def __init__(self, settings_path: str | Path | None = None) -> None:
        self.settings_path = (
            Path(settings_path) if settings_path else get_config_dir() / "document_roots.json"
        )

    def load(self) -> dict[str, str]:
        data = _read_json(self.settings_path) if self.settings_path.exists() else None
        roots = data.get("roots", {}) if data else {}
        if not isinstance(roots, dict):
            return {}
        return {str(key): str(value) for key, value in roots.items() if isinstance(value, str)}

    def get(self, root_id: str) -> Path | None:
        value = self.load().get(root_id)
        return Path(value) if value else None

    def remember(self, root_id: str, path: str | Path) -> None:
        roots = self.load()
        roots[root_id] = str(Path(path).expanduser().resolve())
        self._save(roots)

    def forget(self, root_id: str) -> None:
        roots = self.load()
        if roots.pop(root_id, None) is not None:
            self._save(roots)

    def _save(self, roots: dict[str, str]) -> None:
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(
                json.dumps({"roots": roots}, indent=2) + "\n", encoding="utf-8"
            )
        except OSError as error:
            raise DocumentStoreError(f"Could not save the document root location: {error}") from error


def available_drives() -> list[Path]:
    """Mounted drive roots to search. Floppy letters are skipped to avoid long timeouts."""
    if os.name == "nt":
        try:
            import ctypes

            mask = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            mask = 0
        return [
            Path(f"{chr(ord('A') + index)}:\\")
            for index in range(26)
            if mask & (1 << index) and index >= 2
        ]
    candidates = [Path.home(), Path("/mnt"), Path("/media"), Path("/Volumes")]
    return [path for path in candidates if path.is_dir()]


def _children(folder: Path) -> Iterator[Path]:
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if entry.is_dir() and not is_system_file(entry.name):
                        yield Path(entry.path)
                except OSError:
                    continue
    except OSError:
        return


def _candidate_locations(
    root_name: str, database_path: Path | None, drives: Iterable[Path] | None, remembered: Path | None,
) -> Iterator[Path]:
    if remembered is not None:
        yield remembered
    if database_path is not None:
        for ancestor in database_path.expanduser().resolve().parents:
            yield ancestor
            if root_name:
                yield ancestor / root_name
    if root_name:
        for drive in available_drives() if drives is None else drives:
            yield drive  # A share mapped straight to the root, e.g. "Z:\"
            yield drive / root_name
            # Cloud drives often add one level, e.g. "G:\My Drive\<root>".
            for child in _children(drive):
                yield child / root_name


def locate_document_root(
    root_id: str,
    root_name: str = "",
    *,
    database_path: str | Path | None = None,
    registry: DocumentRootRegistry | None = None,
    drives: Iterable[Path] | None = None,
) -> Path:
    """Find this database's document root on this computer, whatever its drive letter.

    Checks the remembered location, then folders beside the database, then mounted drives.
    A found location is remembered for this computer only.
    """
    registry = registry if registry is not None else DocumentRootRegistry()
    remembered = registry.get(root_id)
    database = Path(database_path) if database_path else None
    seen: set[str] = set()
    retired = False
    for candidate in _candidate_locations(root_name, database, drives, remembered):
        key = os.path.normcase(str(candidate))
        if key in seen:
            continue
        seen.add(key)
        if is_document_root(candidate, root_id):
            if candidate == remembered:
                return candidate
            found = candidate.resolve()
            registry.remember(root_id, found)
            return found
        old = _root_marker(candidate / RETIRED_ROOT_MARKER)
        if old is not None and old.root_id == root_id:
            retired = True
    if retired:
        raise DocumentRootUnavailable(_RETIRED_MESSAGE)
    raise DocumentRootUnavailable(
        f"The document folder '{root_name or root_id}' was not found on this computer. "
        "Check that the shared drive is connected, or locate the folder manually."
    )


# ---------------------------------------------------------------------------
# The database's document root setting
# ---------------------------------------------------------------------------


def read_root_setting(connection: Connection) -> DocumentRootSetting | None:
    try:
        rows = dict(
            connection.execute(
                "SELECT key, value FROM suite_metadata WHERE key IN (?, ?)",
                (DOCUMENT_ROOT_ID_KEY, DOCUMENT_ROOT_NAME_KEY),
            ).fetchall()
        )
    except sqlite3.OperationalError:
        return None
    root_id = rows.get(DOCUMENT_ROOT_ID_KEY)
    if not root_id:
        return None
    return DocumentRootSetting(root_id=str(root_id), name=str(rows.get(DOCUMENT_ROOT_NAME_KEY) or ""))


def write_root_setting(connection: sqlite3.Connection, setting: DocumentRootSetting) -> None:
    connection.executemany(
        "INSERT INTO suite_metadata (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ((DOCUMENT_ROOT_ID_KEY, setting.root_id), (DOCUMENT_ROOT_NAME_KEY, setting.name)),
    )


def load_root_setting(database_path: str | Path | PostgreSQLTarget | None = None) -> DocumentRootSetting | None:
    client = desktop_api.current()
    if client is not None and database_path is None:
        return client.document_root_setting()
    with open_connection(database_path) as connection:
        return read_root_setting(connection)


@contextmanager
def _root_change(database_path: str | Path | None):
    """Only the identity is shared. Validate the marker on the PC that can see the drive."""
    client = desktop_api.current()
    if client is not None and database_path is None:
        existing = client.document_root_setting()
        yield existing, lambda setting: client.change_document_root(setting, existing)
    else:
        with open_connection(database_path) as connection:
            begin_write(connection)
            yield read_root_setting(connection), lambda setting: write_root_setting(connection, setting)


def setup_document_root(
    folder: str | Path,
    *,
    database_path: str | Path | None = None,
    registry: DocumentRootRegistry | None = None,
    adopt_existing: bool = False,
) -> Path:
    """Make ``folder`` this database's document root, creating and marking it as needed.

    A folder already marked as a root is only accepted with ``adopt_existing``; it then keeps
    its marker and this database shares that root ID.
    """
    registry = registry if registry is not None else DocumentRootRegistry()
    target = Path(folder).expanduser().resolve()
    _require_active_root(target)
    with _root_change(database_path) as (existing, save):
        if existing is not None:
            raise DocumentStoreError(
                "This database already has a document folder. Use Locate to point to it instead."
            )
        marker = read_root_marker(target) if target.is_dir() else None
        if marker is not None and not adopt_existing:
            raise DocumentRootAlreadyMarked(
                f"{target} is already marked as an Open ERP document folder.", marker
            )
        root_id = marker.root_id if marker is not None else str(uuid.uuid4())
        root = create_document_root(target, root_id)
        save(DocumentRootSetting(root_id=root_id, name=root.name))
    registry.remember(root_id, root)
    return root


def locate_root_manually(
    folder: str | Path,
    *,
    database_path: str | Path | None = None,
    registry: DocumentRootRegistry | None = None,
    mark_if_unmarked: bool = False,
    this_computer_only: bool = False,
) -> Path:
    """Point this computer at the database's root after it was moved or not found.

    An unmarked folder is only accepted with ``mark_if_unmarked`` (e.g. a restored copy of the
    root). A renamed root updates the stored name so other computers search for the new name.
    With ``this_computer_only`` (a server workspace, whose folder the server PC sets up), only the
    marked root is accepted and nothing shared changes: this computer just remembers where it is.
    """
    registry = registry if registry is not None else DocumentRootRegistry()
    target = Path(folder).expanduser().resolve()
    _require_active_root(target)
    with _root_change(database_path) as (setting, save):
        if setting is None:
            raise DocumentRootNotConfigured("No document folder has been set up for this database.")
        marker = read_root_marker(target) if target.is_dir() else None
        if marker is not None and marker.root_id != setting.root_id:
            raise DocumentStoreError(f"{target} is the document folder of a different database.")
        if marker is None:
            if not target.is_dir():
                raise DocumentStoreError(f"The folder does not exist: {target}")
            if this_computer_only:
                raise DocumentStoreError(
                    f"{target} is not this database's document folder. Choose the folder the server "
                    f"PC set up; it holds a hidden {ROOT_MARKER_NAME} file."
                )
            if not mark_if_unmarked:
                raise DocumentRootUnmarked(f"{target} is not marked as an Open ERP document folder.")
            create_document_root(target, setting.root_id)
        if target.name != setting.name and not this_computer_only:
            save(DocumentRootSetting(setting.root_id, target.name))
    registry.remember(setting.root_id, target)
    return target


def current_document_root(
    *,
    database_path: str | Path | None = None,
    registry: DocumentRootRegistry | None = None,
    drives: Iterable[Path] | None = None,
) -> Path:
    """This database's document root on this computer.

    Raises DocumentRootNotConfigured when none is set up, or DocumentRootUnavailable when it
    cannot be found; callers should disable document actions and keep other work available.
    """
    database = Path(database_path).expanduser().resolve() if database_path else (
        None if desktop_api.current() is not None else get_database_target()
    )
    setting = load_root_setting(database)
    if setting is None:
        raise DocumentRootNotConfigured(
            "No document folder has been set up for this database. "
            "Choose Database > Document Management (Database > Document Folder... in the older client) to set one up."
        )
    # A server database has no local file to search beside, so use the remembered location and drives.
    return locate_document_root(
        setting.root_id, setting.name, database_path=database if isinstance(database, Path) else None,
        registry=registry, drives=drives,
    )


# ---------------------------------------------------------------------------
# Links: root-relative when possible, absolute only when outside the root
# ---------------------------------------------------------------------------


def _is_absolute_link(link: str) -> bool:
    return PureWindowsPath(link).is_absolute() or PurePosixPath(link).is_absolute()


def is_root_relative(link: str) -> bool:
    return bool(link) and not _is_absolute_link(link)


def workspace_file_key(link: str) -> str:
    """A saved link as an API file key, without resolving anything on this computer."""
    path = PureWindowsPath(link)
    if path.anchor or not path.parts or ".." in path.parts or ":" in link:
        raise DocumentStoreError("Document is outside the ERP document folder.")
    for part in path.parts:
        if (_INVALID_CHARACTERS.search(part) or part != part.rstrip(". ") or is_system_file(part)
                or part.split(".")[0].rstrip().upper() in _RESERVED_NAMES):
            raise DocumentStoreError("The saved document link contains an invalid file or folder name.")
    return path.as_posix()


def _relative_parts(relative: str | PurePosixPath) -> tuple[str, ...]:
    parts = tuple(part for part in str(relative).replace("\\", "/").split("/") if part not in ("", "."))
    if not parts or _is_absolute_link(str(relative)) or ".." in parts:
        raise DocumentStoreError(f"Invalid document path: {relative!s}")
    return parts


def to_absolute(root: str | Path, relative: str | PurePosixPath) -> Path:
    base = Path(root).resolve()
    path = base.joinpath(*_relative_parts(relative))
    if not _is_within(path.resolve(), base):
        raise DocumentStoreError(f"Document path escapes the document root: {relative!s}")
    return path


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def to_relative(root: str | Path, path: str | Path) -> str | None:
    """Return ``path`` as a portable root-relative link, or None when outside the root."""
    base = Path(root).resolve()
    target = Path(path).expanduser().resolve()
    if not _is_within(target, base) or target == base:
        return None
    return target.relative_to(base).as_posix()


def make_link(path: str | Path, root: str | Path | None) -> str:
    """The value to store for a chosen file: relative inside the root, otherwise absolute."""
    if root is not None:
        relative = to_relative(root, path)
        if relative is not None:
            return relative
    return str(Path(path).expanduser().resolve())


def resolve_link(link: str, root: str | Path | None) -> Path:
    if not link:
        raise DocumentStoreError("No document is linked.")
    if _is_absolute_link(link):
        return Path(link)
    if root is None:
        raise DocumentRootUnavailable("The document folder is not available on this computer.")
    return to_absolute(root, link)


# ---------------------------------------------------------------------------
# Naming rules
# ---------------------------------------------------------------------------


def sanitize_component(text: object, *, limit: int = COMPONENT_LIMIT) -> str:
    """Make one folder or file-name component safe on Windows, macOS and Linux."""
    value = _INVALID_CHARACTERS.sub("-", str(text if text is not None else ""))
    value = re.sub(r"\s+", " ", value).strip().rstrip(". ")
    if len(value) > limit:
        value = value[:limit].rstrip(". ")
    if not value:
        raise DocumentStoreError(f"'{text}' cannot be used as a folder or file name.")
    if value.split(".")[0].upper() in _RESERVED_NAMES:
        value = f"_{value}"
    return value


def _date_text(value: date | str) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as error:
        raise DocumentStoreError(f"'{value}' is not a valid date (YYYY-MM-DD).") from error


def _year_text(value: int | str | date) -> str:
    if isinstance(value, date):
        return str(value.year)
    text = str(value).strip()[:4]
    if not (len(text) == 4 and text.isdigit()):
        raise DocumentStoreError(f"'{value}' is not a valid year.")
    return text


def customer_folder(customer_code: str, customer_name: str = "") -> PurePosixPath:
    code = str(customer_code or "").strip()
    if not code:
        raise DocumentStoreError("A customer code is required before creating customer folders.")
    name = str(customer_name or "").strip()
    label = f"{code} - {name}" if name and name.casefold() != code.casefold() else code
    return PurePosixPath(CUSTOMERS_FOLDER, sanitize_component(label))


def part_folder(customer: PurePosixPath, part_number: str) -> PurePosixPath:
    return customer / "PARTS" / sanitize_component(part_number)


def revision_folder(part: PurePosixPath, revision: str) -> PurePosixPath:
    value = str(revision or "").strip()
    return part / (sanitize_component(f"REV {value}") if value else "NO REV")


def revision_subfolders(revision: PurePosixPath) -> list[PurePosixPath]:
    return [revision / name for name in REVISION_SUBFOLDERS]


def order_folder(customer: PurePosixPath, received: int | str | date, po_number: str) -> PurePosixPath:
    return customer / "ORDERS" / _year_text(received) / sanitize_component(f"PO {str(po_number).strip()}")


def release_folder(blanket: PurePosixPath, due_date: date | str, release_number: int = 0) -> PurePosixPath:
    label = f"RELEASE R{release_number:02d} -" if release_number else "RELEASE"
    return blanket / f"{label} {_date_text(due_date)}"


def job_folder(
    revision: PurePosixPath, po_number: str, due_date: date | str, quantity: int | float
) -> PurePosixPath:
    quantity_text = f"{quantity:g}" if isinstance(quantity, float) else str(quantity)
    name = f"PO {str(po_number).strip()} - {_date_text(due_date)} - QTY {quantity_text}"
    return revision / JOBS_FOLDER / sanitize_component(name)


def quotes_folder(customer: PurePosixPath, year: int | str | date) -> PurePosixPath:
    return customer / "QUOTES" / _year_text(year)


def invoices_folder(customer: PurePosixPath, year: int | str | date) -> PurePosixPath:
    return customer / "INVOICES" / _year_text(year)


def material_certs_folder(year: int | str | date) -> PurePosixPath:
    return PurePosixPath(MATERIAL_CERTS_FOLDER, _year_text(year))


def receipts_folder(year: int | str | date) -> PurePosixPath:
    return PurePosixPath(FINANCE_FOLDER, "RECEIPTS", _year_text(year))


def payments_folder(year: int | str | date) -> PurePosixPath:
    return PurePosixPath(FINANCE_FOLDER, "PAYMENTS", _year_text(year))


def finance_reports_folder(year: int | str | date) -> PurePosixPath:
    return PurePosixPath(FINANCE_FOLDER, "REPORTS", _year_text(year))


def templates_folder() -> PurePosixPath:
    return PurePosixPath(TEMPLATES_FOLDER)


def inbox_folder() -> PurePosixPath:
    return PurePosixPath(INBOX_FOLDER)


def path_length_warning(path: str | Path) -> str | None:
    length = len(str(path))
    if length > PATH_LIMIT:
        return f"This path is {length} characters; Windows programs may not open it (limit {PATH_LIMIT})."
    if length >= PATH_WARNING_LENGTH:
        return f"This path is {length} characters, close to the Windows limit of {PATH_LIMIT}."
    return None


def _check_length(path: Path) -> None:
    if len(str(path)) > PATH_LIMIT:
        raise DocumentStoreError(
            f"The path would be {len(str(path))} characters, longer than the Windows limit of "
            f"{PATH_LIMIT}:\n{path}"
        )


# ---------------------------------------------------------------------------
# Safe file operations
# ---------------------------------------------------------------------------


def is_system_file(name: str) -> bool:
    lowered = name.casefold()
    return (lowered in _SYSTEM_FILE_NAMES or lowered.startswith(_SYSTEM_PREFIXES)
            or lowered.endswith((RETIRED_SUFFIX, RETIRED_SUFFIX + ".json")))


def ensure_folder(root: str | Path, relative: str | PurePosixPath) -> Path:
    """Create a folder inside the root if needed and return its absolute path."""
    path = to_absolute(root, relative)
    _check_length(path)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise DocumentStoreError(f"Could not create folder {path}: {error}") from error
    return path


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def rename_no_overwrite(source: Path, destination: Path) -> None:
    """Publish a staged file on the same filesystem, failing if the destination exists."""
    if os.name == "nt":
        os.rename(source, destination)  # Raises FileExistsError instead of replacing.
        return
    os.link(source, destination)  # Atomic no-overwrite on POSIX file systems.
    source.unlink()


def _numbered_names(file_name: str) -> Iterator[str]:
    stem, suffix = os.path.splitext(file_name)
    yield file_name
    for number in range(2, 1000):
        yield f"{stem}-{number:02d}{suffix}"
    raise DocumentStoreError(f"Too many files named like {file_name}.")


def free_version_name(folder: Path, file_name: str) -> str:
    """The first of ``file_name``, ``<stem>-02``, ``<stem>-03``... not yet taken in ``folder``."""
    for name in _numbered_names(file_name):
        if not os.path.lexists(folder / name):
            return name
    raise DocumentStoreError(f"Could not find a free name for {file_name}.")


def publish_new_version(staged: Path, target: Path) -> Path:
    """Claim the first available numbered name without replacing an existing file."""
    for name in _numbered_names(target.name):
        candidate = target.with_name(name)
        _check_length(candidate)
        try:
            rename_no_overwrite(staged, candidate)
        except FileExistsError:
            continue
        return candidate
    raise DocumentStoreError(f"Could not find a free name for {target.name}.")


def safe_file_name(requested: str) -> str:
    """A file name safe on every system, at most 120 characters, keeping its extension when shortened."""
    name = sanitize_component(requested, limit=max(120, len(requested)))
    stem, suffix = os.path.splitext(name)
    if len(name) > 120:
        if suffix and len(suffix) < 120:
            name = sanitize_component(stem, limit=120 - len(suffix)) + suffix
        else:
            name = sanitize_component(name, limit=120)
    if is_system_file(name):
        raise DocumentStoreError(f"'{name}' is a reserved system file name.")
    return name


def publish_staged(staged: Path, folder: Path, name: str, sha256: str) -> CopyResult:
    """Move a staged file (same file system) into ``folder`` as ``name``, never overwriting.

    An identical file already there under that name or a numbered variant is reused and the staged
    file is left for the caller to remove; different content gets ``-02``, ``-03``...
    """
    for candidate_name in _numbered_names(name):
        candidate = folder / candidate_name
        _check_length(candidate)
        if candidate.exists():
            if candidate.is_file() and file_sha256(candidate) == sha256:
                return CopyResult(path=candidate, sha256=sha256, reused=True)
            continue
        try:
            rename_no_overwrite(staged, candidate)
        except FileExistsError:
            continue
        return CopyResult(path=candidate, sha256=sha256, reused=False)
    raise DocumentStoreError(f"Could not find a free name for {name}.")


def copy_into_folder(
    source: str | Path, destination_folder: str | Path, file_name: str | None = None
) -> CopyResult:
    """Copy a file into a folder, verifying the copy and never overwriting anything.

    The source is left untouched. An identical file already present under the same name (or a
    numbered variant) is reused instead of duplicated; different content gets ``-02``, ``-03``...
    """
    source_path = Path(source)
    if not source_path.is_file():
        raise DocumentStoreError(f"The file to copy does not exist: {source_path}")
    folder = Path(destination_folder)
    if not folder.is_dir():
        raise DocumentStoreError(f"The destination folder does not exist: {folder}")
    name = safe_file_name(file_name or source_path.name)
    try:
        source_hash = file_sha256(source_path)
        if source_path.resolve().parent == folder.resolve() and source_path.name == name:
            return CopyResult(path=source_path, sha256=source_hash, reused=True)
        temp = folder / f".open-erp-copy-{uuid.uuid4().hex}.tmp"
        _check_length(folder / name)
        try:
            shutil.copy2(source_path, temp)
            if file_sha256(temp) != source_hash:
                raise DocumentStoreError(f"The copy of {source_path.name} did not match the original.")
            return publish_staged(temp, folder, name, source_hash)
        finally:
            temp.unlink(missing_ok=True)
    except OSError as error:
        raise DocumentStoreError(f"Could not copy {source_path.name}: {error}") from error


def list_documents(folder: str | Path, *, recursive: bool = True) -> list[Path]:
    """User documents in a folder, skipping system, sync and Open ERP housekeeping files."""
    base = Path(folder)
    if not base.is_dir():
        return []
    found: list[Path] = []
    if recursive:
        for directory, subdirectories, files in os.walk(base):
            subdirectories[:] = sorted(name for name in subdirectories if not is_system_file(name))
            found.extend(Path(directory) / name for name in sorted(files) if not is_system_file(name))
    else:
        found = sorted(
            path for path in base.iterdir() if path.is_file() and not is_system_file(path.name)
        )
    return found


# ---------------------------------------------------------------------------
# Recycle folder: deleted and replaced documents, kept for RECYCLE_DAYS
# ---------------------------------------------------------------------------


def move_to_recycle(
    root: str | Path, relative: str | PurePosixPath, *, reason: str, by: str | None = None,
    now: datetime | None = None,
) -> str:
    """Move a document or folder into the root's hidden recycle folder instead of deleting it.

    Each item gets its own entry, ``.open-erp-recycle/<date>/<time>-<id>/``, holding the item and a
    small record of where it came from, why and who, so it can be put back by hand. Returns the
    entry (``"<date>/<time>-<id>"``). The root must be on one file system, as moving is a rename.
    """
    parts = _relative_parts(relative)
    source = to_absolute(root, relative)
    if not source.exists():
        raise DocumentStoreError(f"The document does not exist: {'/'.join(parts)}")
    moment = now or datetime.now().astimezone()
    recycle = Path(root).resolve() / RECYCLE_FOLDER_NAME
    day = moment.date().isoformat()
    entry_id = f"{moment:%H%M%S}-{uuid.uuid4().hex[:8]}"
    entry = recycle / day / entry_id
    record = {
        "path": "/".join(parts), "kind": "folder" if source.is_dir() else "file", "reason": reason,
        "by": by, "at": moment.isoformat(timespec="seconds"),
    }
    try:
        entry.mkdir(parents=True)
        _hide(recycle)
        (entry / RECYCLE_RECORD_NAME).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.rename(source, entry / source.name)
    except OSError as error:
        shutil.rmtree(entry, ignore_errors=True)
        raise DocumentStoreError(f"Could not move {source.name} to the recycle folder: {error}") from error
    return f"{day}/{entry_id}"


def purge_recycle(root: str | Path, *, days: int = RECYCLE_DAYS, today: date | None = None) -> int:
    """Permanently remove recycle entries more than ``days`` old; returns how many days were removed."""
    recycle = Path(root) / RECYCLE_FOLDER_NAME
    if not recycle.is_dir():
        return 0
    cutoff = (today or date.today()) - timedelta(days=days)
    removed = 0
    for folder in recycle.iterdir():
        try:
            expired = folder.is_dir() and date.fromisoformat(folder.name) < cutoff
        except ValueError:
            continue
        if expired:
            try:
                shutil.rmtree(folder)
            except OSError as error:
                raise DocumentStoreError(f"Could not empty the recycle folder {folder.name}: {error}") from error
            removed += 1
    return removed
