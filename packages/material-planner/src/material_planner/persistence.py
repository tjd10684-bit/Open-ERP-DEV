"""Saved material plans, remembered part materials and import from PO Builder."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from typing import NamedTuple

from material_certificates.persistence import ensure_schema as ensure_certificate_schema
from part_builder.part_model import ExpenseLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore, cancellation_states, ensure_schema as ensure_po_schema
from qms_common.customer_links import ensure_customer_link
from qms_common.database import (
    begin_write,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    table_columns,
)
from qms_common.database_adapter import PostgreSQLConnection

from .model import MaterialPlan, PlanLine, normalize_material

_LINE_FIELDS = (
    "part_number", "revision", "customer", "quantity", "max_cut_in", "bar_length_in", "material",
    "certificate_id", "source", "source_order_id", "source_line_id", "part_build_id", "note",
    "stock_description", "stock_note",
)
_SCHEMA_VERSION = 3
_STOCK_OPERATIONS = {"purchase stock", "purchase material"}


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_po_schema(connection)
    ensure_certificate_schema(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS material_plans (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- Lines are a planning snapshot: Part Builder and PO references are plain text, so later
        -- edits or deletions there never block or silently change a saved plan.
        CREATE TABLE IF NOT EXISTS material_plan_lines (
            id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL REFERENCES material_plans(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            customer TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            max_cut_in REAL NOT NULL DEFAULT 0 CHECK (max_cut_in >= 0),
            bar_length_in REAL NOT NULL DEFAULT 0 CHECK (bar_length_in >= 0),
            material TEXT NOT NULL DEFAULT '',
            certificate_id TEXT REFERENCES material_certificates(id) ON DELETE RESTRICT,
            source TEXT NOT NULL DEFAULT '',
            source_order_id TEXT NOT NULL DEFAULT '',
            source_line_id TEXT NOT NULL DEFAULT '',
            part_build_id TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            stock_description TEXT NOT NULL DEFAULT '',
            stock_note TEXT NOT NULL DEFAULT '',
            UNIQUE (plan_id, position)
        );
        CREATE INDEX IF NOT EXISTS material_plan_lines_parent_idx
            ON material_plan_lines (plan_id, position);

        -- Purchase bar length per material for one plan (e.g. a bulk supplier bar length).
        CREATE TABLE IF NOT EXISTS material_plan_bar_overrides (
            plan_id TEXT NOT NULL REFERENCES material_plans(id) ON DELETE CASCADE,
            material TEXT NOT NULL,
            bar_length_in REAL NOT NULL CHECK (bar_length_in > 0),
            PRIMARY KEY (plan_id, material)
        );
        """
    )
    if isinstance(connection, PostgreSQLConnection):
        connection.execute("""
            CREATE TABLE IF NOT EXISTS material_planner_part_materials (
                part_number TEXT NOT NULL,
                revision TEXT NOT NULL,
                material TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS material_planner_part_materials_identity_ci_idx
            ON material_planner_part_materials (LOWER(part_number), LOWER(revision))
        """)
    else:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS material_planner_part_materials (
                part_number TEXT NOT NULL COLLATE NOCASE,
                revision TEXT NOT NULL COLLATE NOCASE,
                material TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (part_number, revision)
            )
        """)
    # Version 2 added the Part Builder stock description and note to each line.
    columns = table_columns(connection, "material_plan_lines")
    for column in ("stock_description", "stock_note"):
        if column not in columns:
            connection.execute(f"ALTER TABLE material_plan_lines ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    ensure_customer_link(connection, "material_plan_lines")
    record_schema_version(connection, "material_planner", _SCHEMA_VERSION)


def _line(row: sqlite3.Row) -> PlanLine:
    values = {name: row[name] for name in _LINE_FIELDS}
    values["certificate_id"] = values["certificate_id"] or ""
    return PlanLine(entity_id=row["id"], **values)


class MaterialPlanStore:
    @staticmethod
    def list_summaries() -> list[dict[str, object]]:
        with open_connection() as connection:
            ensure_schema(connection)
            plans = connection.execute(
                "SELECT id, name, notes, updated_at FROM material_plans "
                "ORDER BY updated_at DESC, LOWER(name)"
            ).fetchall()
            summaries = []
            for plan in plans:
                lines = connection.execute(
                    "SELECT source, quantity FROM material_plan_lines WHERE plan_id=? ORDER BY position",
                    (plan["id"],),
                ).fetchall()
                sources = list(dict.fromkeys(line["source"] or "Manual" for line in lines))
                summaries.append({
                    **dict(plan), "sources": ", ".join(sources), "line_count": len(lines),
                    "quantity": sum(line["quantity"] for line in lines),
                })
        return summaries

    @staticmethod
    def load(entity_id: str) -> MaterialPlan:
        with open_connection() as connection:
            ensure_schema(connection)
            plan = connection.execute("SELECT * FROM material_plans WHERE id=?", (entity_id,)).fetchone()
            if plan is None:
                raise ValueError("The selected material plan is no longer saved.")
            lines = connection.execute(
                "SELECT * FROM material_plan_lines WHERE plan_id=? ORDER BY position", (entity_id,)
            ).fetchall()
            overrides = connection.execute(
                "SELECT material, bar_length_in FROM material_plan_bar_overrides WHERE plan_id=?", (entity_id,)
            ).fetchall()
        return MaterialPlan(
            entity_id=plan["id"], name=plan["name"], notes=plan["notes"], lines=[_line(row) for row in lines],
            bar_overrides={row["material"]: row["bar_length_in"] for row in overrides},
        )

    @staticmethod
    def save(plan: MaterialPlan) -> None:
        """Save the plan and remember each part's assigned material for the next plan."""
        if not plan.name.strip():
            raise ValueError("Enter a plan name before saving.")
        if len({line.entity_id for line in plan.lines}) != len(plan.lines):
            raise ValueError("The plan contains the same line twice.")
        now = datetime.now(timezone.utc).isoformat()
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            held = cancellation_states(connection)
            existing = {row["id"]: row["source_line_id"] for row in connection.execute(
                "SELECT id, source_line_id FROM material_plan_lines WHERE plan_id=?", (plan.entity_id,),
            )}
            if any(line.source_line_id in held and existing.get(line.entity_id) != line.source_line_id
                   for line in plan.lines):
                raise ValueError("A line on cancellation hold or already cancelled cannot be added to a material plan.")
            for certificate_id in {line.certificate_id for line in plan.lines if line.certificate_id}:
                if connection.execute(
                    "SELECT 1 FROM material_certificates WHERE id=?", (certificate_id,)
                ).fetchone() is None:
                    raise ValueError("A linked material certificate is no longer in the registry.")
            connection.execute(
                """
                INSERT INTO material_plans (id, name, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, notes=excluded.notes,
                    updated_at=excluded.updated_at
                """,
                (plan.entity_id, plan.name.strip(), plan.notes.strip(), now, now),
            )
            connection.execute("DELETE FROM material_plan_lines WHERE plan_id=?", (plan.entity_id,))
            connection.execute("DELETE FROM material_plan_bar_overrides WHERE plan_id=?", (plan.entity_id,))
            connection.executemany(
                "INSERT INTO material_plan_bar_overrides (plan_id, material, bar_length_in) VALUES (?, ?, ?)",
                [(plan.entity_id, material, length) for material, length in plan.used_bar_overrides().items()],
            )
            for position, line in enumerate(plan.lines):
                values = {name: getattr(line, name) for name in _LINE_FIELDS}
                values["material"] = " ".join(line.material.split())
                values["certificate_id"] = line.certificate_id or None
                connection.execute(
                    f"""
                    INSERT INTO material_plan_lines (id, plan_id, position, {", ".join(_LINE_FIELDS)})
                    VALUES (?, ?, ?, {", ".join("?" for _ in _LINE_FIELDS)})
                    """,
                    (line.entity_id, plan.entity_id, position, *values.values()),
                )
                if values["material"] and line.part_number.strip():
                    cursor = connection.execute(
                        "UPDATE material_planner_part_materials SET material=?, updated_at=? "
                        "WHERE LOWER(part_number)=LOWER(?) AND LOWER(revision)=LOWER(?)",
                        (values["material"], now, line.part_number.strip(), line.revision.strip()),
                    )
                    if cursor.rowcount == 0:
                        connection.execute(
                            "INSERT INTO material_planner_part_materials "
                            "(part_number, revision, material, updated_at) VALUES (?, ?, ?, ?)",
                            (line.part_number.strip(), line.revision.strip(), values["material"], now),
                        )

    @staticmethod
    def delete(entity_id: str) -> None:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute("DELETE FROM material_plans WHERE id=?", (entity_id,))

    @staticmethod
    def remembered_material(part_number: str, revision: str) -> str:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(
                "SELECT material FROM material_planner_part_materials "
                "WHERE LOWER(part_number)=LOWER(?) AND LOWER(revision)=LOWER(?)",
                (part_number.strip(), revision.strip()),
            ).fetchone()
        return row["material"] if row else ""

    @staticmethod
    def material_suggestions() -> list[str]:
        """Every material used before, newest spelling first, without case/space duplicates."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT material FROM material_planner_part_materials
                UNION ALL
                SELECT material FROM material_plan_lines WHERE material != ''
                """
            ).fetchall()
        materials: dict[str, str] = {}
        for row in rows:
            materials.setdefault(normalize_material(row["material"]), " ".join(row["material"].split()))
        return sorted(materials.values(), key=str.casefold)


def _bar_stock(expenses: list[ExpenseLine]) -> list[ExpenseLine]:
    return [
        expense for expense in expenses
        if expense.stock_kind == "bar"
        or (not expense.stock_kind and (expense.cut_length_in > 0 or expense.bar_length_ft > 0 or expense.bar_length_in > 0))
    ]


class PartStock(NamedTuple):
    """What Part Builder says about a part's bar stock."""

    max_cut_in: float = 0.0
    bar_length_in: float = 0.0
    part_build_id: str = ""
    note: str = ""
    stock_description: str = ""
    stock_note: str = ""


def _stock_text(build: PartBuild, stock: ExpenseLine | None = None) -> tuple[str, str]:
    """The stock operation's description and the note line right after it.

    The operation the bar stock entry is linked to wins (any op type, e.g. Purchase Component);
    otherwise the first Purchase Stock / Purchase Material operation.
    """
    steps = build.operation_lines
    linked = stock.linked_operation_id if stock is not None else None
    index = next((i for i, step in enumerate(steps) if linked and step.entity_id == linked), None)
    if index is None:
        index = next((i for i, step in enumerate(steps) if step.op_type.strip().casefold() in _STOCK_OPERATIONS),
                     None)
    if index is None:
        return "", ""
    following = steps[index + 1] if index + 1 < len(steps) else None
    note = following.description.strip() if following and following.step_kind == "note" else ""
    return steps[index].description.strip(), note


def part_builder_stock(
    customer: str, part_number: str, revision: str, part_build_id: str = "", *, part_build_store=PartBuildStore,
) -> PartStock:
    """Lengths from the part's bar stock entry plus its stock operation's description and note."""
    build = part_build_store.load(part_build_id) if part_build_id else None
    if build is None:
        build_id = part_build_store.find_id(customer, part_number, revision)
        build = part_build_store.load(build_id) if build_id else None
    if build is None:
        return PartStock(note="No Part Builder record - enter max cut and bar length")
    stock = _bar_stock(build.expense_lines)
    description, stock_note = _stock_text(build, stock[0] if stock else None)
    if not stock:
        return PartStock(
            part_build_id=build.entity_id, stock_description=description, stock_note=stock_note,
            note="No bar stock entry in Part Builder - enter max cut and bar length",
        )
    first = stock[0]
    note = f"Part Builder has {len(stock)} bar stock entries; used the first" if len(stock) > 1 else ""
    return PartStock(first.cut_length_in, first.bar_length_ft * 12 + first.bar_length_in, build.entity_id,
                     note, description, stock_note)


_PART_BUILDER_FIELDS = ("max_cut_in", "bar_length_in", "part_build_id", "stock_description", "stock_note", "note")


def refresh_from_part_builder(line: PlanLine, *, part_build_store=PartBuildStore) -> bool:
    """Bring a line's lengths and stock text up to date with Part Builder; True if anything changed.

    A length typed by hand is kept while Part Builder still has none for the part.
    """
    if not line.part_number.strip():
        return False
    before = tuple(getattr(line, name) for name in _PART_BUILDER_FIELDS)
    stock = part_builder_stock(
        line.customer, line.part_number, line.revision, line.part_build_id, part_build_store=part_build_store,
    )
    if stock.max_cut_in > 0:
        line.max_cut_in = stock.max_cut_in
    if stock.bar_length_in > 0:
        line.bar_length_in = stock.bar_length_in
    line.part_build_id = stock.part_build_id
    line.stock_description, line.stock_note = stock.stock_description, stock.stock_note
    lengths_missing = line.max_cut_in <= 0 or line.bar_length_in <= 0
    has_lengths = stock.max_cut_in > 0 and stock.bar_length_in > 0
    line.note = stock.note if stock.note and (has_lengths or lengths_missing) else ""
    return tuple(getattr(line, name) for name in _PART_BUILDER_FIELDS) != before


def lines_from_purchase_order(
    purchase_order_id: str, *, purchase_order_store=PurchaseOrderStore,
    part_build_store=PartBuildStore, plan_store=MaterialPlanStore,
) -> list[PlanLine]:
    """Open lines of a PO, with lengths from Part Builder and remembered materials."""
    order = purchase_order_store.load(purchase_order_id)
    if order is None:
        raise ValueError("The selected purchase order is no longer saved.")
    closed = purchase_order_store.closed_line_ids()
    held = {entry.line_id for entry in purchase_order_store.action_history(purchase_order_id)}
    number = order.display_number if order.order_type == "Release" else order.po_number
    source = f"{order.order_type} PO {number}".strip()
    lines = []
    for item in order.line_items:
        if item.entity_id in closed or item.entity_id in held:
            continue
        stock = part_builder_stock(
            order.customer, item.part_number, item.revision, item.part_build_id, part_build_store=part_build_store,
        )
        lines.append(PlanLine(
            part_number=item.part_number, revision=item.revision, customer=order.customer,
            quantity=item.quantity, max_cut_in=stock.max_cut_in, bar_length_in=stock.bar_length_in,
            material=plan_store.remembered_material(item.part_number, item.revision),
            source=source, source_order_id=order.entity_id, source_line_id=item.entity_id,
            part_build_id=stock.part_build_id, note=stock.note,
            stock_description=stock.stock_description, stock_note=stock.stock_note,
        ))
    return lines


def weekly_plan_name(day: date) -> str:
    """The standard weekly plan name, e.g. "2026-49 Material List" (ISO year and week)."""
    year, week, _ = day.isocalendar()
    return f"{year}-{week:02d} Material List"


def add_order_lines_to_plan(
    plan_name: str, line_refs: list[tuple[str, str]], *, material: str = "", notes: str = "",
) -> dict[str, object]:
    """Add chosen open PO lines to the saved plan with this name, creating it if needed, and save.

    ``line_refs`` are (purchase order id, line item id) pairs. Lines are built exactly like
    "Add from PO"; lines already planned, closed, or double counting a planned blanket are skipped.
    """
    plan_name = " ".join(plan_name.split())
    if not plan_name:
        raise ValueError("Enter a plan name.")
    with open_connection() as connection:
        ensure_schema(connection)
        ids = [row["id"] for row in connection.execute(
            "SELECT id FROM material_plans WHERE LOWER(name) = LOWER(?)", (plan_name,)
        ).fetchall()]
    if len(ids) > 1:
        raise ValueError(f"More than one saved plan is named {plan_name}; rename one in Material Planner first.")
    plan = MaterialPlanStore.load(ids[0]) if ids else MaterialPlan(name=plan_name)
    material = " ".join(material.split())
    planned_lines = {line.source_line_id for line in plan.lines if line.source_line_id}
    planned_orders = {line.source_order_id for line in plan.lines if line.source_order_id}
    added: list[PlanLine] = []
    skipped: list[dict[str, str]] = []
    order_lines: dict[str, dict[str, PlanLine]] = {}
    for order_id, line_id in line_refs:
        if line_id in planned_lines:
            skipped.append({"line_id": line_id, "reason": "already in this plan"})
            continue
        order = PurchaseOrderStore.load(order_id)
        if order is None:
            skipped.append({"line_id": line_id, "reason": "the purchase order is no longer saved"})
            continue
        if order.order_type == "Release" and order.blanket_order_id in planned_orders:
            skipped.append({
                "line_id": line_id,
                "reason": "its blanket PO is already in this plan; adding it would count its parts twice",
            })
            continue
        if order_id not in order_lines:
            order_lines[order_id] = {line.source_line_id: line for line in lines_from_purchase_order(order_id)}
        line = order_lines[order_id].get(line_id)
        if line is None:
            skipped.append({"line_id": line_id, "reason": "the line is closed or no longer on the order"})
            continue
        if material:
            line.material = material
        plan.lines.append(line)
        added.append(line)
        planned_lines.add(line_id)
    notes = " ".join(notes.split())
    if notes and notes not in plan.notes:
        plan.notes = f"{plan.notes.strip()} {notes}".strip()
    if added:
        MaterialPlanStore.save(plan)
    return {
        "plan_id": plan.entity_id,
        "plan_name": plan.name,
        "created": bool(added) and not ids,
        "saved": bool(added),
        "added": added,
        "skipped": skipped,
    }


def check_order_can_be_added(
    plan: MaterialPlan, summary: dict[str, str], *, purchase_order_store=PurchaseOrderStore,
) -> None:
    """Refuse a PO already in the plan, or a blanket and its own release (double counting)."""
    order_id = summary["id"]
    number = summary.get("display_number") or summary["po_number"]
    in_plan = {line.source_order_id for line in plan.lines if line.source_order_id}
    if order_id in in_plan:
        raise ValueError(f"PO {number} is already in this plan.")
    blanket_id = summary.get("blanket_order_id") or ""
    if summary.get("order_type") == "Release" and blanket_id in in_plan:
        raise ValueError(
            f"Release PO {number} draws from a blanket already in this plan; "
            "adding it would count its parts twice."
        )
    if summary.get("order_type") == "Blanket":
        releases = {
            row["id"] for row in purchase_order_store.list_summaries()
            if row.get("blanket_order_id") == order_id
        }
        if releases & in_plan:
            raise ValueError(
                f"This plan already has a release of blanket PO {number}; "
                "adding the blanket would count those parts twice."
            )
