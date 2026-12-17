"""Opt-in local API for authorized Open ERP queries and a few user-approved UI actions."""

from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import math
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable

from crystal_ball.ordered_together import OrderedLine, ordered_together
from crystal_ball.projection_model import AVERAGE_YEARS, HistoryEntry, OrderRecord, PartRecord, part_key
from part_builder.persistence import PartBuildStore
from po_builder.po_model import order_display_number
from qms_common.database import Connection, DatabaseTarget, existing_database_uri, open_connection, table_names
from qms_common.database_targets import PostgreSQLTarget

from .persistence import ScheduleStore
from .record_timestamps import SOURCES, date_filter as _date_filter, search_timestamps
from .schedule_model import blanket_lines

API_VERSION = "1"
CAPABILITIES = [
    "jobs.query", "parts.operations", "contacts.query", "parts.ordered_together", "crystal_ball.parts",
    "records.timestamps", "blankets.query", "contacts.identities", "orders.materials",
]
MAX_BODY_BYTES = 16 * 1024
PAIRING_TTL_SECONDS = 10 * 60
SESSION_IDLE_SECONDS = 30 * 60
MAX_RECORDS = 100
MAX_BLANKET_LINES = 500
MAX_PART_BUILDS = 10
MAX_CONTACT_COMPANIES = 20
UI_ACTION_TIMEOUT_SECONDS = 120
_STATUSES = ("NEW", "IN PROCESS", "COMPLETE", "DELIVERED")
_logger = logging.getLogger("open_erp")


class RemoteAgentReads:
    """Pin the approved API database; only the desktop supplies the signed-in user's scope."""

    def __init__(self, client):
        self.client = client
        target = client._get("/v1/agent/target")
        self.name = target["name"]
        self.identity = target["identity"]

    def check_target(self) -> None:
        if self.client._get("/v1/agent/target")["identity"] != self.identity:
            raise ValueError("Open ERP's database changed after the Agent API started; restart the API.")

    def read(self, operation: str, access, request: dict) -> dict:
        from erp_api.client import ApiError

        modules = {source.module for source in SOURCES.values()}
        payload = {
            "identity": self.identity,
            "operation": operation,
            "request": request,
            "modules": sorted(module for module in modules if access.module_allowed(module)),
            "admin": access.allows("access_admin"),
            "employee_id": access.employee_id,
        }
        try:
            return self.client._request("POST", "/v1/agent/read", payload=payload)
        except ApiError as error:
            if isinstance(error.detail, str):
                if error.status == 403:
                    raise PermissionError(error.detail) from error
                if error.status == 400:
                    raise ValueError(error.detail) from error
            raise OSError("The Open ERP database is unavailable or changed; restart the Agent API.") from error


def _read(target, operation, access, request, expected_identity):
    if isinstance(target, RemoteAgentReads):
        return target.read(operation, access, request)
    return AGENT_READS[operation](target, access, request, expected_identity=expected_identity)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not valid JSON.")


def _text_filter(filters: dict, name: str) -> str:
    value = filters.get(name, "")
    if not isinstance(value, str) or len(value) > 200:
        raise ValueError(f"{name} must be text of at most 200 characters.")
    return value.strip().casefold()


def _safe_record(row) -> dict[str, Any]:
    return {
        "customer": row.customer,
        "order_number": row.display_number,
        "line_number": row.line_number,
        "part_number": row.part_number,
        "revision": row.revision,
        "quantity": row.quantity,
        "job_count": row.job_count,
        "due_date": row.due_date,
        "status": row.status,
        "work_center": row.board_location,
        "is_component_job": row.is_component_job,
        "assembly_part_number": row.assembly_part_number,
        "parent_part_number": row.parent_part_number,
        "job_status": row.job_status,
        "component_count": row.component_count,
        "components_ready": row.components_ready,
    }


def query_jobs(
    database_path: DatabaseTarget,
    access,
    request: dict,
    *,
    today: date | None = None,
    expected_identity: tuple[int, int] | None = None,
) -> dict:
    """Run a bounded query through Open ERP's existing schedule model on a read-only connection."""
    if not access.module_allowed("master_schedule"):
        raise PermissionError("Your Open ERP permissions do not allow Master Schedule access.")
    if not isinstance(request, dict) or set(request) - {"filters", "group_by"}:
        raise ValueError("The request may contain only filters and group_by.")
    filters = request.get("filters", {})
    if not isinstance(filters, dict):
        raise ValueError("filters must be an object.")
    allowed_filters = {
        "customer", "part_number", "revision", "work_center", "status",
        "due", "due_after", "due_before", "include_components",
    }
    if set(filters) - allowed_filters:
        raise ValueError("Unsupported job filter.")
    group_by = request.get("group_by")
    if group_by not in (None, "status"):
        raise ValueError("group_by must be status when provided.")

    customer = _text_filter(filters, "customer")
    part_number = _text_filter(filters, "part_number")
    revision = _text_filter(filters, "revision")
    work_center = _text_filter(filters, "work_center")
    status = _text_filter(filters, "status")
    if status and status.upper() not in _STATUSES:
        raise ValueError(f"status must be one of: {', '.join(_STATUSES)}.")
    due = filters.get("due")
    if due not in (None, "overdue", "due_this_week", "overdue_or_this_week"):
        raise ValueError("due must be overdue, due_this_week, or overdue_or_this_week.")
    due_after = _date_filter(filters.get("due_after"), "due_after")
    due_before = _date_filter(filters.get("due_before"), "due_before")
    if due_after and due_before and due_after > due_before:
        raise ValueError("due_after must not be later than due_before.")
    include_components = filters.get("include_components", False)
    if not isinstance(include_components, bool):
        raise ValueError("include_components must be a boolean.")
    if include_components and not access.module_allowed("job_traveler"):
        raise PermissionError("Your Open ERP permissions do not allow component-job queries.")
    today = today or date.today()
    with _read_only_connection(database_path, expected_identity) as connection:
        rows = ScheduleStore.load_rows(
            connection=connection,
            include_components=include_components,
            prepare=False,
            include_financials=False,
            include_comments=False,
            include_traveler_sync=False,
        )
        matches = []
        week_end = today + timedelta(days=7)
        for row in rows:
            if not (row.has_job or row.is_component_job) or row.is_blanket_balance:
                continue
            if customer and customer not in row.customer.casefold():
                continue
            if part_number and part_number not in row.part_number.casefold():
                continue
            if revision and revision not in row.revision.casefold():
                continue
            if work_center and work_center not in row.board_location.casefold():
                continue
            if status and status.upper() != row.status:
                continue
            if due:
                try:
                    due_date = date.fromisoformat((row.due_date or "").strip())
                except ValueError:
                    continue
                overdue = row.is_late(today)
                due_this_week = (
                    not row.is_finished and not row.is_blanket_balance
                    and today <= due_date <= week_end
                )
                if due == "overdue" and not overdue:
                    continue
                if due == "due_this_week" and not due_this_week:
                    continue
                if due == "overdue_or_this_week" and not (overdue or due_this_week):
                    continue
            if due_after or due_before:
                try:
                    due_date = date.fromisoformat((row.due_date or "").strip())
                except ValueError:
                    continue
                if due_after and due_date < due_after:
                    continue
                if due_before and due_date > due_before:
                    continue
            matches.append(row)

    matches.sort(key=lambda row: (
        not bool(row.due_date), row.due_date, row.display_number,
        row.line_number, row.part_number.casefold(), row.is_component_job,
    ))
    result: dict[str, Any] = {
        "api_version": API_VERSION,
        "as_of_date": today.isoformat(),
        "filters": filters,
        "scope": "saved jobs on open customer-order schedule lines; blanket balances are excluded; component jobs require permission",
    }
    if group_by == "status":
        counts = {name: 0 for name in _STATUSES}
        for row in matches:
            if row.status in counts:
                counts[row.status] += row.job_count
        result["groups"] = [{"status": name, "count": count} for name, count in counts.items() if count]
        result["total"] = sum(row.job_count for row in matches)
    else:
        result["records"] = [_safe_record(row) for row in matches[:MAX_RECORDS]]
        result["total"] = sum(row.job_count for row in matches)
        result["truncated"] = len(matches) > MAX_RECORDS
    return result


def query_blankets(
    database_path: DatabaseTarget,
    access,
    request: dict,
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict:
    """Reconcile saved blanket and release quantities using the Master Schedule model."""
    if not access.module_allowed("master_schedule"):
        raise PermissionError("Your Open ERP permissions do not allow Master Schedule access.")
    if not isinstance(request, dict) or set(request) - {"po_number", "customer", "record_offset", "line_offset"}:
        raise ValueError("The request may contain only po_number, customer, record_offset and line_offset.")
    po_number = _text_filter(request, "po_number")
    customer = _text_filter(request, "customer")
    if not po_number:
        raise ValueError("A blanket PO number is required.")
    record_offset = request.get("record_offset", 0)
    line_offset = request.get("line_offset", 0)
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0
           for value in (record_offset, line_offset)):
        raise ValueError("Offsets must be non-negative integers.")

    with _read_only_connection(database_path, expected_identity) as connection:
        rows = ScheduleStore.load_rows(
            include_closed=True, connection=connection, prepare=False, include_financials=False,
            include_comments=False, include_traveler_sync=False, include_invoice_quantities=True,
        )
        orders = [
            row for row in connection.execute(
                "SELECT id, po_number, customer FROM purchase_orders WHERE order_type <> 'Release'"
            )
            if row["po_number"].strip().casefold() == po_number
            and (not customer or row["customer"].strip().casefold() == customer)
        ]
        matches = [
            item for item in blanket_lines(rows)
            if item.po_number.strip().casefold() == po_number
            and (not customer or item.customer.strip().casefold() == customer)
        ]
        parent_ids = {row["id"] for row in orders}
        matched_releases = {row.line_id for item in matches for row in item.release_lines}
        unmatched = sorted([
            row for row in rows
            if row.order_type == "Release" and row.blanket_order_id in parent_ids
            and row.line_id not in matched_releases
        ], key=lambda row: (row.blanket_order_id, row.release_number, row.line_number))

        def line_details(row):
            return {
                "line_number": row.line_number, "release_number": row.release_number or None,
                "part_number": row.part_number, "revision": row.revision, "quantity": row.quantity,
                "invoiced_quantity": row.quantity_invoiced, "closed": row.closed, "due_date": row.due_date,
            }

        budget = MAX_BLANKET_LINES
        skip = line_offset

        def line_page(lines):
            nonlocal skip, budget
            start = min(skip, len(lines))
            skip -= start
            shown = lines[start:start + budget]
            budget -= len(shown)
            return shown

        page = matches[record_offset:record_offset + MAX_RECORDS]
        line_count = sum(len(item.balance_lines) + len(item.release_lines) for item in page) + len(unmatched)
        results = []
        for item in page:
            balance = sorted(item.balance_lines, key=lambda row: row.line_number)
            releases = sorted(item.release_lines, key=lambda row: (row.release_number, row.line_number))
            warnings = []
            if item.explicit and item.released > sum(max(row.quantity - row.quantity_invoiced, 0) for row in balance):
                warnings.append("Released quantity exceeds the blanket quantity available after balance-line invoices.")
            if any(row.quantity_invoiced > row.quantity for row in (*balance, *releases)):
                warnings.append("At least one line has been invoiced for more than its ordered quantity.")
            if any(row.closed for row in balance):
                warnings.append("A closed blanket balance line is excluded from remaining.")
            shown_balance = line_page(balance)
            shown_releases = line_page(releases)
            results.append({
                "blanket_ref": item.purchase_order_id,
                "customer": item.customer, "po_number": item.po_number,
                "part_number": item.part_number, "revision": item.revision,
                "type": "blanket" if item.explicit else "legacy_balance",
                "blanket_quantity": item.blanket_quantity, "released_quantity": item.released,
                "invoiced_quantity": item.delivered, "remaining_unreleased": item.remaining,
                "open_release_quantity": item.open_releases, "total_needed": item.needed,
                "end_date": item.end_date, "shown_on_blankets_tab_by_default": item.is_open,
                "closed_out": item.closed_out,
                "balance_lines": [line_details(row) for row in shown_balance],
                "balance_line_count": len(balance), "release_lines": [line_details(row) for row in shown_releases],
                "release_line_count": len(releases),
                "lines_truncated": len(shown_balance) < len(balance) or len(shown_releases) < len(releases),
                "warnings": warnings,
            })
        shown_unmatched = line_page(unmatched)
        matched_parent_ids = {item.purchase_order_id for item in matches}
        without_blanket = [row for row in orders if row["id"] not in matched_parent_ids]
        return {
            "api_version": API_VERSION,
            "scope": (
                "Saved Open ERP lines, including closed releases; totals use Master Schedule's calculation. "
                "Not independent verification against customer documents or unsaved screen changes."
            ),
            "records": results, "total": len(matches), "record_offset": record_offset,
            "truncated": record_offset + len(page) < len(matches),
            "next_record_offset": record_offset + len(page) if record_offset + len(page) < len(matches) else None,
            "line_offset": line_offset, "line_count": line_count,
            "next_line_offset": line_offset + MAX_BLANKET_LINES
            if line_offset + MAX_BLANKET_LINES < line_count else None,
            "matching_order_count": len(orders),
            "orders_without_blanket_lines": [
                {"blanket_ref": row["id"], "po_number": row["po_number"], "customer": row["customer"]}
                for row in without_blanket[:MAX_RECORDS]
            ],
            "orders_without_blanket_lines_truncated": len(without_blanket) > MAX_RECORDS,
            "unmatched_release_lines": [
                {"blanket_ref": row.blanket_order_id, **line_details(row)} for row in shown_unmatched
            ],
            "unmatched_release_line_count": len(unmatched),
            "unmatched_lines_truncated": len(shown_unmatched) < len(unmatched),
        }


def query_record_timestamps(
    database_path: DatabaseTarget,
    access,
    request: dict,
    *,
    expected_identity: tuple[int, int] | None = None,
    now: datetime | None = None,
) -> dict:
    """Search timestamped records without writing or leaving the paired database."""
    with _read_only_connection(database_path, expected_identity) as connection:
        return {"api_version": API_VERSION, **search_timestamps(connection, access, request, now=now)}


def _normalized(value: str | None) -> str:
    return (value or "").strip().casefold()


def _safe_part_build(build) -> dict[str, Any]:
    """Operational routing details only; prices, charges and costs are omitted."""
    return {
        "build_ref": build.entity_id,
        "customer": build.customer,
        "part_number": build.part_number,
        "revision": build.revision,
        "description": build.description,
        "status": build.status,
        "steps": [
            {
                "position": position,
                "kind": line.step_kind,
                "op_type": line.op_type,
                "description": line.description,
                "work_center": line.work_center,
                "total_minutes": line.total_minutes,
            }
            for position, line in enumerate(build.operation_lines, start=1)
        ],
        "stock": [
            {
                "name": line.name,
                "stock_kind": line.stock_kind,
                "parts_per_bar_or_plate": line.parts_per_container,
                "bar_length_ft": line.bar_length_ft,
                "bar_length_in": line.bar_length_in,
                "cut_length_in": line.cut_length_in,
                "part_dimension_x": line.part_dimension_x,
                "part_dimension_y": line.part_dimension_y,
                "plate_dimension_x": line.plate_dimension_x,
                "plate_dimension_y": line.plate_dimension_y,
            }
            for line in build.expense_lines
            if line.is_container_stock or line.stock_kind
        ],
    }


def query_part_operations(
    database_path: DatabaseTarget,
    access,
    request: dict,
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict:
    """Read saved Part Builder routings through Part Builder's own loader on a read-only connection."""
    if not access.module_allowed("part_builder"):
        raise PermissionError("Your Open ERP permissions do not allow Part Builder access.")
    if not isinstance(request, dict) or set(request) - {"part_number", "revision", "customer"}:
        raise ValueError("The request may contain only part_number, revision and customer.")
    part_number = _text_filter(request, "part_number")
    if not part_number:
        raise ValueError("part_number is required.")
    revision = request.get("revision")
    if revision is not None:
        revision = _text_filter(request, "revision")
    customer = _text_filter(request, "customer")

    with _read_only_connection(database_path, expected_identity) as connection:
        summaries = connection.execute(
            "SELECT id, part_number, revision, customer, status, updated_at FROM part_builds"
        ).fetchall()
        matches = [
            row for row in summaries
            if _normalized(row["part_number"]) == part_number
            and (revision is None or _normalized(row["revision"]) == revision)
            and (not customer or customer in _normalized(row["customer"]))
        ]
        matches.sort(key=lambda row: row["updated_at"] or "", reverse=True)
        matches.sort(key=lambda row: row["status"] != "Active")
        builds = []
        for row in matches[:MAX_PART_BUILDS]:
            build = PartBuildStore.load(row["id"], connection=connection, prepare=False)
            if build is not None:
                builds.append(_safe_part_build(build))
        similar = []
        if not matches:
            similar = sorted({
                row["part_number"] for row in summaries
                if part_number in _normalized(row["part_number"])
            }, key=str.casefold)[:MAX_PART_BUILDS]

    return {
        "api_version": API_VERSION,
        "request": request,
        "scope": "saved Part Builder routings; prices, charges and costs are omitted; active builds first",
        "builds": builds,
        "total": len(matches),
        "truncated": len(matches) > MAX_PART_BUILDS,
        "similar_part_numbers": similar,
    }


def open_part_build(
    database_path: Path | RemoteAgentReads,
    access,
    request: dict,
    open_part: Callable[[dict[str, str]], bool],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Request UI navigation to an exact saved build, preserving Part Builder's normal prompts."""
    row = _read(database_path, "resolve_part", access, request, expected_identity)
    opened = open_part(dict(row))
    return {
        "opened": bool(opened),
        "cancelled": not bool(opened),
        "part_number": row["part_number"],
        "revision": row["revision"],
        "customer": row["customer"],
    }


def _resolve_part(database_path, access, request, *, expected_identity):
    if not access.module_allowed("part_builder"):
        raise PermissionError("Your Open ERP permissions do not allow Part Builder access.")
    if not isinstance(request, dict) or set(request) != {"build_ref", "part_number", "revision", "customer"}:
        raise ValueError("The request must contain build_ref, part_number, revision and customer.")
    build_ref = request["build_ref"]
    if not isinstance(build_ref, str) or not build_ref.strip() or len(build_ref) > 200:
        raise ValueError("build_ref must identify a saved Part Builder build.")
    for key in ("part_number", "revision", "customer"):
        if not isinstance(request[key], str) or len(request[key]) > 200:
            raise ValueError(f"{key} must be text of at most 200 characters.")

    with _read_only_connection(database_path, expected_identity) as connection:
        row = connection.execute(
            "SELECT id, customer, part_number, revision FROM part_builds WHERE id = ?",
            (build_ref,),
        ).fetchone()
    if row is None:
        raise ValueError("The requested saved part build no longer exists.")
    if any(request[key] != row[key] for key in ("part_number", "revision", "customer")):
        raise ValueError("The requested part details do not match the saved build.")
    return {
        "part_build_id": row["id"],
        "customer": row["customer"],
        "part_number": row["part_number"],
        "revision": row["revision"],
    }


def open_erp_module(
    access,
    request: dict,
    open_module: Callable[[str], bool],
    modules: dict[str, str],
) -> dict[str, Any]:
    """Request UI navigation to a module the host offers, as if it were picked in the sidebar."""
    if not isinstance(request, dict) or set(request) != {"module"} or not isinstance(request["module"], str):
        raise ValueError("The request must contain only module.")
    wanted = request["module"].strip().casefold()
    module_id = next(
        (candidate for candidate, label in modules.items() if wanted in (candidate.casefold(), label.casefold())),
        None,
    )
    if module_id is None:
        raise ValueError(f"module must be one of: {', '.join(sorted(modules))}.")
    label = modules[module_id]
    if not access.module_allowed(module_id):
        raise PermissionError(f"Your Open ERP permissions do not allow {label} access.")
    opened = bool(open_module(module_id))
    return {"module": module_id, "label": label, "opened": opened}


_STEP_CHANGE_FIELDS = {"description", "op_type", "total_minutes", "work_center"}


def propose_part_step_edit(
    database_path: Path | RemoteAgentReads,
    access,
    request: dict,
    edit_step: Callable[[dict], bool],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Ask Part Builder to show a build-step edit for review; Open ERP itself never saves it here."""
    row = _read(database_path, "resolve_step", access, request, expected_identity)
    staged = edit_step(dict(row))
    return {
        "staged": bool(staged),
        "cancelled": not bool(staged),
        "saved": False,
        "part_number": row["part_number"],
        "revision": row["revision"],
        "customer": row["customer"],
        "position": row["position"],
        "next_step": (
            "The edit is on screen in Part Builder but not saved; click Save there to keep it."
            if staged else "The reviewer cancelled; nothing was changed."
        ),
    }


def _resolve_step(database_path, access, request, *, expected_identity):
    if not access.module_allowed("part_builder"):
        raise PermissionError("Your Open ERP permissions do not allow Part Builder access.")
    required = {"build_ref", "part_number", "revision", "customer", "position", "current", "changes"}
    if not isinstance(request, dict) or set(request) != required:
        raise ValueError(f"The request must contain {', '.join(sorted(required))}.")
    for key in ("build_ref", "part_number", "revision", "customer"):
        if not isinstance(request[key], str) or len(request[key]) > 200:
            raise ValueError(f"{key} must be text of at most 200 characters.")
    position = request["position"]
    if not isinstance(position, int) or isinstance(position, bool) or position < 1:
        raise ValueError("position must be a build-step number starting at 1.")
    current = request["current"]
    if (not isinstance(current, dict) or set(current) != {"op_type", "description"}
            or not all(isinstance(value, str) for value in current.values())):
        raise ValueError("current must contain the step's op_type and description as read.")
    changes = request["changes"]
    if not isinstance(changes, dict) or not changes or set(changes) - _STEP_CHANGE_FIELDS:
        raise ValueError(f"changes must contain one or more of: {', '.join(sorted(_STEP_CHANGE_FIELDS))}.")
    for key in ("description", "op_type", "work_center"):
        if key in changes and (not isinstance(changes[key], str) or len(changes[key]) > 200):
            raise ValueError(f"changes.{key} must be text of at most 200 characters.")
    if "total_minutes" in changes:
        minutes = changes["total_minutes"]
        if (not isinstance(minutes, (int, float)) or isinstance(minutes, bool)
                or not math.isfinite(minutes) or minutes < 0):
            raise ValueError("changes.total_minutes must be a non-negative number.")
        changes = {**changes, "total_minutes": float(minutes)}
    if "description" in changes:
        changes = {**changes, "description": changes["description"].strip()}

    with _read_only_connection(database_path, expected_identity) as connection:
        row = connection.execute(
            "SELECT id, customer, part_number, revision FROM part_builds WHERE id = ?",
            (request["build_ref"],),
        ).fetchone()
        build = PartBuildStore.load(row["id"], connection=connection, prepare=False) if row else None
    if row is None or build is None:
        raise ValueError("The requested saved part build no longer exists.")
    if any(request[key] != row[key] for key in ("part_number", "revision", "customer")):
        raise ValueError("The requested part details do not match the saved build.")
    if position > len(build.operation_lines):
        raise ValueError(f"The saved build has no step {position}.")
    line = build.operation_lines[position - 1]
    if (line.op_type, line.description) != (current["op_type"], current["description"]):
        raise ValueError(f"Step {position} changed since it was read; read the steps again.")
    if all(getattr(line, key) == value for key, value in changes.items()):
        raise ValueError(f"The proposed values are already on step {position}.")

    return {
        "part_build_id": row["id"],
        "customer": row["customer"],
        "part_number": row["part_number"],
        "revision": row["revision"],
        "position": position,
        "current": dict(current),
        "changes": dict(changes),
    }


MAX_PLAN_LINES = 50
_PLAN_LINE_KEYS = {"po_number", "part_number", "revision"}
_PLAN_LINE_OPTIONAL = {"release_number", "line_number"}


def _plan_line_label(line: dict) -> str:
    release = f" release {line['release_number']}" if line.get("release_number") else ""
    number = f" line {line['line_number']}" if line.get("line_number") else ""
    return f"PO {line['po_number']}{release}{number} {line['part_number']} rev {line['revision']}"


def _resolve_plan_lines(database_path, access, request, *, expected_identity):
    if not access.module_allowed("material_planner"):
        raise PermissionError("Your Open ERP permissions do not allow Material Planner access.")
    if not isinstance(request, dict) or "lines" not in request or set(request) - {"lines", "material", "notes"}:
        raise ValueError("The request must contain lines, and may contain material and notes.")
    for key, limit in (("material", 100), ("notes", 500)):
        if key in request and (not isinstance(request[key], str) or len(request[key]) > limit):
            raise ValueError(f"{key} must be text of at most {limit} characters.")
    lines = request["lines"]
    if not isinstance(lines, list) or not 1 <= len(lines) <= MAX_PLAN_LINES:
        raise ValueError(f"lines must list 1 to {MAX_PLAN_LINES} PO lines.")
    for line in lines:
        if not isinstance(line, dict) or not _PLAN_LINE_KEYS <= set(line) <= _PLAN_LINE_KEYS | _PLAN_LINE_OPTIONAL:
            raise ValueError("Each line must contain po_number, part_number and revision, and may contain "
                             "release_number and line_number.")
        for key in _PLAN_LINE_KEYS:
            if not isinstance(line[key], str) or len(line[key]) > 200:
                raise ValueError(f"{key} must be text of at most 200 characters.")
        if not line["po_number"].strip() or not line["part_number"].strip():
            raise ValueError("po_number and part_number must not be blank.")
        for key in _PLAN_LINE_OPTIONAL:
            value = line.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                raise ValueError(f"{key} must be a whole number starting at 1.")

    with _read_only_connection(database_path, expected_identity) as connection:
        rows = _order_lines(connection)

    resolved = []
    problems: list[str] = []
    for line in lines:
        candidates = [
            row for row in rows
            if _normalized(row["po_number"]) == _normalized(line["po_number"])
            and _normalized(row["part_number"]) == _normalized(line["part_number"])
            and _normalized(row["revision"]) == _normalized(line["revision"])
            and line.get("release_number") in (None, row["release_number"])
            and line.get("line_number") in (None, row["line_number"])
        ]
        open_rows = [row for row in candidates if not row["closed"]]
        label = _plan_line_label(line)
        if len(open_rows) == 1:
            resolved.append(open_rows[0])
        elif open_rows:
            choices = "; ".join(
                f"release {row['release_number']} line {row['line_number']} qty {row['quantity']}"
                if row["order_type"] == "Release" else f"line {row['line_number']} qty {row['quantity']}"
                for row in open_rows
            )
            problems.append(f"{label} matches more than one open line ({choices}); "
                            "add release_number or line_number.")
        elif candidates:
            problems.append(f"{label} is closed.")
        else:
            problems.append(f"{label} is not an open customer order line (blanket balances are not planned here).")
    if problems:
        raise ValueError("Nothing was saved. " + " ".join(problems))

    fields = ("order_id", "po_number", "order_type", "release_number", "line_number", "part_number", "revision")
    return {row["line_id"]: {key: row[key] for key in fields} for row in resolved}


def add_material_plan_lines(
    database_path: Path | RemoteAgentReads,
    access,
    request: dict,
    add_lines: Callable[[dict], dict],
    *,
    expected_identity: tuple[int, int] | None = None,
    today: Callable[[], date] = date.today,
) -> dict[str, Any]:
    """Add open customer PO lines to this week's saved material plan through Material Planner."""
    unique = _read(database_path, "resolve_plan_lines", access, request, expected_identity)
    result = add_lines({
        "week_of": today(),
        "line_refs": [(row["order_id"], line_id) for line_id, row in unique.items()],
        "material": request.get("material", ""),
        "notes": request.get("notes", ""),
    })

    def described(row) -> dict[str, Any]:
        return {
            "po_number": row["po_number"],
            "order_type": row["order_type"],
            "release_number": row["release_number"] or None,
            "line_number": row["line_number"],
            "part_number": row["part_number"],
            "revision": row["revision"],
        }

    added = []
    for plan_line in result.get("added", []):
        row = unique[plan_line.source_line_id]
        added.append({
            **described(row),
            "quantity": plan_line.quantity,
            "max_cut_in": plan_line.max_cut_in,
            "bar_length_in": plan_line.bar_length_in,
            "material": plan_line.material,
            "problems": [*plan_line.problems(), *([plan_line.note] if plan_line.note else [])],
        })
    skipped = [
        {**described(unique[item["line_id"]]), "reason": item["reason"]}
        for item in result.get("skipped", []) if item["line_id"] in unique
    ]
    saved = bool(result.get("saved"))
    return {
        "saved": saved,
        "plan_name": result.get("plan_name", ""),
        "created": bool(result.get("created")),
        "shown_in_material_planner": bool(result.get("shown")),
        "added": added,
        "skipped": skipped,
        "next_step": (
            "Saved. Assign materials and check lengths in Material Planner before ordering stock."
            if saved else "Nothing new was added, so the plan was not changed."
        ),
    }


def _company_name_matches(company, name: str) -> bool:
    return name in _normalized(company["name"]) or name in _normalized(company["customer_code"])


def _company_identities(companies, name: str, kind: str | None, include_inactive: bool) -> dict:
    eligible = [
        company for company in companies
        if (include_inactive or not company["inactive"])
        and (not kind or company["is_customer" if kind == "customer" else "is_supplier"])
    ]
    matches = []
    for company in eligible:
        company_name = _normalized(company["name"])
        code = _normalized(company["customer_code"])
        words = re.findall(r"[^\W_]+", company_name)
        initials = "".join(word[0] for word in words) if len(words) > 1 else ""
        if name == company_name:
            match = "name"
        elif name == code:
            match = "code"
        elif _company_name_matches(company, name):
            match = "partial"
        elif name == initials:
            match = "initials"
        else:
            continue
        matches.append((company, match))

    if not matches and len(name) >= 5:
        for company in eligible:
            company_name = _normalized(company["name"])
            if len(company_name) >= 5 and SequenceMatcher(None, name, company_name).ratio() >= 0.9:
                matches.append((company, "similar"))

    exact = [company for company, match in matches if match in ("name", "code")]
    resolved = None
    if len(exact) == 1 and _normalized(exact[0]["name"]):
        same_name = [company for company in eligible if _normalized(company["name"]) == _normalized(exact[0]["name"])]
        if len(same_name) == 1:
            resolved = exact[0]
        else:
            matched_ids = {company["id"] for company, _match in matches}
            matches.extend((company, "same_name") for company in same_name if company["id"] not in matched_ids)

    matches.sort(key=lambda item: (
        item[1] not in ("name", "code"), _normalized(item[0]["name"]), _normalized(item[0]["customer_code"])
    ))
    status = "resolved" if resolved is not None else "ambiguous" if matches else "not_found"
    return {
        "scope": "Contact Registry company names and codes only, including inactive companies when requested",
        "companies": [
            {
                "company": company["name"],
                "contact_code": company["customer_code"],
                "inactive": bool(company["inactive"]),
                "match": match,
            }
            for company, match in matches[:MAX_CONTACT_COMPANIES]
        ],
        "total": len(matches),
        "truncated": len(matches) > MAX_CONTACT_COMPANIES,
        "resolution": {
            "status": status,
            "customer": resolved["name"] if resolved is not None else None,
        },
    }


def query_contacts(
    database_path: DatabaseTarget,
    access,
    request: dict,
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict:
    """Find Contact Registry companies and their people, with only the details needed to address an email."""
    if not access.module_allowed("customer_registry"):
        raise PermissionError("Your Open ERP permissions do not allow Contact Registry access.")
    if not isinstance(request, dict) or set(request) - {"name", "kind", "include_inactive", "identities_only"}:
        raise ValueError("The request may contain only name, kind, include_inactive and identities_only.")
    name = _text_filter(request, "name")
    if not name:
        raise ValueError("name is required: part of a company, contact code or person's name.")
    kind = request.get("kind")
    if kind not in (None, "customer", "supplier"):
        raise ValueError("kind must be customer or supplier when provided.")
    include_inactive = request.get("include_inactive", False)
    if not isinstance(include_inactive, bool):
        raise ValueError("include_inactive must be a boolean.")
    identities_only = request.get("identities_only", False)
    if not isinstance(identities_only, bool):
        raise ValueError("identities_only must be a boolean.")

    with _read_only_connection(database_path, expected_identity) as connection:
        fields = (
            "id, name, customer_code, is_customer, is_supplier, inactive"
            if identities_only else
            "id, name, customer_code, phone, email, is_customer, is_supplier, inactive"
        )
        companies = connection.execute(f"SELECT {fields} FROM customers ORDER BY lower(name), id").fetchall()
        if identities_only:
            return {"api_version": API_VERSION, "request": request,
                    **_company_identities(companies, name, kind, include_inactive)}
        people: dict[str, list] = {}
        for row in connection.execute(
            "SELECT customer_id, name, title, role, phone, email, is_primary, invoice_attn, inactive "
            "FROM customer_contacts ORDER BY customer_id, position, id"
        ):
            people.setdefault(row["customer_id"], []).append(row)

    matches = []
    for company in companies:
        if (company["inactive"] and not include_inactive) or (
            kind and not company["is_customer" if kind == "customer" else "is_supplier"]
        ):
            continue
        contacts = [person for person in people.get(company["id"], []) if include_inactive or not person["inactive"]]
        if not (_company_name_matches(company, name) or any(name in _normalized(person["name"]) for person in contacts)):
            continue
        matches.append({
            "company": company["name"],
            "contact_code": company["customer_code"],
            "is_customer": bool(company["is_customer"]),
            "is_supplier": bool(company["is_supplier"]),
            "inactive": bool(company["inactive"]),
            "email": company["email"],
            "phone": company["phone"],
            "contacts": [
                {
                    "name": person["name"],
                    "title": person["title"],
                    "role": person["role"],
                    "email": person["email"],
                    "phone": person["phone"],
                    "is_primary": bool(person["is_primary"]),
                    "invoice_attention": bool(person["invoice_attn"]),
                    "inactive": bool(person["inactive"]),
                }
                for person in contacts
            ],
        })
    return {
        "api_version": API_VERSION,
        "request": request,
        "scope": "Contact Registry names, emails and phone numbers; addresses and terms are omitted",
        "companies": matches[:MAX_CONTACT_COMPANIES],
        "total": len(matches),
        "truncated": len(matches) > MAX_CONTACT_COMPANIES,
    }


_DOCUMENT_KINDS = {
    "quote": ("quote_builder", "Quote Builder", "quotes", "quote_number"),
    "invoice": ("invoicing", "Invoice Builder", "invoices", "invoice_number"),
}


def _saved_document_row(database_path: DatabaseTarget, access, request: dict, expected_identity):
    """The newest saved quote or invoice with this number (and customer, when given)."""
    kind = request["kind"]
    module_id, label, table, column = _DOCUMENT_KINDS[kind]
    if not access.module_allowed(module_id):
        raise PermissionError(f"Your Open ERP permissions do not allow {label} access.")
    number = _text_filter(request, "number")
    if not number and "record_ref" not in request:
        raise ValueError("number is required.")
    customer = _text_filter(request, "customer")

    with _read_only_connection(database_path, expected_identity) as connection:
        rows = [
            row for row in connection.execute(
                f"SELECT id, customer, {column} AS number, updated_at FROM {table}"
            )
            if _normalized(row["number"]) == number and (not customer or _normalized(row["customer"]) == customer)
            and ("record_ref" not in request or row["id"] == request["record_ref"])
        ]
    if not rows:
        raise ValueError(f"No saved {kind} is numbered {request['number']!r}"
                         + (f" for {request['customer']!r}" if customer else "")
                         + (" with that record reference." if "record_ref" in request else "."))
    customers = sorted({row["customer"] for row in rows}, key=str.casefold)
    if len({_normalized(name) for name in customers}) > 1:
        raise ValueError(f"{kind.capitalize()} {request['number']!r} is saved for more than one customer "
                         f"({', '.join(customers)}); include customer.")
    # Saved records with the same number share one generated file name and are revisions of one
    # document, so the newest stands for them all.
    return max(rows, key=lambda row: row["updated_at"] or "")


def _resolve_document(database_path, access, request, *, expected_identity):
    if not isinstance(request, dict) or set(request) - {"kind", "number", "customer"} or not {"kind", "number"} <= set(request):
        raise ValueError("The request must contain kind and number, and may contain customer.")
    kind = request["kind"]
    if kind not in _DOCUMENT_KINDS:
        raise ValueError("kind must be quote or invoice.")
    newest = _saved_document_row(database_path, access, request, expected_identity)
    return {key: newest[key] for key in ("id", "number", "customer")}


def show_saved_document(
    database_path: Path | RemoteAgentReads,
    access,
    request: dict,
    show_document: Callable[[dict], dict],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict:
    """Show the PDF that Quote Builder or Invoice Builder generated for one saved record in File Explorer."""
    newest = _read(database_path, "resolve_document", access, request, expected_identity)
    kind = request["kind"]
    label = _DOCUMENT_KINDS[kind][1]
    shown = show_document({"kind": kind, "record_id": newest["id"]})
    found = bool(shown.get("found"))
    return {
        "kind": kind,
        "number": newest["number"],
        "customer": newest["customer"],
        "found": found,
        "shown_in_file_explorer": found,
        "file_name": shown.get("file_name", ""),
        "path": shown.get("path", "") if found else "",
        "other_copies": int(shown.get("other_copies", 0)),
        "next_step": (
            "File Explorer now has the PDF selected; drag it into the email draft to attach it."
            if found else
            f"No generated PDF was found in the customer's {'QUOTES' if kind == 'quote' else 'INVOICES'} folder. "
            f"Open the {kind} in {label} and generate it first."
        ),
    }


_RECORD_KINDS = {
    "po": ("po_builder", "PO Builder", {"release_number", "record_ref"}),
    "quote": ("quote_builder", "Quote Builder", {"record_ref"}),
    "invoice": ("invoicing", "Invoice Builder", {"record_ref"}),
    "job": ("job_traveler", "Job Builder", {"release_number", "line_number", "part_number", "revision"}),
}


def _order_choice(row) -> str:
    kind = f"release {row['release_number']}" if row["order_type"] == "Release" else row["order_type"]
    return f"{kind} for {row['customer']}"


def _resolve_record(database_path, access, request, *, expected_identity, connection=None):
    if not isinstance(request, dict) or request.get("kind") not in _RECORD_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(_RECORD_KINDS)}.")
    kind = request["kind"]
    module_id, label, optional = _RECORD_KINDS[kind]
    if "number" not in request or set(request) - {"kind", "number", "customer"} - optional:
        raise ValueError(f"A {kind} request must contain number, and may contain "
                         f"{', '.join(['customer', *sorted(optional)])}.")
    for key in ("part_number", "revision"):
        if key in request and (not isinstance(request[key], str) or len(request[key]) > 200):
            raise ValueError(f"{key} must be text of at most 200 characters.")
    if "record_ref" in request and (
        not isinstance(request["record_ref"], str) or not request["record_ref"].strip()
        or len(request["record_ref"]) > 200
    ):
        raise ValueError("record_ref must be a non-empty record reference of at most 200 characters.")
    for key in ("release_number", "line_number"):
        value = request.get(key)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
            raise ValueError(f"{key} must be a whole number starting at 1.")
    if not access.module_allowed(module_id):
        raise PermissionError(f"Your Open ERP permissions do not allow {label} access.")

    if kind in _DOCUMENT_KINDS:
        row = _saved_document_row(database_path, access, request, expected_identity)
        action = {"kind": kind, "record_id": row["id"]}
        result = {"number": row["number"], "customer": row["customer"]}
    else:
        number = _text_filter(request, "number")
        if not number and "record_ref" not in request:
            raise ValueError("number is required.")
        customer = _text_filter(request, "customer")
        with (nullcontext(connection) if connection is not None
              else _read_only_connection(database_path, expected_identity)) as connection:
            rows = [
                row for row in (_order_lines(connection) if kind == "job" else _orders(connection))
                if _normalized(row["po_number"]) == number
                and (not customer or _normalized(row["customer"]) == customer)
                and ("record_ref" not in request or row["order_id"] == request["record_ref"])
                and all(_normalized(row[key]) == _normalized(request[key])
                        for key in ("part_number", "revision") if key in request)
                and all(row[key] == request[key] for key in ("release_number", "line_number")
                        if request.get(key) is not None)
            ]
        wanted = f"PO {request['number']!r}" + (f" for {request['customer']!r}" if customer else "")
        if not rows:
            raise ValueError(f"No saved {wanted} matches"
                             + (" (blanket balances have no Job Builder lines)." if kind == "job" else "."))
        if kind == "po" and len(rows) > 1 and request.get("release_number") is None and "record_ref" not in request:
            # A plain PO number means the PO itself rather than one of its releases.
            rows = [row for row in rows if row["order_type"] != "Release"] or rows
        if len(rows) > 1:
            choices = "; ".join(
                _order_choice(row) + (f" line {row['line_number']} {row['part_number']} rev {row['revision']}"
                                      if kind == "job" else "")
                for row in rows[:10]
            )
            raise ValueError(f"{wanted} matches more than one {'line' if kind == 'job' else 'order'} ({choices}); "
                             f"include {'customer, release_number or line_number' if kind == 'job' else 'customer or release_number'}.")
        row = rows[0]
        action = {
            "kind": kind, "record_id": row["order_id"], **({"line_id": row["line_id"]} if kind == "job" else {}),
        }
        result = {
            "number": row["po_number"],
            "customer": row["customer"],
            "order_type": row["order_type"],
            "release_number": row["release_number"] or None,
        }
        if kind == "job":
            result.update(line_number=row["line_number"], part_number=row["part_number"], revision=row["revision"])
    return {"action": action, "result": result}


_MCMASTER_CATALOG_NOTE = re.compile(
    r"(?:MMC|McMaster-Carr)[ \t]+([A-Z0-9][A-Z0-9._/-]{0,63})", re.IGNORECASE | re.ASCII,
)


def _material_purchase_steps(steps: list[dict], material_types: set[str]) -> list[dict]:
    operations = []
    for index, step in enumerate(steps):
        if _normalized(step["op_type"]) not in material_types:
            continue
        operation = {field: step[field] for field in ("position", "op_type", "description")}
        sources = [step]
        if index + 1 < len(steps) and steps[index + 1]["kind"] == "note":
            sources.append(steps[index + 1])
        references = {}
        for source in sources:
            prefix = source["description"].partition(">>")[0].strip()
            match = _MCMASTER_CATALOG_NOTE.fullmatch(prefix)
            if match and any(char.isdigit() for char in match[1]):
                references.setdefault(match[1].casefold(), {
                    "supplier": "MMC", "supplier_part": match[1], "source_position": source["position"],
                })
        if references:
            operation["supplier_references"] = list(references.values())
        operations.append(operation)
    return operations


def query_order_materials(
    database_path: DatabaseTarget, access, request: dict, *, expected_identity=None,
) -> dict:
    """List saved PO lines and their top-level Part Builder material evidence."""
    from part_builder.operation_rates import PURCHASE_COMPONENT_OP_TYPE, PURCHASE_STOCK_OP_TYPE

    if not access.module_allowed("po_builder") or not access.module_allowed("part_builder"):
        raise PermissionError("Reading PO materials requires PO Builder and Part Builder access.")
    if not isinstance(request, dict) or set(request) - {"number", "customer", "release_number", "offset"}:
        raise ValueError("Provide number and optionally customer, release_number and offset.")
    offset = request.get("offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 2_147_483_647:
        raise ValueError("offset must be a nonnegative whole number within the supported range.")
    material_types = {
        _normalized(PURCHASE_COMPONENT_OP_TYPE), _normalized(PURCHASE_STOCK_OP_TYPE), "purchase material",
    }
    with _read_only_connection(database_path, expected_identity) as connection:
        resolved = _resolve_record(database_path, access, {
            "kind": "po", **{key: value for key, value in request.items() if key != "offset"},
        }, expected_identity=expected_identity, connection=connection)
        order = resolved["result"]
        order_id = resolved["action"]["record_id"]
        total = connection.execute(
            "SELECT COUNT(*) AS total FROM purchase_order_line_items WHERE purchase_order_id = ?", (order_id,),
        ).fetchone()["total"]
        lines = connection.execute("""
            SELECT position + 1 AS line_number, part_number, revision, quantity, part_build_id
            FROM purchase_order_line_items WHERE purchase_order_id = ?
            ORDER BY position, id LIMIT ? OFFSET ?
        """, (order_id, MAX_RECORDS, offset)).fetchall()
        results = []
        builds = {}
        build_summaries = None
        for line in lines:
            identity = tuple(_normalized(value) for value in (order["customer"], line["part_number"], line["revision"]))
            key = (line["part_build_id"], identity)
            if key not in builds:
                status = "missing_build"
                build = None
                if line["part_build_id"]:
                    build = PartBuildStore.load(line["part_build_id"], connection=connection, prepare=False)
                    if build is None or tuple(map(_normalized, (build.customer, build.part_number, build.revision))) != identity:
                        build, status = None, "linked_build_mismatch"
                else:
                    if build_summaries is None:
                        build_summaries = {}
                        for row in connection.execute("SELECT id, customer, part_number, revision, status FROM part_builds"):
                            saved_key = tuple(_normalized(row[field]) for field in ("customer", "part_number", "revision"))
                            build_summaries.setdefault(saved_key, []).append(row)
                    candidates = build_summaries.get(identity, [])
                    candidates = [row for row in candidates if row["status"] == "Active"] or candidates
                    if len(candidates) == 1:
                        build = PartBuildStore.load(candidates[0]["id"], connection=connection, prepare=False)
                    elif candidates:
                        status = "ambiguous_build"
                stock, operations = [], []
                if build is not None:
                    routing = _safe_part_build(build)
                    stock = routing["stock"]
                    operations = _material_purchase_steps(routing["steps"], material_types)
                    status = "recorded" if stock or operations else "no_material_recorded"
                builds[key] = {
                    "material_status": status, "stock": stock, "material_operations": operations,
                    "build_ref": build.entity_id if build is not None else None,
                    "build_status": build.status if build is not None else None,
                }
            results.append({
                **{field: line[field] for field in ("line_number", "part_number", "revision", "quantity")},
                **builds[key],
            })
    return {
        "api_version": API_VERSION, **order, "lines": results, "total": total, "offset": offset,
        "truncated": offset + len(results) < total,
        "scope": "Saved PO lines, including closed lines, with current top-level Part Builder stock and "
                 "purchase material steps. Not verified consumption, an expanded bill of materials, or a "
                 "combined list across blanket releases. Structured prices and costs are omitted.",
    }


def open_saved_record(
    database_path: Path | RemoteAgentReads,
    access,
    request: dict,
    open_record: Callable[[dict], bool],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Show a saved record in its builder, keeping its prompt before discarding unsaved work."""
    resolved = _read(database_path, "resolve_record", access, request, expected_identity)
    kind = request["kind"]
    label = _RECORD_KINDS[kind][1]
    opened = bool(open_record(resolved["action"]))
    return {
        "kind": kind,
        "module": label,
        **resolved["result"],
        "opened": opened,
        "next_step": (
            f"{label} is showing it." if opened else
            f"{label} did not open it: the person kept their unsaved work, or Open ERP showed an error. "
            "Ask them to check the Open ERP window."
        ),
    }


_FOLDER_KINDS = {
    "part": ("part_build", "Part Builder"),
    "po": ("purchase_order", "PO Builder"),
    "job": ("job", "Job Builder"),
    "customer": ("customer", "Contact Registry"),
}
MAX_DOCUMENT_PATH = 400


def _resolve_job_folder(database_path, access, request, expected_identity) -> tuple[str, dict]:
    """The saved job on one PO line, or the job ``job_ref`` names when its PO matches."""
    if "job_ref" not in request:
        line = _resolve_record(database_path, access, {**request, "kind": "job"}, expected_identity=expected_identity)
        with _read_only_connection(database_path, expected_identity) as connection:
            jobs = connection.execute(
                "SELECT id, status, due_date, quantity FROM jobs "
                "WHERE purchase_order_line_item_id = ? AND parent_job_id = '' ORDER BY created_at, id",
                (line["action"]["line_id"],),
            ).fetchall()
        wanted = f"PO {request['number']!r} line {line['result']['line_number']}"
        if not jobs:
            raise ValueError(f"{wanted} has no saved job yet; create it in Job Builder first.")
        if len(jobs) > 1:
            choices = "; ".join(
                f"job_ref {job['id']} ({job['status']}, quantity {job['quantity']}, due {job['due_date']})"
                for job in jobs[:10]
            )
            raise ValueError(f"{wanted} has {len(jobs)} saved jobs ({choices}); include job_ref.")
        return jobs[0]["id"], line["result"]

    allowed = {"number", "customer", "part_number", "revision", "job_ref"}
    if "number" not in request or set(request) - allowed:
        raise ValueError(f"With job_ref, a job request must contain number and may contain "
                         f"{', '.join(sorted(allowed - {'number', 'job_ref'}))}.")
    job_ref = request["job_ref"]
    if not isinstance(job_ref, str) or not job_ref.strip() or len(job_ref) > 200:
        raise ValueError("job_ref must be a non-empty job reference of at most 200 characters.")
    if not access.module_allowed("job_traveler"):
        raise PermissionError("Your Open ERP permissions do not allow Job Builder access.")
    with _read_only_connection(database_path, expected_identity) as connection:
        row = connection.execute("""
            SELECT j.id, j.customer, j.part_number, j.revision, po.order_type, po.release_number,
                   CASE WHEN po.order_type = 'Release'
                        THEN COALESCE(NULLIF(parent.po_number, ''), j.po_number)
                        ELSE j.po_number END AS po_number
            FROM jobs j LEFT JOIN purchase_orders po ON po.id = j.purchase_order_id
            LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id
            WHERE j.id = ?
        """, (job_ref,)).fetchone()
    if row is None or any(
        _normalized(row[column]) != _text_filter(request, key)
        for key, column in (("number", "po_number"), ("customer", "customer"),
                            ("part_number", "part_number"), ("revision", "revision"))
        if key in request
    ):
        raise ValueError(f"No saved job with that job_ref is on PO {request['number']!r}"
                         + (" with those details." if set(request) - {"number", "job_ref"} else "."))
    return row["id"], {
        "number": row["po_number"], "customer": row["customer"], "order_type": row["order_type"],
        "release_number": row["release_number"] or None, "part_number": row["part_number"],
        "revision": row["revision"],
    }


def _resolve_customer_folder(database_path, access, request, expected_identity) -> tuple[str, dict]:
    if set(request) != {"customer"}:
        raise ValueError("A customer request must contain only customer: a Contact Registry name or contact code.")
    if not access.module_allowed("customer_registry"):
        raise PermissionError("Your Open ERP permissions do not allow Contact Registry access.")
    name = _text_filter(request, "customer")
    if not name:
        raise ValueError("customer is required.")
    with _read_only_connection(database_path, expected_identity) as connection:
        companies = connection.execute(
            "SELECT id, name, customer_code, is_customer, is_supplier, inactive FROM customers ORDER BY lower(name), id"
        ).fetchall()
    identities = _company_identities(companies, name, None, include_inactive=True)
    resolved = identities["resolution"]["customer"]
    if resolved is None:
        choices = ", ".join(f"{company['company']} ({company['contact_code']})" for company in identities["companies"])
        raise ValueError(f"No single Contact Registry company is named {request['customer']!r}"
                         + (f"; matches: {choices}." if choices else ".")
                         + " Use the exact company name or contact code.")
    company = next(row for row in companies if _normalized(row["name"]) == _normalized(resolved))
    return company["id"], {"customer": company["name"], "contact_code": company["customer_code"]}


def _resolve_document_folder(database_path, access, request, *, expected_identity):
    """The saved part build, PO, job or contact whose document folder a request names."""
    if not isinstance(request, dict) or request.get("kind") not in _FOLDER_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(_FOLDER_KINDS)}.")
    kind = request["kind"]
    identity = {key: value for key, value in request.items() if key != "kind"}
    if kind == "part":
        part = _resolve_part(database_path, access, identity, expected_identity=expected_identity)
        record_id, result = part["part_build_id"], {
            key: part[key] for key in ("customer", "part_number", "revision")
        }
    elif kind == "po":
        order = _resolve_record(database_path, access, {**identity, "kind": "po"}, expected_identity=expected_identity)
        record_id, result = order["action"]["record_id"], order["result"]
    elif kind == "job":
        record_id, result = _resolve_job_folder(database_path, access, identity, expected_identity)
    else:
        record_id, result = _resolve_customer_folder(database_path, access, identity, expected_identity)
    return {"action": {"record_type": _FOLDER_KINDS[kind][0], "record_id": record_id}, "result": result}


def _document_folder_request(request: dict, key: str, required: bool) -> tuple[dict, str]:
    if not isinstance(request, dict):
        raise ValueError("The request body must be an object.")
    value = request.get(key, "")
    if not isinstance(value, str) or len(value) > MAX_DOCUMENT_PATH or (required and not value.strip()):
        raise ValueError(f"{key} must be a path inside the record's folder, as listed, "
                         f"of at most {MAX_DOCUMENT_PATH} characters.")
    return {name: item for name, item in request.items() if name != key}, value


def list_record_documents(
    database_path: Path | RemoteAgentReads,
    access,
    request: dict,
    list_documents: Callable[[dict], dict],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """List the files in a saved part, PO, job or contact's document folder; never creates the folder."""
    identity, subfolder = _document_folder_request(request, "subfolder", required=False)
    resolved = _read(database_path, "resolve_document_folder", access, identity, expected_identity)
    label = _FOLDER_KINDS[request["kind"]][1]
    listing = list_documents({**resolved["action"], "subfolder": subfolder.strip()})
    found = bool(listing.get("found"))
    truncated = bool(listing.get("truncated"))
    if not found:
        next_step = (f"This record has no document folder yet. {label} creates it the first time someone "
                     "opens the record's Documents window.")
    elif truncated:
        next_step = "Not every file is listed; ask again with subfolder set to one of the folders shown."
    else:
        next_step = "To open a file marked openable, ask to open it by its path."
    return {
        "kind": request["kind"],
        **resolved["result"],
        "folder_found": found,
        "folder": listing.get("folder", "") if found else "",
        "subfolder": subfolder.strip(),
        "files": list(listing.get("files", [])) if found else [],
        "other_record_folders": list(listing.get("other_record_folders", [])) if found else [],
        "truncated": truncated,
        "next_step": next_step,
    }


def open_record_document(
    database_path: Path | RemoteAgentReads,
    access,
    request: dict,
    open_document: Callable[[dict], dict],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Open one listed file from a saved record's document folder with the computer's default program."""
    identity, path = _document_folder_request(request, "path", required=True)
    resolved = _read(database_path, "resolve_document_folder", access, identity, expected_identity)
    opened = open_document({**resolved["action"], "path": path})
    return {
        "kind": request["kind"],
        **resolved["result"],
        "opened": True,
        "file_name": opened["file_name"],
        "path": opened["path"],
        "next_step": "The file is open in its default program on this computer.",
    }


MAX_ORDERED_TOGETHER = 50


def query_ordered_together(
    database_path: DatabaseTarget,
    access,
    request: dict,
    *,
    expected_identity: tuple[int, int] | None = None,
    today: Callable[[], date] = date.today,
) -> dict[str, Any]:
    """Groups of one customer's parts that recur together on customer POs, as Crystal Ball keys them."""
    if not access.module_allowed("crystal_ball"):
        raise PermissionError("Your Open ERP permissions do not allow Crystal Ball access.")
    allowed = {"years", "min_orders", "together", "pairs_only", "customer", "part_number", "limit"}
    if not isinstance(request, dict) or set(request) - allowed:
        raise ValueError(f"The request may contain only {', '.join(sorted(allowed))}.")
    numbers = {}
    for key, default, low, high in (("years", 3, 1, 10), ("min_orders", 3, 2, 20), ("limit", 20, 1, MAX_ORDERED_TOGETHER)):
        value = request.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise ValueError(f"{key} must be a whole number from {low} to {high}.")
        numbers[key] = value
    together = request.get("together", "po")
    if together not in ("po", "due_date"):
        raise ValueError("together must be po or due_date.")
    pairs_only = request.get("pairs_only", False)
    if not isinstance(pairs_only, bool):
        raise ValueError("pairs_only must be true or false.")
    customer = _text_filter(request, "customer")
    part_number = _text_filter(request, "part_number")

    current = today()
    try:
        start = current.replace(year=current.year - numbers["years"])
    except ValueError:  # 29 February
        start = current.replace(year=current.year - numbers["years"], day=28)
    with _read_only_connection(database_path, expected_identity) as connection:
        rows = [
            row for row in _order_lines(connection)
            if (row["due_date"] or "") >= start.isoformat() and (not customer or _normalized(row["customer"]) == customer)
        ]
    lines = [
        OrderedLine(
            order_ref=row["order_id"] if together == "po" else row["due_date"],
            customer=row["customer"],
            part_number=row["part_number"],
            revision=row["revision"],
            due_date=row["due_date"],
            order_label=(order_display_number(row["po_number"], row["order_type"], row["release_number"] or 0)
                         if together == "po" else f"due {row['due_date']}"),
        )
        for row in rows
    ]
    groups = ordered_together(lines, min_orders=numbers["min_orders"], pairs_only=pairs_only)
    if part_number:
        groups = [group for group in groups if any(_normalized(part) == part_number for part, _rev in group.parts)]
    shown = groups[:numbers["limit"]]
    return {
        "definition": (
            f"Parts on the same customer {'PO or release' if together == 'po' else 'due date'} at least "
            f"{numbers['min_orders']} times, for lines due on or after {start.isoformat()} "
            "(open orders included; blanket balances and yearly history without orders are not counted)."
        ),
        "due_from": start.isoformat(),
        "groups": [
            {
                "customer": group.customer,
                "parts": [{"part_number": part, "revision": revision} for part, revision in group.parts],
                "times": group.times,
                "last_due_date": group.last_due_date,
                "orders": group.order_labels[:5],
            }
            for group in shown
        ],
        "total": len(groups),
        "truncated": len(groups) > len(shown),
    }


MAX_CRYSTAL_BALL_PARTS = 100


def show_crystal_ball_parts(
    access,
    request: dict,
    show_parts: Callable[[dict], dict],
) -> dict[str, Any]:
    """Limit Crystal Ball's Projections to the listed customer parts, as Master Schedule's "Show in Crystal Ball" does."""
    if not access.module_allowed("crystal_ball"):
        raise PermissionError("Your Open ERP permissions do not allow Crystal Ball access.")
    if not isinstance(request, dict) or not {"parts", "label"} >= set(request) or "parts" not in request:
        raise ValueError("The request must contain parts, and may contain label.")
    label = request.get("label", "assistant")
    if not isinstance(label, str) or not label.strip() or len(label) > 120:
        raise ValueError("label must be text of 1 to 120 characters.")
    parts = request["parts"]
    if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_CRYSTAL_BALL_PARTS:
        raise ValueError(f"parts must list 1 to {MAX_CRYSTAL_BALL_PARTS} parts.")
    triples = []
    for part in parts:
        if not isinstance(part, dict) or set(part) != {"customer", "part_number", "revision"}:
            raise ValueError("Each part must contain exactly customer, part_number and revision.")
        for key in ("customer", "part_number", "revision"):
            if not isinstance(part[key], str) or len(part[key]) > 200:
                raise ValueError(f"{key} must be text of at most 200 characters.")
        if not part["customer"].strip() or not part["part_number"].strip():
            raise ValueError("customer and part_number must not be blank.")
        triples.append([part["customer"], part["part_number"], part["revision"]])
    requested = len({(_normalized(c), _normalized(p), _normalized(r)) for c, p, r in triples})

    shown = show_parts({"parts": triples, "label": label.strip()})
    opened = bool(shown.get("opened"))
    found = int(shown.get("found", 0))
    return {
        "opened": opened,
        "requested": requested,
        "found": found,
        "next_step": (
            ("Crystal Ball's Projections tab is showing only these parts"
             + (f"; {requested - found} are not in Crystal Ball (its banner lists them)" if found < requested else "")
             + ". Clear Filter restores the previous view.")
            if opened else "Crystal Ball did not open; ask the person to check the Open ERP window."
        ),
    }


MAX_CRYSTAL_BALL_READ = 50
_CRYSTAL_BALL_YEARS = 5


def _crystal_ball_records(connection: Connection) -> dict[tuple[str, str, str], PartRecord]:
    """Crystal Ball's parts as ``CrystalBallStore.load_parts`` builds them, read-only and without prices."""
    tables = table_names(connection)
    parts: dict[tuple[str, str, str], PartRecord] = {}
    if "crystal_ball_parts" in tables:
        for row in connection.execute(
            "SELECT customer, part_number, revision, treatment, stock, stock_checked FROM crystal_ball_parts"
        ):
            part = PartRecord(row["customer"], row["part_number"], row["revision"], treatment=row["treatment"],
                              stock=row["stock"], stock_checked=row["stock_checked"])
            parts[part.key] = part
    if "crystal_ball_history" in tables and "crystal_ball_parts" in tables:
        for row in connection.execute("""
            SELECT p.customer, p.part_number, p.revision, h.year, h.quantity
            FROM crystal_ball_history h JOIN crystal_ball_parts p ON p.id = h.part_id
        """):
            key = part_key(row["customer"], row["part_number"], row["revision"])
            parts[key].history[row["year"]] = HistoryEntry(row["year"], row["quantity"])
    for row in connection.execute("""
        SELECT li.id, li.part_number, li.revision, li.quantity, li.due_date, po.po_number, po.customer,
               po.date_received, po.created_at, po.order_type, po.release_number,
               parent.po_number AS blanket_po_number
        FROM purchase_order_line_items li
        JOIN purchase_orders po ON po.id = li.purchase_order_id
        LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id
        WHERE po.order_type <> 'Blanket'
    """):
        key = part_key(row["customer"], row["part_number"], row["revision"])
        part = parts.get(key)
        if part is None:
            part = parts[key] = PartRecord(row["customer"].strip(), row["part_number"].strip(), row["revision"].strip())
        part.orders.append(OrderRecord(
            line_id=row["id"],
            po_number=row["po_number"],
            order_reference=order_display_number(
                row["blanket_po_number"] or row["po_number"], row["order_type"], row["release_number"],
            ),
            order_date=(row["date_received"] or row["created_at"] or "")[:10],
            quantity=int(row["quantity"]),
            due_date=row["due_date"] or "",
        ))
    return parts


def query_crystal_ball_parts(
    database_path: DatabaseTarget,
    access,
    request: dict,
    *,
    expected_identity: tuple[int, int] | None = None,
    today: Callable[[], date] = date.today,
) -> dict[str, Any]:
    """The numbers Crystal Ball's Projections row shows for each listed part: stock, yearly quantities,
    average, pace, delta and short, plus ordering cadence. Revenue and prices are left out."""
    if not access.module_allowed("crystal_ball"):
        raise PermissionError("Your Open ERP permissions do not allow Crystal Ball access.")
    if not isinstance(request, dict) or "parts" not in request or set(request) - {"parts", "year"}:
        raise ValueError("The request must contain parts, and may contain year.")
    current = today()
    year = request.get("year", current.year)
    if not isinstance(year, int) or isinstance(year, bool) or not 1900 <= year <= 2999:
        raise ValueError("year must be a four-digit year.")
    wanted = request["parts"]
    if not isinstance(wanted, list) or not 1 <= len(wanted) <= MAX_CRYSTAL_BALL_READ:
        raise ValueError(f"parts must list 1 to {MAX_CRYSTAL_BALL_READ} parts.")
    for item in wanted:
        if not isinstance(item, dict) or "part_number" not in item or set(item) - {"part_number", "revision", "customer"}:
            raise ValueError("Each part must contain part_number, and may contain revision and customer.")
        for key, value in item.items():
            if not isinstance(value, str) or len(value) > 200:
                raise ValueError(f"{key} must be text of at most 200 characters.")
        if not item["part_number"].strip():
            raise ValueError("part_number must not be blank.")

    with _read_only_connection(database_path, expected_identity) as connection:
        records = _crystal_ball_records(connection)

    matched: dict[tuple[str, str, str], PartRecord] = {}
    not_found = []
    for item in wanted:
        hits = [
            part for part in records.values()
            if _normalized(part.part_number) == _normalized(item["part_number"])
            and ("revision" not in item or _normalized(part.revision) == _normalized(item["revision"]))
            and ("customer" not in item or _normalized(part.customer) == _normalized(item["customer"]))
        ]
        if not hits:
            not_found.append(item)
        matched.update((part.key, part) for part in hits)

    shown = sorted(matched.values(), key=lambda part: part.key)[:MAX_CRYSTAL_BALL_READ]
    first_year = year - (_CRYSTAL_BALL_YEARS - 1)
    return {
        "year": year,
        "year_is_current": year == current.year,
        "meaning": (
            f"Matches Crystal Ball's Projections row for {year}. quantities are due quantities by year (stored "
            f"history plus PO lines due that year). average is the {AVERAGE_YEARS} full years before {year}; pace "
            f"projects {year} to a full year when it is the current year; delta is pace minus average; short is "
            "average minus this year's due quantity minus stock (never below 0). stock is a hand count taken on "
            "stock_checked; null means never counted."
        ),
        "parts": [
            {
                "customer": part.customer,
                "part_number": part.part_number,
                "revision": part.revision,
                "treatment": part.treatment,
                "stock": part.stock,
                "stock_checked": part.stock_checked,
                "quantities": {str(y): part.quantity(y) for y in range(first_year, year + 1)},
                "average": round(part.average(year)),
                "pace": round(part.pace(year, current)),
                "delta": round(part.delta(year, current)),
                "short": part.short(year),
                "last_order_date": part.last_order_date,
                "typical_order_quantity": part.typical_order_quantity,
                "typical_interval_days": part.typical_interval_days,
                "next_expected_date": part.next_expected_date,
            }
            for part in shown
        ],
        "not_found": not_found,
        "truncated": len(matched) > len(shown),
    }


def _orders(connection: Connection):
    """Customer POs with the number people use: a release goes by its blanket's number."""
    return connection.execute("""
        SELECT po.id AS order_id, po.customer, po.order_type, po.release_number,
               CASE WHEN po.order_type = 'Release'
                    THEN COALESCE(NULLIF(parent.po_number, ''), po.po_number)
                    ELSE po.po_number END AS po_number
        FROM purchase_orders po
        LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id
        ORDER BY po.updated_at DESC
    """).fetchall()


def _order_lines(connection: Connection):
    """Standard and release PO lines (not blanket balances), with whether each is closed."""
    return connection.execute("""
        SELECT li.id AS line_id, po.id AS order_id, po.customer, po.order_type, po.release_number,
               CASE WHEN po.order_type = 'Release'
                    THEN COALESCE(NULLIF(parent.po_number, ''), po.po_number)
                    ELSE po.po_number END AS po_number,
               li.position + 1 AS line_number, li.part_number, li.revision, li.quantity, li.due_date,
               closure.purchase_order_line_item_id IS NOT NULL AS closed
        FROM purchase_order_line_items li
        JOIN purchase_orders po ON po.id = li.purchase_order_id
        LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id
        LEFT JOIN master_schedule_line_notes note ON note.purchase_order_line_item_id = li.id
        LEFT JOIN purchase_order_line_closures closure ON closure.purchase_order_line_item_id = li.id
        WHERE po.order_type <> 'Blanket'
          AND NOT (po.order_type = 'Standard' AND COALESCE(note.manual_status, '') = 'BLANKET')
        ORDER BY po.release_number, li.position
    """).fetchall()


QUERY_ROUTES = {
    "/v1/jobs/query": "jobs",
    "/v1/blankets/query": "blankets",
    "/v1/orders/materials": "order_materials",
    "/v1/parts/operations": "operations",
    "/v1/contacts/query": "contacts",
    "/v1/parts/ordered-together": "ordered_together",
    "/v1/crystal-ball/parts": "crystal_ball_parts",
    "/v1/records/timestamps": "timestamps",
}
AGENT_READS = {
    "jobs": query_jobs,
    "blankets": query_blankets,
    "order_materials": query_order_materials,
    "operations": query_part_operations,
    "contacts": query_contacts,
    "ordered_together": query_ordered_together,
    "crystal_ball_parts": query_crystal_ball_parts,
    "timestamps": query_record_timestamps,
    "resolve_part": _resolve_part,
    "resolve_step": _resolve_step,
    "resolve_plan_lines": _resolve_plan_lines,
    "resolve_document": _resolve_document,
    "resolve_record": _resolve_record,
    "resolve_document_folder": _resolve_document_folder,
}


@contextmanager
def _read_only_connection(database_path: DatabaseTarget, expected_identity: tuple[int, int] | None):
    """One read-only transaction on the database the API was started for."""
    if isinstance(database_path, PostgreSQLTarget):
        with open_connection(database_path) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield connection
        return
    database_path = Path(database_path).resolve(strict=True)
    initial_stat = database_path.stat()
    initial_identity = (initial_stat.st_dev, initial_stat.st_ino)
    if expected_identity is not None and initial_identity != expected_identity:
        raise OSError("The selected database file changed after the Agent API started; restart the API.")
    uri = existing_database_uri(database_path, mode="ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        yield connection
    current_stat = database_path.stat()
    if (current_stat.st_dev, current_stat.st_ino) != initial_identity:
        raise OSError("The selected database file changed during the query; try again.")


class AgentApiServer:
    """A one-client, loopback-only server enabled explicitly by an Open ERP operator."""

    def __init__(
        self,
        database_path: Path | RemoteAgentReads,
        access,
        *,
        open_part: Callable[[dict[str, str]], bool] | None = None,
        edit_step: Callable[[dict], bool] | None = None,
        add_plan_lines: Callable[[dict], dict] | None = None,
        show_document: Callable[[dict], dict] | None = None,
        open_module: Callable[[str], bool] | None = None,
        modules: dict[str, str] | None = None,
        open_record: Callable[[dict], bool] | None = None,
        show_crystal_ball: Callable[[dict], dict] | None = None,
        list_documents: Callable[[dict], dict] | None = None,
        open_document: Callable[[dict], dict] | None = None,
        clock=time.monotonic,
    ):
        if not access.module_allowed("master_schedule"):
            raise PermissionError("Your Open ERP permissions do not allow Master Schedule access.")
        if isinstance(database_path, RemoteAgentReads):
            self.database_path = database_path
            self._database_identity = None
        else:
            self.database_path = Path(database_path).resolve(strict=True)
            if not self.database_path.is_file():
                raise ValueError("The selected Open ERP database is not a local file.")
            database_stat = self.database_path.stat()
            self._database_identity = (database_stat.st_dev, database_stat.st_ino)
        self.database_name = self.database_path.name
        self._open_part = open_part
        self._edit_step = edit_step
        self._add_plan_lines = add_plan_lines
        self._show_document = show_document
        if open_module is not None and not modules:
            raise ValueError("Opening modules requires the list of modules the assistant may open.")
        self._open_module = open_module
        self._modules = dict(modules or {})
        self._open_record = open_record
        self._show_crystal_ball = show_crystal_ball
        self._list_documents = list_documents
        self._open_document = open_document
        self.capabilities = [*CAPABILITIES]
        if open_part is not None:
            self.capabilities.append("parts.open")
        if edit_step is not None:
            self.capabilities.append("parts.edit_step")
        if add_plan_lines is not None:
            self.capabilities.append("material_plans.add_lines")
        if show_document is not None:
            self.capabilities.append("documents.show")
        if open_module is not None:
            self.capabilities.append("modules.open")
        if open_record is not None:
            self.capabilities.append("records.open")
        if show_crystal_ball is not None:
            self.capabilities.append("crystal_ball.show_parts")
        if list_documents is not None:
            self.capabilities.append("documents.list")
        if open_document is not None:
            self.capabilities.append("documents.open")
        self.pairing_code = secrets.token_urlsafe(16)
        self._clock = clock
        self._pairing_expires = clock() + PAIRING_TTL_SECONDS
        self._pairing_attempts = 0
        self._token: str | None = None
        self._last_request = 0.0
        self._lock = threading.Lock()
        self._stopped = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "OpenERPAgentAPI"
            sys_version = ""

            def log_message(self, format: str, *args) -> None:
                _logger.info("Agent API: " + format, *args)

            def _respond(self, status: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict:
                if self.headers.get("Origin"):
                    raise ValueError("Browser-originated requests are not supported.")
                if self.headers.get("Host") != f"127.0.0.1:{owner.port}":
                    raise ValueError("Requests must use the local Open ERP endpoint.")
                raw_length = self.headers.get("Content-Length", "")
                if not raw_length.isdigit() or int(raw_length) > MAX_BODY_BYTES:
                    raise ValueError("Request body is missing or too large.")
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Content-Type must be application/json.")
                raw = self.rfile.read(int(raw_length))
                try:
                    value = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                    raise ValueError(f"Invalid JSON request: {error}") from error
                if not isinstance(value, dict):
                    raise ValueError("The request body must be an object.")
                return value

            def do_POST(self) -> None:
                if self.client_address[0] != "127.0.0.1":
                    self._respond(403, {"error": {"code": "forbidden", "message": "Loopback clients only."}})
                    return
                self.connection.settimeout(UI_ACTION_TIMEOUT_SECONDS + 5)
                try:
                    payload = self._body()
                    if self.path == "/v1/pair":
                        response = owner._pair(payload)
                        self._respond(200, response)
                        return
                    if self.path == "/v1/disconnect":
                        if not owner._authorized(self.headers.get("Authorization", "")):
                            self._respond(401, {"error": {"code": "unauthorized", "message": "Pair again with Open ERP."}})
                            return
                        owner._disconnect()
                        self._respond(200, {"disconnected": True})
                        return
                    operation = QUERY_ROUTES.get(self.path)
                    is_open_part = self.path == "/v1/parts/open" and owner._open_part is not None
                    is_edit_step = self.path == "/v1/parts/edit-step" and owner._edit_step is not None
                    is_plan_lines = (self.path == "/v1/material-plans/add-lines"
                                     and owner._add_plan_lines is not None)
                    is_document = self.path == "/v1/documents/show" and owner._show_document is not None
                    is_module = self.path == "/v1/modules/open" and owner._open_module is not None
                    is_record = self.path == "/v1/records/open" and owner._open_record is not None
                    is_crystal_ball = (self.path == "/v1/crystal-ball/show-parts"
                                       and owner._show_crystal_ball is not None)
                    is_list_documents = self.path == "/v1/documents/list" and owner._list_documents is not None
                    is_open_document = self.path == "/v1/documents/open" and owner._open_document is not None
                    if operation is None and not (
                        is_open_part or is_edit_step or is_plan_lines or is_document or is_module or is_record
                        or is_crystal_ball or is_list_documents or is_open_document
                    ):
                        self._respond(404, {"error": {"code": "not_found", "message": "Unknown API route."}})
                        return
                    if not owner._authorized(self.headers.get("Authorization", "")):
                        self._respond(401, {"error": {"code": "unauthorized", "message": "Pair again with Open ERP."}})
                        return
                    if is_open_part:
                        response = open_part_build(
                            owner.database_path, access, payload, owner._open_part,
                            expected_identity=owner._database_identity,
                        )
                    elif is_edit_step:
                        response = propose_part_step_edit(
                            owner.database_path, access, payload, owner._edit_step,
                            expected_identity=owner._database_identity,
                        )
                    elif is_plan_lines:
                        response = add_material_plan_lines(
                            owner.database_path, access, payload, owner._add_plan_lines,
                            expected_identity=owner._database_identity,
                        )
                    elif is_document:
                        response = show_saved_document(
                            owner.database_path, access, payload, owner._show_document,
                            expected_identity=owner._database_identity,
                        )
                    elif is_module:
                        response = open_erp_module(access, payload, owner._open_module, owner._modules)
                    elif is_record:
                        response = open_saved_record(
                            owner.database_path, access, payload, owner._open_record,
                            expected_identity=owner._database_identity,
                        )
                    elif is_crystal_ball:
                        response = show_crystal_ball_parts(access, payload, owner._show_crystal_ball)
                    elif is_list_documents:
                        response = list_record_documents(
                            owner.database_path, access, payload, owner._list_documents,
                            expected_identity=owner._database_identity,
                        )
                    elif is_open_document:
                        response = open_record_document(
                            owner.database_path, access, payload, owner._open_document,
                            expected_identity=owner._database_identity,
                        )
                    else:
                        response = _read(owner.database_path, operation, access, payload, owner._database_identity)
                    self._respond(200, response)
                except PermissionError as error:
                    self._respond(403, {"error": {"code": "forbidden", "message": str(error)}})
                except ValueError as error:
                    self._respond(400, {"error": {"code": "invalid_request", "message": str(error)}})
                except TimeoutError as error:
                    self._respond(503, {"error": {"code": "ui_unavailable", "message": str(error)}})
                except (OSError, sqlite3.Error) as error:
                    self._respond(503, {"error": {"code": "database_unavailable", "message": str(error)}})
                except Exception:
                    _logger.exception("Unexpected Agent API request failure")
                    self._respond(500, {"error": {"code": "internal_error", "message": "The request failed."}})

            def do_GET(self) -> None:
                self._respond(405, {"error": {"code": "method_not_allowed", "message": "Use POST."}})

            def do_OPTIONS(self) -> None:
                self._respond(405, {"error": {"code": "method_not_allowed", "message": "Use POST."}})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self._httpd.timeout = 0.5
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="open-erp-agent-api", daemon=True)
        self._thread.start()

    @property
    def pairing_available(self) -> bool:
        """True while the one-time code can still pair a client."""
        with self._lock:
            return (
                bool(self.pairing_code) and self._token is None and not self._stopped
                and self._clock() <= self._pairing_expires
            )

    def _pair(self, payload: dict) -> dict:
        if set(payload) != {"code"} or not isinstance(payload["code"], str):
            raise ValueError("Pairing requires the displayed one-time code.")
        with self._lock:
            if self._stopped or self._token is not None or self._clock() > self._pairing_expires:
                raise PermissionError("Pairing is unavailable. Restart the Agent API in Open ERP.")
            self._pairing_attempts += 1
            matches = hmac.compare_digest(payload["code"], self.pairing_code)
            if not matches or self._pairing_attempts > 3:
                if self._pairing_attempts >= 3:
                    self.pairing_code = ""
                raise PermissionError("The pairing code is invalid or expired.")
            self.pairing_code = ""
            self._token = secrets.token_urlsafe(32)
            self._last_request = self._clock()
            return {
                "api_version": API_VERSION,
                "access_token": self._token,
                "database_name": self.database_name,
                "capabilities": list(self.capabilities),
                "session_idle_minutes": SESSION_IDLE_SECONDS // 60,
            }

    def _authorized(self, authorization: str) -> bool:
        with self._lock:
            if self._stopped or self._token is None:
                return False
            if self._clock() - self._last_request > SESSION_IDLE_SECONDS:
                self._token = None
                return False
            scheme, separator, token = authorization.partition(" ")
            if not separator or scheme.casefold() != "bearer" or not hmac.compare_digest(token, self._token):
                return False
            self._last_request = self._clock()
            return True

    def _disconnect(self) -> None:
        with self._lock:
            self._token = None

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._token = None
            self.pairing_code = ""
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
