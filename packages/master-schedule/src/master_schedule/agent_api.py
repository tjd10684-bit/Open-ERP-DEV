"""Opt-in local API for authorized Open ERP queries and a few user-approved UI actions."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import math
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable

from part_builder.persistence import PartBuildStore
from qms_common.database import existing_database_uri

from .persistence import ScheduleStore

API_VERSION = "1"
CAPABILITIES = ["jobs.query", "parts.operations", "contacts.query"]
MAX_BODY_BYTES = 16 * 1024
PAIRING_TTL_SECONDS = 10 * 60
SESSION_IDLE_SECONDS = 30 * 60
MAX_RECORDS = 100
MAX_PART_BUILDS = 10
MAX_CONTACT_COMPANIES = 20
UI_ACTION_TIMEOUT_SECONDS = 120
_STATUSES = ("NEW", "IN PROCESS", "COMPLETE", "DELIVERED")
_logger = logging.getLogger("open_erp")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not valid JSON.")


def _date_filter(value: Any, name: str) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 10:
        raise ValueError(f"{name} must be a YYYY-MM-DD date.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date.") from error
    if parsed.isoformat() != value:
        raise ValueError(f"{name} must be a YYYY-MM-DD date.")
    return parsed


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
    database_path: Path,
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
    database_path: Path,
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
    database_path: Path,
    access,
    request: dict,
    open_part: Callable[[dict[str, str]], bool],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Request UI navigation to an exact saved build, preserving Part Builder's normal prompts."""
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
    opened = open_part({
        "part_build_id": row["id"],
        "customer": row["customer"],
        "part_number": row["part_number"],
        "revision": row["revision"],
    })
    return {
        "opened": bool(opened),
        "cancelled": not bool(opened),
        "part_number": row["part_number"],
        "revision": row["revision"],
        "customer": row["customer"],
    }


_STEP_CHANGE_FIELDS = {"description", "op_type", "total_minutes", "work_center"}


def propose_part_step_edit(
    database_path: Path,
    access,
    request: dict,
    edit_step: Callable[[dict], bool],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Ask Part Builder to show a build-step edit for review; Open ERP itself never saves it here."""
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

    staged = edit_step({
        "part_build_id": row["id"],
        "customer": row["customer"],
        "part_number": row["part_number"],
        "revision": row["revision"],
        "position": position,
        "current": dict(current),
        "changes": dict(changes),
    })
    return {
        "staged": bool(staged),
        "cancelled": not bool(staged),
        "saved": False,
        "part_number": row["part_number"],
        "revision": row["revision"],
        "customer": row["customer"],
        "position": position,
        "next_step": (
            "The edit is on screen in Part Builder but not saved; click Save there to keep it."
            if staged else "The reviewer cancelled; nothing was changed."
        ),
    }


MAX_PLAN_LINES = 50
_PLAN_LINE_KEYS = {"po_number", "part_number", "revision"}
_PLAN_LINE_OPTIONAL = {"release_number", "line_number"}


def _plan_line_label(line: dict) -> str:
    release = f" release {line['release_number']}" if line.get("release_number") else ""
    number = f" line {line['line_number']}" if line.get("line_number") else ""
    return f"PO {line['po_number']}{release}{number} {line['part_number']} rev {line['revision']}"


def add_material_plan_lines(
    database_path: Path,
    access,
    request: dict,
    add_lines: Callable[[dict], dict],
    *,
    expected_identity: tuple[int, int] | None = None,
    today: Callable[[], date] = date.today,
) -> dict[str, Any]:
    """Add open customer PO lines to this week's saved material plan through Material Planner."""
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
        rows = connection.execute("""
            SELECT li.id AS line_id, po.id AS order_id, po.order_type, po.release_number,
                   CASE WHEN po.order_type = 'Release'
                        THEN COALESCE(NULLIF(parent.po_number, ''), po.po_number)
                        ELSE po.po_number END AS po_number,
                   li.position + 1 AS line_number, li.part_number, li.revision, li.quantity,
                   closure.purchase_order_line_item_id IS NOT NULL AS closed
            FROM purchase_order_line_items li
            JOIN purchase_orders po ON po.id = li.purchase_order_id
            LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id
            LEFT JOIN purchase_order_line_closures closure ON closure.purchase_order_line_item_id = li.id
            WHERE po.order_type <> 'Blanket'
        """).fetchall()

    resolved: list[tuple[dict, Any]] = []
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
            resolved.append((line, open_rows[0]))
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

    unique: dict[str, tuple[dict, Any]] = {}
    for line, row in resolved:
        unique.setdefault(row["line_id"], (line, row))
    result = add_lines({
        "week_of": today(),
        "line_refs": [(row["order_id"], line_id) for line_id, (_, row) in unique.items()],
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
        _, row = unique[plan_line.source_line_id]
        added.append({
            **described(row),
            "quantity": plan_line.quantity,
            "max_cut_in": plan_line.max_cut_in,
            "bar_length_in": plan_line.bar_length_in,
            "material": plan_line.material,
            "problems": [*plan_line.problems(), *([plan_line.note] if plan_line.note else [])],
        })
    skipped = [
        {**described(unique[item["line_id"]][1]), "reason": item["reason"]}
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


def query_contacts(
    database_path: Path,
    access,
    request: dict,
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict:
    """Find Contact Registry companies and their people, with only the details needed to address an email."""
    if not access.module_allowed("customer_registry"):
        raise PermissionError("Your Open ERP permissions do not allow Contact Registry access.")
    if not isinstance(request, dict) or set(request) - {"name", "kind", "include_inactive"}:
        raise ValueError("The request may contain only name, kind and include_inactive.")
    name = _text_filter(request, "name")
    if not name:
        raise ValueError("name is required: part of a company, contact code or person's name.")
    kind = request.get("kind")
    if kind not in (None, "customer", "supplier"):
        raise ValueError("kind must be customer or supplier when provided.")
    include_inactive = request.get("include_inactive", False)
    if not isinstance(include_inactive, bool):
        raise ValueError("include_inactive must be a boolean.")

    with _read_only_connection(database_path, expected_identity) as connection:
        companies = connection.execute(
            "SELECT id, name, customer_code, phone, email, is_customer, is_supplier, inactive "
            "FROM customers ORDER BY name COLLATE NOCASE, id"
        ).fetchall()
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
        if not (name in _normalized(company["name"]) or name in _normalized(company["customer_code"])
                or any(name in _normalized(person["name"]) for person in contacts)):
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


def show_saved_document(
    database_path: Path,
    access,
    request: dict,
    show_document: Callable[[dict], dict],
    *,
    expected_identity: tuple[int, int] | None = None,
) -> dict:
    """Show the PDF that Quote Builder or Invoice Builder generated for one saved record in File Explorer."""
    if not isinstance(request, dict) or set(request) - {"kind", "number", "customer"} or not {"kind", "number"} <= set(request):
        raise ValueError("The request must contain kind and number, and may contain customer.")
    kind = request["kind"]
    if kind not in ("quote", "invoice"):
        raise ValueError("kind must be quote or invoice.")
    module_id, label, table, column = (
        ("quote_builder", "Quote Builder", "quotes", "quote_number") if kind == "quote"
        else ("invoicing", "Invoice Builder", "invoices", "invoice_number")
    )
    if not access.module_allowed(module_id):
        raise PermissionError(f"Your Open ERP permissions do not allow {label} access.")
    number = _text_filter(request, "number")
    if not number:
        raise ValueError("number is required.")
    customer = _text_filter(request, "customer")

    with _read_only_connection(database_path, expected_identity) as connection:
        rows = [
            row for row in connection.execute(
                f"SELECT id, customer, {column} AS number, updated_at FROM {table}"
            )
            if _normalized(row["number"]) == number and (not customer or _normalized(row["customer"]) == customer)
        ]
    if not rows:
        raise ValueError(f"No saved {kind} is numbered {request['number']!r}"
                         + (f" for {request['customer']!r}." if customer else "."))
    customers = sorted({row["customer"] for row in rows}, key=str.casefold)
    if len({_normalized(name) for name in customers}) > 1:
        raise ValueError(f"{kind.capitalize()} {request['number']!r} is saved for more than one customer "
                         f"({', '.join(customers)}); include customer.")
    # Saved records with the same number share one generated file name, so any of them finds the PDF.
    newest = max(rows, key=lambda row: row["updated_at"] or "")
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


@contextmanager
def _read_only_connection(database_path: Path, expected_identity: tuple[int, int] | None):
    """One read-only transaction on the file the API was started for."""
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
        database_path: Path,
        access,
        *,
        open_part: Callable[[dict[str, str]], bool] | None = None,
        edit_step: Callable[[dict], bool] | None = None,
        add_plan_lines: Callable[[dict], dict] | None = None,
        show_document: Callable[[dict], dict] | None = None,
        clock=time.monotonic,
    ):
        if not access.module_allowed("master_schedule"):
            raise PermissionError("Your Open ERP permissions do not allow Master Schedule access.")
        self.database_path = Path(database_path).resolve(strict=True)
        if not self.database_path.is_file():
            raise ValueError("The selected Open ERP database is not a local file.")
        self.database_name = self.database_path.name
        database_stat = self.database_path.stat()
        self._database_identity = (database_stat.st_dev, database_stat.st_ino)
        self._open_part = open_part
        self._edit_step = edit_step
        self._add_plan_lines = add_plan_lines
        self._show_document = show_document
        self.capabilities = [*CAPABILITIES]
        if open_part is not None:
            self.capabilities.append("parts.open")
        if edit_step is not None:
            self.capabilities.append("parts.edit_step")
        if add_plan_lines is not None:
            self.capabilities.append("material_plans.add_lines")
        if show_document is not None:
            self.capabilities.append("documents.show")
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
                    handler = {
                        "/v1/jobs/query": query_jobs,
                        "/v1/parts/operations": query_part_operations,
                        "/v1/contacts/query": query_contacts,
                    }.get(self.path)
                    is_open_part = self.path == "/v1/parts/open" and owner._open_part is not None
                    is_edit_step = self.path == "/v1/parts/edit-step" and owner._edit_step is not None
                    is_plan_lines = (self.path == "/v1/material-plans/add-lines"
                                     and owner._add_plan_lines is not None)
                    is_document = self.path == "/v1/documents/show" and owner._show_document is not None
                    if handler is None and not (is_open_part or is_edit_step or is_plan_lines or is_document):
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
                    else:
                        response = handler(
                            owner.database_path, access, payload,
                            expected_identity=owner._database_identity,
                        )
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
