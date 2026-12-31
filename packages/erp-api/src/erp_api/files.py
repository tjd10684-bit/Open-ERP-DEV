"""The shop's document folder, served through the API to every client.

Clients name a document by its path inside the document folder, such as
``100 CUSTOMERS/EX - Example/PARTS/P-1/REV A/DRAWINGS/P-1.pdf``. The routes list a folder, give a
file's details, download it, add a file, send back a changed file, make a folder, rename or move,
and delete, find or make a saved record's folder and file loose documents from the inbox. Nothing
is overwritten or lost: an added file whose name is taken gets a numbered name
(``-02``), sending back a change needs the version (sha256) the person downloaded, and deleted or
replaced files go to the folder's recycle area for 90 days (``document_store.move_to_recycle``).

The database's own folder and SQLite files are never served, and Open ERP's hidden housekeeping
files look absent. On a server, each path belongs to an area (``area_for``) whose screens say who
may read it, write it (add files, send back changes, make folders) or manage it (rename, move,
delete), following each screen's role rules. Every change is audited as the signed-in person, and
so is each download of finance and employee files; if the audit record cannot be written, the
change is not made. The desktop's local API answers the same routes for its one person, without
role checks or audit, like its other routes.
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import shutil
import sqlite3
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, TypeVar
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from crystal_ball.pricing import PRICING_FOLDER
from customer_registry.customer_model import Customer
from customer_registry.folders import default_customer_folder, ensure_customer_folder_by_id
from customer_registry.persistence import CustomerStore
from customer_registry.sales_documents import (
    NOTES_NAME, SALES_CUSTOMER, SALES_FOLDER, contact_document, ensure_sales_folder, find_sales_folder,
)
from employee_registry.folders import ensure_employee_folder
from employee_registry.persistence import EmployeeStore
from inspection_front_end.job_service import is_job_workbook
from inspection_front_end.plan_service import is_plan_workbook
from inspection_tools.certificates import CALIBRATION_CERTIFICATES_FOLDER
from job_traveler.folders import ensure_job_folder_by_id, job_target
from job_traveler.persistence import JobStore
from material_certificates.inspection_links import InspectionLinkStore
from material_certificates.persistence import LABELS_FOLDER
from part_builder.folders import ensure_part_build_folder_by_id, part_build_target
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.folders import ensure_purchase_order_folder_by_id, purchase_order_target
from po_builder.persistence import PurchaseOrderStore
from qms_common.database import Connection, DatabaseError, begin_write, get_database_target, open_connection
from qms_common.document_records import INBOX_TYPES
from qms_common.document_store import (
    CUSTOMERS_FOLDER, DOCUMENT_PACKETS_FOLDER, DRAWINGS_FOLDER, FINANCE_FOLDER, INBOX_FOLDER, INSPECTION_PLAN_FOLDER,
    JOBS_FOLDER, MATERIAL_CERTS_FOLDER, MAX_DOCUMENT_BYTES, PRODUCTION_FOLDER, PROGRAMS_FOLDER, RECYCLE_FOLDER_NAME,
    TEMPLATES_FOLDER,
    DocumentRootNotConfigured, DocumentRootUnavailable, DocumentStoreError, current_document_root, ensure_folder,
    FolderTag, file_sha256, is_document_root, is_system_file, list_documents, move_to_recycle, publish_staged, purge_recycle,
    read_folder_tag, read_root_marker, rename_no_overwrite, safe_file_name, sanitize_component, to_absolute,
)
from qms_common.documents import suggested_folder
from qms_common.record_folders import (
    CUSTOMER, EMPLOYEE, JOB, PART_BUILD, PURCHASE_ORDER, get_record_folder, locate_record_folder,
    move_folder_links, planned_move, rename_folder,
)

from . import accounts, audit, auth, server_routes
from .access import INBOX_NEEDS_SCREENS, INBOX_SCREENS
from .server_routes import (
    ADMIN, CERTS, CRYSTAL_BALL, CUSTOMERS, EMPLOYEES, EXPENSES, FINANCE, INVOICES, JOBS, METROLOGY, ORDERS,
    PART_BUILDER, PLANNER, QUALITY, QUOTES, SALES, SCHEDULE, TOOLING,
)

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = MAX_DOCUMENT_BYTES
EMPLOYEES_FOLDER = "500 EMPLOYEES"
SHOP_FLOOR_PACKETS = "SHOP FLOOR"
# Where a shop keeps its SQLite database, backups and drafts when they sit inside the document folder.
DATABASE_FOLDER = "000 DATABASE"
_DATABASE_SUFFIXES = tuple(
    suffix + extra for suffix in (".sqlite3", ".sqlite", ".db") for extra in ("", "-wal", "-shm", "-journal")
)
_CHUNK = 1024 * 1024
_STAGED_PREFIX = ".open-erp-copy-"
_STALE_STAGED_SECONDS = 24 * 60 * 60
_SHA256_LENGTH = 64
_INVALID_CHARACTERS = frozenset('<>:"|?*')

READ, WRITE, MANAGE = "read", "write", "manage"
_VERBS = {READ: "open", WRITE: "add or change files in", MANAGE: "rename, move or delete"}
_LOOK_UP = object()

T = TypeVar("T")


@dataclass(frozen=True)
class Area:
    """Who may use one part of the document folder, by the screens (module ids) a role opens.

    ``read`` of None means every business role. Write is adding files, sending back changes and
    making folders; manage is renaming, moving and deleting. Files cannot be redacted, so both the
    area and the screen granting access must be safe for a person without Prices.
    """

    name: str
    read: frozenset[str] | None
    write: frozenset[str] = frozenset()
    manage: frozenset[str] = frozenset()
    audit_downloads: bool = False
    price_free: bool = False

    def allows(self, role: accounts.AccessRole, level: str) -> bool:
        if not self.price_free and not role.sees_prices:
            return False
        screens = {READ: self.read, WRITE: self.write, MANAGE: self.manage}[level]
        return screens is None or any(server_routes.can_open_screen(role, screen) for screen in screens)


def _on(*screens: str) -> frozenset[str]:
    return frozenset(screens)


_OFFICE = _on(CUSTOMERS, PART_BUILDER, QUOTES, ORDERS, INVOICES)
_PART_READERS = _on(PART_BUILDER, QUOTES, ORDERS, JOBS, INVOICES, SCHEDULE, QUALITY, CRYSTAL_BALL, PLANNER, TOOLING)
_FINANCE = _on(FINANCE, EXPENSES)

OFFICE_FILES = Area("office files", _OFFICE, _OFFICE, _OFFICE)
SALES_FILES = Area("Sales files", _on(SALES), _on(SALES), _on(SALES), audit_downloads=True)
DRAWINGS = Area("drawings", _PART_READERS, _on(PART_BUILDER), _on(PART_BUILDER), price_free=True)
# Quality Builder saves plans, ballooned drawings and inspection records; machinists send back programs.
PART_FILES = Area("part files", _PART_READERS, _on(PART_BUILDER, QUALITY, JOBS), _on(PART_BUILDER), price_free=True)
TRAVELER_PACKETS = Area("traveler packets", PART_FILES.read, PART_FILES.write, PART_FILES.manage)
PRICING = Area("pricing analyses", _on(CRYSTAL_BALL, QUOTES), _on(CRYSTAL_BALL), _on(CRYSTAL_BALL))
QUOTE_FILES = Area("quotes", _on(QUOTES), _on(QUOTES), _on(QUOTES))
ORDER_FILES = Area("orders", _on(ORDERS, INVOICES), _on(ORDERS), _on(ORDERS))
INVOICE_FILES = Area("invoices", _on(INVOICES), _on(INVOICES), _on(INVOICES))
# Certificates change only through their own screens, which check and record each file.
MATERIAL_CERTS = Area("material certificates", _on(CERTS, QUALITY, JOBS, PLANNER), price_free=True)
# Material tags are made from a certificate (in a Labels folder beside it) and can be made again.
MATERIAL_LABELS = Area("material labels", _on(CERTS, QUALITY, JOBS, PLANNER), _on(CERTS), _on(CERTS), price_free=True)
CALIBRATION_CERTS = Area("calibration certificates", _on(METROLOGY, QUALITY), price_free=True)
QUALITY_FILES = Area("quality files", _on(METROLOGY, QUALITY), _on(METROLOGY), _on(METROLOGY), price_free=True)
FINANCE_FILES = Area("finance files", _FINANCE, _FINANCE, _FINANCE, audit_downloads=True)
EMPLOYEE_FILES = Area("employee files", _on(EMPLOYEES), _on(EMPLOYEES), _on(EMPLOYEES), audit_downloads=True)
MATERIAL_PLANS = Area("material plans", _on(PLANNER), _on(PLANNER), _on(PLANNER))
TOOL_SHEETS = Area("tool build sheets", _on(TOOLING, JOBS), _on(TOOLING), _on(TOOLING))
PRODUCTION_FILES = Area("production files", _on(PLANNER, TOOLING), _on(PLANNER, TOOLING), _on(PLANNER, TOOLING))
TEMPLATES = Area("templates", None, _on(ADMIN), _on(ADMIN), price_free=True)


def _key(name: str) -> str:
    """Folder names compare as Windows does, whatever the server's file system."""
    return unicodedata.normalize("NFC", name).strip().casefold()


_PART_SECTIONS = {_key("PARTS"), _key(INSPECTION_PLAN_FOLDER)}
_PACKETS = _key(DOCUMENT_PACKETS_FOLDER)
_REVISION_FOLDERS = {_key(name) for name in (DRAWINGS_FOLDER, PROGRAMS_FOLDER, INSPECTION_PLAN_FOLDER, JOBS_FOLDER)}
_CUSTOMER_SECTIONS = {_key("QUOTES"): QUOTE_FILES, _key("ORDERS"): ORDER_FILES, _key("INVOICES"): INVOICE_FILES}
_PRODUCTION_SECTIONS = {_key("MATERIAL PLANS"): MATERIAL_PLANS, _key("TOOL BUILD SHEETS"): TOOL_SHEETS}
_QUALITY_FOLDER, _CALIBRATION_SECTION = (_key(part) for part in CALIBRATION_CERTIFICATES_FOLDER.parts)


def area_for(parts: Sequence[str]) -> Area:
    """The area a path inside the document folder belongs to; no parts is the folder itself."""
    names = [_key(part) for part in parts]
    top = names[0] if names else ""
    section = names[1] if len(names) > 1 else ""
    if top == _key(CUSTOMERS_FOLDER):
        if _key(PRICING_FOLDER) in names:
            return PRICING
        customer_section = names[2] if len(names) > 2 else ""
        if customer_section in _PART_SECTIONS:
            first = next((name for name in names[3:] if name in _REVISION_FOLDERS), None)
            if first == _key(DRAWINGS_FOLDER):
                return DRAWINGS
            # Existing packets can include quotes and orders. Only the separately filed shop
            # copies were gathered with the price-free file rules.
            for parent, child in zip(names[3:], names[4:]):
                if parent == _PACKETS and child != _key(SHOP_FLOOR_PACKETS):
                    return TRAVELER_PACKETS
            return PART_FILES
        return _CUSTOMER_SECTIONS.get(customer_section, OFFICE_FILES)
    if top == _key(MATERIAL_CERTS_FOLDER):
        return MATERIAL_LABELS if _key(LABELS_FOLDER) in names[1:] else MATERIAL_CERTS
    if top == _key(FINANCE_FOLDER):
        return FINANCE_FILES
    if top == _key(PRODUCTION_FOLDER):
        return _PRODUCTION_SECTIONS.get(section, PRODUCTION_FILES)
    if top == _QUALITY_FOLDER:
        return CALIBRATION_CERTS if section == _CALIBRATION_SECTION else QUALITY_FILES
    if top == _key(EMPLOYEES_FOLDER):
        return EMPLOYEE_FILES
    if top == _key(SALES_FOLDER):
        return SALES_FILES
    if top == _key(TEMPLATES_FOLDER):
        return TEMPLATES
    return OFFICE_FILES


class FileEntryOut(BaseModel):
    name: str
    kind: Literal["file", "folder"]
    size: int | None
    modified: str


class FolderListOut(BaseModel):
    path: str
    entries: list[FileEntryOut]


class FileInfoOut(FileEntryOut):
    path: str
    sha256: str | None


class SavedFileOut(BaseModel):
    path: str
    sha256: str
    size: int
    created: bool


class ReplacedFileOut(BaseModel):
    path: str
    sha256: str
    size: int
    changed: bool
    recycled: str | None


class FolderIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)


class FolderOut(BaseModel):
    path: str
    created: bool


class MoveIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    to: str = Field(min_length=1, max_length=1024)


class MovedOut(BaseModel):
    path: str


class DeletedOut(BaseModel):
    path: str
    recycled: str


class RecordFolderIn(BaseModel):
    record_type: str = Field(min_length=1, max_length=40)
    record_id: str = Field(min_length=1, max_length=128)


class RecordFolderOut(BaseModel):
    path: str | None
    created: bool


class RecordFolderMove(RecordFolderIn, MoveIn):
    root_id: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=256)


class PartDrawingsIn(BaseModel):
    source_id: str = Field(min_length=1, max_length=128)
    customer: str
    part_number: str
    revision: str


class CopyDrawingIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    build_id: str = Field(min_length=1, max_length=128)


class InboxFileIn(RecordFolderIn):
    path: str = Field(min_length=1, max_length=1024)


class InboxRecycleIn(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    filed_path: str = Field(min_length=1, max_length=1024)


def _detail(kind: str, message: str, **extra: object) -> dict[str, object]:
    return {"error": kind, "message": message, **extra}


def _invalid(message: str) -> HTTPException:
    return HTTPException(400, _detail("invalid", message))


def _not_found(path: str) -> HTTPException:
    return HTTPException(404, _detail("not_found", f"Nothing named {path} is in the document folder."))


@contextmanager
def _file_errors() -> Iterator[None]:
    try:
        yield
    except HTTPException:
        raise
    except DocumentRootNotConfigured as error:
        raise HTTPException(409, _detail("no_folder", str(error))) from error
    except DocumentRootUnavailable as error:
        raise HTTPException(503, _detail("unavailable", str(error))) from error
    except DocumentStoreError as error:
        raise HTTPException(409, _detail("document", str(error))) from error
    except FileExistsError as error:
        raise HTTPException(409, _detail("exists", "Something already has that name. Refresh and try again.")) from error
    except FileNotFoundError as error:
        raise HTTPException(404, _detail("not_found", "The file or folder is no longer there. Refresh.")) from error
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Could not read the document folder setting")
        raise HTTPException(503, _detail("unavailable", "The server could not read its document folder setting.")) from error
    except OSError as error:
        logger.exception("Document folder operation failed")
        raise HTTPException(503, _detail("unavailable", "The server could not reach the document folder.")) from error


def _root() -> Path:
    return current_document_root().resolve()


def _parts(path: str) -> tuple[str, ...]:
    text = path.replace("\\", "/")
    if PurePosixPath(text).is_absolute() or PureWindowsPath(path).anchor or any(ord(char) < 32 for char in text):
        raise _invalid("Use a path inside the document folder, such as 100 CUSTOMERS/... .")
    parts = tuple(part for part in text.split("/") if part not in ("", "."))
    if ".." in parts:
        raise _invalid("A document path cannot go up a folder (..).")
    # Windows drops a trailing dot or space and reads ':' as a stream, so such a name could reach a
    # different file than the one checked.
    for part in parts:
        if part != part.rstrip(". ") or any(char in _INVALID_CHARACTERS for char in part):
            raise _invalid(f"'{part}' is not a valid file or folder name.")
    return parts


def _locate(root: Path, path: str) -> tuple[tuple[str, ...], Path]:
    """A path's real location and its real names, which every check uses."""
    parts = _parts(path)
    if any(is_system_file(part) for part in parts):
        raise _not_found(path)
    if not parts:
        return parts, root
    try:
        resolved = to_absolute(root, "/".join(parts)).resolve()
    except DocumentStoreError as error:
        raise _invalid(str(error)) from error
    real = resolved.relative_to(root).parts
    if not real or any(is_system_file(part) for part in real):
        raise _not_found(path)
    return real, resolved


def _locate_new(root: Path, path: str) -> tuple[tuple[str, ...], Path]:
    """Like _locate, keeping the requested last name, such as a new name differing only in case."""
    _locate(root, path)
    parts = _parts(path)
    parent_parts, parent = _locate(root, "/".join(parts[:-1])) if len(parts) > 1 else ((), root)
    return (*parent_parts, parts[-1]), parent / parts[-1]


def _within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _database_file() -> Path | None:
    try:
        target = get_database_target()
    except (DatabaseError, OSError):
        return None
    return target.expanduser().resolve() if isinstance(target, Path) else None


def is_database_path(parts: Sequence[str]) -> bool:
    """Recognize the reserved database area and loose SQLite copies on either host OS."""
    names = [_key(part) for part in parts]
    return (bool(names) and names[0] == _key(DATABASE_FOLDER)) or any(
        name.endswith(_DATABASE_SUFFIXES) for name in names
    )


def _sealed(root: Path, path: Path, parts: Sequence[str], database: Path | None) -> bool:
    """The database, its backups and drafts, and any SQLite copy are never served."""
    if is_database_path(parts):
        return True
    if database is None or not _within(database, root):
        return False
    resolved = path.resolve()
    if database.parent != root:
        return _within(resolved, database.parent)
    # Beside the database in the folder itself: its backups and drafts folders share its name.
    inside = resolved.relative_to(root).parts if _within(resolved, root) else ()
    # Sales is a document area even beside a database named Sales.sqlite3. Sales_backups stays sealed.
    if inside and _key(inside[0]) == _key(SALES_FOLDER) and resolved != database:
        return False
    return bool(inside) and inside[0].casefold().startswith(database.stem.casefold())


def _require(
    role: accounts.AccessRole | None, root: Path, path: Path, parts: Sequence[str], level: str,
    database: Path | None | object = _LOOK_UP,
) -> Area:
    if _sealed(root, path, parts, _database_file() if database is _LOOK_UP else database):  # type: ignore[arg-type]
        raise HTTPException(403, _detail("sealed", "Open ERP's database files are not shared through the document folder."))
    area = area_for(parts)
    if role is not None and not area.allows(role, level):
        raise HTTPException(403, _detail("forbidden", f"Your business role cannot {_VERBS[level]} {area.name} on this server."))
    return area


def checked_area_path(
    role: accounts.AccessRole | None, root: Path, key: str, level: str, area: Area,
) -> Path:
    parts, path = _locate(root, key)
    if _require(role, root, path, parts, level) is not area or path != root.joinpath(*_parts(key)):
        raise _invalid(f"Choose a location in {area.name}.")
    return path


def _descendants(folder: Path) -> Iterator[tuple[str, ...]]:
    """Every file and folder inside ``folder``, as parts below it, skipping Open ERP's own files."""
    for directory, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if not is_system_file(name)]
        below = Path(directory).relative_to(folder).parts
        for name in (*folders, *files):
            if not is_system_file(name):
                yield (*below, name)


def _require_tree(
    role: accounts.AccessRole | None, root: Path, path: Path, parts: tuple[str, ...], level: str,
) -> None:
    """Renaming, moving or deleting a folder needs access to everything inside it."""
    database = _database_file()
    _require(role, root, path, parts, level, database)
    if path.is_dir():
        for below in _descendants(path):
            _require(role, root, path.joinpath(*below), parts + below, level, database)


def _check_new_names(root: Path, parts: Sequence[str]) -> None:
    """Folders and files this request creates need names every computer can use."""
    current = root
    for part in parts:
        current = current / part
        if current.exists():
            continue
        try:
            clean = sanitize_component(part, limit=120) == part and not is_system_file(part)
        except DocumentStoreError:
            clean = False
        if not clean:
            raise _invalid(f"'{part}' cannot be used as a folder or file name on every computer.")


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _modified(stat: os.stat_result) -> str:
    return datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds")


def _entry(name: str, path: Path) -> FileEntryOut:
    stat = path.stat()
    folder = path.is_dir()
    return FileEntryOut(
        name=name, kind="folder" if folder else "file", size=None if folder else stat.st_size, modified=_modified(stat),
    )


def _info(root: Path, target: Path) -> FileInfoOut:
    entry = _entry(target.name, target)
    return FileInfoOut(
        **entry.model_dump(), path=_relative(root, target),
        sha256=file_sha256(target) if entry.kind == "file" else None,
    )


def _version(value: str | None) -> str:
    text = (value or "").strip().removeprefix("W/").strip('"').lower()
    if len(text) != _SHA256_LENGTH or any(char not in "0123456789abcdef" for char in text):
        raise HTTPException(428, _detail(
            "version_required", "Include the document version (If-Match sha256) you received.",
        ))
    return text


def _too_large() -> HTTPException:
    return HTTPException(413, _detail(
        "too_large", f"Files over {MAX_FILE_BYTES // (1024 * 1024)} MB cannot be stored in the document folder.",
    ))


async def _receive(request: Request, root: Path) -> tuple[Path, str, int]:
    """Stream the request body into a hidden staged file in the folder; returns it, its sha256 and size."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_FILE_BYTES:
        raise _too_large()
    staged = root / f"{_STAGED_PREFIX}{uuid4().hex}.tmp"
    digest = hashlib.sha256()
    size = 0
    buffer = bytearray()
    try:
        handle = await run_in_threadpool(staged.open, "xb")
        try:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise _too_large()
                digest.update(chunk)
                buffer += chunk
                if len(buffer) >= _CHUNK:
                    await run_in_threadpool(handle.write, bytes(buffer))
                    buffer.clear()
            if buffer:
                await run_in_threadpool(handle.write, bytes(buffer))
        finally:
            await run_in_threadpool(handle.close)
        sent = request.headers.get("x-content-sha256", "").strip().lower()
        if sent and sent != digest.hexdigest():
            raise HTTPException(400, _detail("damaged", "The file changed on its way to the server. Try again."))
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged, digest.hexdigest(), size


class _Unchanged(Exception):
    """Nothing needed changing: answer with this result and record nothing."""

    def __init__(self, result: object) -> None:
        super().__init__()
        self.result = result


def _apply(
    request: Request, role: accounts.AccessRole | None, action: str,
    change: Callable[[Callable[[list[str]], None]], T],
) -> T:
    """Make one change. On a server it runs in a database transaction and ``change`` calls
    ``record(targets)`` for its audit entry, before touching any file where it can, so a failed
    record stops the change. Raising ``_Unchanged`` answers without recording anything."""
    try:
        if role is None:
            return change(lambda targets: None)
        with open_connection() as connection:
            begin_write(connection)
            return change(
                lambda targets: audit.business_before_commit(request, role, action, targets)(connection),
            )
    except _Unchanged as unchanged:
        return unchanged.result  # type: ignore[return-value]
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Could not record the document change %s", action)
        raise HTTPException(503, _detail(
            "unavailable", "The server could not record this change. Refresh before trying again.",
        )) from error


def _tidy(root: Path) -> None:
    """Empty recycle days past their 90 days, and uploads or drawn documents left behind by a dropped
    connection or a stopped server."""
    try:
        purge_recycle(root)
        stale = time.time() - _STALE_STAGED_SECONDS
        for staged in root.glob(f"{_STAGED_PREFIX}*"):
            if staged.lstat().st_mtime >= stale:
                continue
            if staged.is_dir() and not staged.is_symlink():
                shutil.rmtree(staged, ignore_errors=True)
            else:
                staged.unlink(missing_ok=True)
    except (DocumentStoreError, OSError):
        logger.warning("Could not tidy the document folder's recycle area", exc_info=True)


def _download_name(name: str) -> str:
    quoted = quote(name)
    return f"attachment; filename*=utf-8''{quoted}" if quoted != name else f'attachment; filename="{name}"'


def _publish_add(
    root: Path, folder: Path, name: str, staged: Path, sha256: str, record: Callable[[list[str]], None],
) -> SavedFileOut:
    size = staged.stat().st_size
    published = publish_staged(staged, folder, name, sha256)
    saved = SavedFileOut(path=_relative(root, published.path), sha256=sha256, size=size, created=not published.reused)
    if published.reused:
        raise _Unchanged(saved)
    # The numbered name is only known once published, so a failed record removes the new file.
    try:
        record([saved.path])
    except BaseException:
        published.path.unlink(missing_ok=True)
        raise
    return saved


def _employee_folder(root: Path, employee_id: str) -> Path:
    employee = EmployeeStore.load(employee_id)
    if employee is None:
        raise DocumentStoreError("This employee is not saved in the database.")
    return ensure_employee_folder(root, employee)


# A saved record's own folder: the area it is expected in and how it is made on first use.
_RECORDS: dict[str, tuple[Area, Callable[[Path, str], Path]]] = {
    CUSTOMER: (OFFICE_FILES, ensure_customer_folder_by_id),
    PART_BUILD: (PART_FILES, ensure_part_build_folder_by_id),
    PURCHASE_ORDER: (ORDER_FILES, ensure_purchase_order_folder_by_id),
    JOB: (PART_FILES, ensure_job_folder_by_id),
    EMPLOYEE: (EMPLOYEE_FILES, _employee_folder),
}


def _record_area(role: accounts.AccessRole | None, record_type: str, level: str) -> Callable[[Path, str], Path]:
    """The record type's folder maker, once the person may use that kind of folder at all."""
    if record_type not in _RECORDS:
        raise _invalid(f"Open ERP keeps no folder for '{record_type}' records.")
    area, ensure = _RECORDS[record_type]
    if role is not None and not area.allows(role, level):
        raise HTTPException(403, _detail("forbidden", f"Your business role cannot {_VERBS[level]} {area.name} on this server."))
    return ensure


def _record_path(role: accounts.AccessRole | None, root: Path, folder: Path, level: str) -> str:
    """A record folder's path inside the document folder, checked where it really is (it may have moved)."""
    resolved = folder.resolve()
    if resolved == root or not _within(resolved, root):
        raise DocumentStoreError("This record's folder is outside the document folder. Move it back inside.")
    parts, located = _locate(root, _relative(root, resolved))
    _require(role, root, located, parts, level)
    return "/".join(parts)


_MOVE_VERSIONS = {
    CUSTOMER: "SELECT updated_at FROM customers WHERE id=?",
    PART_BUILD: "SELECT updated_at FROM part_builds WHERE id=?",
    PURCHASE_ORDER: (
        "SELECT p.updated_at || ':' || COALESCE(b.updated_at, '') FROM purchase_orders p "
        "LEFT JOIN purchase_orders b ON b.id=p.blanket_order_id WHERE p.id=?"
    ),
    JOB: (
        "SELECT j.updated_at || ':' || COALESCE(p.updated_at, '') || ':' || COALESCE(b.updated_at, '') "
        "FROM jobs j LEFT JOIN purchase_orders p ON p.id=j.purchase_order_id "
        "LEFT JOIN part_builds b ON b.id=j.part_build_id WHERE j.id=?"
    ),
}


def _move_version(connection: Connection, kind: str, key: str) -> str:
    """Check the saved inputs again under the write lock without opening another store connection."""
    row = connection.execute(_MOVE_VERSIONS[kind], (key,)).fetchone()
    if row is None:
        raise DocumentStoreError("The saved record for this folder no longer exists.")
    return row[0]


def _record_target(root: Path, kind: str, key: str) -> PurePosixPath:
    if kind == CUSTOMER:
        customer = CustomerStore.load(key)
        if customer is not None:
            return default_customer_folder(customer)
    elif kind == PART_BUILD:
        build = PartBuildStore.load(key)
        if build is not None:
            return part_build_target(root, build)
    elif kind == PURCHASE_ORDER:
        order = PurchaseOrderStore.load(key)
        if order is not None:
            return purchase_order_target(root, order)
    elif kind == JOB:
        job = JobStore.load(key)
        if job is not None:
            return job_target(root, job)
    raise DocumentStoreError("The saved record for this folder no longer exists.")


def _check_move_access(
    role: accounts.AccessRole | None, root: Path, source: Path, destination: Path,
) -> None:
    source_parts = source.relative_to(root).parts
    parts = destination.relative_to(root).parts
    if source.is_dir() and len(source_parts) == 1:
        raise HTTPException(403, _detail("layout", "The top folders are the document folder's layout."))
    if source.is_dir() and _within(destination.resolve(), source.resolve()):
        raise _invalid("A folder cannot be moved inside itself.")
    _require_tree(role, root, source, source_parts, MANAGE)
    _require(role, root, destination, parts, WRITE)
    if source.is_dir():
        for below in _descendants(source):
            _require(role, root, destination.joinpath(*below), parts + below, WRITE)
    _check_new_names(root, parts)


def _record_move_plan(
    role: accounts.AccessRole | None, root: Path, kind: str, key: str, confirmed: RecordFolderMove | None = None,
) -> RecordFolderMove | None:
    if kind not in _MOVE_VERSIONS:
        raise _invalid("Choose a contact, part build, purchase order or job.")
    _record_area(role, kind, MANAGE)
    with open_connection() as connection:
        link = get_record_folder(kind, key, connection=connection)
        if not link:
            return None
        version = _move_version(connection, kind, key)
    if confirmed is not None:
        # Check before lookup: locate_record_folder can adopt an untagged replacement.
        if (link != confirmed.path or version != confirmed.version or not is_document_root(root, confirmed.root_id)
                or read_folder_tag(_locate(root, link)[1]) != FolderTag(kind, key)):
            raise DocumentStoreError("The record or its folder changed. Refresh before moving it.")
    target = _record_target(root, kind, key)
    move = planned_move(root, kind, key, target)
    if move is None:
        return None
    source, destination = move
    path = _record_path(role, root, source, MANAGE)
    if source != root / path or _locate(root, target.as_posix())[1] != destination:
        raise _invalid("Record folders cannot be moved through redirected paths.")
    if confirmed is None:
        _check_move_access(role, root, source, destination)
    marker = read_root_marker(root)
    if marker is None:
        raise DocumentStoreError("The document root marker is missing or invalid.")
    return RecordFolderMove(
        record_type=kind, record_id=key, path=path, to=target.as_posix(), root_id=marker.root_id, version=version,
    )


def _move_record_folder(request: Request, role: accounts.AccessRole | None, root: Path, move: RecordFolderMove) -> None:
    """Keep the link updates and audit in one transaction. Rename last, undoing it if commit fails."""
    kind, key = move.record_type, move.record_id
    source, destination = root / move.path, root / move.to
    renamed = False
    try:
        with open_connection() as connection:
            begin_write(connection)
            if (not is_document_root(root, move.root_id) or _move_version(connection, kind, key) != move.version
                    or get_record_folder(kind, key, connection=connection) != move.path
                    or _locate(root, move.path)[1] != source or _locate(root, move.to)[1] != destination
                    or read_folder_tag(source) != FolderTag(kind, key) or os.path.lexists(destination)):
                raise DocumentStoreError("The record or its folder changed. Refresh before moving it.")
            _check_move_access(role, root, source, destination)
            if role is not None:
                audit.business_before_commit(request, role, "file.move", [move.path, move.to])(connection)
            move_folder_links(kind, key, move.path, move.to, connection=connection)
            InspectionLinkStore.move_folder(connection, move.path, move.to)
            ensure_folder(root, PurePosixPath(move.to).parent)
            rename_folder(source, destination)
            renamed = True
    except (DatabaseError, sqlite3.Error, OSError) as error:
        if renamed:
            rename_folder(destination, source)
        if isinstance(error, (DatabaseError, sqlite3.Error)):
            logger.exception("Could not save the record folder move")
            raise HTTPException(503, _detail(
                "unavailable", "The server could not save the folder links. Refresh before trying again.",
            )) from error
        raise


def _sales_documents(role: accounts.AccessRole | None, root: Path, key: str) -> tuple[Customer, Path | None]:
    checked_area_path(role, root, SALES_FOLDER, READ, SALES_FILES)
    customer = CustomerStore.load(key)
    if customer is None or not customer.is_customer:
        raise DocumentStoreError("This customer is no longer in Sales. Refresh the customer list.")
    folder = find_sales_folder(root, key)
    if folder is not None:
        checked_area_path(role, root, _relative(root, folder), READ, SALES_FILES)
    else:
        # The old SQLite layout can also arrive inside a complete copy of the Drive tree.
        database = _database_file()
        previous = {root / DATABASE_FOLDER}
        if database is not None:
            previous.add(database.parent)
        if any(find_sales_folder(parent, key) for parent in previous if parent != root):
            raise DocumentStoreError(
                "This customer's older Sales files have not been copied into the workspace Sales folder. "
                "Ask an administrator to transfer the tagged folder before continuing."
            )
    return customer, folder


def _ensure_sales_path(
    request: Request, role: accounts.AccessRole | None, root: Path, key: str,
) -> tuple[str, bool]:
    customer, existing = _sales_documents(role, root, key)
    if existing is not None:
        return _record_path(role, root, existing, WRITE), False

    # Check the tags again under the write lock: two first uploads must not create two folders.
    with open_connection() as connection:
        begin_write(connection)
        if _move_version(connection, CUSTOMER, key) != customer.updated_at:
            raise DocumentStoreError("This customer changed. Refresh the customer list and try again.")
        created = False

        def before_create(folder: Path) -> None:
            nonlocal created
            relative = _relative(root, folder)
            checked_area_path(role, root, relative, WRITE, SALES_FILES)
            _check_new_names(root, folder.relative_to(root).parts)
            if role is not None:
                audit.business_before_commit(request, role, "file.make_folder", [relative])(connection)
            created = True

        folder = ensure_sales_folder(root, customer, before_create=before_create)
        return _record_path(role, root, folder, WRITE), created


def _ensure_record_path(
    request: Request, role: accounts.AccessRole | None, root: Path, body: RecordFolderIn,
) -> tuple[str, bool]:
    if body.record_type == SALES_CUSTOMER:
        return _ensure_sales_path(request, role, root, body.record_id)
    ensure = _record_area(role, body.record_type, WRITE)
    existing = locate_record_folder(root, body.record_type, body.record_id)
    if existing is not None:
        # Check a moved folder before its maker restores any missing subfolders.
        _record_path(role, root, existing, WRITE)
    # The folder makers link the folder on their own connection, before _apply takes the write lock.
    path = _record_path(role, root, ensure(root, body.record_id), WRITE)
    if role is not None and existing is None:
        _apply(request, role, "file.make_folder", lambda record: record([path]))
    return path, existing is None


def _inbox_source(role: accounts.AccessRole | None, root: Path, path: str, level: str) -> Path:
    parts, source = _locate(root, path)
    if len(parts) < 2 or parts[0] != INBOX_FOLDER or source != root.joinpath(*_parts(path)):
        raise _invalid("Select a file inside the Document Inbox.")
    _require(role, root, source, parts, level)
    if not source.is_file():
        raise _not_found(path)
    return source


@contextmanager
def _staged_copy(root: Path, source: Path) -> Iterator[Path]:
    if source.stat().st_size > MAX_FILE_BYTES:
        raise _too_large()
    staged = root / f"{_STAGED_PREFIX}{uuid4().hex}.tmp"
    try:
        shutil.copy2(source, staged)
        yield staged
    finally:
        staged.unlink(missing_ok=True)


def _check_copy_version(path: Path, expected: str, *, inbox: bool = False) -> None:
    current = file_sha256(path)
    if current != expected:
        message = ("The document has changed. The inbox file was kept. Refresh before filing again."
                   if inbox else "The drawing has changed since Save As started. Check the original before adding it.")
        raise HTTPException(412, _detail("changed", message, sha256=current))


def register(app: FastAPI, *, server: bool) -> None:
    """Add the file routes. On a server they are registered before the shared routes, as they check
    each path's area themselves (see server_routes)."""

    def role_of(request: Request) -> accounts.AccessRole | None:
        return auth.require_role(request) if server else None

    def drawing_role(request: Request) -> accounts.AccessRole | None:
        role = role_of(request)
        if role is not None and not DRAWINGS.allows(role, WRITE):
            raise HTTPException(403, _detail("forbidden", "Copying drawings requires Part Builder access."))
        return role

    def inbox_role(request: Request) -> accounts.AccessRole | None:
        role = role_of(request)
        if role is not None and not all(server_routes.can_open_screen(role, screen) for screen in INBOX_SCREENS):
            raise HTTPException(403, _detail("forbidden", INBOX_NEEDS_SCREENS))
        return role

    @app.get("/v1/files/list")
    def list_folder(request: Request, path: Annotated[str, Query(max_length=1024)] = "") -> FolderListOut:
        role = role_of(request)
        with _file_errors():
            root = _root()
            database = _database_file()
            parts, folder = _locate(root, path)
            _require(role, root, folder, parts, READ, database)
            if not folder.is_dir():
                raise _not_found(path)
            entries = []
            for child in folder.iterdir():
                child_parts = (*parts, child.name)
                if is_system_file(child.name) or _sealed(root, child, child_parts, database):
                    continue
                if role is not None and not area_for(child_parts).allows(role, READ):
                    continue
                try:
                    entries.append(_entry(child.name, child))
                except OSError:
                    continue
        entries.sort(key=lambda entry: (entry.kind != "folder", entry.name.casefold()))
        return FolderListOut(path="/".join(parts), entries=entries)

    @app.get("/v1/files/info")
    def file_info(request: Request, path: Annotated[str, Query(min_length=1, max_length=1024)]) -> FileInfoOut:
        role = role_of(request)
        with _file_errors():
            root = _root()
            parts, target = _locate(root, path)
            _require(role, root, target, parts, READ)
            if not parts or not target.exists():
                raise _not_found(path)
            return _info(root, target)

    @app.get("/v1/files/content")
    def download(request: Request, path: Annotated[str, Query(min_length=1, max_length=1024)]) -> StreamingResponse:
        role = role_of(request)
        with _file_errors():
            root = _root()
            parts, target = _locate(root, path)
            area = _require(role, root, target, parts, READ)
            if not target.is_file():
                raise _not_found(path)
            handle = target.open("rb")
            try:
                size = os.fstat(handle.fileno()).st_size
                digest = hashlib.sha256()
                for block in iter(lambda: handle.read(_CHUNK), b""):
                    digest.update(block)
                handle.seek(0)
                if role is not None and area.audit_downloads:
                    _apply(request, role, "file.download", lambda record: record(["/".join(parts)]))
            except BaseException:
                handle.close()
                raise

        def chunks() -> Iterator[bytes]:
            remaining = size
            try:
                while remaining > 0:
                    block = handle.read(min(_CHUNK, remaining))
                    if not block:
                        break
                    remaining -= len(block)
                    yield block
            finally:
                handle.close()

        sha256 = digest.hexdigest()
        return StreamingResponse(
            chunks(), media_type=mimetypes.guess_type(target.name)[0] or "application/octet-stream",
            headers={
                "Content-Length": str(size), "ETag": f'"{sha256}"', "X-Content-SHA256": sha256,
                "Content-Disposition": _download_name(target.name), "Cache-Control": "no-store",
            },
        )

    @app.get("/v1/files/sales-notes")
    def sales_notes(request: Request, record_id: Annotated[str, Query(min_length=1, max_length=128)]) -> Response:
        """Export the saved default notes, or a new template without creating a workspace file."""
        role = role_of(request)
        with _file_errors():
            root = _root()
            customer, folder = _sales_documents(role, root, record_id)
            if folder is not None:
                notes = [path for path in folder.iterdir() if _key(path.name) == _key(NOTES_NAME)]
                if len(notes) > 1:
                    raise DocumentStoreError("More than one file matches the default customer notes name.")
                if notes:
                    relative = _relative(root, notes[0])
                    checked_area_path(role, root, relative, READ, SALES_FILES)
                    return download(request, relative)
            content = contact_document(customer)
            if role is not None:
                _apply(request, role, "file.download", lambda record: record([f"{SALES_CUSTOMER}:{record_id}"]))
            return Response(
                content, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={
                    "Content-Disposition": _download_name(NOTES_NAME), "Cache-Control": "no-store",
                    "X-Content-SHA256": hashlib.sha256(content).hexdigest(),
                },
            )

    @app.post("/v1/files/content", status_code=201)
    async def add_file(
        request: Request, response: Response, path: Annotated[str, Query(min_length=1, max_length=1024)],
    ) -> SavedFileOut:
        """Add a file; the body is its bytes. A taken name gets -02, -03...; identical content is reused."""
        role = role_of(request)

        def prepare() -> tuple[Path, tuple[str, ...]]:
            root = _root()
            if not _parts(path):
                raise _invalid("Name the file to add.")
            parts, target = _locate_new(root, path)
            name = safe_file_name(parts[-1])
            parts = (*parts[:-1], name)
            target = target.with_name(name)
            _require(role, root, target, parts, WRITE)
            _check_new_names(root, parts[:-1])
            return root, parts

        with _file_errors():
            root, parts = await run_in_threadpool(prepare)
            staged, sha256, _size = await _receive(request, root)
            try:
                def change(record: Callable[[list[str]], None]) -> SavedFileOut:
                    folder = ensure_folder(root, "/".join(parts[:-1])) if len(parts) > 1 else root
                    return _publish_add(root, folder, parts[-1], staged, sha256, record)

                saved = await run_in_threadpool(_apply, request, role, "file.add", change)
            finally:
                staged.unlink(missing_ok=True)
        response.status_code = 201 if saved.created else 200
        return saved

    @app.put("/v1/files/content")
    async def replace_file(
        request: Request, path: Annotated[str, Query(min_length=1, max_length=1024)],
        if_match: Annotated[str | None, Header()] = None,
    ) -> ReplacedFileOut:
        """Send back a changed file. Refused (412) if it changed since the version in If-Match."""
        role = role_of(request)
        expected = _version(if_match)

        def prepare() -> tuple[Path, tuple[str, ...], Path, str]:
            root = _root()
            parts, target = _locate(root, path)
            _require(role, root, target, parts, WRITE)
            if not parts or not target.is_file():
                raise _not_found(path)
            if is_job_workbook(target):
                raise HTTPException(409, _detail(
                    "inspection_job", "Inspection jobs are changed only in Quality Builder, so your copy was not "
                    "sent. Make the change in Quality Builder instead.",
                ))
            if is_plan_workbook(target):
                raise HTTPException(409, _detail(
                    "inspection_plan", "Use Save Plan in Quality Builder to change a reusable inspection plan.",
                ))
            return root, parts, target, server_routes.signed_in_name(request) or ""

        with _file_errors():
            root, parts, target, by = await run_in_threadpool(prepare)
            relative = "/".join(parts)
            staged, sha256, size = await _receive(request, root)
            try:
                def change(record: Callable[[list[str]], None]) -> ReplacedFileOut:
                    if not target.is_file():
                        raise _not_found(path)
                    current = file_sha256(target)
                    if current != expected:
                        raise HTTPException(412, _detail(
                            "changed", "This file was changed after you opened it, so your copy was not sent. "
                            "Save your copy as a new file, or open the new version and make your changes again.",
                            sha256=current,
                        ))
                    if current == sha256:
                        raise _Unchanged(ReplacedFileOut(
                            path=relative, sha256=sha256, size=size, changed=False, recycled=None,
                        ))
                    record([relative])
                    recycled = move_to_recycle(root, relative, reason="replaced", by=by or None)
                    try:
                        rename_no_overwrite(staged, target)
                    except OSError:
                        entry = root.joinpath(RECYCLE_FOLDER_NAME, *recycled.split("/"))
                        os.rename(entry / target.name, target)
                        shutil.rmtree(entry, ignore_errors=True)
                        raise
                    return ReplacedFileOut(path=relative, sha256=sha256, size=size, changed=True, recycled=recycled)

                replaced = await run_in_threadpool(_apply, request, role, "file.replace", change)
            finally:
                staged.unlink(missing_ok=True)
        if replaced.changed:
            await run_in_threadpool(_tidy, root)
        return replaced

    @app.post("/v1/files/folder")
    def make_folder(body: FolderIn, request: Request, response: Response) -> FolderOut:
        role = role_of(request)
        with _file_errors():
            root = _root()
            parts, target = _locate(root, body.path)
            if not parts:
                raise _invalid("Name the folder to make.")
            _require(role, root, target, parts, WRITE)
            _check_new_names(root, parts)
            relative = "/".join(parts)

            def change(record: Callable[[list[str]], None]) -> FolderOut:
                if target.is_dir():
                    raise _Unchanged(FolderOut(path=relative, created=False))
                if target.exists():
                    raise HTTPException(409, _detail("exists", "A file already has this name."))
                record([relative])
                ensure_folder(root, relative)
                return FolderOut(path=relative, created=True)

            made = _apply(request, role, "file.make_folder", change)
        response.status_code = 201 if made.created else 200
        return made

    @app.post("/v1/files/move")
    def move(body: MoveIn, request: Request) -> MovedOut:
        """Rename or move a file or folder. Nothing already at the new path is replaced."""
        role = role_of(request)
        with _file_errors():
            root = _root()
            source_parts, source = _locate(root, body.path)
            if not _parts(body.to):
                raise _invalid("Name the file or folder to move and its new path.")
            parts, destination = _locate_new(root, body.to)
            if not source_parts:
                raise _invalid("Name the file or folder to move and its new path.")
            if not source.exists():
                raise _not_found(body.path)
            _check_move_access(role, root, source, destination)
            old, new = "/".join(source_parts), "/".join(parts)

            def change(record: Callable[[list[str]], None]) -> MovedOut:
                renaming_case = destination.exists() and os.path.samefile(source, destination)
                if destination.exists() and not renaming_case:
                    raise HTTPException(409, _detail("exists", f"Something is already at {new}."))
                record([old, new])
                if len(parts) > 1:
                    ensure_folder(root, "/".join(parts[:-1]))
                if source.is_dir() or renaming_case:
                    os.rename(source, destination)
                else:
                    rename_no_overwrite(source, destination)
                return MovedOut(path=new)

            return _apply(request, role, "file.move", change)

    @app.delete("/v1/files")
    def delete(request: Request, path: Annotated[str, Query(min_length=1, max_length=1024)]) -> DeletedOut:
        """Move a file or folder to the recycle area, where it is kept for 90 days."""
        role = role_of(request)
        with _file_errors():
            root = _root()
            parts, target = _locate(root, path)
            if not parts or not target.exists():
                raise _not_found(path)
            if target.is_dir() and len(parts) == 1:
                raise HTTPException(403, _detail("layout", "The top folders are the document folder's layout."))
            _require_tree(role, root, target, parts, MANAGE)
            relative = "/".join(parts)
            by = server_routes.signed_in_name(request)

            def change(record: Callable[[list[str]], None]) -> DeletedOut:
                record([relative])
                return DeletedOut(path=relative, recycled=move_to_recycle(root, relative, reason="deleted", by=by))

            deleted = _apply(request, role, "file.delete", change)
        _tidy(root)
        return deleted

    @app.get("/v1/files/record-folder")
    def record_folder(
        request: Request, record_type: Annotated[str, Query(min_length=1, max_length=40)],
        record_id: Annotated[str, Query(min_length=1, max_length=128)],
    ) -> RecordFolderOut:
        """Where a saved record keeps its files, or no path when it has none yet. Creates nothing."""
        role = role_of(request)
        with _file_errors():
            if record_type != SALES_CUSTOMER:
                _record_area(role, record_type, READ)
            root = _root()
            if record_type == SALES_CUSTOMER:
                _, folder = _sales_documents(role, root, record_id)
            else:
                folder = locate_record_folder(root, record_type, record_id)
            path = _record_path(role, root, folder, READ) if folder is not None else None
        return RecordFolderOut(path=path, created=False)

    @app.post("/v1/files/record-folder", status_code=201)
    def make_record_folder(body: RecordFolderIn, request: Request, response: Response) -> RecordFolderOut:
        """A saved record's folder, made where Open ERP files that record on first use."""
        role = role_of(request)
        with _file_errors():
            path, created = _ensure_record_path(request, role, _root(), body)
        response.status_code = 201 if created else 200
        return RecordFolderOut(path=path, created=created)

    @app.get("/v1/files/record-folder/move")
    def plan_record_move(
        request: Request, record_type: Annotated[str, Query(min_length=1, max_length=40)],
        record_id: Annotated[str, Query(min_length=1, max_length=128)],
    ) -> RecordFolderMove | None:
        """Offer an existing folder's new name from the saved record, never a client-supplied destination."""
        role = role_of(request)
        with _file_errors():
            return _record_move_plan(role, _root(), record_type, record_id)

    @app.post("/v1/files/record-folder/move")
    def move_record(body: RecordFolderMove, request: Request) -> MovedOut:
        role = role_of(request)
        with _file_errors():
            root = _root()
            plan = _record_move_plan(role, root, body.record_type, body.record_id, confirmed=body)
            if plan is None or plan != body:
                raise DocumentStoreError("The record or its folder changed. Refresh before moving it.")
            _move_record_folder(request, role, root, plan)
            return MovedOut(path=plan.to)

    @app.post("/v1/files/part-drawings")
    def part_drawings(body: PartDrawingsIn, request: Request) -> list[FileInfoOut]:
        """Check both ends of Save As before creating a build. Do not create either folder."""
        role = drawing_role(request)
        with _file_errors():
            root = _root()
            if PartBuildStore.load(body.source_id) is None:
                raise _invalid("The original part build is no longer saved.")
            folder = locate_record_folder(root, PART_BUILD, body.source_id)
            entries = []
            if folder is not None:
                key = _record_path(role, root, folder, READ)
                drawings = checked_area_path(role, root, f"{key}/{DRAWINGS_FOLDER}", READ, DRAWINGS)
                for item in list_documents(drawings):
                    source = checked_area_path(role, root, _relative(root, item), READ, DRAWINGS)
                    if not source.is_file():
                        raise _not_found(_relative(root, item))
                    if source.stat().st_size > MAX_FILE_BYTES:
                        raise _too_large()
                    entries.append(_info(root, source))
            if not entries:
                raise DocumentStoreError(
                    "No manufacturing drawings are on file for the original build. "
                    "Uncheck Copy manufacturing drawings to save without them."
                )
            candidate = PartBuild(customer=body.customer, part_number=body.part_number, revision=body.revision)
            target = part_build_target(root, candidate) / DRAWINGS_FOLDER
            checked_area_path(role, root, target.as_posix(), WRITE, DRAWINGS)
            return entries

    @app.post("/v1/files/part-drawings/copy")
    def copy_part_drawing(
        body: CopyDrawingIn, request: Request, response: Response, if_match: Annotated[str | None, Header()] = None,
    ) -> SavedFileOut:
        """Copy only the listed version to a saved part's own DRAWINGS folder."""
        role = drawing_role(request)
        expected = _version(if_match)
        with _file_errors():
            root = _root()
            source = checked_area_path(role, root, body.path, READ, DRAWINGS)
            if not source.is_file():
                raise _not_found(body.path)
            with _staged_copy(root, source) as staged:
                _check_copy_version(staged, expected)
                build = RecordFolderIn(record_type=PART_BUILD, record_id=body.build_id)
                path, _created = _ensure_record_path(request, role, root, build)
                key = f"{path}/{DRAWINGS_FOLDER}/{safe_file_name(source.name)}"

                def change(record: Callable[[list[str]], None]) -> SavedFileOut:
                    target = checked_area_path(role, root, key, WRITE, DRAWINGS)
                    original = checked_area_path(role, root, body.path, READ, DRAWINGS)
                    _check_copy_version(original, expected)
                    return _publish_add(root, target.parent, target.name, staged, expected, record)

                saved = _apply(request, role, "file.add", change)
        response.status_code = 201 if saved.created else 200
        return saved

    @app.get("/v1/files/inbox")
    def inbox_files(request: Request) -> list[FileInfoOut]:
        """One recursive listing, including the versions used to open and file the selection."""
        role = inbox_role(request)
        with _file_errors():
            root = _root()
            parts, inbox = _locate(root, INBOX_FOLDER)
            if inbox != root / INBOX_FOLDER:
                raise _invalid("The Document Inbox cannot be a link to another folder.")
            database = _database_file()
            _require(role, root, inbox, parts, READ, database)
            entries = []
            for path in list_documents(inbox):
                if path.resolve() != path or _sealed(root, path, path.relative_to(root).parts, database):
                    continue
                if path.is_file():
                    entries.append(_info(root, path))
            return entries

    @app.post("/v1/files/inbox/file")
    def file_from_inbox(
        body: InboxFileIn, request: Request, response: Response, if_match: Annotated[str | None, Header()] = None,
    ) -> SavedFileOut:
        """Copy the listed version into the saved record's folder without removing the inbox original."""
        role = inbox_role(request)
        expected = _version(if_match)
        if body.record_type not in INBOX_TYPES.values():
            raise _invalid("Choose a part build, purchase order, job or contact.")
        with _file_errors():
            root = _root()
            source = _inbox_source(role, root, body.path, READ)
            with _staged_copy(root, source) as staged:
                _check_copy_version(staged, expected, inbox=True)
                path, _created = _ensure_record_path(request, role, root, body)
                folder = suggested_folder(root / path, source)
                name = safe_file_name(source.name)

                def change(record: Callable[[list[str]], None]) -> SavedFileOut:
                    parts, target = _locate(root, _relative(root, folder / name))
                    if target != folder / name or _within(folder, root / INBOX_FOLDER):
                        raise _invalid("Choose a record folder outside the inbox without redirected files.")
                    _require(role, root, target, parts, WRITE)
                    _check_copy_version(_inbox_source(role, root, body.path, READ), expected, inbox=True)
                    return _publish_add(root, folder, name, staged, expected, record)

                saved = _apply(request, role, "file.add", change)
        response.status_code = 201 if saved.created else 200
        return saved

    @app.post("/v1/files/inbox/recycle")
    def recycle_inbox_file(
        body: InboxRecycleIn, request: Request, if_match: Annotated[str | None, Header()] = None,
    ) -> DeletedOut:
        """On confirmation, recycle only while both copies still match the filed version."""
        role = inbox_role(request)
        expected = _version(if_match)
        with _file_errors():
            root = _root()
            by = server_routes.signed_in_name(request)

            def change(record: Callable[[list[str]], None]) -> DeletedOut:
                source = _inbox_source(role, root, body.path, MANAGE)
                parts, filed = _locate(root, body.filed_path)
                _require(role, root, filed, parts, READ)
                if not filed.is_file() or _within(filed, root / INBOX_FOLDER):
                    raise _invalid("The filed copy was not found outside the inbox. The inbox file was kept.")
                _check_copy_version(filed, expected, inbox=True)
                _check_copy_version(source, expected, inbox=True)
                path = _relative(root, source)
                record([path])
                return DeletedOut(path=path, recycled=move_to_recycle(root, path, reason="filed", by=by))

            deleted = _apply(request, role, "file.delete", change)
        _tidy(root)
        return deleted
