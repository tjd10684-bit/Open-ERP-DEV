"""SQLite persistence for Part Builder, using the suite-selected Open ERP database."""

from __future__ import annotations

import sqlite3
import json
import getpass
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

from qms_common.customer_links import ensure_customer_link
from qms_common.database import (
    DatabaseError,
    StaleRecordError,
    begin_write,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    table_columns,
)

from .operation_rates import _ensure_operation_rates_schema, validate_work_center
from .part_model import ExpenseLine, OperationLine, PartBuild
from tooling_library.churn import ChurnProfile

SCHEMA_VERSION = 10


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS part_builds (
            id TEXT PRIMARY KEY,
            part_number TEXT NOT NULL,
            revision TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            customer TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            edit_version TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS part_builds_lookup_idx
            ON part_builds (part_number, revision, updated_at);

        CREATE TABLE IF NOT EXISTS part_build_steps (
            id TEXT PRIMARY KEY,
            part_build_id TEXT NOT NULL REFERENCES part_builds(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            op_type TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            total_minutes REAL NOT NULL DEFAULT 0,
            line_charge REAL NOT NULL DEFAULT 0,
            UNIQUE (part_build_id, position)
        );
        CREATE INDEX IF NOT EXISTS part_build_steps_parent_idx
            ON part_build_steps (part_build_id, position);

        CREATE TABLE IF NOT EXISTS part_build_expenses (
            id TEXT PRIMARY KEY,
            part_build_id TEXT NOT NULL REFERENCES part_builds(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            name TEXT NOT NULL,
            cost REAL NOT NULL DEFAULT 0,
            package_quantity REAL NOT NULL DEFAULT 0,
            assembly_quantity REAL NOT NULL DEFAULT 0,
            cost_per_package REAL NOT NULL DEFAULT 0,
            parts_per_container REAL NOT NULL DEFAULT 0,
            cost_per_container REAL NOT NULL DEFAULT 0,
            stock_kind TEXT NOT NULL DEFAULT '',
            bar_length_ft REAL NOT NULL DEFAULT 0,
            bar_length_in REAL NOT NULL DEFAULT 0,
            cut_length_in REAL NOT NULL DEFAULT 0,
            part_dimension_x REAL NOT NULL DEFAULT 0,
            part_dimension_y REAL NOT NULL DEFAULT 0,
            plate_dimension_x REAL NOT NULL DEFAULT 0,
            plate_dimension_y REAL NOT NULL DEFAULT 0,
            linked_operation_id TEXT,
            UNIQUE (part_build_id, position)
        );
        CREATE INDEX IF NOT EXISTS part_build_expenses_parent_idx
            ON part_build_expenses (part_build_id, position);

        """
    )
    _ensure_operation_rates_schema(connection)
    step_columns = table_columns(connection, "part_build_steps")
    if "work_center" not in step_columns:
        connection.execute("ALTER TABLE part_build_steps ADD COLUMN work_center TEXT NOT NULL DEFAULT ''")
    # Databases created before the Customer field was added are still compatible; add the
    # missing column before creating any index that depends on it.
    existing_columns = table_columns(connection, "part_builds")
    if "customer" not in existing_columns:
        connection.execute("ALTER TABLE part_builds ADD COLUMN customer TEXT NOT NULL DEFAULT ''")
    if "tooling_churn_json" not in existing_columns:
        connection.execute("ALTER TABLE part_builds ADD COLUMN tooling_churn_json TEXT NOT NULL DEFAULT '[]'")
    if "edit_version" not in existing_columns:
        connection.execute("ALTER TABLE part_builds ADD COLUMN edit_version TEXT NOT NULL DEFAULT ''")
    for name, definition in (
        ("assembly_pricing_policy", "TEXT NOT NULL DEFAULT 'component_quantities'"),
        ("status", "TEXT NOT NULL DEFAULT 'Active' CHECK (status IN ('Active', 'Obsolete'))"),
        ("status_changed_at", "TEXT NOT NULL DEFAULT ''"),
        ("status_changed_by", "TEXT NOT NULL DEFAULT ''"),
        ("status_reason", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in existing_columns:
            connection.execute(f"ALTER TABLE part_builds ADD COLUMN {name} {definition}")
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS part_builds_customer_idx
            ON part_builds (LOWER(customer), LOWER(part_number))
        """
    )
    # Databases created before purchased-component or bar/plate-stock expenses were supported
    # are still compatible; add the missing columns (older expenses default to 0/'' for all of
    # these, which keeps them flat-cost rows).
    existing_expense_columns = table_columns(connection, "part_build_expenses")
    if "component_build_id" not in existing_expense_columns:
        connection.execute(
            "ALTER TABLE part_build_expenses ADD COLUMN component_build_id TEXT "
            "REFERENCES part_builds(id) ON DELETE RESTRICT"
        )
    if "component_quantity" not in existing_expense_columns:
        connection.execute(
            "ALTER TABLE part_build_expenses ADD COLUMN component_quantity INTEGER NOT NULL DEFAULT 1 "
            "CHECK (component_quantity > 0)"
        )
    text_expense_columns = {"linked_operation_id", "stock_kind"}
    for column in (
        "package_quantity",
        "assembly_quantity",
        "cost_per_package",
        "parts_per_container",
        "cost_per_container",
        "stock_kind",
        "bar_length_ft",
        "bar_length_in",
        "cut_length_in",
        "part_dimension_x",
        "part_dimension_y",
        "plate_dimension_x",
        "plate_dimension_y",
        "linked_operation_id",
    ):
        if column not in existing_expense_columns:
            if column == "linked_operation_id":
                connection.execute(
                    "ALTER TABLE part_build_expenses ADD COLUMN linked_operation_id TEXT"
                )
            elif column in text_expense_columns:
                connection.execute(
                    f"ALTER TABLE part_build_expenses ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
            else:
                connection.execute(
                    f"ALTER TABLE part_build_expenses ADD COLUMN {column} REAL NOT NULL DEFAULT 0"
                )
    ensure_customer_link(connection, "part_builds")
    record_schema_version(connection, "part_builder", SCHEMA_VERSION)


class PartBuildStore:
    """CRUD and ordered listing for part builds."""

    @staticmethod
    def list_summaries(*, include_obsolete: bool = True) -> list[dict[str, str]]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT id, part_number, revision, description, customer, updated_at,
                    status, status_changed_at, status_changed_by, status_reason
                FROM part_builds
                WHERE ? OR status = 'Active'
                ORDER BY LOWER(customer), LOWER(part_number), LOWER(revision), updated_at DESC
                """, (include_obsolete,),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def find_id(customer: str, part_number: str, revision: str) -> str | None:
        """Newest saved build for ``part_number``/``revision`` (case-insensitive), preferring one
        for ``customer``; ``None`` if the part has never been built."""

        def normalize(text: str | None) -> str:
            return (text or "").strip().casefold()

        matches = [
            summary
            for summary in PartBuildStore.list_summaries()
            if normalize(summary.get("part_number")) == normalize(part_number)
            and normalize(summary.get("revision")) == normalize(revision)
        ]
        if not matches:
            return None
        same_customer = [summary for summary in matches if normalize(summary.get("customer")) == normalize(customer)]
        candidates = same_customer or matches
        return max(candidates, key=lambda summary: summary.get("updated_at") or "")["id"]

    @staticmethod
    def load(
        entity_id: str, *, connection: sqlite3.Connection | None = None, prepare: bool = True,
    ) -> PartBuild | None:
        """``prepare=False`` skips schema setup so an already-prepared read-only connection works."""
        with open_connection() if connection is None else nullcontext(connection) as connection:
            if prepare:
                ensure_schema(connection)
            record = connection.execute(
                "SELECT * FROM part_builds WHERE id = ?",
                (entity_id,),
            ).fetchone()
            if record is None:
                return None
            steps = connection.execute(
                """
                SELECT id, op_type, description, total_minutes, line_charge, work_center
                FROM part_build_steps WHERE part_build_id = ? ORDER BY position
                """,
                (entity_id,),
            ).fetchall()
            expenses = connection.execute(
                """
                SELECT id, name, cost, package_quantity, assembly_quantity, cost_per_package,
                    parts_per_container, cost_per_container, stock_kind,
                    bar_length_ft, bar_length_in, cut_length_in,
                    part_dimension_x, part_dimension_y, plate_dimension_x, plate_dimension_y,
                    linked_operation_id, component_build_id, component_quantity
                FROM part_build_expenses WHERE part_build_id = ? ORDER BY position
                """,
                (entity_id,),
            ).fetchall()
        return PartBuild(
            entity_id=record["id"],
            part_number=record["part_number"],
            revision=record["revision"],
            description=record["description"],
            customer=record["customer"],
            assembly_pricing_policy=record["assembly_pricing_policy"],
            status=record["status"],
            status_changed_at=record["status_changed_at"],
            status_changed_by=record["status_changed_by"],
            status_reason=record["status_reason"],
            loaded_version=record["edit_version"],
            tooling_churn=[ChurnProfile.from_dict(profile) for profile in json.loads(record["tooling_churn_json"])],
            operation_lines=[
                OperationLine(
                    entity_id=row["id"],
                    op_type=row["op_type"],
                    description=row["description"],
                    total_minutes=row["total_minutes"],
                    line_charge=row["line_charge"],
                    work_center=row["work_center"],
                )
                for row in steps
            ],
            expense_lines=[
                ExpenseLine(
                    entity_id=row["id"],
                    name=row["name"],
                    cost=row["cost"],
                    package_quantity=row["package_quantity"],
                    assembly_quantity=row["assembly_quantity"],
                    cost_per_package=row["cost_per_package"],
                    parts_per_container=row["parts_per_container"],
                    cost_per_container=row["cost_per_container"],
                    stock_kind=row["stock_kind"],
                    bar_length_ft=row["bar_length_ft"],
                    bar_length_in=row["bar_length_in"],
                    cut_length_in=row["cut_length_in"],
                    part_dimension_x=row["part_dimension_x"],
                    part_dimension_y=row["part_dimension_y"],
                    plate_dimension_x=row["plate_dimension_x"],
                    plate_dimension_y=row["plate_dimension_y"],
                    linked_operation_id=row["linked_operation_id"],
                    component_build_id=row["component_build_id"],
                    component_quantity=row["component_quantity"],
                )
                for row in expenses
            ],
        )

    @staticmethod
    def save(
        part_build: PartBuild, as_new: bool = False, *, reject_duplicate_identity: bool = False,
        reject_missing: bool = False, connection: sqlite3.Connection | None = None,
    ) -> str:
        """``reject_missing`` refuses to recreate a loaded build that was deleted after it was opened.

        ``connection`` saves inside the caller's write transaction, which the caller commits.
        """
        if part_build.status not in ("Active", "Obsolete"):
            raise ValueError("Part status must be Active or Obsolete.")
        part_build.validate_tooling_churn()
        for line in part_build.operation_lines:
            validate_work_center(line.work_center)
            if line.work_center and not line.op_type.strip():
                raise ValueError("Only operation steps can have a work-center override.")
        entity_id = str(uuid4()) if as_new else part_build.entity_id
        step_ids = [
            str(uuid4()) if as_new else line.entity_id
            for line in part_build.operation_lines
        ]
        expense_ids = [
            str(uuid4()) if as_new else expense.entity_id
            for expense in part_build.expense_lines
        ]
        operation_id_map = {
            line.entity_id: step_ids[position]
            for position, line in enumerate(part_build.operation_lines)
        }
        now = datetime.now(timezone.utc).isoformat()
        owned = connection is None
        try:
            with open_connection() if owned else nullcontext(connection) as connection:
                if owned:
                    ensure_schema(connection)
                    connection.commit()
                    begin_write(connection)
                previous = connection.execute(
                    "SELECT created_at, edit_version, customer, part_number, revision "
                    "FROM part_builds WHERE id = ?", (entity_id,)
                ).fetchone()
                if previous is None and not as_new and reject_missing and part_build.loaded_version is not None:
                    raise StaleRecordError(
                        "This part build was deleted after you opened it. "
                        "Use Save As to keep your changes as a new part build."
                    )
                if previous is not None and not as_new:
                    if part_build.loaded_version is None:
                        raise StaleRecordError(
                            "This part build was not loaded from the database. Reload it before saving."
                        )
                    if previous["edit_version"] != part_build.loaded_version:
                        raise StaleRecordError(
                            "This part build changed after you opened it. Reload it and reapply your changes."
                        )
                identity_changed = (
                    as_new or previous is None
                    or (
                        part_build.customer.strip(),
                        part_build.part_number.strip(),
                        part_build.revision.strip(),
                    )
                    != (previous["customer"], previous["part_number"], previous["revision"])
                )
                if reject_duplicate_identity and identity_changed:
                    identity_conflict = connection.execute(
                        """
                        SELECT 1 FROM part_builds
                        WHERE LOWER(TRIM(customer))=LOWER(?)
                          AND LOWER(TRIM(part_number))=LOWER(?)
                          AND LOWER(TRIM(revision))=LOWER(?)
                          AND id<>?
                        LIMIT 1
                        """,
                        (
                            part_build.customer.strip(),
                            part_build.part_number.strip(),
                            part_build.revision.strip(),
                            entity_id,
                        ),
                    ).fetchone()
                    if identity_conflict is not None:
                        raise ValueError(
                            "A part build already exists for this customer, part number and revision. "
                            "Open that part build and use Save to update it; no duplicate was saved."
                        )
                created_at = previous["created_at"] if previous else now
                edit_version = str(uuid4())
                values = (
                    entity_id,
                    part_build.part_number.strip(),
                    part_build.revision.strip(),
                    part_build.description.strip(),
                    part_build.customer.strip(),
                    json.dumps([profile.to_dict() for profile in part_build.tooling_churn]),
                    created_at,
                    now,
                    part_build.status,
                    part_build.status_changed_at,
                    part_build.status_changed_by,
                    part_build.status_reason,
                    part_build.assembly_pricing_policy,
                    edit_version,
                )
                if previous is None or as_new:
                    connection.execute(
                        """
                        INSERT INTO part_builds
                            (id, part_number, revision, description, customer, tooling_churn_json,
                             created_at, updated_at, status, status_changed_at, status_changed_by,
                             status_reason, assembly_pricing_policy, edit_version)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        values,
                    )
                else:
                    cursor = connection.execute(
                        """
                        UPDATE part_builds SET
                            part_number=?, revision=?, description=?, customer=?, tooling_churn_json=?,
                            updated_at=?, assembly_pricing_policy=?, edit_version=?
                        WHERE id=? AND edit_version=?
                        """,
                        (
                            part_build.part_number.strip(),
                            part_build.revision.strip(),
                            part_build.description.strip(),
                            part_build.customer.strip(),
                            json.dumps([profile.to_dict() for profile in part_build.tooling_churn]),
                            now,
                            part_build.assembly_pricing_policy,
                            edit_version,
                            entity_id,
                            part_build.loaded_version,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise StaleRecordError(
                            "This part build changed after you opened it. Reload it and reapply your changes."
                        )
                replace(part_build, entity_id=entity_id).component_requirements(
                    lambda key: PartBuildStore.load(key, connection=connection)
                )
                connection.execute("DELETE FROM part_build_steps WHERE part_build_id = ?", (entity_id,))
                connection.execute("DELETE FROM part_build_expenses WHERE part_build_id = ?", (entity_id,))
                connection.executemany(
                    """
                    INSERT INTO part_build_steps
                        (id, part_build_id, position, op_type, description, total_minutes, line_charge, work_center)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            step_ids[position],
                            entity_id,
                            position,
                            line.op_type,
                            line.description,
                            line.total_minutes,
                            line.line_charge,
                            line.work_center,
                        )
                        for position, line in enumerate(part_build.operation_lines)
                    ],
                )
                connection.executemany(
                    """
                    INSERT INTO part_build_expenses
                        (id, part_build_id, position, name, cost,
                         package_quantity, assembly_quantity, cost_per_package,
                         parts_per_container, cost_per_container, stock_kind,
                         bar_length_ft, bar_length_in, cut_length_in,
                         part_dimension_x, part_dimension_y, plate_dimension_x, plate_dimension_y,
                         linked_operation_id, component_build_id, component_quantity)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            expense_ids[position],
                            entity_id,
                            position,
                            expense.name,
                            expense.cost,
                            expense.package_quantity,
                            expense.assembly_quantity,
                            expense.cost_per_package,
                            expense.parts_per_container,
                            expense.cost_per_container,
                            expense.stock_kind,
                            expense.bar_length_ft,
                            expense.bar_length_in,
                            expense.cut_length_in,
                            expense.part_dimension_x,
                            expense.part_dimension_y,
                            expense.plate_dimension_x,
                            expense.plate_dimension_y,
                            operation_id_map.get(expense.linked_operation_id, expense.linked_operation_id),
                            expense.component_build_id,
                            expense.component_quantity,
                        )
                        for position, expense in enumerate(part_build.expense_lines)
                    ],
                )
                lifecycle = connection.execute(
                    "SELECT status, status_changed_at, status_changed_by, status_reason FROM part_builds WHERE id = ?",
                    (entity_id,),
                ).fetchone()
        except DatabaseError:
            raise
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save part build: {error}") from error
        part_build.entity_id = entity_id
        part_build.loaded_version = edit_version
        for name in ("status", "status_changed_at", "status_changed_by", "status_reason"):
            setattr(part_build, name, lifecycle[name])
        if as_new:
            for line, step_id in zip(part_build.operation_lines, step_ids):
                line.entity_id = step_id
            for expense, expense_id in zip(part_build.expense_lines, expense_ids):
                expense.entity_id = expense_id
                if expense.linked_operation_id is not None:
                    expense.linked_operation_id = operation_id_map.get(
                        expense.linked_operation_id, expense.linked_operation_id
                    )
        return entity_id

    @staticmethod
    def set_status(
        entity_id: str,
        status: str,
        reason: str = "",
        expected_version: str | None = None,
    ) -> None:
        if status not in ("Active", "Obsolete"):
            raise ValueError("Part status must be Active or Obsolete.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            current = connection.execute(
                "SELECT edit_version FROM part_builds WHERE id=?",
                (entity_id,),
            ).fetchone()
            if current is None:
                raise ValueError("This part build no longer exists in the database.")
            if expected_version is not None and current["edit_version"] != expected_version:
                raise StaleRecordError(
                    "This part build changed after you opened it. Reload it before changing status."
                )
            updated_at = datetime.now(timezone.utc).isoformat()
            changed = connection.execute(
                """UPDATE part_builds SET status=?, status_changed_at=?, status_changed_by=?,
                   status_reason=?, updated_at=?, edit_version=? WHERE id=? AND edit_version=?""",
                (
                    status,
                    updated_at,
                    getpass.getuser(),
                    reason.strip(),
                    updated_at,
                    str(uuid4()),
                    entity_id,
                    current["edit_version"],
                ),
            )
            if changed.rowcount != 1:
                raise StaleRecordError(
                    "This part build changed while its status was being updated. Reload and try again."
                )
