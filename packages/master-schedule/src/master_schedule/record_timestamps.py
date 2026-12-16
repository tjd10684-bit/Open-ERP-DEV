"""Permission-checked timestamp searches over saved, non-financial record identifiers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import sqlite3
from typing import Any

from qms_common.database import Connection, table_names


@dataclass(frozen=True)
class TimestampSource:
    module: str
    label: str
    tables: tuple[str, ...]
    query: str
    timestamps: tuple[str, ...] = ("updated_at", "created_at")
    filters: tuple[str, ...] = ()
    local_times: bool = False
    employee_scope: bool = False


# The regular stores open the current database and may run schema migrations. The
# API instead selects only these identifiers and timestamps on its pinned,
# read-only connection; it never exposes arbitrary tables or financial fields.
SOURCES = {
    "part": TimestampSource(
        "part_builder", "Part Builder", ("part_builds",),
        """SELECT id AS record_ref, customer, part_number, revision, created_at, updated_at
           FROM part_builds""",
        filters=("customer", "part_number", "revision"),
    ),
    "quote": TimestampSource(
        "quote_builder", "Quote Builder", ("quotes",),
        """SELECT id AS record_ref, quote_number AS number, customer, part_number, revision,
                  created_at, updated_at FROM quotes""",
        filters=("number", "customer", "part_number", "revision"),
    ),
    "invoice": TimestampSource(
        "invoicing", "Invoice Builder", ("invoices",),
        """SELECT id AS record_ref, invoice_number AS number, customer, created_at, updated_at
           FROM invoices""",
        filters=("number", "customer"),
    ),
    "po": TimestampSource(
        "po_builder", "PO Builder", ("purchase_orders",),
        """SELECT po.id AS record_ref, po.customer,
                  CASE WHEN po.order_type = 'Release'
                       THEN COALESCE(NULLIF(parent.po_number, ''), po.po_number)
                       ELSE po.po_number END AS number,
                  po.order_type, CASE WHEN po.order_type = 'Release' THEN po.release_number END AS release_number,
                  po.created_at, po.updated_at
           FROM purchase_orders po LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id""",
        filters=("number", "customer"),
    ),
    "job": TimestampSource(
        "job_traveler", "Job Builder", ("jobs", "purchase_orders", "purchase_order_line_items"),
        """SELECT j.id AS record_ref, j.customer, j.part_number, j.revision,
                  CASE WHEN po.order_type = 'Release'
                       THEN COALESCE(NULLIF(parent.po_number, ''), j.po_number)
                       ELSE j.po_number END AS number,
                  po.order_type, CASE WHEN po.order_type = 'Release' THEN po.release_number END AS release_number,
                  li.position + 1 AS line_number, CASE WHEN j.parent_job_id <> '' THEN 1 ELSE 0 END AS component,
                  j.created_at, j.updated_at
           FROM jobs j LEFT JOIN purchase_orders po ON po.id = j.purchase_order_id
           LEFT JOIN purchase_orders parent ON parent.id = po.blanket_order_id
           LEFT JOIN purchase_order_line_items li ON li.id = j.purchase_order_line_item_id""",
        filters=("number", "customer", "part_number", "revision"),
    ),
    "traveler": TimestampSource(
        "job_traveler", "Job Builder", ("job_travelers",),
        """SELECT id AS record_ref, po_number AS number, customer, part_number, revision,
                  created_at, updated_at FROM job_travelers""",
        filters=("number", "customer", "part_number", "revision"),
    ),
    "contact": TimestampSource(
        "customer_registry", "Contact Registry", ("customers",),
        """SELECT id AS record_ref, name, customer_code AS number, created_at, updated_at FROM customers""",
        filters=("name", "number"),
    ),
    "quote_follow_up": TimestampSource(
        "quote_builder", "Quote Builder", ("quote_follow_ups", "quotes"),
        """SELECT q.id AS record_ref, q.quote_number AS number, q.customer, q.part_number, q.revision,
                  f.updated_at FROM quote_follow_ups f JOIN quotes q ON q.id = f.quote_id""",
        timestamps=("updated_at",), filters=("number", "customer", "part_number", "revision"),
    ),
    "historical_quote": TimestampSource(
        "quote_builder", "Quote Builder", ("historical_quote_lines",),
        """SELECT id AS record_ref, quote_number AS number, customer, part_number, revision,
                  imported_at FROM historical_quote_lines""",
        timestamps=("imported_at",), filters=("number", "customer", "part_number", "revision"),
    ),
    "material_plan": TimestampSource(
        "material_planner", "Material Planner", ("material_plans",),
        "SELECT id AS record_ref, name, created_at, updated_at FROM material_plans",
        filters=("name",),
    ),
    "material_assignment": TimestampSource(
        "material_planner", "Material Planner", ("material_planner_part_materials",),
        """SELECT part_number || '\x1f' || revision AS record_ref, part_number, revision, updated_at
           FROM material_planner_part_materials""",
        timestamps=("updated_at",), filters=("part_number", "revision"),
    ),
    "material_certificate": TimestampSource(
        "material_certificates", "Material Certificates", ("material_certificates",),
        """SELECT id AS record_ref, cert_number AS number, supplier AS name, created_at, updated_at
           FROM material_certificates""",
        filters=("number", "name"),
    ),
    "tooling_item": TimestampSource(
        "tooling_library", "Tooling Library", ("tooling_items",),
        """SELECT id AS record_ref, manufacturer_part AS number, description AS name, created_at, updated_at
           FROM tooling_items""",
        filters=("number", "name"),
    ),
    "tooling_assembly": TimestampSource(
        "tooling_library", "Tooling Library", ("tooling_assemblies",),
        "SELECT id AS record_ref, name, machine, tool_number, created_at, updated_at FROM tooling_assemblies",
        filters=("name",),
    ),
    "metrology_tool": TimestampSource(
        "metrology_library", "Metrology Library", ("inspection_tools",),
        "SELECT id AS record_ref, asset_tag AS number, name, created_at, updated_at FROM inspection_tools",
        filters=("number", "name"),
    ),
    "calibration_event": TimestampSource(
        "metrology_library", "Metrology Library", ("calibration_events", "inspection_tools"),
        """SELECT c.id AS record_ref, t.asset_tag AS number, t.name, c.created_at
           FROM calibration_events c JOIN inspection_tools t ON t.id = c.tool_id""",
        timestamps=("created_at",), filters=("number", "name"),
    ),
    "crystal_ball_part": TimestampSource(
        "crystal_ball", "Crystal Ball", ("crystal_ball_parts",),
        """SELECT id AS record_ref, customer, part_number, revision, updated_at FROM crystal_ball_parts""",
        timestamps=("updated_at",), filters=("customer", "part_number", "revision"),
    ),
    "crystal_ball_history": TimestampSource(
        "crystal_ball", "Crystal Ball", ("crystal_ball_history", "crystal_ball_parts"),
        """SELECT h.id AS record_ref, p.customer, p.part_number, p.revision, h.year, h.updated_at
           FROM crystal_ball_history h JOIN crystal_ball_parts p ON p.id = h.part_id""",
        timestamps=("updated_at",), filters=("customer", "part_number", "revision"),
    ),
    "expense": TimestampSource(
        "expense_tracker", "Expense Tracker", ("expense_purchases", "expense_suppliers"),
        """SELECT p.id AS record_ref, p.reference AS number, s.name, p.created_at, p.updated_at
           FROM expense_purchases p JOIN expense_suppliers s ON s.id = p.supplier_id""",
        filters=("number", "name"),
    ),
    "finance_scenario": TimestampSource(
        "finance", "Finance", ("finance_scenarios",),
        "SELECT id AS record_ref, name, year, created_at, updated_at FROM finance_scenarios",
        filters=("name",),
    ),
    "finance_tax_mapping": TimestampSource(
        "finance", "Finance", ("finance_tax_mappings", "expense_categories"),
        """SELECT m.category_id AS record_ref, c.name, m.updated_at
           FROM finance_tax_mappings m LEFT JOIN expense_categories c ON c.id = m.category_id""",
        timestamps=("updated_at",), filters=("name",),
    ),
    "bank_import": TimestampSource(
        "finance", "Finance", ("finance_bank_imports", "finance_bank_accounts"),
        """SELECT i.id AS record_ref, a.name, i.imported_at
           FROM finance_bank_imports i JOIN finance_bank_accounts a ON a.id = i.account_id""",
        timestamps=("imported_at",), filters=("name",),
    ),
    "bank_event": TimestampSource(
        "finance", "Finance", ("finance_bank_events",),
        "SELECT id AS record_ref, action, recorded_at FROM finance_bank_events",
        timestamps=("recorded_at",),
    ),
    "board_card": TimestampSource(
        "master_schedule", "Master Schedule", ("shop_board_cards", "purchase_order_line_items", "purchase_orders"),
        """SELECT b.line_id AS record_ref, p.customer,
                  CASE WHEN p.order_type = 'Release'
                       THEN COALESCE(NULLIF(parent.po_number, ''), p.po_number) ELSE p.po_number END AS number,
                  l.part_number, l.revision,
                  l.position + 1 AS line_number, b.location, b.updated_at
           FROM shop_board_cards b LEFT JOIN purchase_order_line_items l ON l.id = b.line_id
           LEFT JOIN purchase_orders p ON p.id = l.purchase_order_id
           LEFT JOIN purchase_orders parent ON parent.id = p.blanket_order_id""",
        timestamps=("updated_at",), filters=("number", "customer", "part_number", "revision"),
    ),
    "board_event": TimestampSource(
        "master_schedule", "Master Schedule", ("shop_board_events", "purchase_order_line_items", "purchase_orders"),
        """SELECT e.id AS record_ref, p.customer,
                  CASE WHEN p.order_type = 'Release'
                       THEN COALESCE(NULLIF(parent.po_number, ''), p.po_number) ELSE p.po_number END AS number,
                  l.part_number, l.revision,
                  l.position + 1 AS line_number, e.action, e.happened_at
           FROM shop_board_events e LEFT JOIN purchase_order_line_items l ON l.id = e.line_id
           LEFT JOIN purchase_orders p ON p.id = l.purchase_order_id
           LEFT JOIN purchase_orders parent ON parent.id = p.blanket_order_id""",
        timestamps=("happened_at",), filters=("number", "customer", "part_number", "revision"),
    ),
    "schedule_note": TimestampSource(
        "master_schedule", "Master Schedule",
        ("master_schedule_line_notes", "purchase_order_line_items", "purchase_orders"),
        """SELECT n.purchase_order_line_item_id AS record_ref, p.customer,
                  CASE WHEN p.order_type = 'Release'
                       THEN COALESCE(NULLIF(parent.po_number, ''), p.po_number) ELSE p.po_number END AS number,
                  l.part_number, l.revision, l.position + 1 AS line_number, n.updated_at
           FROM master_schedule_line_notes n
           JOIN purchase_order_line_items l ON l.id = n.purchase_order_line_item_id
           JOIN purchase_orders p ON p.id = l.purchase_order_id
           LEFT JOIN purchase_orders parent ON parent.id = p.blanket_order_id""",
        timestamps=("updated_at",), filters=("number", "customer", "part_number", "revision"),
    ),
    "schedule_component_note": TimestampSource(
        "job_traveler", "Job Builder",
        ("master_schedule_line_notes", "jobs", "purchase_order_line_items", "purchase_orders"),
        """SELECT n.purchase_order_line_item_id AS record_ref, j.customer, j.part_number, j.revision,
                  CASE WHEN p.order_type = 'Release'
                       THEN COALESCE(NULLIF(parent.po_number, ''), j.po_number) ELSE j.po_number END AS number,
                  l.position + 1 AS line_number, n.updated_at
           FROM master_schedule_line_notes n JOIN jobs j ON j.id = n.purchase_order_line_item_id
           LEFT JOIN purchase_order_line_items l ON l.id = j.purchase_order_line_item_id
           LEFT JOIN purchase_orders p ON p.id = j.purchase_order_id
           LEFT JOIN purchase_orders parent ON parent.id = p.blanket_order_id
           WHERE j.parent_job_id <> ''""",
        timestamps=("updated_at",), filters=("number", "customer", "part_number", "revision"),
    ),
    "po_closure": TimestampSource(
        "po_builder", "PO Builder", ("purchase_order_line_closures", "purchase_order_line_items", "purchase_orders"),
        """SELECT c.purchase_order_line_item_id AS record_ref, p.customer,
                  CASE WHEN p.order_type = 'Release'
                       THEN COALESCE(NULLIF(parent.po_number, ''), p.po_number) ELSE p.po_number END AS number,
                  l.part_number, l.revision, l.position + 1 AS line_number, c.closed_at
           FROM purchase_order_line_closures c
           JOIN purchase_order_line_items l ON l.id = c.purchase_order_line_item_id
           JOIN purchase_orders p ON p.id = l.purchase_order_id
           LEFT JOIN purchase_orders parent ON parent.id = p.blanket_order_id""",
        timestamps=("closed_at",), filters=("number", "customer", "part_number", "revision"),
    ),
    "work_session": TimestampSource(
        "time_tracker", "Time Tracker", ("work_sessions", "employees"),
        """SELECT s.id AS record_ref, s.employee_id AS _employee_id, e.name AS employee,
                  s.start AS started_at, s.end AS ended_at
           FROM work_sessions s JOIN employees e ON e.id = s.employee_id""",
        timestamps=("started_at", "ended_at"), filters=("employee",), local_times=True, employee_scope=True,
    ),
}

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_FILTERS = frozenset({"number", "customer", "part_number", "revision", "name", "employee"})
_REQUEST_FIELDS = _FILTERS | {
    "kind", "timestamp", "date_from", "date_to", "last_days", "limit", "offset", "order",
}


def _read_timestamp(value: Any, local_times: bool) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        text = value.strip()
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if parsed.tzinfo is None:
            parsed = parsed.astimezone() if local_times else parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _microseconds(value: datetime) -> int:
    delta = value - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def date_filter(value: Any, name: str) -> date | None:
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


def _local_midnight(day: date) -> datetime:
    try:
        return datetime.combine(day, time.min).astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError) as error:
        raise ValueError("The date is outside the range supported by the local time zone.") from error


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be a whole number from {minimum} to {maximum}.")
    return value


def search_timestamps(
    connection: Connection, access, request: dict, *, now: datetime | None = None,
) -> dict:
    if not isinstance(request, dict) or set(request) - _REQUEST_FIELDS:
        raise ValueError("Unsupported timestamp search field.")
    kind = request.get("kind")
    if not isinstance(kind, str) or kind not in SOURCES:
        raise ValueError(f"kind must be one of: {', '.join(SOURCES)}.")
    source = SOURCES[kind]
    if not access.module_allowed(source.module):
        raise PermissionError(f"Your Open ERP permissions do not allow {source.label} access.")
    timestamp = request.get("timestamp", source.timestamps[0])
    if not isinstance(timestamp, str) or timestamp not in source.timestamps:
        raise ValueError(f"{kind} supports these timestamps: {', '.join(source.timestamps)}.")
    unsupported = (set(request) & _FILTERS) - set(source.filters)
    if unsupported:
        raise ValueError(f"{kind} does not support these filters: {', '.join(sorted(unsupported))}.")
    limit = _integer(request.get("limit", 20), "limit", 1, 100)
    offset = _integer(request.get("offset", 0), "offset", 0, 1_000_000)
    order = request.get("order", "newest")
    if order not in ("newest", "oldest"):
        raise ValueError("order must be newest or oldest.")

    date_from = date_filter(request.get("date_from"), "date_from")
    date_to = date_filter(request.get("date_to"), "date_to")
    if date_from and date_to and date_from > date_to:
        raise ValueError("date_from must not be later than date_to.")
    days = request.get("last_days")
    if days is not None:
        days = _integer(days, "last_days", 1, 3650)
        if date_from or date_to:
            raise ValueError("Use last_days or date_from/date_to, not both.")

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("The search clock must include a time zone.")
    now = now.astimezone(timezone.utc)
    lower = now - timedelta(days=days) if days is not None else _local_midnight(date_from) if date_from else None
    upper = (
        now if days is not None else
        _local_midnight(date_to + timedelta(days=1)) if date_to and date_to < date.max else None
    )
    upper_inclusive = days is not None

    present = table_names(connection)
    if any(table not in present for table in source.tables):
        raise ValueError(f"{source.label} timestamp data is not available in this database; "
                         f"open {source.label} normally and try again.")

    filters = {}
    for field in sorted(set(request) & _FILTERS):
        value = request[field]
        if not isinstance(value, str) or len(value) > 200 or (field != "revision" and not value.strip()):
            raise ValueError(f"{field} must be text of at most 200 characters"
                             + ("." if field == "revision" else " and not blank."))
        filters[field] = value.strip().casefold()
    scope = []
    scope_values = []
    if source.employee_scope and not access.allows("access_admin"):
        if not access.employee_id:
            raise PermissionError("Time Tracker searches require a signed-in employee.")
        scope.append("_employee_id = ?")
        scope_values.append(access.employee_id)

    def normalized(value: Any) -> str:
        return (value or "").strip().casefold()

    def instant(value: Any) -> int | None:
        parsed = _read_timestamp(value, source.local_times)
        return _microseconds(parsed) if parsed is not None else None

    source_sql = f"({source.query}) AS records"
    if isinstance(connection, sqlite3.Connection):
        connection.create_function("agent_normalized", 1, normalized)
        connection.create_function("agent_timestamp", 1, instant)
        clauses = [*scope, *(f"agent_normalized({field}) = ?" for field in filters)]
        values = [*scope_values, *filters.values()]
        rows, total, unusable = _sqlite_page(
            connection, source_sql, timestamp, clauses, values, lower, upper, upper_inclusive, order, limit, offset,
        )
    else:
        # PostgreSQL cannot register Python SQLite functions. Restrict employee scope in SQL
        # before applying the same case folding and tolerant timestamp parsing on the host.
        where = "WHERE " + " AND ".join(scope) if scope else ""
        unusable = {"missing": 0, "invalid": 0}
        matches = []
        for row in connection.execute(f"SELECT * FROM {source_sql} {where}", scope_values):
            if any(normalized(row[field]) != value for field, value in filters.items()):
                continue
            parsed = _read_timestamp(row[timestamp], source.local_times)
            if parsed is None:
                unusable["invalid" if normalized(row[timestamp]) else "missing"] += 1
                continue
            if lower and parsed < lower or upper and (parsed > upper or parsed == upper and not upper_inclusive):
                continue
            stamp = _microseconds(parsed)
            matches.append((stamp if order == "oldest" else -stamp, row["record_ref"], row))
        total = len(matches)
        matches.sort(key=lambda item: item[:2])
        rows = [row for _, _, row in matches[offset:offset + limit]]
    records = []
    for row in rows:
        record = dict(row)
        record.pop("_employee_id", None)
        parsed = _read_timestamp(record[timestamp], source.local_times)
        if parsed is None:
            raise RuntimeError("A timestamp became invalid during the read-only search.")
        record["timestamp_local"] = parsed.astimezone().isoformat()
        records.append(record)
    result = {
        "kind": kind,
        "module": source.label,
        "timestamp": timestamp,
        "as_of_utc": now.isoformat(),
        "from_inclusive_utc": lower.isoformat() if lower else None,
        "until_utc": upper.isoformat() if upper else None,
        "until_inclusive": upper_inclusive if upper else None,
        "order": order,
        "limit": limit,
        "offset": offset,
        "total": total,
        "truncated": offset + len(records) < total,
        "missing_timestamps": unusable["missing"],
        "invalid_timestamps": unusable["invalid"],
        "records": records,
    }
    if source.local_times:
        result["timezone_note"] = (
            "Time Tracker stores local times without UTC offsets; daylight-saving transitions or time-zone "
            "changes can make their converted instants ambiguous."
        )
    return result


def _sqlite_page(connection, source_sql, timestamp, clauses, values, lower, upper, upper_inclusive, order, limit, offset):
    scope = " AND ".join(clauses) if clauses else "1 = 1"
    unusable = connection.execute(
        f"""SELECT
                COUNT(*) FILTER (WHERE {timestamp} IS NULL OR trim({timestamp}) = '') AS missing,
                COUNT(*) FILTER (WHERE {timestamp} IS NOT NULL AND trim({timestamp}) <> ''
                                 AND agent_timestamp({timestamp}) IS NULL) AS invalid
            FROM {source_sql} WHERE {scope}""",
        values,
    ).fetchone()
    matches = [scope, f"agent_timestamp({timestamp}) IS NOT NULL"]
    query_values = list(values)
    if lower is not None:
        matches.append(f"agent_timestamp({timestamp}) >= ?")
        query_values.append(_microseconds(lower))
    if upper is not None:
        matches.append(f"agent_timestamp({timestamp}) {'<=' if upper_inclusive else '<'} ?")
        query_values.append(_microseconds(upper))
    where = " AND ".join(matches)
    total = connection.execute(f"SELECT COUNT(*) FROM {source_sql} WHERE {where}", query_values).fetchone()[0]
    rows = connection.execute(
        f"""SELECT * FROM {source_sql} WHERE {where}
            ORDER BY agent_timestamp({timestamp}) {'DESC' if order == 'newest' else 'ASC'}, record_ref ASC
            LIMIT ? OFFSET ?""",
        [*query_values, limit, offset],
    ).fetchall()
    return rows, total, unusable
