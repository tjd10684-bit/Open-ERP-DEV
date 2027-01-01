"""Client for the Open ERP API, so screens never import FastAPI.

The same client talks to the local API (single-user) or the shop server (multi-user); only the
base URL and token differ.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from http.client import HTTPResponse, IncompleteRead
from pathlib import Path, PurePosixPath
from ssl import SSLCertVerificationError, SSLError, create_default_context
from typing import Any, BinaryIO, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, OpenerDirector, Request, build_opener, urlopen
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError

from crystal_ball.pricing import CostRow, PricingAnalysis, PricingOrder, PricingYear
from crystal_ball.projection_model import HistoryEntry, OrderRecord, PartRecord
from crystal_ball.revisions import RevisionUsage
from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, StaleCustomerError
from customer_registry.sales_documents import SALES_CUSTOMER
from employee_registry.persistence import Employee
from expense_tracker.expense_model import Purchase, purchase_from_dict, purchase_to_dict
from expense_tracker.reporting import ExpenseRow
from finance.finance_model import (
    FinanceData, Scenario, finance_data_from_dict, scenario_from_dict,
)
from finance.ledger_sync import CashPosting, PostingIssue, PostingPreview
from finance.opening_balances import OpeningBalancePreview
from finance.tax import TaxReport, TaxRow
from inspection_front_end.modules.asset_traceability import AssetEvidence
from inspection_front_end.modules.excel_storage import (
    InspectionPlan, InspectionWorkbook, plan_from_dict as inspection_plan_from_dict, workbook_from_dict, workbook_to_dict,
)
from inspection_tools.asset_tags import TagSettings, TypeCode
from inspection_tools.models import CalibrationEvent, InspectionTool
from invoicing.invoice_model import CloseoutRow, Invoice, InvoiceLineItem
from invoicing.payment_documents import check_payment_document
from invoicing.persistence import MissingInvoiceError, PaidInvoiceError, PaymentConflictError, StalePaymentError
from job_traveler.job_model import Job, JobTraveler, JobTree, PurchasedComponentRequirement, TravelerOperationStep
from job_traveler.po_review import CREATE, PDF_ONLY, SKIP, UPDATE, BatchLine, BatchPlan, LineReview, OrderReview
from ledger.persistence import JournalLine
from master_schedule.board_model import BoardCard, BoardDocumentKey, BoardStep
from master_schedule.capacity import Machine
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from material_planner.model import MaterialPlan, PlanLine, plan_from_dict, plan_to_dict
from material_certificates.job_links import JobCertificateLink
from material_certificates.persistence import (
    CERTS_FOLDER, MAX_UPLOAD_BYTES, Certificate, CertificateStore, ClassAction, StaleCertificateError,
)
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import StaleRecordError
from po_builder.persistence import (
    DueDateChange, DueDateHistoryEntry, OrderAction, OrderActionEntry, QuantityChange, QuantityHistoryEntry,
)
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.database import DatabaseError
from qms_common.inspection_documents import ProductionCounts
from qms_common.company_profile import CompanyProfile
from qms_common.todo_settings import TodoSettings
from qms_common.part_stock import StockCounts, part_key
from qms_common.document_store import (
    INBOX_FOLDER, MAX_DOCUMENT_BYTES, DocumentRootNotConfigured, DocumentRootSetting, DocumentRootUnavailable,
    DocumentStoreError,
    current_document_root, ensure_folder, is_root_relative, locate_document_root, payments_folder, receipts_folder,
    rename_no_overwrite, safe_file_name, to_relative, workspace_file_key,
)
from quote_builder.margin import MarginLimits
from quote_builder.quote_model import Quote
from quote_builder.followup import FollowUp
from time_tracker.persistence import WorkSession
from tooling_library.churn import ChurnProfile
from tooling_library.fusion import FusionTool, ImportResult, PreviewRow
from tooling_library.model import (
    SupplierPrice, ToolAssembly, ToolItem, assembly_from_dict, item_to_dict,
)
from qms_common.machines import Machine as SharedMachine
from qms_common.session_core import jsonable
from .compatibility import (
    CLIENT_TOO_OLD, COMPATIBILITY_PATH, CONTRACT, CONTRACT_HEADER, FIRST_CONTRACT, RELEASE_HEADER, SERVER_TOO_OLD,
    ServerContract, mismatch,
)
from .money import decimal_text as _decimal_text, quote_amounts as _quote_amounts
from .monitoring import ServerHealth
from .server_updates import ServerUpdate

# A child of the desktop's "open_erp" logger, so failures land in open-erp.log.
logger = logging.getLogger("open_erp.api")


class ApiError(DatabaseError):
    """The API could not be reached or refused the request; the message is safe to show.

    It is a ``DatabaseError`` so screens report API failures the same way as local ones."""

    def __init__(self, message: str, *, status: int | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


_INCOMPATIBLE = {
    CLIENT_TOO_OLD: "This version of Open ERP is too old for the server. Update Open ERP on this PC "
                    "(Help > Check for Updates), then sign in again.",
    SERVER_TOO_OLD: "This version of Open ERP is newer than the server. Ask your administrator to update the "
                    "server, or install the Open ERP version that matches it.",
}


class IncompatibleServerError(ApiError):
    """This desktop and the server do not accept each other's contract number (erp_api.compatibility).

    ``problem`` is CLIENT_TOO_OLD (update this desktop) or SERVER_TOO_OLD (update the server, or
    install the desktop version that matches it); ``server`` holds the server's numbers."""

    def __init__(
        self, problem: str, server: ServerContract, *, status: int | None = None, detail: Any = None,
    ) -> None:
        super().__init__(_INCOMPATIBLE[problem], status=status, detail=detail)
        self.problem = problem
        self.server = server

def server_origin(value: str) -> str:
    """Validate a server profile's HTTPS origin before sending any credentials."""
    origin = value.strip()
    try:
        parts = urlsplit(origin)
        host, port = parts.hostname, parts.port
        if (
            parts.scheme != "https" or not host or parts.username is not None
            or parts.path not in ("", "/") or port == 0
            or not origin.isascii() or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in origin)
            or any(char in origin for char in "\\?#%")
        ):
            raise ValueError
    except ValueError as error:
        raise ValueError("Enter an HTTPS server URL with only a hostname and optional port.") from error
    authority = f"[{host}]" if ":" in host else host
    return f"https://{authority}" + (f":{port}" if port and port != 443 else "")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _role_pairs(data: object) -> tuple[tuple[str, str], ...] | None:
    if not isinstance(data, list) or not all(
        isinstance(item, dict) and isinstance(item.get("role_id"), str) and isinstance(item.get("name"), str)
        for item in data
    ):
        return None
    return tuple((item["role_id"], item["name"]) for item in data)


@dataclass(frozen=True)
class AccountSummary:
    account_id: str
    username: str
    is_admin: bool
    active: bool
    # The account's business roles as (role id, name) pairs; empty for none.
    roles: tuple[tuple[str, str], ...] = ()
    employee_id: str | None = None
    employee_name: str | None = None
    employee_number: str | None = None

    @property
    def role_ids(self) -> tuple[str, ...]:
        return tuple(role_id for role_id, _name in self.roles)

    @property
    def role_names(self) -> str:
        return ", ".join(name for _role_id, name in self.roles)

    @classmethod
    def from_response(cls, data: object) -> AccountSummary:
        roles = _role_pairs(data.get("roles", [])) if isinstance(data, dict) else None
        if (
            not isinstance(data, dict) or not isinstance(data.get("id"), str)
            or not isinstance(data.get("username"), str) or not isinstance(data.get("is_admin"), bool)
            or not isinstance(data.get("active"), bool) or roles is None
            or any(data.get(key) is not None and not isinstance(data.get(key), str)
                   for key in ("employee_id", "employee_name", "employee_number"))
        ):
            raise ApiError("The Open ERP API returned an invalid account.")
        return cls(data["id"], data["username"], data["is_admin"], data["active"], roles,
                   data.get("employee_id"), data.get("employee_name"), data.get("employee_number"))


@dataclass(frozen=True)
class ServerRole:
    """A business role on the shop server: what every account holding it may open and do."""

    role_id: str
    name: str
    permissions: frozenset[str]

    @classmethod
    def from_response(cls, data: object) -> ServerRole:
        if (
            not isinstance(data, dict) or not isinstance(data.get("role_id"), str)
            or not isinstance(data.get("name"), str) or not isinstance(data.get("permissions"), list)
            or not all(isinstance(permission, str) for permission in data["permissions"])
        ):
            raise ApiError("The Open ERP API returned an invalid role.")
        return cls(data["role_id"], data["name"], frozenset(data["permissions"]))


@dataclass(frozen=True)
class UserSessionSummary:
    session_id: str
    account_id: str
    username: str
    created_at: str
    expires_at: str
    is_current: bool
    device: str | None = None  # Left out by servers without Connected Devices
    address: str | None = None
    release: str | None = None
    last_seen_at: str | None = None

    @classmethod
    def from_response(cls, data: object) -> UserSessionSummary:
        optional = ("device", "address", "release", "last_seen_at")
        if (
            not isinstance(data, dict)
            or any(not isinstance(data.get(key), str) for key in ("id", "account_id", "username", "created_at", "expires_at"))
            or not isinstance(data.get("is_current"), bool)
            or any(not isinstance(data.get(key), (str, type(None))) for key in optional)
        ):
            raise ApiError("The Open ERP API returned an invalid session.")
        return cls(data["id"], data["account_id"], data["username"], data["created_at"],
                   data["expires_at"], data["is_current"], *(data.get(key) for key in optional))


@dataclass(frozen=True)
class AuthAuditEntry:
    event_id: str
    occurred_at: str
    actor_id: str | None
    actor_name: str
    action: str
    target_id: str

    @classmethod
    def from_response(cls, data: object) -> AuthAuditEntry:
        if (
            not isinstance(data, dict)
            or any(not isinstance(data.get(key), str) for key in ("id", "occurred_at", "actor_name", "action", "target_id"))
            or (data.get("actor_id") is not None and not isinstance(data.get("actor_id"), str))
        ):
            raise ApiError("The Open ERP API returned an invalid audit entry.")
        return cls(data["id"], data["occurred_at"], data.get("actor_id"), data["actor_name"],
                   data["action"], data["target_id"])


@dataclass(frozen=True)
class NewerClientAttempt:
    """Someone signed in with an app release this server is too old for, so it refused them."""

    release: str
    contract: int
    username: str
    attempts: int
    last_seen: str

    @classmethod
    def from_response(cls, data: object) -> NewerClientAttempt:
        if (
            not isinstance(data, dict)
            or any(not isinstance(data.get(key), str) for key in ("release", "username", "last_seen"))
            or any(type(data.get(key)) is not int for key in ("contract", "attempts"))
        ):
            raise ApiError("The Open ERP API returned an invalid newer-desktop entry.")
        return cls(data["release"], data["contract"], data["username"], data["attempts"], data["last_seen"])


@dataclass(frozen=True)
class RemoteInvoiceStatus:
    id: str
    invoice_number: str
    customer: str
    po_number: str
    invoice_date: str
    terms: str
    due_date: str | None
    total: Decimal
    paid_date: str
    paid: bool
    outstanding: bool
    aging: str
    days_overdue: int


@dataclass(frozen=True)
class PilotScheduleRow:
    po_number: str
    part_number: str
    revision: str
    quantity: int
    due_date: str
    quoted_price: str | None = None
    po_unit_price: str | None = None

    @classmethod
    def from_response(cls, data: object, *, show_prices: bool) -> PilotScheduleRow:
        if (
            not isinstance(data, dict)
            or not all(isinstance(data.get(key), str) for key in ("po_number", "part_number", "revision", "due_date"))
            or type(data.get("quantity")) is not int
        ):
            raise ApiError("The server returned an invalid schedule row.")
        price_fields = ("quoted_price", "po_unit_price")
        if show_prices:
            if any(key not in data or (data[key] is not None and not isinstance(data[key], str)) for key in price_fields):
                raise ApiError("The server returned invalid schedule prices.")
        elif any(key in data for key in price_fields):
            raise ApiError("The server returned prices in a production-only schedule.")
        return cls(
            data["po_number"], data["part_number"], data["revision"], data["quantity"], data["due_date"],
            data.get("quoted_price"), data.get("po_unit_price"),
        )


def _read_upload(path: Path, message: str) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(message)
    return data


# Files can be large and the server may be busy hashing one; this is the wait for each read or write.
FILE_TIMEOUT = 120.0
_FILE_CHUNK = 1024 * 1024
# Material Recall's Rebuild reads every inspection workbook in the document folder.
REBUILD_TIMEOUT = 600.0


@dataclass(frozen=True)
class FileEntry:
    """A file or folder in the document folder; ``path`` is its full path inside the folder."""

    path: str
    name: str
    kind: str
    size: int | None
    modified: str
    sha256: str | None = None

    @property
    def is_folder(self) -> bool:
        return self.kind == "folder"

    @classmethod
    def from_response(cls, data: object, folder: str = "") -> FileEntry:
        if (
            not isinstance(data, dict)
            or not all(isinstance(data.get(key), str) for key in ("name", "modified"))
            or data.get("kind") not in ("file", "folder")
            or (data.get("size") is not None and type(data.get("size")) is not int)
            or (data.get("sha256") is not None and not isinstance(data.get("sha256"), str))
        ):
            raise ApiError("The Open ERP API returned an invalid file entry.")
        path = data.get("path")
        if not isinstance(path, str):
            path = f"{folder}/{data['name']}" if folder else data["name"]
        return cls(path, data["name"], data["kind"], data.get("size"), data["modified"], data.get("sha256"))


@dataclass(frozen=True)
class RecordFolderMove:
    """A folder move offered by the host. Both names are relative to the workspace's document folder."""

    record_type: str
    record_id: str
    root_id: str
    path: str
    to: str
    version: str


@dataclass(frozen=True)
class SavedFile:
    """A file added or sent back. ``changed`` is False when the server already had identical content."""

    path: str
    sha256: str
    size: int
    changed: bool
    recycled: str | None = None


class FileChangedError(ApiError):
    """A changed file was not sent back because someone changed it after it was downloaded."""

    def __init__(self, message: str, *, sha256: str, detail: Any = None) -> None:
        super().__init__(message, status=412, detail=detail)
        self.sha256 = sha256


@dataclass(frozen=True)
class GeneratedFile:
    """A document the API made and filed; ``download_file(path, ...)`` saves a copy of it."""

    path: str
    sha256: str
    size: int
    recycled: str | None = None


@dataclass(frozen=True)
class CleanupFolder:
    """A part revision folder Folder Cleanup found on the API host.

    ``eligible`` folders belong to a recorded Open ERP part deletion and may be deleted. Orphans
    can only be flagged. Blocked rows have no review version and allow neither action. ``contents``
    lists the first of its ``file_count`` files (``size`` bytes in all), relative to the folder.
    """

    path: str
    part_id: str
    eligible: bool
    status: str
    reason: str
    deleted_at: str
    file_count: int
    size: int
    contents: tuple[str, ...]
    version: str

    @classmethod
    def from_response(cls, data: object) -> CleanupFolder:
        if not isinstance(data, dict):
            raise ApiError("The Open ERP API returned an invalid cleanup folder.")
        texts = ("path", "part_id", "status", "reason", "deleted_at", "version")
        contents = data.get("contents")
        if (
            not all(isinstance(data.get(key), str) for key in texts) or not data["path"]
            or type(data.get("eligible")) is not bool
            or not all(type(data.get(key)) is int and data[key] >= 0 for key in ("file_count", "size"))
            or not isinstance(contents, list) or not all(isinstance(item, str) for item in contents)
        ):
            raise ApiError("The Open ERP API returned an invalid cleanup folder.")
        blocked = not data["eligible"] and bool(data["deleted_at"])
        if not blocked and not re.fullmatch("[0-9a-f]{64}", data["version"]):
            raise ApiError("The Open ERP API returned an invalid cleanup folder version.")
        return cls(
            data["path"], data["part_id"], data["eligible"], data["status"], data["reason"], data["deleted_at"],
            data["file_count"], data["size"], tuple(contents), data["version"],
        )


@dataclass(frozen=True)
class InspectionReports:
    """Full and summary PDFs (or one asset list), plus any calibration gaps noted in the full PDF."""

    files: list[GeneratedFile]
    warnings: tuple[str, ...]


class DocumentExistsError(ApiError):
    """A generated document is already filed at ``paths``; ask again with ``replace=True`` to replace it."""

    def __init__(self, message: str, *, paths: tuple[str, ...], detail: Any = None) -> None:
        super().__init__(message, status=409, detail=detail)
        self.paths = paths


@dataclass(frozen=True)
class PacketSource:
    """A saved PDF a document packet can hold: its path in the document folder and sha256, the
    category it is listed under, whether it starts checked, and every identical copy found (``path``
    first). Send it back as gathered; the API refuses it if the file changed since."""

    path: str
    sha256: str
    category: str
    include: bool
    copies: tuple[str, ...]


@dataclass(frozen=True)
class PacketSources:
    """What a packet can hold, in packet order, and what was noticed while gathering it."""

    documents: list[PacketSource]
    warnings: list[str]


@dataclass(frozen=True)
class SavedPacket:
    """A filed packet; ``modified`` is when it was saved, in UTC (ISO 8601)."""

    path: str
    size: int
    modified: str


@dataclass(frozen=True)
class InspectionJob:
    """An inspection job as saved in the document folder. ``path`` names it, ``sha256`` is the version
    read, ``line_id`` is the PO line or component job it is linked to ("" for an older job), and ``note``
    says what preparing it did. Plan links are written from the job's folder, as stored."""

    path: str
    sha256: str
    line_id: str
    workbook: InspectionWorkbook
    note: str = ""


@dataclass(frozen=True)
class SavedInspectionJob:
    """A saved inspection job's new version; ``note`` warns when Material Recall could not record its material."""

    path: str
    sha256: str
    note: str = ""


@dataclass(frozen=True)
class SyncedInspectionJob:
    """One job's inspection job after its traveler was saved; ``path`` is None when it could not be made."""

    part_number: str
    path: str | None
    note: str
    ready: bool


@dataclass(frozen=True)
class SyncedInspectionJobs:
    """The saved job's inspection job first, then its component jobs'; ``note`` sums them up."""

    jobs: tuple[SyncedInspectionJob, ...]
    note: str
    ready: bool


@dataclass(frozen=True)
class LinkedInspectionCounts:
    """The hand counts in the inspection job linked to a Shop Board row, at version ``sha256``."""

    path: str
    line_id: str
    sha256: str
    counts: ProductionCounts


class InspectionJobChangedError(ApiError):
    """The inspection job changed after it was read; review it again before saving or reporting."""


@dataclass(frozen=True)
class InspectionPlanFile:
    """A reusable plan with document-root-relative links. No version means an unsaved part plan."""

    path: str
    sha256: str | None
    plan: InspectionPlan
    drawings: tuple[str, ...] = ()
    filled: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class InspectionDrawing:
    path: str
    existing: bool


@dataclass(frozen=True)
class InspectionImages:
    folder: str
    images: tuple[str, ...]
    suggested: str
    can_upload: bool


class InspectionPlanChangedError(ApiError):
    """The reusable plan changed, or a new plan would replace an existing file."""


def _plan_part(plan: InspectionPlan) -> dict[str, str]:
    return {"customer": plan.customer, "part_number": plan.part_number, "revision": plan.revision}


def is_folder_problem(error: BaseException) -> bool:
    """The API could not use the document folder (not set up, unreachable, or no place for this
    document), so a screen may offer to save outside the ERP instead."""
    return (
        isinstance(error, ApiError) and error.status in (409, 503)
        and _error_kind(error) in ("no_folder", "unavailable", "document")
    )


def _generated_files(data: object) -> list[GeneratedFile]:
    entries = data.get("files") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries or not all(
        isinstance(entry, dict) and isinstance(entry.get("path"), str) and isinstance(entry.get("sha256"), str)
        and type(entry.get("size")) is int
        and (entry.get("recycled") is None or isinstance(entry.get("recycled"), str))
        for entry in entries
    ):
        raise ApiError("The Open ERP API returned an invalid generated document result.")
    return [GeneratedFile(entry["path"], entry["sha256"], entry["size"], entry.get("recycled")) for entry in entries]


def _inspection_warnings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ApiError("The Open ERP API returned invalid calibration certificate notes.")
    return tuple(value)


def _packet_sources(data: object) -> PacketSources:
    documents = data.get("documents") if isinstance(data, dict) else None
    warnings = data.get("warnings") if isinstance(data, dict) else None
    if not isinstance(documents, list) or not isinstance(warnings, list) or not all(
        isinstance(warning, str) for warning in warnings
    ) or not all(
        isinstance(entry, dict) and isinstance(entry.get("path"), str) and isinstance(entry.get("sha256"), str)
        and isinstance(entry.get("category"), str) and isinstance(entry.get("include"), bool)
        and isinstance(entry.get("copies"), list) and entry["copies"]
        and all(isinstance(copy, str) for copy in entry["copies"])
        for entry in documents
    ):
        raise ApiError("The Open ERP API returned an invalid list of packet documents.")
    return PacketSources([
        PacketSource(entry["path"], entry["sha256"], entry["category"], entry["include"], tuple(entry["copies"]))
        for entry in documents
    ], list(warnings))


def _packet_documents(documents: Sequence[PacketSource]) -> list[dict[str, str]]:
    return [{"path": document.path, "sha256": document.sha256} for document in documents]


def _save_download(response: HTTPResponse, staged: Path, target: Path) -> str:
    """Stream a download into ``staged``, checked against the version the API says it sent."""
    expected = (response.headers.get("X-Content-SHA256") or "").strip().lower()
    if not expected:
        raise ApiError("The Open ERP API did not say which version of the file it sent.")
    digest = hashlib.sha256()
    try:
        stream = staged.open("xb")
    except OSError as error:
        raise ApiError(f"Could not save {target.name} in {target.parent}: {error}") from error
    with stream:
        for block in iter(lambda: response.read(_FILE_CHUNK), b""):
            digest.update(block)
            try:
                stream.write(block)
            except OSError as error:
                raise ApiError(f"Could not save {target.name} in {target.parent}: {error}") from error
    if digest.hexdigest() != expected:
        raise ApiError(f"The download of {target.name} was incomplete. Try again.")
    return expected


def _file_upload(source: Path) -> tuple[int, str]:
    """A file's size and sha256 before sending it, refusing files the document folder will not take."""
    try:
        size = source.stat().st_size
        if size > MAX_DOCUMENT_BYTES:
            raise ApiError(f"{source.name} is larger than {MAX_DOCUMENT_BYTES // (1024 * 1024)} MB, "
                           "the most the document folder accepts.")
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for block in iter(lambda: stream.read(_FILE_CHUNK), b""):
                digest.update(block)
    except OSError as error:
        raise ApiError(f"Could not read {source.name}: {error}") from error
    return size, digest.hexdigest()


def _saved_file(data: object, *, changed_key: str) -> SavedFile:
    if (
        not isinstance(data, dict)
        or not all(isinstance(data.get(key), str) for key in ("path", "sha256"))
        or type(data.get("size")) is not int
        or not isinstance(data.get(changed_key), bool)
        or (data.get("recycled") is not None and not isinstance(data.get("recycled"), str))
    ):
        raise ApiError("The Open ERP API returned an invalid file result.")
    return SavedFile(data["path"], data["sha256"], data["size"], data[changed_key], data.get("recycled"))


class ApiClient:
    def __init__(self, base_url: str, token: str = "", *, timeout: float = 10.0, release: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout
        # The app's release number, sent so a server too old for it can tell its administrators.
        self.release = release
        self._opener: OpenerDirector | None = None
        self._features: frozenset[str] | None = None

    @classmethod
    def for_server(
        cls, url: str, *, timeout: float = 10.0, authority: str | None = None, release: str | None = None,
    ) -> ApiClient:
        """A client for a shop server.

        ``authority`` is the certificate saved from a connection code (connection_code.py): when
        given, it is the only certificate authority this client trusts, instead of the computer's.
        """
        client = cls(server_origin(url), timeout=timeout, release=release)
        # A redirect must never forward a username, password, or bearer token elsewhere.
        handlers: list[Any] = [_NoRedirect()]
        if authority is not None:
            try:
                handlers.append(HTTPSHandler(context=create_default_context(cadata=authority)))
            except (SSLError, ValueError) as error:
                raise ApiError("The certificate saved for this server is damaged. Add the server again with a "
                               "connection code from your administrator.") from error
        client._opener = build_opener(*handlers)
        return client

    def _request(
        self, method: str, path: str, *, params: dict[str, str] | None = None, payload: Any = None,
        timeout: float | None = None, body: BinaryIO | None = None, headers: Mapping[str, str] | None = None,
        read: Callable[[HTTPResponse], Any] | None = None,
    ) -> Any:
        """Send one request; returns the decoded JSON body, or None for an empty response.

        ``body`` streams a file as the request (set its Content-Length in ``headers``), and ``read``
        receives the response to stream it instead, returning the result.
        """
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params)
        request_headers = {"Accept": "application/json", CONTRACT_HEADER: str(CONTRACT)}
        if self.release:
            request_headers[RELEASE_HEADER] = self.release
        if self._token:
            request_headers["Authorization"] = f"Bearer {self._token}"
        data: bytes | BinaryIO | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        elif body is not None:
            data = body
            request_headers["Content-Type"] = "application/octet-stream"
        request_headers.update(headers or {})
        request = Request(url, data=data, headers=request_headers, method=method)
        try:
            open_request = self._opener.open if self._opener is not None else urlopen
            with open_request(request, timeout=self.timeout if timeout is None else timeout) as response:
                try:
                    if read is not None:
                        return read(response)
                    content = response.read()
                    return json.loads(content.decode("utf-8")) if content else None
                except (IncompleteRead, UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise ApiError(
                        "The Open ERP API returned an incomplete or invalid response. "
                        "Refresh to check any changes before retrying.", status=response.status,
                    ) from error
        except HTTPError as error:
            if error.code == 401:
                raise ApiError("The Open ERP API rejected this credential or token.", status=401) from error
            if self._opener is not None and 300 <= error.code < 400:
                raise ApiError("The server redirected the request. Use the server's direct HTTPS URL.",
                               status=error.code) from error
            try:
                detail = json.loads(error.read().decode("utf-8")).get("detail")
            except (OSError, IncompleteRead, ValueError, AttributeError):
                detail = None
            server = _server_contract(detail) if error.code == 426 else None
            if server is not None and detail["error"] in _INCOMPATIBLE:
                raise IncompatibleServerError(detail["error"], server, status=426, detail=detail) from error
            raise ApiError(
                f"The Open ERP API returned an error ({error.code}).", status=error.code, detail=detail,
            ) from error
        except (URLError, TimeoutError, OSError) as error:
            if isinstance(error, URLError) and isinstance(error.reason, SSLCertVerificationError):
                reason = getattr(error.reason, "verify_message", None) or "refused"
                raise ApiError(f"The server's HTTPS certificate could not be verified ({reason}). "
                               "If this PC is new to the server, add the server with a connection code from "
                               "your administrator.") from error
            cause = error.reason if isinstance(error, URLError) else error
            logger.warning("%s %s to the Open ERP API failed: %r", method, path, cause)
            if isinstance(cause, ConnectionRefusedError):
                raise ApiError(f"The Open ERP API at {self.base_url} is not running or refused the "
                               "connection. Restart Open ERP to start it again.") from error
            if isinstance(cause, TimeoutError):
                seconds = self.timeout if timeout is None else timeout
                raise ApiError(f"The Open ERP API at {self.base_url} did not answer within "
                               f"{seconds:g} seconds. The database may be busy or slow to reach.") from error
            raise ApiError(f"Could not reach the Open ERP API at {self.base_url}.") from error

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict:
        return self._request("GET", path, params=params)

    def _put(self, path: str, payload: dict[str, str]) -> None:
        if self._request("PUT", path, payload=payload) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def health(self) -> dict:
        data = self._get("/health")
        if not isinstance(data, dict) or data.get("status") != "ok" or data.get("api_version") != "1":
            raise ApiError("The Open ERP API did not report a healthy status.")
        features = data.get("features", [])
        if not isinstance(features, list) or not all(isinstance(item, str) for item in features):
            raise ApiError("The Open ERP API returned an invalid feature list.")
        self._features = frozenset(features)
        return data

    def _supports(self, feature: str, *, optimistic: bool = False) -> bool:
        # Desktop startup already checked health. Standalone clients can try read-only routes first.
        if optimistic and self._features is None:
            return True
        if self._features is None:
            self.health()
        return self._features is not None and feature in self._features

    def compatibility(self) -> ServerContract:
        """The server's contract numbers (erp_api.compatibility); works before sign-in.

        Servers from before the check have no such route and accept contract 1 only."""
        try:
            data = self._get(COMPATIBILITY_PATH)
        except ApiError as error:
            if error.status == 404:
                return FIRST_CONTRACT
            raise
        server = _server_contract(data)
        if server is None or data.get("api_version") != "1":
            raise ApiError("The server returned invalid version numbers.")
        return server

    def check_compatibility(self) -> ServerContract:
        """The server's numbers; raises IncompatibleServerError when this desktop cannot work with it."""
        server = self.compatibility()
        problem = mismatch(CONTRACT, server)
        if problem is not None:
            raise IncompatibleServerError(problem, server)
        return server

    # -- Document folder files -------------------------------------------------------------------

    def _files(self, method: str, path: str = "", **kwargs: Any) -> Any:
        """A /v1/files request, turning the server's explanation into the error message."""
        try:
            return self._request(method, "/v1/files" + path, timeout=FILE_TIMEOUT, **kwargs)
        except ApiError as error:
            if error.status == 412 and _error_kind(error) == "changed":
                raise FileChangedError(
                    _error_message(error), sha256=str(error.detail.get("sha256", "")), detail=error.detail,
                ) from error
            message = _error_message(error) if isinstance(error.detail, dict) else error.detail
            if isinstance(message, str) and message and message != str(error):
                raise ApiError(message, status=error.status, detail=error.detail) from error
            raise

    def list_files(self, folder: str = "") -> list[FileEntry]:
        """The files and subfolders this person may open in a document-folder folder, folders first."""
        data = self._files("GET", "/list", params={"path": folder})
        if not isinstance(data, dict) or not isinstance(data.get("path"), str) or not isinstance(data.get("entries"), list):
            raise ApiError("The Open ERP API returned an invalid folder listing.")
        return [FileEntry.from_response(entry, data["path"]) for entry in data["entries"]]

    def file_info(self, path: str) -> FileEntry:
        """Details of one file or folder; files include their version (sha256)."""
        return FileEntry.from_response(self._files("GET", "/info", params={"path": path}))

    def part_drawings_to_copy(self, source_id: str, candidate: PartBuild) -> list[FileEntry]:
        """Check the proposed revision and get the original drawing versions before Save As."""
        if not self._supports("part-drawings"):
            raise ApiError("Update the Open ERP server to copy manufacturing drawings with Save As.")
        data = self._files("POST", "/part-drawings", payload={
            "source_id": source_id, "customer": candidate.customer,
            "part_number": candidate.part_number, "revision": candidate.revision,
        })
        if not isinstance(data, list) or not data:
            raise ApiError("The Open ERP API returned an invalid drawing list.")
        entries = [FileEntry.from_response(item) for item in data]
        if any(entry.is_folder or not re.fullmatch("[0-9a-f]{64}", entry.sha256 or "") for entry in entries):
            raise ApiError("The Open ERP API returned an invalid drawing version.")
        return entries

    def copy_part_drawing(self, build_id: str, drawing: FileEntry) -> SavedFile:
        """Copy a drawing on the host, without downloading it to this PC."""
        data = self._files(
            "POST", "/part-drawings/copy", headers={"If-Match": f'"{drawing.sha256}"'},
            payload={"build_id": build_id, "path": drawing.path},
        )
        saved = _saved_file(data, changed_key="created")
        if saved.sha256 != drawing.sha256:
            raise ApiError("The copied drawing did not match the original. Check the new part's drawings.")
        return saved

    def _require_folder_cleanup(self) -> None:
        if not self._supports("folder-cleanup"):
            raise ApiError("Update the Open ERP server to use Folder Cleanup.")

    def cleanup_folders(self) -> list[CleanupFolder]:
        """Scan the host's document folder for deleted-part folders and orphan candidates (Admin only on a server)."""
        self._require_folder_cleanup()
        data = self._files("GET", "/cleanup")
        if not isinstance(data, dict) or not isinstance(data.get("folders"), list):
            raise ApiError("The Open ERP API returned an invalid Folder Cleanup scan.")
        return [CleanupFolder.from_response(item) for item in data["folders"]]

    def delete_cleanup_folder(self, folder: CleanupFolder) -> None:
        """Permanently delete an eligible folder; the host checks it again first."""
        self._require_folder_cleanup()
        self._files("POST", "/cleanup/delete", payload={
            "path": folder.path, "part_id": folder.part_id, "deleted_at": folder.deleted_at, "version": folder.version,
        })

    def flag_orphan_folder(self, folder: CleanupFolder) -> str:
        """Add the ``ORPHANED - `` prefix to an orphan candidate; returns its new path."""
        self._require_folder_cleanup()
        data = self._files("POST", "/cleanup/rename", payload={
            "path": folder.path, "part_id": folder.part_id, "version": folder.version,
        })
        if not isinstance(data, dict) or not isinstance(data.get("path"), str) or not data["path"]:
            raise ApiError("The Open ERP API returned an invalid folder name.")
        return data["path"]

    def rebuild_orphan_part(self, folder: CleanupFolder, part_number: str, revision: str) -> tuple[str, str]:
        """Save a blank part build for an orphan and link the folder back to it; returns (part ID, folder path)."""
        if not self._supports("folder-cleanup-rebuild"):
            raise ApiError("Update the Open ERP server to rebuild parts from orphan folders.")
        data = self._files("POST", "/cleanup/rebuild", payload={
            "path": folder.path, "part_id": folder.part_id, "version": folder.version,
            "part_number": part_number, "revision": revision,
        })
        if (not isinstance(data, dict) or not isinstance(data.get("path"), str) or not data["path"]
                or not isinstance(data.get("part_id"), str) or not data["part_id"]):
            raise ApiError("The Open ERP API returned an invalid rebuilt part.")
        return data["part_id"], data["path"]

    def cleanup_reminder_due(self) -> bool:
        """Whether this month's Folder Cleanup review is due; never due on a server without Folder Cleanup."""
        if not self._supports("folder-cleanup"):
            return False
        data = self._files("GET", "/cleanup/reminder")
        if not isinstance(data, dict) or type(data.get("due")) is not bool:
            raise ApiError("The Open ERP API returned an invalid Folder Cleanup reminder.")
        return data["due"]

    def acknowledge_cleanup_reminder(self) -> None:
        """Count this month's Folder Cleanup review as done."""
        self._require_folder_cleanup()
        self._files("PUT", "/cleanup/reminder")

    def _require_inbox(self) -> None:
        if not self._supports("document-inbox"):
            raise ApiError("Update the Open ERP server to use the Document Inbox.")

    def inbox_files(self) -> list[FileEntry]:
        """All inbox files, including subfolders, with the version the user is selecting."""
        self._require_inbox()
        data = self._files("GET", "/inbox")
        if not isinstance(data, list):
            raise ApiError("The Open ERP API returned an invalid inbox listing.")
        entries = [FileEntry.from_response(item) for item in data]
        for entry in entries:
            path = PurePosixPath(entry.path)
            if (entry.is_folder or not entry.path.startswith(f"{INBOX_FOLDER}/") or ".." in path.parts
                    or "\\" in entry.path or ":" in entry.path or path.name != entry.name
                    or not re.fullmatch("[0-9a-f]{64}", entry.sha256 or "")):
                raise ApiError("The Open ERP API returned an invalid inbox file.")
        return entries

    def add_to_inbox(self, source: Path) -> SavedFile:
        self._require_inbox()
        return self.add_file(f"{INBOX_FOLDER}/{safe_file_name(source.name)}", source)

    def file_from_inbox(self, entry: FileEntry, record_type: str, record_id: str) -> SavedFile:
        """File a copy on the host, retaining the original until removal is confirmed."""
        self._require_inbox()
        data = self._files(
            "POST", "/inbox/file", headers={"If-Match": f'"{entry.sha256}"'},
            payload={"path": entry.path, "record_type": record_type, "record_id": record_id},
        )
        saved = _saved_file(data, changed_key="created")
        if saved.sha256 != entry.sha256:
            raise ApiError("The filed copy did not match the selected inbox file. Refresh before trying again.")
        return saved

    def recycle_inbox_file(self, entry: FileEntry, filed: SavedFile) -> str:
        self._require_inbox()
        data = self._files(
            "POST", "/inbox/recycle", headers={"If-Match": f'"{entry.sha256}"'},
            payload={"path": entry.path, "filed_path": filed.path},
        )
        if not isinstance(data, dict) or not isinstance(data.get("recycled"), str):
            raise ApiError("The Open ERP API returned an invalid inbox removal result.")
        return data["recycled"]

    def download_file(self, path: str, destination: str | Path) -> str:
        """Download a document to ``destination`` (replacing it), verified; returns its version (sha256).

        The copy is written beside the destination first, so a failed download leaves nothing behind.
        """
        return self._download(
            destination, lambda save: self._files("GET", "/content", params={"path": path}, read=save),
        )

    def _require_sales_documents(self) -> None:
        if not self._supports("sales-documents"):
            raise ApiError("Update the Open ERP server to use Sales documents.")

    def sales_notes_copy(self, customer_id: str, destination: str | Path) -> str:
        """Export the workspace's notes or a prefilled template, never replacing an existing copy."""
        self._require_sales_documents()
        destination = Path(destination)
        if destination.suffix.lower() != ".docx":
            raise ApiError("Choose a Word document filename ending in .docx.")
        return self._download(
            destination, lambda save: self._files("GET", "/sales-notes", params={"record_id": customer_id}, read=save),
            overwrite=False,
        )

    def _download(
        self, destination: str | Path, fetch: Callable[[Callable[[HTTPResponse], str]], str], *, overwrite: bool = True,
    ) -> str:
        """Verify the streamed download before publishing it. Returns its sha256."""
        target = Path(destination)
        staged = target.with_name(f".open-erp-copy-{uuid4().hex}.tmp")
        try:
            sha256 = fetch(lambda response: _save_download(response, staged, target))
            try:
                if overwrite:
                    os.replace(staged, target)
                else:
                    rename_no_overwrite(staged, target)
            except FileExistsError as error:
                raise ApiError(f"{target.name} already exists. Choose an unused filename.") from error
            except OSError as error:
                raise ApiError(f"Could not save {target.name} in {target.parent}: {error}") from error
            return sha256
        finally:
            staged.unlink(missing_ok=True)

    def _send_file(self, method: str, path: str, source: Path, headers: dict[str, str]) -> Any:
        size, sha256 = _file_upload(source)
        try:
            stream = source.open("rb")
        except OSError as error:
            raise ApiError(f"Could not read {source.name}: {error}") from error
        with stream:
            return self._files(method, "/content", params={"path": path}, body=stream, headers={
                "Content-Length": str(size), "X-Content-SHA256": sha256, **headers,
            })

    def add_file(self, path: str, source: str | Path) -> SavedFile:
        """Add a file as ``path`` (folder and name). A taken name gets -02, -03...; ``path`` in the
        result is where it went. Identical content already there is reused (``changed`` False)."""
        return _saved_file(self._send_file("POST", path, Path(source), {}), changed_key="created")

    def file_receipt(self, source: str | Path, expense_date: str, label: str) -> str:
        """Upload a receipt, credit memo or bank evidence and return the stored link."""
        path = Path(source).expanduser()
        name = safe_file_name(f"{expense_date} - {label} - {path.name}")
        return self.add_file((receipts_folder(expense_date) / name).as_posix(), path).path

    def file_payment_document(self, document: str, paid_date: str, invoice_number: str) -> str:
        """Keep an existing workspace link or upload a selected payment PDF or image."""
        document = document.strip()
        if not document:
            return ""
        source = Path(document)
        check_payment_document(source)
        if is_root_relative(document):
            entry = self.file_info(workspace_file_key(document))
            if entry.is_folder:
                raise ValueError("Select a payment document, not a folder.")
            return entry.path
        name = safe_file_name(f"{paid_date} - {invoice_number} - {source.name}")
        return self.add_file((payments_folder(paid_date) / name).as_posix(), source).path

    def replace_file(self, path: str, source: str | Path, expected_sha256: str) -> SavedFile:
        """Send back a changed file. ``expected_sha256`` is the version downloaded; if the server's
        copy changed since, FileChangedError says so and nothing is replaced. The old version goes to
        the recycle area (``recycled``)."""
        return _saved_file(
            self._send_file("PUT", path, Path(source), {"If-Match": f'"{expected_sha256}"'}), changed_key="changed",
        )

    def make_folder(self, path: str) -> bool:
        """Make a folder (and any missing parents); False if it was already there."""
        data = self._files("POST", "/folder", payload={"path": path})
        if not isinstance(data, dict) or not isinstance(data.get("created"), bool):
            raise ApiError("The Open ERP API returned an invalid folder result.")
        return data["created"]

    def move_file(self, path: str, to: str) -> str:
        """Rename or move a file or folder; nothing at ``to`` is ever replaced. Returns the new path."""
        data = self._files("POST", "/move", payload={"path": path, "to": to})
        if not isinstance(data, dict) or not isinstance(data.get("path"), str):
            raise ApiError("The Open ERP API returned an invalid move result.")
        return data["path"]

    def delete_file(self, path: str) -> str:
        """Move a file or folder to the recycle area (kept 90 days); returns its recycle entry."""
        data = self._files("DELETE", "", params={"path": path})
        if not isinstance(data, dict) or not isinstance(data.get("recycled"), str):
            raise ApiError("The Open ERP API returned an invalid delete result.")
        return data["recycled"]

    def record_folder(self, record_type: str, record_id: str, *, create: bool = False) -> str | None:
        """A saved record's folder path in the document folder (record types from ``record_folders``).

        Without ``create`` nothing is made and None means the record has no folder yet; with it the
        folder is made where Open ERP files that record."""
        if record_type == SALES_CUSTOMER:
            self._require_sales_documents()
        if create:
            data = self._files("POST", "/record-folder", payload={"record_type": record_type, "record_id": record_id})
        else:
            data = self._files("GET", "/record-folder", params={"record_type": record_type, "record_id": record_id})
        path = data.get("path") if isinstance(data, dict) else ""
        if not (isinstance(path, str) and path or path is None and not create):
            raise ApiError("The Open ERP API returned an invalid record folder.")
        return path

    def plan_record_folder_move(self, record_type: str, record_id: str) -> RecordFolderMove | None:
        """After saving, check whether the record's existing folder should be renamed."""
        if not self._supports("record-folder-moves"):
            raise ApiError("Update the Open ERP server to move folders after renaming records.")
        try:
            data = self._files("GET", "/record-folder/move", params={"record_type": record_type, "record_id": record_id})
        except ApiError as error:
            if _error_kind(error) == "no_folder":
                return None
            raise
        if data is None:
            return None
        if (not isinstance(data, dict) or data.get("record_type") != record_type or data.get("record_id") != record_id
                or not all(isinstance(data.get(key), str) and data[key] for key in ("root_id", "path", "to", "version"))):
            raise ApiError("The Open ERP API returned an invalid record folder move.")
        return RecordFolderMove(record_type, record_id, data["root_id"], data["path"], data["to"], data["version"])

    def move_record_folder(self, move: RecordFolderMove) -> str:
        """Apply the confirmed offer only while the saved record and folder still match it."""
        data = self._files("POST", "/record-folder/move", payload=asdict(move))
        if not isinstance(data, dict) or data.get("path") != move.to:
            raise ApiError("The Open ERP API did not confirm the requested folder move. Refresh the record.")
        return move.to

    # -- Generated documents ---------------------------------------------------------------------

    def _generated(
        self, kind: str, payload: Any, *, replace: bool = False, read: Callable[[HTTPResponse], Any] | None = None,
    ) -> Any:
        """A /v1/generated request. With ``read`` the API files nothing and sends the PDF, or a ZIP of
        the files when there are several, to ``read``."""
        params = {"replace": "true" if replace else "false", "file": "false" if read is not None else "true"}
        return self._generated_request("POST", kind, params=params, payload=payload, read=read)

    def _generated_request(self, method: str, kind: str, **kwargs: Any) -> Any:
        """A /v1/generated request, turning the server's explanation into the error message."""
        if not self._supports("generated-documents"):
            raise ApiError("This Open ERP server cannot make documents yet. Ask your administrator to update it.")
        try:
            return self._request(method, f"/v1/generated/{kind}", timeout=FILE_TIMEOUT, **kwargs)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "exists":
                paths = error.detail.get("paths")
                raise DocumentExistsError(
                    _error_message(error), detail=error.detail,
                    paths=tuple(path for path in paths if isinstance(path, str)) if isinstance(paths, list) else (),
                ) from error
            message = _error_message(error) if isinstance(error.detail, dict) else error.detail
            if isinstance(message, str) and message and message != str(error):
                raise ApiError(message, status=error.status, detail=error.detail) from error
            raise

    def generate_quote(self, draft: Quote, *, replace: bool = False) -> list[GeneratedFile]:
        """Make the quote's PDF and file it in the customer's QUOTES folder; the quote need not be saved.

        DocumentExistsError means it is already filed: ask, then call again with ``replace=True``.
        """
        return _generated_files(self._generated("quote", _quote_to_json(draft), replace=replace))

    def quote_pdf(self, draft: Quote, destination: str | Path) -> Path:
        """Make the quote's PDF and save it at ``destination`` only, filing nothing in the ERP."""
        self._download(destination, lambda save: self._generated("quote", _quote_to_json(draft), read=save))
        return Path(destination)

    def generate_material_plan(self, plan: MaterialPlan, *, replace: bool = False) -> list[GeneratedFile]:
        """Make the plan's cut sheet and file it in Production / Material Plans; the plan need not be saved."""
        return _generated_files(self._generated("material-plan", {"plan": plan_to_dict(plan)}, replace=replace))

    def material_plan_pdf(self, plan: MaterialPlan, destination: str | Path) -> Path:
        """Make the plan's cut sheet and save it at ``destination`` only, filing nothing in the ERP."""
        payload = {"plan": plan_to_dict(plan)}
        self._download(destination, lambda save: self._generated("material-plan", payload, read=save))
        return Path(destination)

    def generate_material_label(self, record: Certificate) -> list[GeneratedFile]:
        """Make a saved certificate's tag (a PNG) and file it in a Labels folder beside its PDF. The same
        tag again gives the label already filed; a changed one is a new version. Refused if the
        certificate changed since ``record`` was loaded."""
        if not self._supports("material-labels"):
            raise ApiError("This Open ERP server cannot make material labels yet. Ask your administrator to update it.")
        payload = {"certificate_id": record.entity_id, "updated_at": record.updated_at}
        return _generated_files(self._generated("material-label", payload))

    def _inspection_reports(
        self, path: str, expected_sha256: str, *, asset_list_only: bool = False, replace: bool = False,
        read: Callable[[HTTPResponse], str] | None = None,
    ) -> Any:
        if not self._supports("inspection-reports"):
            raise ApiError(
                "This Open ERP server cannot make inspection reports yet. Ask your administrator to update it."
            )
        payload = {"path": path, "expected_sha256": expected_sha256, "asset_list_only": asset_list_only}
        try:
            return self._generated("inspection-reports", payload, replace=replace, read=read)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "changed":
                raise InspectionJobChangedError(str(error), status=409, detail=error.detail) from error
            raise

    def generate_inspection_reports(
        self, path: str, expected_sha256: str, *, asset_list_only: bool = False, replace: bool = False,
    ) -> InspectionReports:
        """File the reports beside the saved inspection job, only for the version reviewed in Results."""
        data = self._inspection_reports(path, expected_sha256, asset_list_only=asset_list_only, replace=replace)
        files = _generated_files(data)
        if len(files) != (1 if asset_list_only else 2):
            raise ApiError("The Open ERP API returned an incomplete set of inspection reports.")
        return InspectionReports(files, _inspection_warnings(data.get("warnings")))

    def inspection_asset_pdf(self, path: str, expected_sha256: str, destination: str | Path) -> Path:
        """Save just the batch asset list outside the ERP."""
        self._download(destination, lambda save: self._inspection_reports(
            path, expected_sha256, asset_list_only=True, read=save,
        ))
        return Path(destination)

    def inspection_report_pdfs(
        self, path: str, expected_sha256: str, destination: str | Path, summary: str | Path,
    ) -> tuple[str, ...]:
        """Save both PDFs outside the ERP at the confirmed destinations; return the calibration notes."""
        full, brief = Path(destination), Path(summary)
        if full.parent != brief.parent or full.resolve() == brief.resolve():
            raise ValueError("Choose different filenames in the same folder for the Full and Summary reports.")
        with tempfile.TemporaryDirectory(prefix=".open-erp-reports-", dir=full.parent) as folder:
            made = self._unpack(folder, lambda save: self._inspection_reports(path, expected_sha256, read=save))
            warnings: tuple[str, ...] = ()
            if made and made[-1].name == "warnings.json":
                try:
                    warnings = _inspection_warnings(json.loads(made.pop().read_text(encoding="utf-8")))
                except ValueError as error:
                    raise ApiError("The Open ERP API returned unreadable calibration certificate notes.") from error
            if len(made) != 2 or not all(item.suffix.lower() == ".pdf" for item in made):
                raise ApiError("The Open ERP API did not send both inspection report PDFs.")
            backup = Path(folder) / "previous.bak"
            if full.is_file():
                os.replace(full, backup)
            try:
                os.replace(made[0], full)
                os.replace(made[1], brief)
            except OSError:
                if backup.exists():
                    os.replace(backup, full)
                elif not made[0].exists():
                    full.unlink()
                raise
            return warnings

    def generate_tool_build_sheet(
        self, assemblies: list[ToolAssembly], *, include_cost: bool = False, replace: bool = False,
    ) -> list[GeneratedFile]:
        """Make one PDF of build sheets for ``assemblies`` (saved or not) and file it in Production /
        Tool Build Sheets."""
        payload = {"assemblies": [asdict(assembly) for assembly in assemblies], "include_cost": include_cost}
        return _generated_files(self._generated("tool-build-sheet", payload, replace=replace))

    def tool_build_sheet_pdf(
        self, assemblies: list[ToolAssembly], destination: str | Path, *, include_cost: bool = False,
    ) -> Path:
        """Make the build sheets and save them at ``destination`` only, filing nothing in the ERP."""
        payload = {"assemblies": [asdict(assembly) for assembly in assemblies], "include_cost": include_cost}
        self._download(destination, lambda save: self._generated("tool-build-sheet", payload, read=save))
        return Path(destination)

    def generate_invoice(self, invoice_id: str, *, replace: bool = False) -> list[GeneratedFile]:
        """Make the saved invoice's PDF and file it in the customer's INVOICES folder.

        DocumentExistsError means it is already filed: ask, then call again with ``replace=True``.
        """
        return _generated_files(self._generated("invoice", {"invoice_id": invoice_id}, replace=replace))

    def invoice_pdf(self, invoice_id: str, destination: str | Path) -> Path:
        """Make the saved invoice's PDF and save it at ``destination`` only, filing nothing in the ERP."""
        payload = {"invoice_id": invoice_id}
        self._download(destination, lambda save: self._generated("invoice", payload, read=save))
        return Path(destination)

    def generate_packing_labels(self, invoice_id: str, *, replace: bool = False) -> list[GeneratedFile]:
        """Make the saved invoice's packing labels and file them in the customer's INVOICES folder: one
        PDF, then the same labels as images in a folder of the same name (``.../Label 001.png``...).
        Replacing replaces the whole folder."""
        return _generated_files(self._generated("packing-labels", {"invoice_id": invoice_id}, replace=replace))

    def packing_labels_files(self, invoice_id: str, folder: str | Path) -> list[Path]:
        """Make the saved invoice's packing labels and save them in ``folder``, such as a temporary
        folder, filing nothing in the ERP. Returns the files laid out as they would be filed: the PDF,
        then each label image in a folder of the same name."""
        payload = {"invoice_id": invoice_id}
        return self._unpack(folder, lambda save: self._generated("packing-labels", payload, read=save))

    def generate_traveler(
        self, job_id: str, *, reviewed_version: str = "", replace: bool = False,
    ) -> list[GeneratedFile]:
        """Make the saved job's traveler PDF and file it in the job's folder. With ``reviewed_version``,
        the review stamp of the PO line it is printed from, the API refuses if the PO line, part build
        or traveler changed since.

        DocumentExistsError means it is already filed: ask, then call again with ``replace=True``.
        """
        payload = {"job_id": job_id, "reviewed_version": reviewed_version}
        return _generated_files(self._generated("traveler", payload, replace=replace))

    def traveler_pdf(self, job_id: str, destination: str | Path, *, reviewed_version: str = "") -> Path:
        """Make the saved job's traveler PDF and save it at ``destination`` only, filing nothing in the ERP."""
        payload = {"job_id": job_id, "reviewed_version": reviewed_version}
        self._download(destination, lambda save: self._generated("traveler", payload, read=save))
        return Path(destination)

    def shop_board_documents(self, card: BoardCard) -> PacketSources:
        """The saved PDFs for this PO line or component, with each readable file listed separately."""
        if not self._supports("shop-board-documents"):
            raise ApiError("Update the Open ERP server to open Shop Board documents.")
        payload = asdict(BoardDocumentKey.from_row(card.row))
        sources = _packet_sources(self._generated_request("POST", "shop-board/sources", payload=payload))
        for item in sources.documents:
            path = PurePosixPath(item.path)
            if (path.is_absolute() or ".." in path.parts or "\\" in item.path or ":" in item.path
                    or path.suffix.lower() != ".pdf"):
                raise ApiError("The Open ERP API returned an invalid Shop Board PDF path.")
        return sources

    def traveler_packet_sources(self, job_id: str, *, reviewed_version: str = "") -> PacketSources:
        """The saved PDFs the saved job's traveler packet can hold, each once, in packet order."""
        payload = {"job_id": job_id, "reviewed_version": reviewed_version}
        return _packet_sources(self._generated_request("POST", "traveler-packet/sources", payload=payload))

    def generate_traveler_packet(
        self, job_id: str, documents: Sequence[PacketSource], *, reviewed_version: str = "", replace: bool = False,
    ) -> list[GeneratedFile]:
        """Combine ``documents``, in order, into the job's traveler packet, filed in its job folder's
        DOCUMENT PACKETS folder. ``reviewed_version`` is checked as for ``generate_traveler``.

        DocumentExistsError means it is already filed: ask, then call again with ``replace=True``.
        """
        payload = {"job_id": job_id, "reviewed_version": reviewed_version, "documents": _packet_documents(documents)}
        return _generated_files(self._generated("traveler-packet", payload, replace=replace))

    def traveler_packet_pdf(
        self, job_id: str, documents: Sequence[PacketSource], destination: str | Path, *, reviewed_version: str = "",
    ) -> Path:
        """Combine ``documents`` into the job's traveler packet and save it at ``destination`` only."""
        payload = {"job_id": job_id, "reviewed_version": reviewed_version, "documents": _packet_documents(documents)}
        self._download(destination, lambda save: self._generated("traveler-packet", payload, read=save))
        return Path(destination)

    def invoice_packet_sources(self, invoice_id: str) -> PacketSources:
        """The saved PDFs the saved invoice's packet can hold, each once, in packet order."""
        payload = {"invoice_id": invoice_id}
        return _packet_sources(self._generated_request("POST", "invoice-packet/sources", payload=payload))

    def generate_invoice_packet(self, invoice_id: str, documents: Sequence[PacketSource]) -> list[GeneratedFile]:
        """Combine ``documents``, in order, into a new version of the invoice's packet; earlier ones are kept."""
        payload = {"invoice_id": invoice_id, "documents": _packet_documents(documents)}
        return _generated_files(self._generated("invoice-packet", payload))

    def invoice_packet_pdf(self, invoice_id: str, documents: Sequence[PacketSource], destination: str | Path) -> Path:
        """Combine ``documents`` into the invoice's packet and save it at ``destination`` only."""
        payload = {"invoice_id": invoice_id, "documents": _packet_documents(documents)}
        self._download(destination, lambda save: self._generated("invoice-packet", payload, read=save))
        return Path(destination)

    def invoice_packets(self, invoice_id: str) -> list[SavedPacket]:
        """The saved invoice's filed packets, newest first."""
        data = self._generated_request("GET", "invoice-packets", params={"invoice_id": invoice_id})
        packets = data.get("packets") if isinstance(data, dict) else None
        if not isinstance(packets, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("path"), str) and type(entry.get("size")) is int
            and isinstance(entry.get("modified"), str)
            for entry in packets
        ):
            raise ApiError("The Open ERP API returned an invalid list of saved packets.")
        return [SavedPacket(entry["path"], entry["size"], entry["modified"]) for entry in packets]

    def _unpack(self, folder: str | Path, fetch: Callable[[Callable[[HTTPResponse], str]], str]) -> list[Path]:
        """Save the ZIP ``fetch`` streams, then unpack it into ``folder``; returns the files, in order."""
        target = Path(folder)
        archive = target / f".open-erp-copy-{uuid4().hex}.zip"
        try:
            self._download(archive, fetch)
            saved = []
            with zipfile.ZipFile(archive) as unpacking:
                for entry in unpacking.infolist():
                    if entry.is_dir():
                        continue
                    parts = entry.filename.split("/")
                    if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
                        raise ApiError(f"The Open ERP API sent a file with an unsafe name: {entry.filename}")
                    path = target.joinpath(*parts)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with unpacking.open(entry) as source, path.open("xb") as copy:
                        shutil.copyfileobj(source, copy)
                    saved.append(path)
            return saved
        except (OSError, zipfile.BadZipFile) as error:
            raise ApiError(f"Could not save the documents in {target}: {error}") from error
        finally:
            archive.unlink(missing_ok=True)

    def login(self, username: str, password: str) -> dict[str, Any]:
        payload = {"username": username, "password": password}
        try:
            # Named in the administrators' Connected Devices list; older servers ignore it.
            payload["device"] = socket.gethostname()[:64]
        except OSError:
            pass
        data = self._request("POST", "/v1/auth/login", payload=payload)
        if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
            raise ApiError("The Open ERP API returned an invalid sign-in response.")
        account = data.get("account")
        if not isinstance(account, dict) or not isinstance(account.get("id"), str):
            raise ApiError("The Open ERP API returned an invalid sign-in response.")
        self._token = data["access_token"]
        return account

    def current_user(self) -> dict[str, Any]:
        data = self._get("/v1/auth/me")
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise ApiError("The Open ERP API returned an invalid user identity.")
        return data

    def certificate_authority(self) -> str:
        """The shop server's public certificate authority (PEM); works before sign-in."""
        data = self._get("/v1/connection/certificate-authority")
        authority = data.get("certificate_authority") if isinstance(data, dict) else None
        if not isinstance(authority, str) or not authority:
            raise ApiError("The server returned an invalid certificate authority.")
        return authority

    def pilot_schedule(self) -> tuple[bool, list[PilotScheduleRow]]:
        data = self._get("/v1/pilot/schedule")
        if (
            not isinstance(data, dict) or not isinstance(data.get("show_prices"), bool)
            or not isinstance(data.get("rows"), list)
        ):
            raise ApiError("The server returned an invalid schedule preview.")
        show_prices = data["show_prices"]
        return show_prices, [PilotScheduleRow.from_response(row, show_prices=show_prices) for row in data["rows"]]

    def logout(self) -> None:
        if not self._token:  # The server update hand-off already signed this session out.
            return
        try:
            if self._request("POST", "/v1/auth/logout") is not None:
                raise ApiError("The Open ERP API returned an unexpected response.")
        finally:
            self._token = ""

    def user_accounts(self) -> list[AccountSummary]:
        data = self._request("GET", "/v1/auth/accounts")
        if not isinstance(data, list):
            raise ApiError("The Open ERP API returned an invalid accounts list.")
        return [AccountSummary.from_response(account) for account in data]

    def user_sessions(self) -> list[UserSessionSummary]:
        data = self._request("GET", "/v1/auth/sessions")
        if not isinstance(data, list):
            raise ApiError("The Open ERP API returned an invalid sessions list.")
        return [UserSessionSummary.from_response(item) for item in data]

    def auth_audit_history(self) -> list[AuthAuditEntry]:
        data = self._request("GET", "/v1/auth/audit")
        if not isinstance(data, list):
            raise ApiError("The Open ERP API returned an invalid audit history.")
        return [AuthAuditEntry.from_response(item) for item in data]

    def newer_clients(self) -> list[NewerClientAttempt]:
        """Newer app releases this server refused at sign-in, newest first; empty from servers without the list."""
        if not self._supports("newer-clients"):
            return []
        data = self._request("GET", "/v1/auth/newer-clients")
        if not isinstance(data, list):
            raise ApiError("The Open ERP API returned an invalid newer-desktop list.")
        return [NewerClientAttempt.from_response(item) for item in data]

    def server_health(self) -> ServerHealth | None:
        """The setup administrators' Server Health board; None from servers without it."""
        if not self._supports("server-monitoring"):
            return None
        data = self._request("GET", "/v1/monitoring/health", timeout=30)
        try:
            return ServerHealth.model_validate(data)
        except ValidationError as error:
            raise ApiError("The server returned an invalid Server Health reading.") from error

    def server_update(self) -> ServerUpdate | None:
        """Read the last result without contacting the release site. Older servers have no updater."""
        if not self._supports("server-updates"):
            return None
        data = self._request("GET", "/v1/server-updates", timeout=30)
        try:
            return ServerUpdate.model_validate(data)
        except ValidationError as error:
            raise ApiError("The server returned an invalid update status.") from error

    def check_server_update(self) -> None:
        if self._request("POST", "/v1/server-updates/check") != {"state": "checking"}:
            raise ApiError("The server did not confirm the release check.")

    def install_server_update(self, version: str, commit: str, *, confirm_pause: bool) -> None:
        result = self._request("POST", "/v1/server-updates/install", payload={
            "version": version, "commit": commit, "confirm_pause": confirm_pause,
        }, timeout=30)
        if result != {"state": "queued", "version": version}:
            raise ApiError("The server did not confirm the update request. Check Server Health before retrying.")
        self._token = ""

    def skip_newer_release(self, release: str) -> None:
        """Stop telling administrators about ``release`` and older ones."""
        if self._request("POST", "/v1/auth/newer-clients/skip", payload={"release": release}) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def revoke_user_session(self, session_id: str) -> None:
        if self._request("DELETE", f"/v1/auth/sessions/{quote(session_id, safe='')}") is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def create_user_account(
        self, username: str, password: str, *, is_admin: bool, employee_id: str | None = None,
    ) -> AccountSummary:
        payload: dict[str, object] = {"username": username, "password": password, "is_admin": is_admin}
        if employee_id is not None:
            payload["employee_id"] = employee_id
        return AccountSummary.from_response(self._request("POST", "/v1/auth/accounts", payload=payload))

    def set_user_active(self, account_id: str, active: bool) -> None:
        if self._request("PUT", f"/v1/auth/accounts/{quote(account_id, safe='')}/active",
                         payload={"active": active}) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def reset_user_password(self, account_id: str, password: str, *, confirm_password: str | None = None) -> None:
        """A role holder's password needs ``confirm_password``: an owner-level administrator's own password."""
        payload = {"password": password}
        if confirm_password is not None:
            payload["confirm_password"] = confirm_password
        if self._request("POST", f"/v1/auth/accounts/{quote(account_id, safe='')}/reset-password",
                         payload=payload) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def set_user_roles(
        self, account_id: str, roles: list[str], *, confirm_password: str, password: str | None = None,
    ) -> None:
        """Replace another account's roles (owner-level); an empty list removes them all.

        Giving roles to an account without any needs a new ``password``."""
        payload: dict[str, object] = {"roles": list(roles), "confirm_password": confirm_password}
        if password is not None:
            payload["password"] = password
        if self._request("PUT", f"/v1/auth/accounts/{quote(account_id, safe='')}/roles", payload=payload) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def server_roles(self) -> list[ServerRole]:
        """The server's business roles, in name order (setup administrators)."""
        data = self._request("GET", "/v1/auth/roles")
        if not isinstance(data, list):
            raise ApiError("The Open ERP API returned an invalid roles list.")
        return [ServerRole.from_response(item) for item in data]

    def save_server_roles(self, roles: list[ServerRole], *, confirm_password: str) -> None:
        """Replace the server's roles (owner-level). Holders of a changed role are signed out."""
        payload = {
            "roles": [
                {"role_id": role.role_id, "name": role.name, "permissions": sorted(role.permissions)}
                for role in roles
            ],
            "confirm_password": confirm_password,
        }
        if self._request("PUT", "/v1/auth/roles", payload=payload) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def set_user_employee(self, account_id: str, employee_id: str | None, *, confirm_password: str) -> str | None:
        """Link an account to an employee, or unlink it with None (owner-level). Returns the employee's name."""
        data = self._request("PUT", f"/v1/auth/accounts/{quote(account_id, safe='')}/employee",
                             payload={"employee_id": employee_id, "confirm_password": confirm_password})
        if not isinstance(data, dict) or (data.get("employee_name") is not None
                                          and not isinstance(data.get("employee_name"), str)):
            raise ApiError("The Open ERP API returned an unexpected response.")
        return data.get("employee_name")

    def server_documents(self) -> dict[str, str]:
        data = self._get("/v1/setup/documents")
        if (
            not isinstance(data, dict) or data.get("status") not in ("ready", "not_configured", "unavailable")
            or (data["status"] == "ready" and not isinstance(data.get("name"), str))
        ):
            raise ApiError("The Open ERP API returned an invalid document folder status.")
        return data

    def workspace(self) -> dict[str, str]:
        data = self._get("/v1/workspace")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("workspace_id"), str)
            or not isinstance(data.get("backend"), str)
            or not isinstance(data.get("api_version"), str)
        ):
            raise ApiError("The Open ERP API returned an invalid workspace identity.")
        try:
            UUID(data["workspace_id"])
        except ValueError as error:
            raise ApiError("The Open ERP API returned an invalid workspace identity.") from error
        return data

    def prepare_workspace(self, *, timeout: float | None = None) -> None:
        if self._request("POST", "/v1/workspace/prepare", timeout=timeout) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def _settings(self, method: str, key: str, payload: Any = None) -> Any:
        try:
            return self._request(method, f"/v1/settings/{key}", payload=payload)
        except ApiError as error:
            if error.status == 400:
                raise ValueError(_error_message(error)) from error
            if error.status == 409:
                raise StaleRecordError(_error_message(error)) from error
            raise

    def company_profile(self) -> CompanyProfile:
        data = self._settings("GET", "company")
        try:
            for key in ("logo", "application_icon"):
                data[key] = base64.b64decode(data[key], validate=True)
            profile = CompanyProfile(**data)
            profile.validate_print_settings()
            return profile
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid company profile.") from error

    def save_company_profile(self, profile: CompanyProfile) -> None:
        data = asdict(profile)
        for key in ("logo", "application_icon"):
            data[key] = base64.b64encode(data[key]).decode("ascii")
        self._settings("PUT", "company", data)

    def todo_settings(self) -> TodoSettings:
        data = self._settings("GET", "todo")
        try:
            data["messages"] = tuple(data["messages"])
            settings = TodoSettings(**data)
            settings.validate()
            return settings
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid To Do settings.") from error

    def save_todo_settings(self, settings: TodoSettings) -> None:
        settings.validate()
        self._settings("PUT", "todo", asdict(settings))

    def timeout_minutes(self) -> int:
        data = self._settings("GET", "timeout")
        if not isinstance(data, dict) or type(data.get("minutes")) is not int:
            raise ApiError("The Open ERP API returned an invalid idle timeout.")
        return data["minutes"]

    def save_timeout_minutes(self, minutes: int) -> None:
        self._settings("PUT", "timeout", {"minutes": minutes})

    def save_margin_limits(self, limits: MarginLimits) -> None:
        self._settings("PUT", "margin-limits", {
            "red_below": str(limits.red_below), "green_above": str(limits.green_above),
        })

    def document_root_setting(self) -> DocumentRootSetting | None:
        data = self._settings("GET", "document-root")
        try:
            return None if data is None else DocumentRootSetting(**data)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid document root.") from error

    def change_document_root(self, setting: DocumentRootSetting, expected: DocumentRootSetting | None) -> None:
        try:
            self._settings("PUT", "document-root", {
                "setting": asdict(setting), "expected": asdict(expected) if expected else None,
            })
        except ValueError as error:
            raise DocumentStoreError(str(error)) from error

    def cpi_values(self) -> dict:
        return self._settings("GET", "cpi")

    def claim_cpi_check(self, manual: bool, updated_by: str) -> bool:
        result = self._settings("POST", "cpi/check", {"manual": manual, "updated_by": updated_by})
        if not isinstance(result, bool):
            raise ApiError("The Open ERP API returned an invalid CPI check result.")
        return result

    def save_cpi(self, values: dict[int, float], updated_by: str) -> dict:
        return self._settings("PUT", "cpi", {"values": values, "updated_by": updated_by})

    def quote_history(self, part_number: str) -> list[dict[str, object]]:
        rows = self._request("GET", "/v1/quote-history", params={"part_number": part_number})
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ApiError("The Open ERP API returned invalid quote history.")
        return rows

    def invoice_statuses(
        self, as_of: date | None = None, *, number: str = "", open_only: bool = False,
    ) -> list[RemoteInvoiceStatus]:
        params = {"open_only": "true" if open_only else "false"}
        if as_of is not None:
            params["as_of"] = as_of.isoformat()
        if number.strip():
            params["number"] = number.strip()
        payload = self._get("/v1/invoices/status", params)
        return [
            RemoteInvoiceStatus(**{**item, "total": Decimal(item["total"])})
            for item in payload["invoices"]
        ]

    def master_schedule_rows(self) -> list[ScheduleRow]:
        """Load the same complete schedule snapshot used by the Master Schedule screen."""
        try:
            payload = self._get("/v1/master-schedule/rows")
            return [_schedule_row_from_json(item) for item in payload["rows"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Master Schedule response.") from error

    def set_master_schedule_comment(self, line_id: str, comment: str) -> None:
        """Set a schedule-line comment through the authenticated API."""
        self._put(
            f"/v1/master-schedule/rows/{quote(line_id, safe='')}/comment",
            {"comment": comment},
        )

    def _schedule_action(self, method: str, path: str, payload: dict[str, object] | None = None) -> None:
        try:
            if self._request(method, f"/v1/master-schedule/{path}", payload=payload) is not None:
                raise ApiError("The Open ERP API returned an unexpected response.")
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def set_master_schedule_status(self, line_id: str, manual_status: str, *, expected: str) -> None:
        self._schedule_action(
            "PUT", f"rows/{quote(line_id, safe='')}/manual-status",
            {"manual_status": manual_status, "expected": expected},
        )

    def close_master_schedule_lines(self, line_ids: list[str]) -> None:
        self._schedule_action("POST", "close", {"line_ids": line_ids})

    def reopen_master_schedule_line(self, line_id: str) -> None:
        self._schedule_action("POST", f"rows/{quote(line_id, safe='')}/reopen")

    def auto_close_paid_lines(self) -> list[str]:
        """Close lines that have sat in the board's Paid view for 60 days and return their ids."""
        payload = self._request("POST", "/v1/master-schedule/auto-close", payload={})
        try:
            line_ids = payload["line_ids"]
            if not isinstance(line_ids, list) or not all(isinstance(line_id, str) for line_id in line_ids):
                raise TypeError
            return line_ids
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid auto-close response.") from error

    def part_build_summaries(self, *, include_obsolete: bool = True) -> list[dict[str, str]]:
        try:
            return [dict(item) for item in self._get(
                "/v1/part-builds", {"include_obsolete": _flag(include_obsolete)},
            )["parts"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid part-build list.") from error

    def quote_summaries(self) -> list[dict[str, str]]:
        try:
            return [dict(item) for item in self._get("/v1/quotes")["quotes"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid quote list.") from error

    def quote(self, entity_id: str) -> Quote | None:
        try:
            return _quote_from_json(self._get(f"/v1/quotes/{quote(entity_id, safe='')}"))
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def save_quote(self, saved_quote: Quote, *, as_new: bool = False) -> Quote:
        payload = _quote_to_json(saved_quote)
        try:
            if as_new:
                response = self._request("POST", "/v1/quotes", payload=payload)
            else:
                response = self._request(
                    "PUT", f"/v1/quotes/{quote(saved_quote.entity_id, safe='')}", payload=payload,
                )
            return _quote_from_json(response)
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def quote_line_price(
        self, customer: str, part_number: str, revision: str, quantity: int,
    ) -> dict[str, str] | None:
        try:
            result = self._get("/v1/quotes/line-price", {
                "customer": customer,
                "part_number": part_number,
                "revision": revision,
                "quantity": str(quantity),
            })
            return None if result is None else dict(result)
        except (TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid quote price.") from error

    def latest_quote_for_part(self, customer: str, part_number: str, revision: str = "") -> Quote | None:
        result = self._get("/v1/quotes/latest-for-part", {
            "customer": customer,
            "part_number": part_number,
            "revision": revision,
        })
        return _quote_from_json(result) if result is not None else None

    def quote_settings(self) -> dict[str, Any]:
        try:
            result = self._get("/v1/quotes/settings")
            return {
                "rounding_increment": float(result["rounding_increment"]),
                "closing_messages": tuple(result["closing_messages"]),
                "default_salesperson_id": result["default_salesperson_id"],
                "sales_contact": dict(result["sales_contact"]),
            }
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid Quote Builder settings.") from error

    def save_quote_settings(self, rounding_increment: float, closing_messages: str) -> None:
        try:
            self._put("/v1/quotes/settings", {
                "rounding_increment": _decimal_text(rounding_increment),
                "closing_messages": closing_messages,
            })
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def save_quote_sales_contact(self, sales_contact: Mapping[str, str]) -> None:
        self._put("/v1/quotes/sales-contact", dict(sales_contact))

    def sent_quote_follow_ups(self) -> list[dict[str, str]]:
        fields = (
            "quote_id", "quote_number", "customer", "salesperson_id", "salesperson",
            "sent_date", "follow_up_date", "status", "parts",
        )
        try:
            quotes = self._get("/v1/quotes/follow-ups")["quotes"]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid quote follow-up list.") from error
        if not isinstance(quotes, list) or any(
            not isinstance(item, dict) or any(not isinstance(item.get(field), str) for field in fields)
            for item in quotes
        ):
            raise ApiError("The Open ERP API returned an invalid quote follow-up list.")
        return [{field: item[field] for field in fields} for item in quotes]

    def quote_follow_up(self, quote_id: str) -> FollowUp:
        try:
            return FollowUp(**self._get(f"/v1/quotes/{quote(quote_id, safe='')}/follow-up"))
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid quote follow-up data.") from error

    def save_quote_follow_up(
        self, quote_id: str, *, sent_date: str, follow_up_date: str, status: str,
    ) -> FollowUp:
        try:
            result = self._request(
                "PUT", f"/v1/quotes/{quote(quote_id, safe='')}/follow-up",
                payload={
                    "sent_date": sent_date, "follow_up_date": follow_up_date, "status": status,
                },
            )
            return FollowUp(**result)
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def clear_quote_follow_up(self, quote_id: str) -> None:
        self._request("DELETE", f"/v1/quotes/{quote(quote_id, safe='')}/follow-up")

    def mark_quote_sent(self, quote_id: str, sent_date: date | None = None) -> FollowUp:
        params = {"sent_date": sent_date.isoformat()} if sent_date else None
        try:
            result = self._request(
                "POST", f"/v1/quotes/{quote(quote_id, safe='')}/follow-up/sent", params=params,
            )
            return FollowUp(**result)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid quote follow-up data.") from error

    def employee_choices(self, *, include_inactive: bool = False) -> list[Employee]:
        try:
            return [
                Employee(entity_id=item["entity_id"], name=item["name"], active=item["active"],
                         employee_number=item.get("employee_number", ""))
                for item in self._get("/v1/employees/choices", {
                    "include_inactive": _flag(include_inactive),
                })["employees"]
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid employee choices.") from error

    def employees(self, *, include_inactive: bool = False) -> list[Employee]:
        try:
            return [Employee(**item) for item in self._get(
                "/v1/employees", {"include_inactive": _flag(include_inactive)},
            )["employees"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid employee list.") from error

    def employee(self, entity_id: str) -> Employee | None:
        try:
            payload = self._get(f"/v1/employees/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        try:
            return Employee(**payload)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid employee.") from error

    def save_employee(self, employee: Employee, *, overwrite: bool = False) -> Employee:
        try:
            payload = self._request(
                "PUT", f"/v1/employees/{quote(employee.entity_id, safe='')}",
                params={"overwrite": _flag(overwrite)}, payload=asdict(employee),
            )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise
        try:
            return Employee(**payload)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid employee.") from error

    def time_sessions(self, employee_id: str, first: date, last: date) -> list[WorkSession]:
        try:
            return [WorkSession(**item) for item in self._get("/v1/time-sessions", {
                "employee_id": employee_id, "first": first.isoformat(), "last": last.isoformat(),
            })["sessions"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid work sessions.") from error

    def time_session(self, entity_id: str) -> WorkSession | None:
        try:
            payload = self._get(f"/v1/time-sessions/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        try:
            return WorkSession(**payload)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid work session.") from error

    def save_time_session(self, session: WorkSession) -> None:
        try:
            self._request(
                "PUT", f"/v1/time-sessions/{quote(session.entity_id, safe='')}", payload=asdict(session),
            )
        except ApiError as error:
            if (error.status, _error_kind(error)) in ((400, "invalid"), (409, "conflict")):
                raise ValueError(_error_message(error)) from error
            raise

    def save_time_session_checked(self, session: WorkSession, baseline: WorkSession | None) -> None:
        try:
            self._request(
                "POST", f"/v1/time-sessions/{quote(session.entity_id, safe='')}/checked",
                payload={"session": asdict(session), "baseline": asdict(baseline) if baseline is not None else None},
            )
        except ApiError as error:
            if (error.status, _error_kind(error)) in ((400, "invalid"), (409, "conflict"), (409, "stale")):
                raise ValueError(_error_message(error)) from error
            raise

    def delete_time_session(self, entity_id: str) -> None:
        try:
            self._request("DELETE", f"/v1/time-sessions/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404 and _error_kind(error) == "not_found":
                raise ValueError(_error_message(error)) from error
            raise

    def part_build(self, entity_id: str) -> PartBuild | None:
        try:
            return _part_build_from_json(
                self._get(f"/v1/part-builds/{quote(entity_id, safe='')}")
            )
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def save_part_build(self, build: PartBuild, *, as_new: bool = False) -> PartBuild:
        payload = _part_build_to_json(build)
        try:
            if as_new:
                response = self._request("POST", "/v1/part-builds", payload=payload)
            else:
                response = self._request(
                    "PUT", f"/v1/part-builds/{quote(build.entity_id, safe='')}", payload=payload,
                )
            return _part_build_from_json(response)
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def set_part_build_status(
        self, entity_id: str, status: str, reason: str, expected_version: str,
    ) -> None:
        try:
            self._put(
                f"/v1/part-builds/{quote(entity_id, safe='')}/status",
                {"status": status, "reason": reason, "expected_version": expected_version},
            )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def part_build_deletion_references(self, entity_id: str) -> tuple[list[str], str]:
        try:
            result = self._get(
                f"/v1/part-builds/{quote(entity_id, safe='')}/deletion-check",
            )
            blockers = result["blockers"]
            expected_version = result["expected_version"]
            if not isinstance(blockers, list) or not all(isinstance(item, str) for item in blockers):
                raise TypeError("blockers must be a list of strings")
            if not isinstance(expected_version, str):
                raise TypeError("expected_version must be text")
            return blockers, expected_version
        except ApiError as error:
            if error.status in (404, 409) and _error_kind(error) in ("not_found", "invalid"):
                raise ValueError(_error_message(error)) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Part Build deletion check.") from error

    def delete_part_build(self, entity_id: str, expected_version: str) -> tuple[str, str | None]:
        try:
            result = self._request(
                "DELETE", f"/v1/part-builds/{quote(entity_id, safe='')}",
                params={"expected_version": expected_version},
                timeout=max(self.timeout, 150),
            )
            snapshot = result["snapshot"]
            folder = result["folder"]
            if not isinstance(snapshot, str) or (folder is not None and not isinstance(folder, str)):
                raise TypeError("snapshot and folder must be text")
            return snapshot, folder
        except ApiError as error:
            kind = _error_kind(error)
            if (error.status, kind) in ((404, "not_found"), (409, "invalid")):
                raise ValueError(_error_message(error)) from error
            if error.status == 503 and kind in ("backup_failed", "not_deleted"):
                raise ApiError(_error_message(error), status=error.status, detail=error.detail) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Part Build deletion response.") from error

    def operation_rates(self) -> tuple[float, list[OperationRate]]:
        try:
            payload = self._get("/v1/part-builder/operation-rates")
            return float(payload["shop_rate_per_hour"]), [
                _operation_rate_from_json(item) for item in payload["operations"]
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid operation rates.") from error

    def save_operation_rates(self, shop_rate_per_hour: float, operations: list[OperationRate]) -> None:
        body = {
            "shop_rate_per_hour": _decimal_text(shop_rate_per_hour),
            "operations": [_operation_rate_to_json(operation) for operation in operations],
        }
        try:
            if self._request("PUT", "/v1/part-builder/operation-rates", payload=body) is not None:
                raise ApiError("The Open ERP API returned an unexpected response.")
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def part_builder_work_centers(self) -> list[str]:
        try:
            return list(self._get("/v1/part-builder/work-centers")["choices"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid work-center choices.") from error

    def customer_summaries(
        self, *, customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
    ) -> list[dict[str, str]]:
        params = {
            "customers_only": _flag(customers_only),
            "suppliers_only": _flag(suppliers_only),
            "active_only": _flag(active_only),
        }
        try:
            return [dict(item) for item in self._get("/v1/customers", params)["customers"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid contact list.") from error

    def customer(self, entity_id: str) -> Customer | None:
        try:
            payload = self._get(f"/v1/customers/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return _customer_from_json(payload)

    def customer_by_name(self, name: str) -> Customer | None:
        payload = self._get("/v1/customers/lookup", {"name": name})
        return _customer_from_json(payload) if payload is not None else None

    def save_customer(self, customer: Customer, *, as_new: bool = False, overwrite: bool = False) -> Customer:
        """Save through the API; raises the same errors as ``CustomerStore.save``."""
        body = asdict(customer)
        try:
            if as_new:
                payload = self._request("POST", "/v1/customers", payload=body)
            else:
                payload = self._request(
                    "PUT", f"/v1/customers/{quote(customer.entity_id, safe='')}",
                    params={"overwrite": _flag(overwrite)}, payload=body,
                )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleCustomerError(customer.name.strip()) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _customer_from_json(payload)

    def delete_customer(self, entity_id: str) -> None:
        try:
            self._request("DELETE", f"/v1/customers/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "in_use":
                raise CustomerInUseError(dict(error.detail["usage"])) from error
            raise

    def material_certificates(self, *, available_only: bool = False) -> list[Certificate]:
        payload = self._get("/v1/material-certificates", {"available_only": _flag(available_only)})
        return [Certificate(**item) for item in payload["certificates"]]

    def material_plan_summaries(self) -> list[dict[str, object]]:
        return self._get("/v1/material-plans")["plans"]

    def material_plan(self, entity_id: str) -> MaterialPlan:
        try:
            return plan_from_dict(self._get(f"/v1/material-plans/{quote(entity_id, safe='')}"))
        except ApiError as error:
            if error.status == 404:
                raise ValueError("The selected material plan is no longer saved.") from error
            raise

    def save_material_plan(self, plan: MaterialPlan) -> None:
        result = self._request(
            "PUT", f"/v1/material-plans/{quote(plan.entity_id, safe='')}",
            payload={"plan": plan_to_dict(plan)},
        )
        if result is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def delete_material_plan(self, entity_id: str) -> None:
        self._request("DELETE", f"/v1/material-plans/{quote(entity_id, safe='')}")

    def material_plan_suggestions(self) -> list[str]:
        return self._get("/v1/material-plans/material-suggestions")["materials"]

    def remembered_material(self, part_number: str, revision: str) -> str:
        return self._get(
            "/v1/material-plans/remembered-material",
            {"part_number": part_number, "revision": revision},
        )["material"]

    def material_plan_lines_from_purchase_order(self, order_id: str) -> list[PlanLine]:
        payload = self._get(f"/v1/material-plans/purchase-orders/{quote(order_id, safe='')}/lines")
        return [PlanLine(**line) for line in payload["lines"]]

    def add_order_lines_to_material_plan(
        self, plan_name: str, line_refs: list[tuple[str, str]], *, material: str = "", notes: str = "",
    ) -> dict[str, object]:
        result = self._request(
            "POST", "/v1/material-plans/add-order-lines",
            payload={
                "plan_name": plan_name, "line_refs": line_refs, "material": material, "notes": notes,
            },
        )
        result["added"] = [PlanLine(**line) for line in result["added"]]
        return result

    def crystal_ball_parts(self) -> list[PartRecord]:
        try:
            parts = []
            for row in self._get("/v1/crystal-ball/parts")["parts"]:
                values = dict(row)
                values["history"] = {
                    int(entry["year"]): HistoryEntry(**entry) for entry in values["history"]
                }
                values["orders"] = [OrderRecord(**order) for order in values["orders"]]
                parts.append(PartRecord(**values))
            return parts
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid Crystal Ball part history.") from error

    def save_crystal_ball_part_info(
        self, customer: str, part_number: str, revision: str, treatment: str, notes: str,
    ) -> None:
        self._crystal_ball_write("PUT", "/v1/crystal-ball/part-info", {
            "customer": customer, "part_number": part_number, "revision": revision,
            "treatment": treatment, "notes": notes,
        })

    def set_crystal_ball_stock(
        self, customer: str, part_number: str, revision: str, stock: int | None, checked: date | None = None,
    ) -> None:
        self._crystal_ball_write("PUT", "/v1/crystal-ball/stock", {
            "customer": customer, "part_number": part_number, "revision": revision,
            "stock": stock, "checked": checked.isoformat() if checked else None,
        })

    def crystal_ball_stock_counts(self) -> StockCounts:
        try:
            rows = self._get("/v1/crystal-ball/stock")["counts"]
            if not isinstance(rows, list):
                raise TypeError("counts must be a list")
            counts = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise TypeError("count must be an object")
                customer, part_number, revision, stock, checked = (
                    row["customer"], row["part_number"], row["revision"], row["stock"], row["checked"],
                )
                if (
                    not all(isinstance(value, str) for value in (customer, part_number, revision, checked))
                    or not isinstance(stock, int)
                    or isinstance(stock, bool)
                ):
                    raise TypeError("count fields have invalid types")
                counts[part_key(customer, part_number, revision)] = (stock, checked)
            return counts
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid Crystal Ball stock counts.") from error

    def set_crystal_ball_history(
        self, customer: str, part_number: str, revision: str, year: int, quantity: int, revenue: float | None,
    ) -> None:
        self._crystal_ball_write("PUT", "/v1/crystal-ball/history", {
            "customer": customer, "part_number": part_number, "revision": revision,
            "year": year, "quantity": quantity, "revenue": revenue,
        })

    def delete_crystal_ball_history(self, customer: str, part_number: str, revision: str, year: int) -> None:
        params = urlencode({
            "customer": customer, "part_number": part_number, "revision": revision, "year": year,
        })
        self._crystal_ball_write("DELETE", f"/v1/crystal-ball/history?{params}")

    def crystal_ball_revision_usage(self, customer: str, part_number: str) -> list[RevisionUsage]:
        try:
            rows = self._get("/v1/crystal-ball/revision-usage", {
                "customer": customer, "part_number": part_number,
            })["revisions"]
            return [RevisionUsage(**row) for row in rows]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid Crystal Ball revision usage.") from error

    def combine_crystal_ball_revisions(
        self, customer: str, part_number: str, revisions: list[str], new_revision: str,
    ) -> dict[str, int]:
        try:
            return self._request("POST", "/v1/crystal-ball/revisions/combine", payload={
                "customer": customer, "part_number": part_number,
                "revisions": revisions, "new_revision": new_revision,
            })["changed"]
        except ApiError as error:
            if error.status in (400, 409) and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def crystal_ball_pricing_analysis(
        self, customer: str, part_number: str, revision: str, year: int,
    ) -> PricingAnalysis:
        try:
            payload = self._get("/v1/crystal-ball/pricing-analysis", {
                "customer": customer, "part_number": part_number, "revision": revision, "year": str(year),
            })
            return _pricing_analysis_from_dict(payload)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid Crystal Ball pricing data.") from error

    def crystal_ball_margin_limits(self) -> MarginLimits:
        try:
            values = self._get("/v1/crystal-ball/margin-limits")
            return MarginLimits(
                red_below=Decimal(values["red_below"]), green_above=Decimal(values["green_above"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid Crystal Ball margin limits.") from error

    def crystal_ball_stock_label_settings(self) -> CompanyProfile:
        try:
            values = self._get("/v1/crystal-ball/stock-label-settings")
            return CompanyProfile(
                report_color=values["report_color"],
                packing_label_mode=values["packing_label_mode"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid stock-label settings.") from error

    def prepare_crystal_ball_pricing_folder(self, build_id: str) -> Path:
        try:
            values = self._request(
                "POST", "/v1/crystal-ball/pricing-folder", payload={"build_id": build_id},
            )
        except ApiError as error:
            if error.status == 404 and _error_kind(error) == "not_found":
                raise ValueError(_error_message(error)) from error
            raise
        try:
            relative = PurePosixPath(values["folder"])
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise ValueError("The API returned an invalid pricing folder.")
            return ensure_folder(current_document_root(), relative)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid pricing folder.") from error

    def _require_crystal_ball_reports(self) -> None:
        if not self._supports("crystal-ball-reports"):
            raise ApiError("Update the Open ERP server to save Crystal Ball reports.")

    def save_pricing_analysis(
        self, customer: str, part_number: str, revision: str, year: int, *, proposed: str = "", adjusted: bool = False,
    ) -> list[GeneratedFile]:
        """Have the API work out a part's pricing analysis for ``year`` (CPI-adjusted when ``adjusted``)
        with the typed ``proposed`` price, and file it as a dated PDF and JSON pair in the part
        revision's PRICING ANALYSIS folder. Each save is a new pair; nothing is replaced."""
        self._require_crystal_ball_reports()
        payload = {
            "customer": customer, "part_number": part_number, "revision": revision, "year": year,
            "proposed": proposed, "adjusted": adjusted,
        }
        made = _generated_files(self._generated("pricing-analysis", payload))
        if sorted(PurePosixPath(item.path).suffix.casefold() for item in made) != [".json", ".pdf"]:
            raise ApiError("The Open ERP API returned an invalid pricing analysis.")
        return made

    def stock_label_files(
        self, customer: str, part_number: str, revision: str, year: int, average: float, folder: str | Path,
    ) -> tuple[Path, Path]:
        """Have the API draw a part's stock label and save its PNG and PDF in ``folder``, such as a
        temporary folder; nothing is filed in the ERP. Returns (png, pdf)."""
        self._require_crystal_ball_reports()
        payload = {
            "customer": customer, "part_number": part_number, "revision": revision, "year": year, "average": average,
        }
        made = self._unpack(folder, lambda save: self._generated("stock-label", payload, read=save))
        found = {path.suffix.casefold(): path for path in made}
        if len(made) != 2 or set(found) != {".png", ".pdf"}:
            raise ApiError("The Open ERP API returned an invalid stock label.")
        return found[".png"], found[".pdf"]

    def _crystal_ball_write(self, method: str, path: str, payload: Any = None) -> None:
        try:
            result = self._request(method, path, payload=payload)
        except ApiError as error:
            if error.status in (400, 404, 409) and _error_kind(error) in ("invalid", "not_found"):
                raise ValueError(_error_message(error)) from error
            raise
        if result is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

    def tooling_items(self) -> dict[str, ToolItem]:
        try:
            rows = self._get("/v1/tooling/items")["items"]
            items = []
            for row in rows:
                values = dict(row)
                values["suppliers"] = [SupplierPrice(**supplier) for supplier in values.get("suppliers", [])]
                items.append(ToolItem(**values))
            return {item.entity_id: item for item in items}
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid tooling catalog data.") from error

    def tooling_assemblies(self) -> list[ToolAssembly]:
        try:
            return [assembly_from_dict(row) for row in self._get("/v1/tooling/assemblies")["assemblies"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid tooling assembly data.") from error

    def tooling_usage(self) -> dict[str, int]:
        try:
            usage = self._get("/v1/tooling/usage")["usage"]
            if not isinstance(usage, dict) or any(type(value) is not int or value < 0 for value in usage.values()):
                raise TypeError("usage must map item IDs to non-negative counts")
            return usage
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid tooling usage data.") from error

    def tooling_machines(self) -> list[SharedMachine]:
        try:
            return [
                SharedMachine(**{**row, "weekdays": tuple(row["weekdays"])})
                for row in self._get("/v1/tooling/machines")["machines"]
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid tooling machine data.") from error

    def tooling_machine_by_name(self, name: str) -> SharedMachine | None:
        try:
            row = self._get("/v1/tooling/machines/by-name", {"name": name})
            return None if row is None else SharedMachine(**{**row, "weekdays": tuple(row["weekdays"])})
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid tooling machine data.") from error

    def tooling_custom_types(self) -> dict[str, bool]:
        try:
            values = self._get("/v1/tooling/types")["types"]
            if not isinstance(values, dict) or any(type(value) is not bool for value in values.values()):
                raise TypeError("types must map names to booleans")
            return values
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid tooling type data.") from error

    def tooling_stored_series(self) -> dict[str, list[str]]:
        try:
            values = self._get("/v1/tooling/series")["series"]
            if not isinstance(values, dict) or any(
                not isinstance(rows, list) or not all(isinstance(row, str) for row in rows)
                for rows in values.values()
            ):
                raise TypeError("series must map types to lists of names")
            return values
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid tooling series data.") from error

    def tooling_churn_profiles(self) -> list[ChurnProfile]:
        try:
            return [ChurnProfile.from_dict(row) for row in self._get("/v1/tooling/churn-profiles")["profiles"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid tooling churn profiles.") from error

    def tooling_fusion_import(self, tools: list[FusionTool], machine: str, *, preview: bool) -> ImportResult:
        action = "preview" if preview else "apply"
        result = self._request(
            "POST", f"/v1/tooling/fusion-import/{action}",
            payload={"machine": machine, "tools": [asdict(tool) for tool in tools]},
        )
        try:
            return ImportResult(rows=[PreviewRow(**row) for row in result["rows"]])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid Fusion import preview.") from error

    def _tooling_write(self, method: str, path: str, payload: Any = None, *, params: dict[str, str] | None = None) -> Any:
        try:
            return self._request(method, path, params=params, payload=payload)
        except ApiError as error:
            if error.status in (400, 404, 409) and _error_kind(error) in ("invalid", "not_found"):
                raise ValueError(_error_message(error)) from error
            raise

    def save_tooling_item(self, item: ToolItem) -> None:
        self._tooling_write("PUT", f"/v1/tooling/items/{quote(item.entity_id, safe='')}",
                            {"record": item_to_dict(item)})

    def delete_tooling_item(self, entity_id: str) -> None:
        self._tooling_write("DELETE", f"/v1/tooling/items/{quote(entity_id, safe='')}")

    def save_tooling_assembly(self, assembly: ToolAssembly) -> None:
        self._tooling_write("PUT", f"/v1/tooling/assemblies/{quote(assembly.entity_id, safe='')}",
                            {"record": asdict(assembly)})

    def delete_tooling_assembly(self, entity_id: str) -> None:
        self._tooling_write("DELETE", f"/v1/tooling/assemblies/{quote(entity_id, safe='')}")

    def add_tooling_type(self, name: str, is_component: bool) -> str:
        return self._tooling_write("POST", "/v1/tooling/types", {
            "name": name, "is_component": is_component,
        })["name"]

    def update_tooling_type(self, old: str, new: str, is_component: bool) -> int:
        return self._tooling_write("PUT", f"/v1/tooling/types/{quote(old, safe='')}", {
            "new_name": new, "is_component": is_component,
        })["items_changed"]

    def remove_tooling_type(self, name: str) -> None:
        self._tooling_write("DELETE", f"/v1/tooling/types/{quote(name, safe='')}")

    def add_tooling_series(self, item_type: str, name: str) -> str:
        return self._tooling_write("POST", "/v1/tooling/series", {
            "item_type": item_type, "name": name,
        })["name"]

    def rename_tooling_series(self, item_type: str, old: str, new: str) -> int:
        return self._tooling_write("PUT", "/v1/tooling/series", {
            "item_type": item_type, "old_name": old, "new_name": new,
        })["items_changed"]

    def remove_tooling_series(self, item_type: str, name: str) -> int:
        return self._tooling_write(
            "DELETE", "/v1/tooling/series", params={"item_type": item_type, "name": name},
        )["items_changed"]

    def save_tooling_churn_profile(self, profile: ChurnProfile) -> None:
        self._tooling_write(
            "PUT", f"/v1/tooling/churn-profiles/{quote(profile.entity_id, safe='')}",
            {"profile": profile.to_dict()},
        )

    def delete_tooling_churn_profile(self, entity_id: str) -> None:
        self._tooling_write("DELETE", f"/v1/tooling/churn-profiles/{quote(entity_id, safe='')}")

    def material_classes(self) -> dict[str, list[str]]:
        return self._get("/v1/material-classes")

    def change_material_class(
        self, action: ClassAction, name: str, *, parent: str = "", new_name: str = "",
    ) -> dict[str, list[str]]:
        try:
            return self._request("POST", "/v1/material-classes", payload={
                "action": action, "name": name, "parent": parent, "new_name": new_name,
            })
        except ApiError as error:
            raise _certificate_error(error) from error

    def material_certificate(self, entity_id: str) -> Certificate:
        try:
            return Certificate(**self._get(f"/v1/material-certificates/{quote(entity_id, safe='')}"))
        except ApiError as error:
            raise _certificate_error(error) from error

    # -- Inspection plans and jobs -------------------------------------------------------------------

    def _inspection(self, kind: str, method: str, path: str, **kwargs: Any) -> Any:
        if not self._supports(f"inspection-{kind}"):
            raise ApiError(f"This Open ERP server cannot keep inspection {kind} yet. Ask your administrator to update it.")
        try:
            return self._request(method, f"/v1/inspection-{kind}" + path, timeout=FILE_TIMEOUT, **kwargs)
        except ApiError as error:
            message = _error_message(error)
            if error.status == 409 and _error_kind(error) == "changed":
                changed = InspectionPlanChangedError if kind == "plans" else InspectionJobChangedError
                raise changed(message, status=409, detail=error.detail) from error
            if isinstance(error.detail, dict) and message and message != str(error):
                raise ApiError(message, status=error.status, detail=error.detail) from error
            raise

    def inspection_plan(self, path: str) -> InspectionPlanFile:
        return _inspection_plan(self._inspection("plans", "GET", "", params={"path": path}))

    def inspection_plan_for_part(
        self, build_id: str = "", *, part: InspectionPlan | None = None,
    ) -> InspectionPlanFile:
        """The revision's current or legacy plan, or a blank plan and the attached customer PDFs."""
        payload = _plan_part(part) if part is not None else {"build_id": build_id}
        return _inspection_plan(self._inspection("plans", "POST", "/part", payload=payload), allow_new=True)

    def save_inspection_plan(
        self, plan: InspectionPlan, path: str = "", expected_sha256: str | None = None, *, name: str = "",
    ) -> InspectionPlanFile:
        """Update a version read, or create only. A new name stays in the part revision's folder."""
        return _inspection_plan(self._inspection("plans", "PUT", "", payload={
            "plan": asdict(plan), "path": path, "expected_sha256": expected_sha256, "name": name,
        }))

    def inspection_drawing(self, part: InspectionPlan, path: str, *, new_copy: bool = False) -> InspectionDrawing:
        data = self._inspection("plans", "POST", "/drawing", payload={
            **_plan_part(part), "path": path, "new_copy": new_copy,
        })
        try:
            return InspectionDrawing(path=data["path"], existing=data["existing"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid working drawing.") from error

    def inspection_images(
        self, *, part: InspectionPlan | None = None, method: str = "", description: str = "",
    ) -> InspectionImages:
        """The stock image library, or one part's custom images when given a part."""
        data = self._inspection("plans", "POST", "/images", payload={
            "stock": part is None, "method": method, "description": description,
            **(_plan_part(part) if part is not None else {}),
        })
        try:
            return InspectionImages(
                folder=data["folder"], images=tuple(data["images"]), suggested=data["suggested"],
                can_upload=data["can_upload"],
            )
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid inspection image library.") from error

    def _jobs(self, method: str, path: str = "", **kwargs: Any) -> Any:
        return self._inspection("jobs", method, path, **kwargs)

    def inspection_job(self, path: str) -> InspectionJob:
        """An inspection job as saved, named by its path in the document folder."""
        return _inspection_job(self._jobs("GET", params={"path": path}))

    def open_inspection_job(self, path: str) -> InspectionJob:
        """Open a job, such as one chosen in the document folder, adding the plan QC saved since it was made."""
        return _inspection_job(self._jobs("POST", "/open", payload={"path": path}))

    def find_inspection_job(self, *, po_id: str = "", line_id: str = "", scan: str = "") -> InspectionJob | None:
        """Open the job of a PO line or a scanned traveler; None while it has none."""
        data = self._jobs("POST", "/find", payload={"po_id": po_id, "line_id": line_id, "scan": scan})
        if not isinstance(data, dict) or "job" not in data:
            raise ApiError("The Open ERP API returned an invalid inspection job.")
        return None if data["job"] is None else _inspection_job(data["job"])

    def prepare_inspection_job(self, *, po_id: str = "", line_id: str = "", scan: str = "") -> InspectionJob:
        """Make, or bring up to date, the job of a PO line's or a scanned traveler's saved traveler."""
        return _inspection_job(self._jobs("POST", "/prepare", payload={"po_id": po_id, "line_id": line_id, "scan": scan}))

    def sync_inspection_jobs(self, job_id: str) -> SyncedInspectionJobs:
        """After a traveler is saved, make or update the inspection jobs of the job and its component jobs."""
        data = self._jobs("POST", "/sync", payload={"job_id": job_id})
        try:
            return SyncedInspectionJobs(
                jobs=tuple(SyncedInspectionJob(**item) for item in data["jobs"]), note=data["note"], ready=data["ready"],
            )
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid inspection job update.") from error

    def save_inspection_job(
        self, path: str, workbook: InspectionWorkbook, expected_sha256: str | None = None, *,
        certificate: Certificate | None = None,
    ) -> SavedInspectionJob:
        """Save the whole job. With ``expected_sha256``, a job changed since that version is not saved
        (InspectionJobChangedError); without it, the last save wins. ``certificate``, chosen in the Material
        Library, replaces the material the job names; the server checks it and its PDF."""
        payload = {
            "path": path, "workbook": workbook_to_dict(workbook), "expected_sha256": expected_sha256,
            "certificate_id": certificate.entity_id if certificate else "",
            "certificate_version": certificate.updated_at if certificate else "",
        }
        data = self._jobs("PUT", payload=payload)
        sha256 = _sha256(data)
        return SavedInspectionJob(path=data.get("path") or path, sha256=sha256, note=data.get("note") or "")

    def save_inspection_counts(
        self, path: str, counts: ProductionCounts, expected_sha256: str, line_id: str = "",
    ) -> str:
        """Save a job's hand counts on the version read; answers its new version."""
        return _sha256(self._jobs("PUT", "/counts", payload={
            "path": path, "counts": {"parts_cut": counts.parts_cut, "finished_pieces": counts.finished_pieces},
            "expected_sha256": expected_sha256, "line_id": line_id,
        }))

    def linked_inspection_counts(
        self, *, part_build_id: str, part_number: str, revision: str, po_number: str, line_id: str, customer: str,
    ) -> LinkedInspectionCounts | None:
        """The hand counts in the job explicitly linked to a Shop Board row; None when it has none."""
        data = self._jobs("POST", "/linked-counts", payload={
            "part_build_id": part_build_id, "part_number": part_number, "revision": revision,
            "po_number": po_number, "line_id": line_id, "customer": customer,
        })
        if data is None:
            return None
        try:
            counts = data["counts"]
            return LinkedInspectionCounts(
                path=data["path"], line_id=data["line_id"], sha256=data["sha256"],
                counts=ProductionCounts(counts["parts_cut"], counts["finished_pieces"]),
            )
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid inspection counts.") from error

    # -- Material Recall ---------------------------------------------------------------------------

    def _require_material_recall(self) -> None:
        if not self._supports("material-recall"):
            raise ApiError("This Open ERP server cannot show Material Recall yet. Ask your administrator to update it.")

    def certificate_uses(self, entity_id: str) -> list[dict[str, Any]]:
        """Every job that used the certificate: inspections, saw scans and planned plan lines, one row per job."""
        self._require_material_recall()
        try:
            data = self._get(f"/v1/material-certificates/{quote(entity_id, safe='')}/uses")
        except ApiError as error:
            raise _certificate_error(error) from error
        uses = data.get("uses") if isinstance(data, dict) else None
        if not isinstance(uses, list) or not all(isinstance(use, dict) for use in uses):
            raise ApiError("The Open ERP API returned an invalid material recall.")
        return uses

    def record_inspection_certificate(
        self, workbook_path: str, certificate_id: str, *, record_id: str = "", po_number: str = "",
        customer: str = "", part_number: str = "", revision: str = "", quantity: int = 0, inspection_date: str = "",
    ) -> bool:
        """Tell Material Recall which certificate an inspection workbook names (blank: none).

        False when the server is too old to keep Material Recall, so there is nothing to tell it."""
        if not self._supports("material-recall"):
            return False
        try:
            self._request("PUT", "/v1/inspection-certificate-links", payload={
                "workbook_path": workbook_path, "certificate_id": certificate_id, "record_id": record_id,
                "po_number": po_number, "customer": customer, "part_number": part_number, "revision": revision,
                "quantity": quantity, "inspection_date": inspection_date,
            })
        except ApiError as error:
            raise _certificate_error(error) from error
        return True

    def rebuild_inspection_certificates(self) -> dict[str, Any]:
        """Re-read every inspection workbook in the API host's document folder. Can take minutes."""
        self._require_material_recall()
        try:
            return self._request(
                "POST", "/v1/inspection-certificate-links/rebuild", timeout=max(self.timeout, REBUILD_TIMEOUT),
            )
        except ApiError as error:
            raise _certificate_error(error) from error

    def job_certificate_for_record(self, record_id: str) -> JobCertificateLink | None:
        """The material tag a phone scanned at the saw for the job behind an inspection record, if any."""
        data = self._get(f"/v1/job-certificates/by-record/{quote(record_id, safe='')}")
        try:
            return _job_certificate_link(data["certificate_link"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid job certificate.") from error

    def lookup_job_certificate_traveler(self, scan: str) -> dict[str, Any]:
        return self._request("POST", "/v1/job-certificates/lookup-traveler", payload={"scan": scan})

    def lookup_job_certificate(self, scan: str) -> dict[str, Any]:
        return self._request("POST", "/v1/job-certificates/lookup-certificate", payload={"scan": scan})

    def attach_job_certificate(
        self, traveler_scan: str, certificate_scan: str, certificate_version: str,
    ) -> tuple[JobCertificateLink, bool]:
        """Attach the scanned certificate to the scanned traveler's job; returns (link, created)."""
        data = self._request("POST", "/v1/job-certificates", payload={
            "traveler_scan": traveler_scan, "certificate_scan": certificate_scan,
            "certificate_version": certificate_version,
        })
        try:
            return _job_certificate_link(data["certificate_link"]), bool(data["created"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid job certificate.") from error

    def register_material_certificate(
        self, record: Certificate, source: Path, *, separate_material: bool = False,
    ) -> tuple[Certificate, bool]:
        """Send a new PDF's contents, or just the link when it is already in the shared certificate folder."""
        if not record.cert_number.strip():
            raise ValueError("Enter the supplier-issued certificate number before registering the PDF.")
        source = Path(source)
        if source.suffix.lower() != ".pdf" or not source.is_file():
            raise ValueError("Select an existing PDF certificate.")
        data = _read_upload(source, "Certificate PDFs must be 50 MB or smaller.")
        body: dict[str, Any] = {
            "certificate": asdict(record), "filename": source.name,
            "sha256": hashlib.sha256(data).hexdigest(), "separate_material": separate_material,
        }
        try:
            relative = to_relative(current_document_root(), source)
        except DocumentRootUnavailable:
            relative = None  # This PC cannot see the shop's document folder, so the contents are sent.
        if relative is not None and relative.split("/")[0] == CERTS_FOLDER:
            body["existing_path"] = relative
        else:
            body["pdf_base64"] = base64.b64encode(data).decode("ascii")
        return self._register_certificate(body)

    def register_material_line(
        self, record: Certificate, existing: Certificate, *, separate_material: bool = True,
    ) -> tuple[Certificate, bool]:
        """Register ``record`` with the PDF of the registered certificate ``existing``, such as another
        material on the same certificate. The server already holds that PDF, so nothing is read here."""
        if not record.cert_number.strip():
            raise ValueError("Enter the supplier-issued certificate number before registering the PDF.")
        return self._register_certificate({
            "certificate": asdict(record), "filename": PurePosixPath(existing.file_path).name,
            "existing_path": existing.file_path, "sha256": existing.sha256, "separate_material": separate_material,
        })

    def _register_certificate(self, body: dict[str, Any]) -> tuple[Certificate, bool]:
        try:
            payload = self._request(
                "POST", "/v1/material-certificates/register", payload=body, timeout=max(self.timeout, 120.0),
            )
        except ApiError as error:
            raise _certificate_error(error) from error
        return Certificate(**payload["certificate"]), bool(payload["reused"])

    def save_material_certificate(self, record: Certificate) -> Certificate:
        try:
            payload = self._request(
                "PUT", f"/v1/material-certificates/{quote(record.entity_id, safe='')}", payload=asdict(record),
            )
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "stale":
                raise StaleCertificateError(record.cert_number.strip()) from error
            raise _certificate_error(error) from error
        return Certificate(**payload)

    def purchase_order_summaries(
        self, *, exclude_fully_closed: bool = False, exclude_blankets: bool = False,
    ) -> list[dict[str, object]]:
        try:
            return [dict(item) for item in self._get("/v1/purchase-orders", {
                "exclude_fully_closed": _flag(exclude_fully_closed),
                "exclude_blankets": _flag(exclude_blankets),
            })["purchase_orders"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order list.") from error

    def newest_purchase_order_id(
        self, *, exclude_prefix: str = "", exclude_blankets: bool = False,
        exclude_fully_closed: bool = False,
    ) -> str | None:
        try:
            return self._get("/v1/purchase-orders/newest", {
                "exclude_prefix": exclude_prefix,
                "exclude_blankets": _flag(exclude_blankets),
                "exclude_fully_closed": _flag(exclude_fully_closed),
            })["id"]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid newest purchase order.") from error

    def purchase_order(self, entity_id: str) -> PurchaseOrder | None:
        try:
            payload = self._get(f"/v1/purchase-orders/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return _purchase_order_from_json(payload)

    def purchase_order_line_usage(self, line_ids: list[str]) -> dict[str, str]:
        try:
            return dict(self._request(
                "POST", "/v1/purchase-orders/line-usage", payload={"line_ids": line_ids},
            )["usage"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid purchase order line usage.") from error

    def save_purchase_order(
        self, order: PurchaseOrder, *, as_new: bool = False, baseline: PurchaseOrder | None = None,
    ) -> PurchaseOrder:
        if as_new and baseline is not None:
            raise ValueError("A new purchase order cannot have an original record.")
        body = _purchase_order_to_json(order)
        path = f"/v1/purchase-orders/{quote(order.entity_id, safe='')}"
        try:
            if as_new:
                payload = self._request("POST", "/v1/purchase-orders", payload=body)
            elif baseline is not None:
                payload = self._request("POST", f"{path}/checked", payload={
                    "order": body, "baseline": _purchase_order_to_json(baseline),
                })
            else:
                payload = self._request("PUT", path, payload=body)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _purchase_order_from_json(payload)

    def purchase_order_date_history(self, order_id: str, line_id: str) -> list[DueDateHistoryEntry]:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/lines/{quote(line_id, safe='')}/date-changes"
        try:
            return [DueDateHistoryEntry(**item) for item in self._request("GET", path)]
        except TypeError as error:
            raise ApiError("The Open ERP API returned invalid PO date history.") from error

    def change_purchase_order_date(self, order_id: str, line_id: str, change: DueDateChange) -> None:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/lines/{quote(line_id, safe='')}/date-changes"
        try:
            self._request("POST", path, payload=asdict(change))
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise

    def change_purchase_order_dates(self, order_id: str, changes: list[tuple[str, DueDateChange]]) -> list[str]:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/date-changes"
        payload = {"lines": [{"line_id": line_id, "change": asdict(change)} for line_id, change in changes]}
        try:
            result = self._request("POST", path, payload=payload)
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        try:
            return [str(line_id) for line_id in result["skipped_line_ids"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid PO date change results.") from error

    def purchase_order_quantity_history(self, order_id: str, line_id: str) -> list[QuantityHistoryEntry]:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/lines/{quote(line_id, safe='')}/quantity-changes"
        try:
            return [QuantityHistoryEntry(**item) for item in self._request("GET", path)]
        except TypeError as error:
            raise ApiError("The Open ERP API returned invalid PO quantity history.") from error

    def change_purchase_order_quantities(self, order_id: str, changes: list[tuple[str, QuantityChange]]) -> None:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/quantity-changes"
        payload = {"lines": [{"line_id": line_id, "change": asdict(change)} for line_id, change in changes]}
        try:
            self._request("POST", path, payload=payload)
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise

    def purchase_order_deletion_references(self, entity_id: str) -> tuple[list[str], str]:
        try:
            result = self._get(
                f"/v1/purchase-orders/{quote(entity_id, safe='')}/deletion-check",
            )
            return list(result["blockers"]), str(result["updated_at"])
        except ApiError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order deletion check.") from error

    def delete_purchase_order(self, entity_id: str, expected_updated_at: str, action: OrderAction) -> tuple[str, str | None]:
        try:
            result = self._request(
                "DELETE", f"/v1/purchase-orders/{quote(entity_id, safe='')}",
                params={"expected_updated_at": expected_updated_at},
                payload=asdict(action),
                timeout=max(self.timeout, 150),  # Allow the server's 120s pg_dump budget plus lock time.
            )
            return str(result["snapshot"]), result["folder"]
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            if error.status == 503 and _error_kind(error) == "backup_failed":
                raise ApiError(error.detail["message"], status=error.status, detail=error.detail) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order deletion response.") from error

    def closed_purchase_order_line_ids(self) -> set[str]:
        try:
            return set(self._get("/v1/purchase-orders/closed-line-ids")["line_ids"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid closed PO lines.") from error

    def customer_for_record(self, table: str, record_id: str, name: str = "") -> Customer | None:
        try:
            payload = self._get("/v1/customers/for-record", {"table": table, "record_id": record_id, "name": name})
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _customer_from_json(payload) if payload is not None else None

    def invoice_summaries(self) -> list[dict[str, str]]:
        try:
            return [dict(item) for item in self._get("/v1/invoices")["invoices"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice list.") from error

    def invoice(self, entity_id: str) -> Invoice | None:
        try:
            payload = self._get(f"/v1/invoices/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return _invoice_from_json(payload)

    def save_invoice(
        self, invoice: Invoice, *, as_new: bool = False, allow_paid: bool = False, baseline: Invoice | None = None,
    ) -> Invoice:
        """Save through the API; raises the same errors as ``InvoiceStore.save``."""
        if as_new and baseline is not None:
            raise ValueError("A new invoice cannot have an original record.")
        body = _invoice_to_json(invoice)
        path = f"/v1/invoices/{quote(invoice.entity_id, safe='')}"
        params = {"allow_paid": _flag(allow_paid)}
        try:
            if as_new:
                payload = self._request("POST", "/v1/invoices", payload=body)
            elif baseline is not None:
                payload = self._request("POST", f"{path}/checked", params=params, payload={
                    "invoice": body, "baseline": _invoice_to_json(baseline),
                })
            else:
                payload = self._request("PUT", path, params=params, payload=body)
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 409 and kind == "paid":
                raise PaidInvoiceError(error.detail["invoice_number"], error.detail["paid_date"]) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _invoice_from_json(payload)

    def invoice_closeout_rows(self, invoice_id: str) -> list[CloseoutRow]:
        try:
            rows = self._get(f"/v1/invoices/{quote(invoice_id, safe='')}/closeout-rows")["rows"]
            return [
                CloseoutRow(**{**row, "price_each": None if row["price_each"] is None else float(row["price_each"])})
                for row in rows
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid blanket closeout rows.") from error

    def invoice_deletion_references(self, invoice_id: str) -> tuple[list[str], str, bool]:
        try:
            result = self._get(f"/v1/invoices/{quote(invoice_id, safe='')}/deletion-check")
            return list(result["blockers"]), str(result["updated_at"]), bool(result["blanket_closeout"])
        except ApiError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice deletion check.") from error

    def delete_invoice(
        self,
        invoice_id: str,
        expected_updated_at: str,
        *,
        confirmed_unissued_and_unshipped: bool,
    ) -> str:
        try:
            result = self._request(
                "DELETE",
                f"/v1/invoices/{quote(invoice_id, safe='')}",
                params={
                    "expected_updated_at": expected_updated_at,
                    "confirmed_unissued_and_unshipped": _flag(confirmed_unissued_and_unshipped),
                },
                timeout=max(self.timeout, 150),
            )
            return str(result["snapshot"])
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            if error.status == 503 and _error_kind(error) == "backup_failed":
                raise ApiError(error.detail["message"], status=error.status, detail=error.detail) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice deletion response.") from error

    def invoiced_quantity(self, purchase_order_line_item_id: str, exclude_invoice_id: str = "") -> int:
        try:
            quantity = self._get("/v1/invoices/invoiced-quantity", {
                "line_id": purchase_order_line_item_id, "exclude_invoice_id": exclude_invoice_id,
            })["quantity"]
            if type(quantity) is not int:
                raise ValueError("Invalid quantity.")
            return quantity
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoiced quantity.") from error

    def invoiced_quantities(self, line_ids: list[str], exclude_invoice_id: str = "") -> dict[str, int]:
        if not line_ids:
            return {}
        def legacy_totals() -> dict[str, int]:
            return {key: self.invoiced_quantity(key, exclude_invoice_id) for key in dict.fromkeys(line_ids)}

        if not self._supports("invoiced-quantities", optimistic=True):
            return legacy_totals()
        try:
            result = self._request("POST", "/v1/invoices/invoiced-quantities", payload={
                "line_ids": line_ids, "exclude_invoice_id": exclude_invoice_id,
            })
        except ApiError as error:
            if error.status in (404, 405) and not self._supports("invoiced-quantities"):
                return legacy_totals()
            raise
        if not isinstance(result, dict) or result.keys() != set(line_ids) or any(
            type(quantity) is not int for quantity in result.values()
        ):
            raise ApiError("The Open ERP API returned invalid invoiced quantities.")
        return result

    def next_invoice_number(self, customer_code: str, invoice_date: date | None = None) -> str:
        params = {"customer_code": customer_code}
        if invoice_date is not None:
            params["invoice_date"] = invoice_date.isoformat()
        try:
            return str(self._get("/v1/invoices/next-number", params)["invoice_number"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice number.") from error

    def set_invoice_paid_date(
        self, invoice_id: str, paid_date: str, *, expected: tuple[str, str, str] | None = None,
    ) -> None:
        try:
            self._request(
                "PUT", f"/v1/invoices/{quote(invoice_id, safe='')}/paid-date",
                payload={"paid_date": paid_date, "expected": None if expected is None else list(expected)},
            )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StalePaymentError(error.detail["message"]) from error
            if error.status == 404 and kind == "not_found":
                raise MissingInvoiceError(error.detail["message"]) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise

    def record_invoice_payment(
        self, invoice_ids: list[str], paid_date: str, payment_method: str = "", payment_document: str = "",
        *, expected_payments: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None:
        try:
            self._request("POST", "/v1/invoices/payments", payload={
                "invoice_ids": list(invoice_ids),
                "paid_date": paid_date,
                "payment_method": payment_method,
                "payment_document": payment_document,
                "expected_payments": None if expected_payments is None else {
                    key: list(value) for key, value in expected_payments.items()
                },
            })
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "conflict":
                raise PaymentConflictError(error.detail["message"]) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise


class RemoteScheduleStore:
    """Master Schedule actions, with the same eligibility check for single and bulk closes."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def set_manual_status(self, line_id: str, manual_status: str, *, expected: str) -> None:
        self._client.set_master_schedule_status(line_id, manual_status, expected=expected)

    def set_line_closed(self, line_id: str, closed: bool) -> None:
        if closed:
            self.close_confirmed_lines([line_id])
        else:
            self._client.reopen_master_schedule_line(line_id)

    def close_confirmed_lines(self, line_ids: list[str]) -> None:
        self._client.close_master_schedule_lines(line_ids)


def _schedule_row_from_json(item: dict[str, Any]) -> ScheduleRow:
    values = dict(item)
    values["invoices"] = [
        InvoiceRef(**{**invoice, "price_each": float(invoice["price_each"])})
        for invoice in values["invoices"]
    ]
    for field in ("quoted_price", "po_unit_price"):
        if values[field] is not None:
            values[field] = float(values[field])
    return ScheduleRow(**values)


def _board_card_to_json(card: BoardCard) -> dict[str, Any]:
    values = asdict(card)
    row = values["row"]
    row["invoices"] = [
        {**invoice, "price_each": _decimal_text(invoice["price_each"])}
        for invoice in row["invoices"]
    ]
    for field in ("quoted_price", "po_unit_price"):
        if row[field] is not None:
            row[field] = _decimal_text(row[field])
    return values


def _board_card_from_json(payload: dict[str, Any]) -> BoardCard:
    values = dict(payload)
    values["row"] = _schedule_row_from_json(values["row"])
    values["steps"] = [BoardStep(**step) for step in values["steps"]]
    return BoardCard(**values)


class RemoteBoardStore:
    """Shop Board reads and production progress actions, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        try:
            return self._client._request(method, path, payload=payload)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def load_state(self, _rows: list[ScheduleRow]) -> tuple[tuple[str, ...], list[BoardCard], list[Machine]]:
        return self._board(self._client._get("/v1/shop-board"))

    def load_snapshot(self) -> tuple[list[ScheduleRow], tuple[tuple[str, ...], list[BoardCard], list[Machine]]]:
        payload = self._client._get("/v1/shop-board", {"include_rows": "true"})
        board = self._board(payload)
        if "rows" not in payload:  # Older v1 servers ignore include_rows.
            return self._client.master_schedule_rows(), board
        try:
            return [_schedule_row_from_json(item) for item in payload["rows"]], board
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Master Schedule response.") from error

    @staticmethod
    def _board(payload: dict) -> tuple[tuple[str, ...], list[BoardCard], list[Machine]]:
        try:
            return (
                tuple(payload["stages"]),
                [_board_card_from_json(card) for card in payload["cards"]],
                [Machine(**{**machine, "weekdays": tuple(machine["weekdays"])}) for machine in payload["machines"]],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Shop Board response.") from error

    def proposal(self, card: BoardCard) -> tuple[str, list[BoardStep], str]:
        payload = self._request(
            "POST", "/v1/shop-board/proposal", payload={"card": _board_card_to_json(card)},
        )
        try:
            return payload["source"], [BoardStep(**step) for step in payload["steps"]], payload["warning"]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Shop Board route proposal.") from error

    def review(self, card: BoardCard, source: str, steps: list[BoardStep]) -> None:
        self._request("POST", "/v1/shop-board/review", {
            "card": _board_card_to_json(card), "source": source, "steps": [asdict(step) for step in steps],
        })

    def advance(self, card: BoardCard, through: int | None = None) -> None:
        self._request("POST", "/v1/shop-board/advance", {
            "card": _board_card_to_json(card), "through": through,
        })

    def relocate(self, card: BoardCard, station: str) -> None:
        self._request("POST", "/v1/shop-board/relocate", {
            "card": _board_card_to_json(card), "station": station,
        })

    def undo(self, card: BoardCard) -> None:
        self._request("POST", "/v1/shop-board/undo", {"card": _board_card_to_json(card)})

    def assign_machines(self, card: BoardCard, choices: dict[int, str]) -> None:
        self._request("POST", "/v1/shop-board/assign-machines", {
            "card": _board_card_to_json(card), "choices": choices,
        })

    def add_station(self, name: str) -> None:
        self._request("POST", "/v1/shop-board/stations", {"name": name})

    def history(self, card: BoardCard) -> list[str]:
        payload = self._request(
            "POST", "/v1/shop-board/history", {"card": _board_card_to_json(card)},
        )
        if not isinstance(payload, list) or any(not isinstance(item, str) for item in payload):
            raise ApiError("The Open ERP API returned an invalid Shop Board history response.")
        return payload


class RemoteMachineCapacityStore:
    """Machine capacity registry operations, backed by the Shop Board API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        try:
            return self._client._request(method, path, payload=payload)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def load(self) -> list[Machine]:
        try:
            payload = self._client._get("/v1/shop-board/machines")
            return [Machine(**{**machine, "weekdays": tuple(machine["weekdays"])}) for machine in payload]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid machine capacity data.") from error

    def save(self, machine: Machine) -> None:
        self._request("PUT", "/v1/shop-board/machines", asdict(machine))

    def assigned_operations(self, entity_id: str) -> int:
        payload = self._client._get(
            f"/v1/shop-board/machines/{quote(entity_id, safe='')}/assigned-operations"
        )
        if type(payload) is not int or payload < 0:
            raise ApiError("The Open ERP API returned an invalid assigned-operation count.")
        return payload

    def delete(self, entity_id: str) -> None:
        self._request("DELETE", f"/v1/shop-board/machines/{quote(entity_id, safe='')}")


class RemotePartBuildStore:
    """PartBuildStore's screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(self, *, include_obsolete: bool = True) -> list[dict[str, str]]:
        return self._client.part_build_summaries(include_obsolete=include_obsolete)

    def find_id(self, customer: str, part_number: str, revision: str) -> str | None:
        def normalize(text: str | None) -> str:
            return (text or "").strip().casefold()

        matches = [
            summary for summary in self.list_summaries()
            if normalize(summary.get("part_number")) == normalize(part_number)
            and normalize(summary.get("revision")) == normalize(revision)
        ]
        if not matches:
            return None
        same_customer = [
            summary for summary in matches if normalize(summary.get("customer")) == normalize(customer)
        ]
        candidates = same_customer or matches
        return max(candidates, key=lambda summary: summary.get("updated_at") or "")["id"]

    def load(self, entity_id: str) -> PartBuild | None:
        return self._client.part_build(entity_id)

    def save(self, build: PartBuild, as_new: bool = False) -> str:
        saved = self._client.save_part_build(build, as_new=as_new)
        build.entity_id = saved.entity_id
        build.loaded_version = saved.loaded_version
        for name in ("status", "status_changed_at", "status_changed_by", "status_reason"):
            setattr(build, name, getattr(saved, name))
        for line, stored in zip(build.operation_lines, saved.operation_lines):
            line.entity_id = stored.entity_id
        for expense, stored in zip(build.expense_lines, saved.expense_lines):
            expense.entity_id = stored.entity_id
            expense.linked_operation_id = stored.linked_operation_id
        return saved.entity_id

    def set_status(
        self, entity_id: str, status: str, reason: str = "", expected_version: str | None = None,
    ) -> None:
        if expected_version is None:
            raise StaleRecordError("Reload this part build before changing its status.")
        self._client.set_part_build_status(entity_id, status, reason, expected_version)


class RemoteQuoteStore:
    """QuoteStore's screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(self) -> list[dict[str, str]]:
        return self._client.quote_summaries()

    def load(self, entity_id: str) -> Quote | None:
        return self._client.quote(entity_id)

    def save(self, quote_record: Quote, as_new: bool = False) -> str:
        saved = self._client.save_quote(quote_record, as_new=as_new)
        for field_name in saved.__dataclass_fields__:
            setattr(quote_record, field_name, getattr(saved, field_name))
        return saved.entity_id

    def find_line_item(
        self, customer: str, part_number: str, revision: str, quantity: int,
    ) -> dict[str, object] | None:
        result = self._client.quote_line_price(customer, part_number, revision, quantity)
        if result is None:
            return None
        return {
            "quote_number": result["quote_number"],
            "price_each": float(result["price_each"]),
            "extended_price": float(result["extended_price"]),
        }

    def find_latest_for_part(self, customer: str, part_number: str, revision: str = "") -> Quote | None:
        return self._client.latest_quote_for_part(customer, part_number, revision)


class RemoteQuoteSettingsStore:
    """QuoteSettingsStore's screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def get_rounding_increment(self) -> float:
        return self._client.quote_settings()["rounding_increment"]

    def get_closing_messages(self) -> tuple[str, ...]:
        return self._client.quote_settings()["closing_messages"]

    def get_default_salesperson_id(self) -> str:
        return self._client.quote_settings()["default_salesperson_id"]

    def get_sales_contact(self) -> dict[str, str]:
        return self._client.quote_settings()["sales_contact"]

    def save_settings(self, rounding_increment: float, closing_messages: str) -> None:
        self._client.save_quote_settings(rounding_increment, closing_messages)

    def save_sales_contact(self, **sales_contact: str) -> None:
        self._client.save_quote_sales_contact(sales_contact)


class RemoteQuoteFollowUpStore:
    """FollowUpStore's database operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_sent(self) -> list[dict[str, str]]:
        return self._client.sent_quote_follow_ups()

    def get(self, quote_id: str) -> FollowUp | None:
        try:
            return self._client.quote_follow_up(quote_id)
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def save(self, quote_id: str, *, sent_date: str, follow_up_date: str, status: str) -> FollowUp:
        return self._client.save_quote_follow_up(
            quote_id, sent_date=sent_date, follow_up_date=follow_up_date, status=status,
        )

    def clear(self, quote_id: str) -> None:
        self._client.clear_quote_follow_up(quote_id)

    def mark_sent(self, quote_id: str, sent: date | None = None) -> FollowUp:
        return self._client.mark_quote_sent(quote_id, sent)


class RemoteCertificateStore:
    """``CertificateStore`` for screens, backed by the API. Screens download PDF copies through the
    API; ``pdf`` finds one in this PC's document folder, for Quality Builder's job workbooks."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def class_choices(self) -> dict[str, list[str]]:
        return self._client.material_classes()

    def change_class(
        self, action: ClassAction, name: str, *, parent: str = "", new_name: str = "",
    ) -> dict[str, list[str]]:
        return self._client.change_material_class(action, name, parent=parent, new_name=new_name)

    def list_records(self, *, available_only: bool = False) -> list[Certificate]:
        return self._client.material_certificates(available_only=available_only)

    def load(self, entity_id: str) -> Certificate:
        return self._client.material_certificate(entity_id)

    def register(
        self, record: Certificate, source: Path, *, separate_material: bool = False,
    ) -> tuple[Certificate, bool]:
        return self._client.register_material_certificate(record, source, separate_material=separate_material)

    def register_line(
        self, record: Certificate, existing: Certificate, *, separate_material: bool = True,
    ) -> tuple[Certificate, bool]:
        return self._client.register_material_line(record, existing, separate_material=separate_material)

    def save_metadata(self, record: Certificate) -> None:
        record.updated_at = self._client.save_material_certificate(record).updated_at

    require_available = staticmethod(CertificateStore.require_available)
    pdf = staticmethod(CertificateStore.pdf)


class RemoteJobCertificates:
    """Quality Builder's read of the material tag a phone scanned for a job, through the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def for_inspection_record(self, record_id: str) -> JobCertificateLink | None:
        return self._client.job_certificate_for_record(record_id)


class RemoteMaterialPlannerStore:
    """Material Planner's saved plans and order-line imports, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(self) -> list[dict[str, object]]:
        return self._client.material_plan_summaries()

    def load(self, entity_id: str) -> MaterialPlan:
        return self._client.material_plan(entity_id)

    def save(self, plan: MaterialPlan) -> None:
        self._client.save_material_plan(plan)

    def delete(self, entity_id: str) -> None:
        self._client.delete_material_plan(entity_id)

    def remembered_material(self, part_number: str, revision: str) -> str:
        return self._client.remembered_material(part_number, revision)

    def material_suggestions(self) -> list[str]:
        return self._client.material_plan_suggestions()

    def lines_from_purchase_order(self, order_id: str) -> list[PlanLine]:
        return self._client.material_plan_lines_from_purchase_order(order_id)

    def add_order_lines_to_plan(
        self, plan_name: str, line_refs: list[tuple[str, str]], *, material: str = "", notes: str = "",
    ) -> dict[str, object]:
        return self._client.add_order_lines_to_material_plan(
            plan_name, line_refs, material=material, notes=notes,
        )


class RemoteReconciliationStore:
    """Finance reconciliation operations executed against the API host."""

    _ACTIONS = frozenset({
        "accounts", "bank_rules", "save_bank_rule", "delete_bank_rule", "payee_choices", "payee_rules",
        "save_payee_rule", "delete_payee_rule", "add_account", "rename_account", "periods", "save_period",
        "import_csv", "attach_import_files", "candidates", "match", "classify", "annotate", "create_expense",
        "mark_owner_paid", "mark_paid_to_owner", "invoice_payment_eligible", "record_invoice_payment", "report",
        "review", "open_items", "load_board", "journal_accounts", "source_record", "transaction",
        "allocation_effect", "verify_import_files", "reconciliation_snapshot", "allocated_amount",
        "duplicate_expense_hashes",
    })

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    @staticmethod
    def _upload_data(path: Path, expected_hash: str | None = None) -> tuple[str, str]:
        contents = _read_upload(path, "The bank file exceeds the 50 MB upload limit.")
        if expected_hash is not None and hashlib.sha256(contents).hexdigest() != expected_hash:
            raise ValueError(f"{Path(path).name} does not match the saved or previewed SHA256.")
        return Path(path).name, base64.b64encode(contents).decode("ascii")

    def import_with_files(
        self, account_id: str, preview: Any, csv_path: Path, *, pdf_path: Path | None = None,
        period_id: str | None = None, complete_interim: bool = False, expected_period: str | None = None,
        create_period: tuple[str, str, Any, Any] | None = None, saved_name: str | None = None,
    ) -> int:
        csv_name, csv_data = self._upload_data(Path(csv_path), preview.sha256)
        pdf_name = pdf_data = None
        if preview.evidence is not None:
            if pdf_path is None:
                raise ValueError("Select the statement PDF used in the import preview.")
            pdf_name, pdf_data = self._upload_data(Path(pdf_path), preview.evidence.sha256)
        elif pdf_path is not None:
            raise ValueError("A statement PDF cannot be attached without verified PDF evidence.")
        try:
            result = self._client._request(
                "POST", "/v1/finance/reconciliation/import", timeout=60,
                payload={
                    "account_id": account_id, "preview": self._preview_payload(preview),
                    "csv_filename": csv_name, "csv_base64": csv_data,
                    "pdf_filename": pdf_name, "pdf_base64": pdf_data,
                    "period_id": period_id, "complete_interim": complete_interim,
                    "expected_period": expected_period, "create_period": create_period, "saved_name": saved_name,
                },
            )
            return int(result["imported"])
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def attach_import_files(
        self, identity: str, *, csv_path: Path | None = None, pdf_path: Path | None = None,
    ) -> None:
        csv_name = csv_data = pdf_name = pdf_data = None
        if csv_path is not None:
            csv_name, csv_data = self._upload_data(csv_path)
        if pdf_path is not None:
            pdf_name, pdf_data = self._upload_data(pdf_path)
        try:
            self._client._request(
                "POST", "/v1/finance/reconciliation/attach-files", timeout=60,
                payload={
                    "identity": identity, "csv_filename": csv_name, "csv_base64": csv_data,
                    "pdf_filename": pdf_name, "pdf_base64": pdf_data,
                },
            )
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    @staticmethod
    def _preview_payload(preview: Any) -> dict:
        payload = jsonable(preview)
        if preview.evidence is not None:
            payload["evidence"]["activity"] = [
                [when, str(amount), count] for (when, amount), count in preview.evidence.activity.items()
            ]
        return payload

    def _call(self, action: str, *args, **kwargs) -> Any:
        values = list(args)
        if action == "import_csv":
            values[1] = self._preview_payload(values[1])
        elif action == "create_expense":
            values[1] = purchase_to_dict(values[1])
        try:
            result = self._client._request(
                "POST", "/v1/finance/reconciliation/action",
                payload={"action": action, "args": jsonable(values), "kwargs": jsonable(kwargs)},
            )
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise
        if action == "candidates":
            for row in result:
                for key in ("total", "remaining"):
                    row[key] = Decimal(row[key])
        elif action == "source_record":
            result = tuple(result)
            result = (Decimal(result[0]), *result[1:])
        elif action in ("allocation_effect", "allocated_amount"):
            result = Decimal(result)
        elif action == "load_board":
            for card in (*result["expenses"], *result["invoices"]):
                for key in ("total", "used", "remaining"):
                    card[key] = Decimal(card[key])
        return result

    def __getattr__(self, name: str):
        if name not in self._ACTIONS:
            raise AttributeError(name)
        return lambda *args, **kwargs: self._call(name, *args, **kwargs)


class RemoteFinanceStore:
    """Finance reports, planning, and ledger operations backed by the application API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(
        self, method: str, path: str, *, payload: Any = None, params: dict[str, str] | None = None,
    ) -> Any:
        try:
            return self._client._request(method, f"/v1/finance/{path}", payload=payload, params=params)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def load_data(self) -> FinanceData:
        try:
            return finance_data_from_dict(self._request("GET", "data"))
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise ApiError("The Open ERP API returned invalid Finance report data.") from error

    def accounts_payable(self, as_of: str) -> list[dict]:
        rows = self._request("GET", "accounts-payable", params={"as_of": as_of})
        try:
            for row in rows:
                for key in ("total", "paid", "balance"):
                    row[key] = Decimal(row[key])
            return rows
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise ApiError("The Open ERP API returned invalid accounts-payable data.") from error

    def tax_report(self, year: int, as_of: date) -> TaxReport:
        payload = self._request("GET", "tax-report", params={
            "year": str(year), "as_of": as_of.isoformat(),
        })
        try:
            rows = []
            for row in payload["rows"]:
                expense = dict(row["expense"])
                for key in ("quantity", "price", "amount"):
                    expense[key] = Decimal(expense[key]) if expense[key] is not None else None
                rows.append(TaxRow(ExpenseRow(**expense), row["tax_category"], row["receipt"]))
            return TaxReport(
                year=payload["year"], through=payload["through"], categories=payload["categories"],
                mappings=payload["mappings"], rows=rows,
            )
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise ApiError("The Open ERP API returned invalid Finance tax report data.") from error

    def save_tax_mapping(self, category_id: str, tax_category: str) -> None:
        self._request("PUT", "tax-mapping", payload={
            "category_id": category_id, "tax_category": tax_category,
        })

    def list_scenarios(self) -> list[dict]:
        return self._request("GET", "scenarios")

    def load_scenario(self, identity: str) -> Scenario:
        try:
            payload = self._request("GET", f"scenarios/{quote(identity, safe='')}")
            return scenario_from_dict(payload)
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise ApiError("The Open ERP API returned invalid Finance scenario data.") from error

    def save_scenario(self, scenario: Scenario) -> str:
        scenario.validate()
        if not self._client._supports("scenario-versions"):
            raise ApiError("Update the Open ERP server before saving Finance scenarios.")
        result = self._request("PUT", "scenarios", payload={"scenario": jsonable(scenario)})
        if (not isinstance(result, dict) or result.get("id") != scenario.entity_id
                or not isinstance(result.get("updated_at"), str) or not result["updated_at"]):
            raise ApiError("The Open ERP API returned an invalid Finance save response.")
        scenario.updated_at = result["updated_at"]
        return scenario.entity_id

    def document_root(self) -> Path:
        setting = self._request("GET", "document-root")
        if setting is None:
            raise DocumentRootNotConfigured("No document folder has been set up on the Finance API host.")
        return locate_document_root(setting["root_id"], setting["name"])

    def reports(self):
        return nullcontext(self)

    def report_accounts(self) -> dict:
        return self._request("GET", "ledger/report-accounts")

    def report(self, name: str, start: str, end: str, account_id: str = "") -> list[dict]:
        if name == "Accounts Payable":
            return self.accounts_payable(end)
        return self._request("GET", "ledger/report", params={
            "name": name, "start": start, "end": end, "account_id": account_id,
        })

    def accounts(self) -> list[dict]:
        return self._request("GET", "ledger/accounts")

    def post(self, entry_date: str, memo: str, lines: list[JournalLine]) -> str:
        return self._request("POST", "ledger/journals", payload={
            "entry_date": entry_date, "memo": memo, "lines": [
                {"account_id": line.account_id, "description": line.description,
                 "debit_cents": line.debit_cents, "credit_cents": line.credit_cents} for line in lines
            ],
        })["id"]

    def reverse(self, entry_id: str, reversal_date: str, memo: str) -> str:
        return self._request("POST", f"ledger/journals/{quote(entry_id, safe='')}/reverse", payload={
            "reversal_date": reversal_date, "memo": memo,
        })["id"]

    @staticmethod
    def _posting_preview(data: dict) -> PostingPreview:
        return PostingPreview(
            candidates=[CashPosting(**(row | {"lines": tuple(JournalLine(**line) for line in row["lines"])}))
                        for row in data["candidates"]],
            issues=[PostingIssue(**row) for row in data["issues"]],
            already_posted=data["already_posted"], posted_count=data["posted_count"],
        )

    def preview_cash_postings(self, start: str, end: str) -> PostingPreview:
        return self._posting_preview(self._request("GET", "ledger/cash-postings", params={"start": start, "end": end}))

    def post_cash_postings(self, start: str, end: str, *, expected_signature: str) -> PostingPreview:
        return self._posting_preview(self._request("POST", "ledger/cash-postings", payload={
            "start": start, "end": end, "expected_signature": expected_signature,
        }))

    def opening_balance_accounts(self) -> list[dict]:
        return self._request("GET", "ledger/opening-accounts")

    def add_opening_balance_account(self, name: str, account_type: str) -> str:
        return self._request("POST", "ledger/opening-accounts", payload={
            "name": name, "account_type": account_type,
        })["id"]

    def confirmed_opening_balances(self) -> list[dict]:
        return self._request("GET", "ledger/opening-balances")

    def preview_opening_balances(self, balances: dict[str, int]) -> OpeningBalancePreview:
        data = self._request("POST", "ledger/opening-balances/preview", payload={"balances": balances})
        return OpeningBalancePreview(**(data | {
            "rows": tuple(data["rows"]), "lines": tuple(JournalLine(**line) for line in data["lines"]),
        }))

    def confirm_opening_balances(
        self, balances: dict[str, int], actor: str, expected_signature: str,
    ) -> str | None:
        return self._request("POST", "ledger/opening-balances", payload={
            "balances": balances, "actor": actor, "expected_signature": expected_signature,
        })["id"]

    def period_close_readiness(self, year: int, month: int) -> dict:
        return self._request("GET", f"ledger/periods/{year}/{month}")

    def close_period(self, year: int, month: int, actor: str, *, expected_snapshot: str) -> dict:
        return self._request("POST", f"ledger/periods/{year}/{month}/close", payload={
            "actor": actor, "expected_snapshot": expected_snapshot,
        })

    def reopen_period(self, starts: str, actor: str, reason: str, expected: str) -> dict:
        return self._request("POST", f"ledger/periods/{quote(starts, safe='')}/reopen", payload={
            "actor": actor, "reason": reason, "expected": expected,
        })


class RemoteExpenseStore:
    """Expense Tracker store backed by the application API, not the desktop database."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(
        self, method: str, path: str, *, payload: Any = None, params: dict[str, str] | None = None,
    ) -> Any:
        try:
            return self._client._request(method, f"/v1/expenses/{path}", payload=payload, params=params)
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def references(self, kind: str, *, active_only: bool = False) -> list[dict]:
        return self._request("GET", f"references/{quote(kind, safe='')}", params={"active_only": str(active_only)})

    def supplier_choices(self) -> list[dict]:
        return self._request("GET", "supplier-choices")

    def resolve_supplier(self, name: str) -> str:
        return self._request("POST", "supplier-choices/resolve", payload={"name": name})["id"]

    def save_reference(
        self, kind: str, name: str, description: str = "", *, entity_id: str | None = None, active: bool = True,
    ) -> str:
        return self._request("PUT", f"references/{quote(kind, safe='')}", payload={
            "name": name, "description": description, "entity_id": entity_id, "active": active,
        })["id"]

    def load(self, entity_id: str) -> Purchase | None:
        try:
            payload = self._request("GET", f"purchases/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404 and _error_kind(error) == "not_found":
                return None
            raise
        return self._parse_purchase(payload)

    def all_purchases(self) -> list[Purchase]:
        return [self._parse_purchase(row) for row in self._request("GET", "purchases")]

    def duplicate_references(self, purchase: Purchase) -> list[Purchase]:
        rows = self._request("POST", "purchases/duplicate-references", payload=purchase_to_dict(purchase))
        return [self._parse_purchase(row) for row in rows]

    def credit_status(self, identity: str) -> dict[str, Decimal]:
        payload = self._request("GET", f"purchases/{quote(identity, safe='')}/credit-status")
        try:
            return {key: Decimal(payload[key]) for key in ("total", "applied", "bank_matched", "remaining")}
        except (KeyError, TypeError, InvalidOperation) as error:
            raise ApiError("The Open ERP API returned invalid supplier credit totals.") from error

    def save(self, purchase: Purchase) -> str:
        return self._request("PUT", "purchases", payload=purchase_to_dict(purchase))["id"]

    @staticmethod
    def _parse_purchase(payload: dict) -> Purchase:
        try:
            return purchase_from_dict(payload)
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise ApiError("The Open ERP API returned invalid purchase data.") from error


class RemoteCrystalBallStore:
    """Crystal Ball history, pricing and revision operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def load_parts(self) -> list[PartRecord]:
        return self._client.crystal_ball_parts()

    def save_part_info(
        self, customer: str, part_number: str, revision: str, treatment: str = "", notes: str = "",
    ) -> None:
        self._client.save_crystal_ball_part_info(customer, part_number, revision, treatment, notes)

    def set_stock(
        self, customer: str, part_number: str, revision: str, stock: int | None, checked: date | None = None,
    ) -> None:
        self._client.set_crystal_ball_stock(customer, part_number, revision, stock, checked)

    def stock_counts(self) -> StockCounts:
        return self._client.crystal_ball_stock_counts()

    def set_history(
        self, customer: str, part_number: str, revision: str, year: int, quantity: int, revenue: float | None,
    ) -> None:
        self._client.set_crystal_ball_history(customer, part_number, revision, year, quantity, revenue)

    def delete_history(self, customer: str, part_number: str, revision: str, year: int) -> None:
        self._client.delete_crystal_ball_history(customer, part_number, revision, year)

    def revision_usage(self, customer: str, part_number: str) -> list[RevisionUsage]:
        return self._client.crystal_ball_revision_usage(customer, part_number)

    def combine_revisions(
        self, customer: str, part_number: str, revisions: list[str], new_revision: str,
    ) -> dict[str, int]:
        return self._client.combine_crystal_ball_revisions(customer, part_number, revisions, new_revision)

    def load_analysis(self, customer: str, part_number: str, revision: str, year: int) -> PricingAnalysis:
        return self._client.crystal_ball_pricing_analysis(customer, part_number, revision, year)

    def load_margin_limits(self) -> MarginLimits:
        return self._client.crystal_ball_margin_limits()

    def load_stock_label_settings(self) -> CompanyProfile:
        return self._client.crystal_ball_stock_label_settings()

    def prepare_pricing_folder(self, build_id: str) -> Path:
        return self._client.prepare_crystal_ball_pricing_folder(build_id)


class RemoteToolingStore:
    """Tooling Library catalog, assemblies, churn and Fusion imports, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def items(self) -> dict[str, ToolItem]:
        return self._client.tooling_items()

    def assemblies(self) -> list[ToolAssembly]:
        return self._client.tooling_assemblies()

    def usage(self) -> dict[str, int]:
        return self._client.tooling_usage()

    def machine_records(self) -> list[SharedMachine]:
        return self._client.tooling_machines()

    def find_machine(self, name: str) -> SharedMachine | None:
        return self._client.tooling_machine_by_name(name)

    def machines(self) -> list[str]:
        return sorted((machine.name for machine in self.machine_records()), key=str.casefold)

    def custom_types(self) -> dict[str, bool]:
        return self._client.tooling_custom_types()

    def component_types(self) -> set[str]:
        return {name for name, is_component in self.custom_types().items() if is_component}

    def stored_series(self) -> dict[str, list[str]]:
        return self._client.tooling_stored_series()

    def save_item(self, item: ToolItem) -> None:
        self._client.save_tooling_item(item)

    def delete_item(self, entity_id: str) -> None:
        self._client.delete_tooling_item(entity_id)

    def save_assembly(self, assembly: ToolAssembly) -> None:
        self._client.save_tooling_assembly(assembly)

    def delete_assembly(self, entity_id: str) -> None:
        self._client.delete_tooling_assembly(entity_id)

    def add_type(self, name: str, is_component: bool) -> str:
        return self._client.add_tooling_type(name, is_component)

    def update_type(self, old: str, new: str, is_component: bool) -> int:
        return self._client.update_tooling_type(old, new, is_component)

    def remove_type(self, name: str) -> None:
        self._client.remove_tooling_type(name)

    def add_series(self, item_type: str, name: str) -> str:
        return self._client.add_tooling_series(item_type, name)

    def rename_series(self, item_type: str, old: str, new: str) -> int:
        return self._client.rename_tooling_series(item_type, old, new)

    def remove_series(self, item_type: str, name: str) -> int:
        return self._client.remove_tooling_series(item_type, name)

    def profiles(self) -> list[ChurnProfile]:
        return self._client.tooling_churn_profiles()

    def save_profile(self, profile: ChurnProfile) -> None:
        self._client.save_tooling_churn_profile(profile)

    def delete_profile(self, entity_id: str) -> None:
        self._client.delete_tooling_churn_profile(entity_id)

    def preview_import(self, tools: list[FusionTool], machine: str) -> ImportResult:
        return self._client.tooling_fusion_import(tools, machine, preview=True)

    def apply_import(self, tools: list[FusionTool], machine: str) -> ImportResult:
        return self._client.tooling_fusion_import(tools, machine, preview=False)


class RemoteEmployeeStore:
    """Read-only employee choices (name, number, active) for pickers using the API database."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_employees(self, *, include_inactive: bool = False) -> list[Employee]:
        return self._client.employee_choices(include_inactive=include_inactive)


class RemoteEmployeeRegistryStore:
    """``EmployeeStore``'s full profile operations for Employee Registry, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_employees(self, *, include_inactive: bool = False) -> list[Employee]:
        return self._client.employees(include_inactive=include_inactive)

    def load(self, entity_id: str) -> Employee | None:
        return self._client.employee(entity_id)

    def save(self, employee: Employee, *, overwrite: bool = False) -> str:
        saved = self._client.save_employee(employee, overwrite=overwrite)
        # EmployeeStore.save updates the caller's copy in place; the screen relies on that.
        employee.updated_at = saved.updated_at
        return saved.entity_id


class RemoteSessionStore:
    """Time Tracker's ``SessionStore`` operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_sessions(self, employee_id: str, first: date, last: date) -> list[WorkSession]:
        return self._client.time_sessions(employee_id, first, last)

    def load(self, entity_id: str) -> WorkSession | None:
        return self._client.time_session(entity_id)

    def save(self, session: WorkSession) -> str:
        self._client.save_time_session(session)
        return session.entity_id

    def save_checked(self, session: WorkSession, baseline: WorkSession | None) -> str:
        self._client.save_time_session_checked(session, baseline)
        return session.entity_id

    def delete(self, entity_id: str) -> None:
        self._client.delete_time_session(entity_id)


class RemotePartBuildDeletion:
    """Part Build deletion checks and recovery snapshots, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def references(self, entity_id: str) -> tuple[list[str], str]:
        return self._client.part_build_deletion_references(entity_id)

    def delete_unused(self, entity_id: str, expected_version: str) -> tuple[str, str | None]:
        return self._client.delete_part_build(entity_id, expected_version)


class RemoteOperationRates(OperationRates):
    """OperationRates interface backed by the API instead of a client database connection."""

    def __init__(self, client: ApiClient) -> None:
        super().__init__()
        self._client = client

    def load(self) -> tuple[float, list[OperationRate]]:
        return self._snapshot if self._snapshot is not None else self._client.operation_rates()

    def save(self, shop_rate_per_hour: float, operations: list[OperationRate]) -> None:
        self._validate_save_input(operations)
        self._client.save_operation_rates(shop_rate_per_hour, operations)
        self._snapshot = None

    def work_center_choices(self) -> list[str]:
        return self._client.part_builder_work_centers()


class RemoteCustomerStore:
    """``CustomerStore``'s interface for screens, backed by the API instead of the database."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(
        self, *, customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
    ) -> list[dict[str, str]]:
        return self._client.customer_summaries(
            customers_only=customers_only, suppliers_only=suppliers_only, active_only=active_only,
        )

    def load(self, entity_id: str) -> Customer | None:
        return self._client.customer(entity_id)

    def save(self, customer: Customer, as_new: bool = False, *, overwrite: bool = False) -> str:
        saved = self._client.save_customer(customer, as_new=as_new, overwrite=overwrite)
        # CustomerStore.save updates the caller's copy in place; screens rely on that.
        customer.entity_id = saved.entity_id
        customer.updated_at = saved.updated_at
        for contact, stored in zip(customer.contacts, saved.contacts):
            contact.entity_id = stored.entity_id
        return saved.entity_id

    def delete(self, entity_id: str) -> None:
        self._client.delete_customer(entity_id)

    def find_by_name(self, name: str) -> Customer | None:
        return self._client.customer_by_name(name)

    def for_record(self, table: str, record_id: str, name: str = "") -> Customer | None:
        return self._client.customer_for_record(table, record_id, name)


class RemotePurchaseOrderStore:
    """``PurchaseOrderStore``'s screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(
        self, exclude_fully_closed: bool = False, exclude_blankets: bool = False,
    ) -> list[dict[str, object]]:
        return self._client.purchase_order_summaries(
            exclude_fully_closed=exclude_fully_closed, exclude_blankets=exclude_blankets,
        )

    def newest_id(
        self, exclude_prefix: str = "", exclude_blankets: bool = False, exclude_fully_closed: bool = False,
    ) -> str | None:
        return self._client.newest_purchase_order_id(
            exclude_prefix=exclude_prefix,
            exclude_blankets=exclude_blankets,
            exclude_fully_closed=exclude_fully_closed,
        )

    def load(self, entity_id: str) -> PurchaseOrder | None:
        return self._client.purchase_order(entity_id)

    def line_usage(self, line_ids) -> dict[str, str]:
        return self._client.purchase_order_line_usage(list(line_ids))

    def closed_line_ids(self) -> set[str]:
        return self._client.closed_purchase_order_line_ids()

    def date_history(self, order_id: str, line_id: str) -> list[DueDateHistoryEntry]:
        return self._client.purchase_order_date_history(order_id, line_id)

    def change_due_date(self, order_id: str, line_id: str, change: DueDateChange) -> None:
        self._client.change_purchase_order_date(order_id, line_id, change)

    def change_due_dates(self, order_id: str, changes: list[tuple[str, DueDateChange]]) -> list[str]:
        return self._client.change_purchase_order_dates(order_id, changes)

    def quantity_history(self, order_id: str, line_id: str) -> list[QuantityHistoryEntry]:
        return self._client.purchase_order_quantity_history(order_id, line_id)

    def change_quantities(self, order_id: str, changes: list[tuple[str, QuantityChange]]) -> None:
        self._client.change_purchase_order_quantities(order_id, changes)

    def action_history(self, order_id: str) -> list[OrderActionEntry]:
        try:
            return [OrderActionEntry(**entry) for entry in self._client._get(
                f"/v1/purchase-orders/{quote(order_id, safe='')}/actions",
            )]
        except TypeError as error:
            raise ApiError("The Open ERP API returned invalid PO action history.") from error

    def cancel_line(
        self, order_id: str, line_id: str, expected_updated_at: str, action: OrderAction,
        *, finalize: bool = False, documents: list[str] | None = None,
    ) -> OrderActionEntry:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/lines/{quote(line_id, safe='')}/cancellation"
        try:
            return OrderActionEntry(**self._client._request(
                "POST", path, params={"expected_updated_at": expected_updated_at, "finalize": _flag(finalize)},
                payload={"action": asdict(action), "documents": documents},
            ))
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid cancellation response.") from error

    def save(self, order: PurchaseOrder, as_new: bool = False) -> str:
        saved = self._client.save_purchase_order(order, as_new=as_new)
        order.entity_id = saved.entity_id
        order.release_number = saved.release_number
        order.blanket_po_number = saved.blanket_po_number
        for line, stored in zip(order.line_items, saved.line_items):
            line.entity_id = stored.entity_id
        return saved.entity_id


class RemotePurchaseOrderDeletion:
    """Deletion checks and cascading PO deletion handled by the API process."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def references(self, entity_id: str) -> tuple[list[str], str]:
        return self._client.purchase_order_deletion_references(entity_id)

    def delete_order(self, entity_id: str, expected_updated_at: str, action: OrderAction) -> tuple[str, str | None]:
        return self._client.delete_purchase_order(entity_id, expected_updated_at, action)


class RemoteJobReviewStore:
    """PO-driven Job Builder review and transactional save through the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    @staticmethod
    def _order_path(po_id: str) -> str:
        return f"/v1/job-review/orders/{quote(po_id, safe='')}"

    def _request(
        self, method: str, path: str, payload: dict[str, object] | None = None, *, params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        try:
            return self._client._request(method, path, payload=payload, params=params, timeout=timeout)
        except ApiError as error:
            if error.status in (400, 409) and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def production_order_summaries(self) -> list[dict[str, str]]:
        result = self._request("GET", "/v1/job-review/orders")
        try:
            return result["purchase_orders"]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder PO list.") from error

    def newest_order_id(self) -> str | None:
        return self._client.newest_purchase_order_id(
            exclude_prefix="INT", exclude_blankets=True, exclude_fully_closed=True,
        )

    def review_order(self, po_id: str, *, target_id: str = "") -> OrderReview:
        result = self._request("GET", self._order_path(po_id), params={"target_id": target_id} if target_id else None)
        try:
            return OrderReview(
                _purchase_order_from_json(result["order"]), set(result["covered_lines"]), set(result["out_of_sync"]),
                result["selected_line_id"], result["component_job_id"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder PO review.") from error

    def review_batch(self, po_id: str) -> BatchPlan:
        upgrade = "Update the Open ERP server to use Batch Travelers + PDFs."
        if not self._client._supports("batch-preview", optimistic=True):
            raise ApiError(upgrade)
        try:
            result = self._request(
                "POST", f"{self._order_path(po_id)}/batch-preview", timeout=max(self._client.timeout, 120.0),
            )
        except ApiError as error:
            if error.status in (404, 405) and not self._client._supports("batch-preview"):
                raise ApiError(upgrade, status=error.status) from error
            raise
        try:
            order = _purchase_order_from_json(result["order"])
            lines = TypeAdapter(list[BatchLine]).validate_python(result["lines"])
            if order.entity_id != po_id or [item.line_id for item in lines] != [
                line.entity_id for line in order.line_items
            ]:
                raise ValueError("The batch lines do not match the purchase order.")
            for item in lines:
                if item.action not in (CREATE, UPDATE, PDF_ONLY, SKIP):
                    raise ValueError("Unknown batch action.")
                if item.action == SKIP:
                    if item.version:
                        raise ValueError("A skipped line must not authorize execution.")
                elif not re.fullmatch(r"[0-9a-f]{64}", item.version):
                    raise ValueError("Missing or invalid review version.")
                if item.action == UPDATE:
                    if not item.traveler_id or not item.traveler_id.strip():
                        raise ValueError("A traveler update needs a saved traveler.")
                elif item.traveler_id is not None:
                    raise ValueError("Only updates may select a saved traveler.")
                if (item.action == PDF_ONLY) != (item.job is not None):
                    raise ValueError("Only PDF-only lines must supply a saved job.")
                if item.job is not None and (
                    not item.job.entity_id.strip() or item.job.purchase_order_id != po_id
                    or item.job.purchase_order_line_item_id != item.line_id
                ):
                    raise ValueError("The saved job does not match the batch line.")
            return BatchPlan(order, lines)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder batch preview.") from error

    def review_line(
        self, po_id: str, line_id: str, traveler_id: str | None = None, *,
        reviewed_version: str | None = None, due_date_overrides: dict[tuple[str, ...], str] | None = None,
        received_overrides: dict[tuple[str, ...], bool] | None = None,
    ) -> LineReview:
        result = self._request(
            "POST", f"{self._order_path(po_id)}/lines/{quote(line_id, safe='')}/preview",
            _job_review_payload(traveler_id, reviewed_version, due_date_overrides, received_overrides),
        )
        try:
            return LineReview(
                order=_purchase_order_from_json(result["order"]), version=result["version"],
                build=_part_build_from_json(result["build"]) if result["build"] is not None else None,
                choices=result["choices"], relink_candidates=result["relink_candidates"], changes=result["changes"],
                tree=_job_tree_from_json(result["tree"]) if result["tree"] is not None else None,
                job=Job(**result["job"]) if result["job"] is not None else None,
                traveler=_traveler_from_json(result["traveler"]) if result["traveler"] is not None else None,
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder line review.") from error

    def save_reviewed(
        self, po_id: str, line_id: str, traveler_id: str | None = None, *, reviewed_version: str,
        due_date_overrides: dict[tuple[str, ...], str] | None = None,
        received_overrides: dict[tuple[str, ...], bool] | None = None, allow_component_removal: bool = False,
    ) -> tuple[Job, JobTraveler]:
        payload = _job_review_payload(traveler_id, reviewed_version, due_date_overrides, received_overrides)
        payload["allow_component_removal"] = allow_component_removal
        result = self._request("POST", f"{self._order_path(po_id)}/lines/{quote(line_id, safe='')}/save", payload)
        try:
            return Job(**result["job"]), _traveler_from_json(result["traveler"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder save response.") from error

    def relink_build(self, po_id: str, line_id: str, build_id: str, *, reviewed_version: str) -> None:
        result = self._request(
            "PUT", f"{self._order_path(po_id)}/lines/{quote(line_id, safe='')}/build-link",
            {"build_id": build_id, "reviewed_version": reviewed_version},
        )
        if result is not None:
            raise ApiError("The Open ERP API returned an unexpected Job Builder relink response.")


class RemoteProductionLookups:
    """Quality Builder's PO, job and traveler reads through the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _get(self, path: str, *, params: dict[str, str] | None = None, missing_ok: bool = False) -> Any:
        try:
            return self._client._request("GET", path, params=params)
        except ApiError as error:
            kind = _error_kind(error)
            if missing_ok and error.status == 404 and kind == "not_found":
                return None
            if error.status in (400, 409) and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    @staticmethod
    def _line_path(po_id: str, line_id: str) -> str:
        return f"/v1/quality/orders/{quote(po_id, safe='')}/lines/{quote(line_id, safe='')}"

    def line_summaries(self, database=None) -> list[dict[str, Any]]:
        # The API host reads its own selected database; ``database`` only matters locally.
        result = self._get("/v1/quality/po-lines")
        try:
            return list(result["lines"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid PO line list.") from error

    def production_order_summaries(self) -> list[dict[str, str]]:
        return RemoteJobReviewStore(self._client).production_order_summaries()

    def load_production_order(self, po_id: str) -> PurchaseOrder:
        result = self._get(f"/v1/quality/orders/{quote(po_id, safe='')}")
        try:
            return _purchase_order_from_json(result)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order.") from error

    def load_line(self, po_id: str, line_id: str) -> tuple[PurchaseOrder, PurchaseOrderLineItem]:
        result = self._get(self._line_path(po_id, line_id))
        try:
            order = _purchase_order_from_json(result)
            line = next(item for item in order.line_items if item.entity_id == line_id)
        except (KeyError, TypeError, ValueError, StopIteration) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order line.") from error
        return order, line

    def require_current(self, traveler_id: str) -> tuple[Job, JobTraveler]:
        result = self._get(f"/v1/quality/travelers/{quote(traveler_id, safe='')}/current")
        try:
            return Job(**result["job"]), _traveler_from_json(result["traveler"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid traveler.") from error

    def source_version(self, po_id: str, line_id: str) -> str:
        result = self._get(self._line_path(po_id, line_id) + "/version")
        try:
            return str(result["version"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid PO line version.") from error

    def _job(self, path: str) -> Job | None:
        result = self._get(path, missing_ok=True)
        try:
            return None if result is None else Job(**result)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid job.") from error

    def job(self, job_id: str) -> Job | None:
        return self._job(f"/v1/jobs/{quote(job_id, safe='')}")

    def purchased_requirements(self, job_id: str) -> list[PurchasedComponentRequirement]:
        result = self._get(f"/v1/jobs/{quote(job_id, safe='')}/purchased-requirements")
        try:
            return [PurchasedComponentRequirement(**item) for item in result["requirements"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid purchased requirements.") from error

    def top_level_job(self, job_id: str) -> Job | None:
        return self._job(f"/v1/jobs/{quote(job_id, safe='')}/top-level")

    def child_jobs(self, job_id: str) -> list[Job]:
        result = self._get(f"/v1/jobs/{quote(job_id, safe='')}/children")
        try:
            return [Job(**item) for item in result["jobs"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid job list.") from error

    def travelers_for_job(self, job_id: str) -> list[JobTraveler]:
        result = self._get(f"/v1/jobs/{quote(job_id, safe='')}/travelers")
        try:
            return [_traveler_from_json(item) for item in result["travelers"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid traveler list.") from error


class RemoteMetrologyLookups:
    """Calibrated-equipment reads for Quality Builder through the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def asset_options(self) -> list[dict[str, Any]]:
        result = self._client._request("GET", "/v1/metrology/asset-options")
        try:
            return list(result["assets"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid asset list.") from error

    def inspection_methods(self) -> list[str]:
        result = self._client._request("GET", "/v1/metrology/inspection-methods")
        try:
            return [str(item) for item in result["methods"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid inspection method list.") from error

    def asset_evidence(
        self, tag: str, measured_on: str, expected_category: str | None = None, *, asset_id: str = "",
    ) -> AssetEvidence:
        payload = {"tag": tag, "measured_on": measured_on, "expected_category": expected_category,
                   "asset_id": asset_id}
        try:
            result = self._client._request("POST", "/v1/metrology/asset-evidence", payload=payload)
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            if error.status == 422:
                raise ValueError("Select a valid Asset Tag and measurement date.") from error
            raise
        try:
            return AssetEvidence(**result)
        except TypeError as error:
            raise ApiError("The Open ERP API returned invalid asset evidence.") from error

    def same_asset(self, tag: str, asset_id: str) -> bool:
        if not tag or not asset_id:
            return False
        result = self._client._request("GET", "/v1/metrology/same-asset", params={"tag": tag, "asset_id": asset_id})
        try:
            return bool(result["same"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid asset check.") from error


class RemoteMetrologyStore:
    """Inventory, tag settings and calibration history through the Open ERP API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(
        self, method: str, path: str, *, payload: Any = None, params: dict[str, str] | None = None,
        missing_ok: bool = False,
    ) -> Any:
        try:
            return self._client._request(method, path, payload=payload, params=params)
        except ApiError as error:
            kind = _error_kind(error)
            if missing_ok and error.status == 404 and kind == "not_found":
                return None
            if error.status in (400, 404) and kind in ("invalid", "not_found"):
                raise ValueError(_error_message(error)) from error
            if error.status == 409 and kind == "stale":
                raise RuntimeError(_error_message(error)) from error
            if error.status in (409, 413) and kind in ("conflict", "document", "invalid"):
                if kind == "document":
                    raise DocumentStoreError(_error_message(error)) from error
                raise ValueError(_error_message(error)) from error
            raise

    @staticmethod
    def _tool(payload: dict[str, Any]) -> InspectionTool:
        try:
            return InspectionTool.from_record(payload)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Metrology tool.") from error

    @staticmethod
    def _event(payload: dict[str, Any]) -> CalibrationEvent:
        try:
            return CalibrationEvent.from_record(payload)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid calibration event.") from error

    def list_tools(self) -> list[InspectionTool]:
        result = self._request("GET", "/v1/metrology/tools")
        try:
            return [self._tool(item) for item in result["tools"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid Metrology inventory.") from error

    def find_tool_by_asset_tag(self, tag: str) -> InspectionTool | None:
        result = self._request("GET", "/v1/metrology/tools/by-tag", params={"tag": tag}, missing_ok=True)
        return None if result is None else self._tool(result)

    def get_tool(self, tool_id: UUID) -> InspectionTool | None:
        result = self._request(
            "GET", f"/v1/metrology/tools/{quote(str(tool_id), safe='')}", missing_ok=True,
        )
        return None if result is None else self._tool(result)

    def add_tool(self, values: dict[str, object]) -> InspectionTool:
        result = self._request("POST", "/v1/metrology/tools", payload=values)
        return self._tool(result)

    def update_tool(
        self, tool_id: UUID, values: dict[str, object], *, expected_updated_at: datetime | str | None = None,
    ) -> InspectionTool:
        if expected_updated_at is None:
            raise ValueError("An expected tool version is required to save changes.")
        expected = expected_updated_at.isoformat() if isinstance(expected_updated_at, datetime) else expected_updated_at
        result = self._request(
            "PUT", f"/v1/metrology/tools/{quote(str(tool_id), safe='')}",
            payload=values, params={"expected_updated_at": expected},
        )
        return self._tool(result)

    def list_calibration_events(self, tool_id: UUID) -> list[CalibrationEvent]:
        result = self._request(
            "GET", f"/v1/metrology/tools/{quote(str(tool_id), safe='')}/calibrations",
        )
        try:
            return [self._event(item) for item in result["events"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid calibration history.") from error

    def get_calibration_event(self, event_id: UUID) -> CalibrationEvent | None:
        result = self._request(
            "GET", f"/v1/metrology/calibrations/{quote(str(event_id), safe='')}", missing_ok=True,
        )
        return None if result is None else self._event(result)

    def record_calibration_event(
        self, tool_id: UUID, values: dict[str, object], certificate_source: str | Path | None = None,
    ) -> CalibrationEvent:
        payload: dict[str, Any] = {
            key: value.isoformat() if isinstance(value, (date, datetime)) else value
            for key, value in values.items()
        }
        if certificate_source:
            data = _read_upload(Path(certificate_source), "The PDF exceeds the 50 MB upload limit.")
            payload["certificate_base64"] = base64.b64encode(data).decode("ascii")
        result = self._request(
            "POST", f"/v1/metrology/tools/{quote(str(tool_id), safe='')}/calibrations", payload=payload,
        )
        return self._event(result)

    def attach_calibration_certificate(self, event_id: UUID, source: str | Path) -> CalibrationEvent:
        data = _read_upload(Path(source), "The PDF exceeds the 50 MB upload limit.")
        encoded = base64.b64encode(data).decode("ascii")
        result = self._request(
            "PUT", f"/v1/metrology/calibrations/{quote(str(event_id), safe='')}/certificate",
            payload={"pdf_base64": encoded},
        )
        return self._event(result)

    def preview_asset_tag(self, category: str) -> str:
        result = self._request("GET", "/v1/metrology/tag-settings/preview", params={"category": category})
        try:
            return str(result["tag"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid asset tag preview.") from error

    def get_tag_settings(self) -> TagSettings:
        result = self._request("GET", "/v1/metrology/tag-settings")
        try:
            return TagSettings(prefix=str(result["prefix"]), next_sequence=int(result["next_sequence"]))
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid asset tag settings.") from error

    def set_prefix(self, prefix: str, *, expected: str | None = None) -> str:
        result = self._request(
            "PUT", "/v1/metrology/tag-settings/prefix", payload={"prefix": prefix, "expected": expected},
        )
        try:
            return str(result["prefix"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid asset tag settings.") from error

    def list_type_codes(self) -> list[TypeCode]:
        result = self._request("GET", "/v1/metrology/type-codes")
        try:
            return [TypeCode(**row) for row in result["rows"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid asset tag type codes.") from error

    def set_type_code(self, category: str, code: str, *, expected: str | None = None) -> str:
        self._request(
            "PUT", "/v1/metrology/type-codes",
            payload={"category": category, "code": code, "expected": expected},
        )
        return code.strip().upper()

    def retag_legacy_tools(self, expected: dict[str, str]) -> dict[str, str]:
        result = self._request("POST", "/v1/metrology/retag-legacy", payload={"expected": expected})
        try:
            return dict(result["tags"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid asset tag update.") from error

    def load_lookup_lists(self) -> dict[str, list[str]]:
        result = self._request("GET", "/v1/metrology/lookup-lists")
        try:
            return {"categories": list(result["categories"]), "manufacturers": list(result["manufacturers"])}
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned invalid lookup lists.") from error

    def set_lookup_list(self, key: str, items: list[str], *, expected: list[str] | None = None) -> None:
        if key not in ("categories", "manufacturers"):
            raise ValueError(f"Unknown lookup list: {key}")
        if expected is None:
            raise ValueError("An expected lookup list is required to save changes.")
        self._request(
            "PUT", "/v1/metrology/lookup-lists",
            payload={"key": key, "values": items, "expected": expected},
        )


def _job_review_payload(
    traveler_id: str | None, reviewed_version: str | None, due_date_overrides: dict[tuple[str, ...], str] | None,
    received_overrides: dict[tuple[str, ...], bool] | None,
) -> dict[str, object]:
    return {
        "traveler_id": traveler_id, "reviewed_version": reviewed_version,
        "dates": [{"path": path, "value": value} for path, value in (due_date_overrides or {}).items()],
        "receipts": [{"path": path, "value": value} for path, value in (received_overrides or {}).items()],
    }


def _traveler_from_json(payload: dict[str, Any]) -> JobTraveler:
    return JobTraveler(**{
        **payload, "operation_steps": [TravelerOperationStep(**step) for step in payload["operation_steps"]],
    })


def _job_tree_from_json(payload: dict[str, Any]) -> JobTree:
    return JobTree(
        job=Job(**payload["job"]), traveler=_traveler_from_json(payload["traveler"]),
        children=[_job_tree_from_json(child) for child in payload["children"]],
        purchased_requirements=[PurchasedComponentRequirement(**item) for item in payload["purchased_requirements"]],
        component_path=tuple(payload["component_path"]), removed_job_ids=payload["removed_job_ids"],
    )


class RemoteInvoiceStore:
    """``InvoiceStore``'s screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(self) -> list[dict[str, str]]:
        return self._client.invoice_summaries()

    def load(self, entity_id: str) -> Invoice | None:
        return self._client.invoice(entity_id)

    def save(self, invoice: Invoice, as_new: bool = False, *, allow_paid: bool = False) -> str:
        saved = self._client.save_invoice(invoice, as_new=as_new, allow_paid=allow_paid)
        # InvoiceStore.save updates the caller's copy in place; the screen relies on that.
        invoice.entity_id = saved.entity_id
        if as_new:
            invoice.paid_date = ""
            invoice.payment_method = ""
            invoice.payment_document = ""
            for line, stored in zip(invoice.line_items, saved.line_items):
                line.entity_id = stored.entity_id
        return saved.entity_id

    def closeout_rows(self, invoice_id: str) -> list[CloseoutRow]:
        return self._client.invoice_closeout_rows(invoice_id)

    def deletion_references(self, invoice_id: str) -> tuple[list[str], str, bool]:
        return self._client.invoice_deletion_references(invoice_id)

    def delete_invoice(
        self,
        invoice_id: str,
        expected_updated_at: str,
        *,
        confirmed_unissued_and_unshipped: bool,
    ) -> str:
        return self._client.delete_invoice(
            invoice_id,
            expected_updated_at,
            confirmed_unissued_and_unshipped=confirmed_unissued_and_unshipped,
        )

    def quantity_invoiced_for_line(self, purchase_order_line_item_id: str, exclude_invoice_id: str = "") -> int:
        return self._client.invoiced_quantity(purchase_order_line_item_id, exclude_invoice_id)

    def next_invoice_number(self, customer_code: str, today: date | None = None) -> str:
        return self._client.next_invoice_number(customer_code, today)

    def set_paid_date(
        self, invoice_id: str, paid_date: str, *, expected: tuple[str, str, str] | None = None,
    ) -> None:
        self._client.set_invoice_paid_date(invoice_id, paid_date, expected=expected)

    def record_payment(
        self, invoice_ids: list[str], paid_date: str, payment_method: str = "", payment_document: str = "",
        *, expected_payments: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None:
        self._client.record_invoice_payment(
            invoice_ids, paid_date, payment_method, payment_document, expected_payments=expected_payments,
        )


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _pricing_analysis_from_dict(payload: Mapping[str, Any]) -> PricingAnalysis:
    def decimal(value: object) -> Decimal:
        if value is None:
            raise ValueError("A required pricing amount was missing.")
        return Decimal(str(value))

    def optional_decimal(value: object) -> Decimal | None:
        return None if value is None else decimal(value)

    values = dict(payload)
    values["build_cost"] = optional_decimal(values["build_cost"])
    values["proposed"] = optional_decimal(values["proposed"])
    values["costs"] = tuple(
        CostRow(**{
            **row,
            "minutes": optional_decimal(row["minutes"]),
            "rate_per_minute": optional_decimal(row["rate_per_minute"]),
            "line_charge": optional_decimal(row["line_charge"]),
            "unit_cost": decimal(row["unit_cost"]),
        })
        for row in values["costs"]
    )
    values["orders"] = tuple(
        PricingOrder(**{**row, "unit_price": optional_decimal(row["unit_price"])})
        for row in values["orders"]
    )
    values["years"] = tuple(
        PricingYear(**{
            **row,
            "sales": optional_decimal(row["sales"]),
            "cpi_factor": optional_decimal(row["cpi_factor"]),
        })
        for row in values["years"]
    )
    values["warnings"] = tuple(values["warnings"])
    limits = values["margin_limits"]
    values["margin_limits"] = MarginLimits(
        red_below=Decimal(str(limits["red_below"])),
        green_above=Decimal(str(limits["green_above"])),
    )
    return PricingAnalysis(**values)


def _job_certificate_link(data: object) -> JobCertificateLink | None:
    if data is None:
        return None
    try:
        return JobCertificateLink(**{**data, "checks_passed": tuple(data["checks_passed"])})
    except (KeyError, TypeError) as error:
        raise ApiError("The Open ERP API returned an invalid job certificate.") from error


def _inspection_plan(data: object, *, allow_new: bool = False) -> InspectionPlanFile:
    try:
        version = data["sha256"]
        if not (allow_new and version is None) and (not isinstance(version, str) or len(version) != 64):
            raise ValueError("Missing plan version.")
        return InspectionPlanFile(
            path=data["path"], sha256=version, plan=inspection_plan_from_dict(data["plan"]),
            drawings=tuple(data["drawings"]), filled=tuple(data["filled"]), problems=tuple(data["problems"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid inspection plan.") from error


def _inspection_job(data: object) -> InspectionJob:
    try:
        return InspectionJob(
            path=data["path"], sha256=data["sha256"], line_id=data["line_id"],
            workbook=workbook_from_dict(data["workbook"]), note=data.get("note", ""),
        )
    except (AttributeError, KeyError, TypeError) as error:
        raise ApiError("The Open ERP API returned an invalid inspection job.") from error


def _sha256(data: object) -> str:
    sha256 = data.get("sha256") if isinstance(data, dict) else None
    if not isinstance(sha256, str) or not sha256:
        raise ApiError("The Open ERP API returned an invalid inspection job save.")
    return sha256


def _error_kind(error: ApiError) -> str:
    return error.detail.get("error", "") if isinstance(error.detail, dict) else ""


def _error_message(error: ApiError) -> str:
    return error.detail.get("message", str(error)) if isinstance(error.detail, dict) else str(error)


def _server_contract(data: object) -> ServerContract | None:
    """The contract numbers in a compatibility answer or refusal, or None when they are missing or invalid."""
    if not isinstance(data, dict):
        return None
    contract, oldest = data.get("contract"), data.get("oldest_client_contract")
    if type(contract) is not int or type(oldest) is not int or not 1 <= oldest <= contract:
        return None
    return ServerContract(contract, oldest)


def _certificate_error(error: ApiError) -> Exception:
    """Turn certificate API refusals back into the errors ``CertificateStore`` raises."""
    kind = _error_kind(error)
    if error.status in (400, 404) and kind in ("invalid", "not_found"):
        return ValueError(_error_message(error))
    if error.status == 409 and kind == "document":
        return DocumentStoreError(_error_message(error))
    return error


def _quote_to_json(quote_record: Quote) -> dict[str, Any]:
    return _quote_amounts(quote_record.to_dict(), _decimal_text)


def _quote_from_json(payload: dict[str, Any]) -> Quote:
    return Quote.from_dict(_quote_amounts(payload, float))


def _part_build_to_json(build: PartBuild) -> dict[str, Any]:
    values = asdict(build)
    for line in values["operation_lines"]:
        line["line_charge"] = _decimal_text(line["line_charge"])
    for line in values["expense_lines"]:
        for field in ("cost", "cost_per_package", "cost_per_container"):
            line[field] = _decimal_text(line[field])
    return values


def _part_build_from_json(payload: Any) -> PartBuild:
    try:
        values = dict(payload)
        operation_lines = []
        for line in values.pop("operation_lines"):
            item = dict(line)
            item["line_charge"] = float(item["line_charge"])
            operation_lines.append(OperationLine(**item))
        expense_lines = []
        for line in values.pop("expense_lines"):
            item = dict(line)
            for field in ("cost", "cost_per_package", "cost_per_container"):
                item[field] = float(item[field])
            expense_lines.append(ExpenseLine(**item))
        values["tooling_churn"] = [ChurnProfile.from_dict(item) for item in values["tooling_churn"]]
        return PartBuild(**values, operation_lines=operation_lines, expense_lines=expense_lines)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid part build.") from error


def _operation_rate_to_json(operation: OperationRate) -> dict[str, Any]:
    values = asdict(operation)
    for field in ("min_charge", "min_cost", "standard_line_charge"):
        values[field] = _decimal_text(values[field])
    return values


def _operation_rate_from_json(payload: Any) -> OperationRate:
    values = dict(payload)
    for field in ("min_charge", "min_cost", "standard_line_charge"):
        values[field] = float(values[field])
    return OperationRate(**values)


def _customer_from_json(payload: Any) -> Customer:
    try:
        values = dict(payload)
        contacts = [Contact(**contact) for contact in values.pop("contacts")]
        return Customer(**values, contacts=contacts)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid contact.") from error


def _invoice_to_json(invoice: Invoice) -> dict[str, Any]:
    body = asdict(invoice)
    for line in body["line_items"]:
        line["price_each"] = str(line["price_each"])
        line["extended_price"] = str(line["extended_price"])
    return body


def _invoice_from_json(payload: Any) -> Invoice:
    try:
        values = dict(payload)
        lines = []
        for line in values.pop("line_items"):
            item = dict(line)
            item["price_each"] = float(item["price_each"])
            item["extended_price"] = float(item["extended_price"])
            lines.append(InvoiceLineItem(**item))
        return Invoice(**values, line_items=lines)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid invoice.") from error


def _purchase_order_to_json(order: PurchaseOrder) -> dict[str, Any]:
    body = asdict(order)
    for line in body["line_items"]:
        if line["unit_price"] is not None:
            line["unit_price"] = str(line["unit_price"])
    return body


def _purchase_order_from_json(payload: Any) -> PurchaseOrder:
    try:
        values = dict(payload)
        lines = []
        for line in values.pop("line_items"):
            item = dict(line)
            if item["unit_price"] is not None:
                item["unit_price"] = float(item["unit_price"])
            lines.append(PurchaseOrderLineItem(**item))
        return PurchaseOrder(**values, line_items=lines)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid purchase order.") from error
