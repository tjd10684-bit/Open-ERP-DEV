"""SQLite persistence for Job Traveler in the shared Open ERP database."""

from __future__ import annotations

import sqlite3
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from part_builder.persistence import SCHEMA_VERSION as PART_SCHEMA_VERSION, ensure_schema as ensure_part_schema
from po_builder.persistence import (
    SCHEMA_VERSION as PO_SCHEMA_VERSION, closeout_line_quantities, ensure_schema as ensure_po_schema,
    require_active_line,
)
from po_builder.po_model import order_display_number
from qms_common.customer_links import ensure_customer_link
from qms_common.record_folders import JOB
from qms_common.database import (
    DatabaseError,
    begin_write,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    table_exists,
    table_names,
    table_columns,
)

from .job_model import Job, JobTree, JobTraveler, PurchasedComponentRequirement, TravelerOperationStep

SCHEMA_VERSION = 3


def infer_component_due_date_overrides(
    connection: sqlite3.Connection, job_ids: list[str] | None = None,
) -> None:
    """Preserve non-default component dates from records written before the override flag."""
    query = """UPDATE jobs SET due_date_override=1 WHERE parent_job_id!=''
               AND due_date != (SELECT date(parent.due_date,'-5 days') FROM jobs parent
                                WHERE parent.id=jobs.parent_job_id)"""
    if job_ids is None:
        connection.execute(query)
    else:
        for start in range(0, len(job_ids), 400):
            batch = job_ids[start:start + 400]
            connection.execute(query + f" AND id IN ({','.join('?' for _ in batch)})", batch)


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    # Check this connection's database, not a process cache: switching/restoring databases
    # must still run migrations when required.
    if table_exists(connection, "schema_migrations"):
        versions = dict(connection.execute(
            "SELECT module, version FROM schema_migrations WHERE module IN ('part_builder','po_builder','job_traveler')",
        ))
        if versions == {
            "part_builder": PART_SCHEMA_VERSION, "po_builder": PO_SCHEMA_VERSION,
            "job_traveler": SCHEMA_VERSION,
        }:
            return
    initialize_database(connection)
    ensure_part_schema(connection)
    ensure_po_schema(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            purchase_order_id TEXT REFERENCES purchase_orders(id) ON DELETE SET NULL,
            -- Not a REFERENCES column on purpose - see job_model module docstring: PO Builder
            -- rewrites every line row of a purchase order on each save, so a hard FK here would
            -- corrupt or block ordinary PO saves once a Job exists.
            purchase_order_line_item_id TEXT NOT NULL DEFAULT '',
            part_build_id TEXT REFERENCES part_builds(id) ON DELETE RESTRICT,
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 0,
            due_date TEXT NOT NULL DEFAULT '',
            customer TEXT NOT NULL DEFAULT '',
            po_number TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'Open',
            parent_job_id TEXT NOT NULL DEFAULT '',
            quantity_per_parent INTEGER NOT NULL DEFAULT 1 CHECK (quantity_per_parent > 0),
            due_date_override INTEGER NOT NULL DEFAULT 0 CHECK (due_date_override IN (0,1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS jobs_po_line_idx ON jobs (purchase_order_line_item_id);
        CREATE INDEX IF NOT EXISTS jobs_lookup_idx ON jobs (part_number, customer, updated_at);
        CREATE TABLE IF NOT EXISTS job_purchased_component_requirements (
            id TEXT PRIMARY KEY,
            parent_job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            source_expense_id TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            quantity_per_parent REAL NOT NULL CHECK (quantity_per_parent > 0),
            required_quantity REAL NOT NULL CHECK (required_quantity > 0),
            received INTEGER NOT NULL DEFAULT 0 CHECK (received IN (0,1)),
            UNIQUE (parent_job_id, source_expense_id)
        );
        CREATE INDEX IF NOT EXISTS job_purchased_requirements_parent_idx
            ON job_purchased_component_requirements (parent_job_id);

        CREATE TABLE IF NOT EXISTS job_travelers (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 0,
            due_date TEXT NOT NULL DEFAULT '',
            customer TEXT NOT NULL DEFAULT '',
            po_number TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS job_travelers_job_idx ON job_travelers (job_id);
        CREATE INDEX IF NOT EXISTS job_travelers_lookup_idx
            ON job_travelers (part_number, customer, updated_at);

        CREATE TABLE IF NOT EXISTS job_traveler_operation_steps (
            id TEXT PRIMARY KEY,
            traveler_id TEXT NOT NULL REFERENCES job_travelers(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            op_type TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            value_add INTEGER NOT NULL DEFAULT 0,
            step_kind TEXT NOT NULL DEFAULT 'operation',
            UNIQUE (traveler_id, position)
        );
        CREATE INDEX IF NOT EXISTS job_traveler_operation_steps_parent_idx
            ON job_traveler_operation_steps (traveler_id, position);
        """
    )
    job_columns = table_columns(connection, "jobs")
    if "parent_job_id" not in job_columns:
        connection.execute("ALTER TABLE jobs ADD COLUMN parent_job_id TEXT NOT NULL DEFAULT ''")
    if "quantity_per_parent" not in job_columns:
        connection.execute(
            "ALTER TABLE jobs ADD COLUMN quantity_per_parent INTEGER NOT NULL DEFAULT 1 "
            "CHECK (quantity_per_parent > 0)"
        )
    if "due_date_override" not in job_columns:
        connection.execute(
            "ALTER TABLE jobs ADD COLUMN due_date_override INTEGER NOT NULL DEFAULT 0 "
            "CHECK (due_date_override IN (0,1))"
        )
        infer_component_due_date_overrides(connection)
    connection.execute(
        "CREATE INDEX IF NOT EXISTS jobs_parent_idx ON jobs (parent_job_id, part_build_id)"
    )
    ensure_customer_link(connection, "jobs")
    ensure_customer_link(connection, "job_travelers")
    record_schema_version(connection, "job_traveler", SCHEMA_VERSION)


def _save_job_with_connection(
    connection: sqlite3.Connection, job: Job, entity_id: str, now: str
) -> None:
    line_id = job.purchase_order_line_item_id
    if job.parent_job_id:
        root = connection.execute(
            """WITH RECURSIVE chain(id,parent_job_id,purchase_order_line_item_id) AS (
                   SELECT id,parent_job_id,purchase_order_line_item_id FROM jobs WHERE id=?
                   UNION SELECT j.id,j.parent_job_id,j.purchase_order_line_item_id FROM jobs j
                   JOIN chain child ON j.id=child.parent_job_id
               ) SELECT purchase_order_line_item_id FROM chain WHERE parent_job_id=''""",
            (job.parent_job_id,),
        ).fetchone()
        line_id = root["purchase_order_line_item_id"] if root else ""
    if line_id:
        require_active_line(connection, line_id)
    parent = connection.execute("SELECT order_type FROM purchase_orders WHERE id=?",
                                (job.purchase_order_id,)).fetchone()
    closeout_quantities = closeout_line_quantities(connection, job.purchase_order_id)
    if parent is not None and parent["order_type"] == "Blanket":
        if line_id not in closeout_quantities:
            raise ValueError("Create a job for a linked Release, not the Blanket commitment.")
    if not job.parent_job_id and job.purchase_order_line_item_id in closeout_quantities:
        if job.quantity != closeout_quantities[job.purchase_order_line_item_id]:
            raise ValueError("A closeout job's quantity must match its closeout invoice.")
    if job.parent_job_id:
        ancestors = connection.execute(
            """WITH RECURSIVE chain(id,parent_job_id) AS (
                   SELECT id,parent_job_id FROM jobs WHERE id=?
                   UNION SELECT parent.id,parent.parent_job_id FROM jobs parent
                   JOIN chain child ON parent.id=child.parent_job_id
               )
               SELECT 1 FROM chain WHERE id=? LIMIT 1""",
            (job.parent_job_id, entity_id),
        ).fetchone()
        if ancestors:
            raise ValueError("A job cannot be made a descendant of itself.")
        parent_job = connection.execute(
            "SELECT id, purchase_order_id, purchase_order_line_item_id FROM jobs WHERE id=?",
            (job.parent_job_id,),
        ).fetchone()
        if parent_job is None or parent_job["id"] == entity_id:
            raise ValueError("A component job must reference an existing, different parent job.")
        if (parent_job["purchase_order_id"] or "") != job.purchase_order_id:
            raise ValueError("A component job and its parent must belong to the same order.")
        if job.purchase_order_line_item_id:
            raise ValueError("A component job cannot be linked directly to a customer PO line.")
        if job.quantity_per_parent <= 0:
            raise ValueError("Quantity per parent must be positive.")
    previous = connection.execute(
        "SELECT created_at FROM jobs WHERE id = ?", (entity_id,)
    ).fetchone()
    created_at = previous["created_at"] if previous else now
    connection.execute(
        """
        INSERT INTO jobs (
            id, purchase_order_id, purchase_order_line_item_id, part_build_id,
            part_number, revision, quantity, due_date, customer, po_number, status,
            parent_job_id, quantity_per_parent, due_date_override,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            purchase_order_id = excluded.purchase_order_id,
            purchase_order_line_item_id = excluded.purchase_order_line_item_id,
            part_build_id = excluded.part_build_id,
            part_number = excluded.part_number,
            revision = excluded.revision,
            quantity = excluded.quantity,
            due_date = excluded.due_date,
            customer = excluded.customer,
            po_number = excluded.po_number,
            status = excluded.status,
            parent_job_id = excluded.parent_job_id,
            quantity_per_parent = excluded.quantity_per_parent,
            due_date_override = excluded.due_date_override,
            updated_at = excluded.updated_at
        """,
        (
            entity_id,
            job.purchase_order_id or None,
            job.purchase_order_line_item_id,
            job.part_build_id or None,
            job.part_number,
            job.revision,
            job.quantity,
            job.due_date,
            job.customer,
            job.po_number,
            job.status,
            job.parent_job_id,
            job.quantity_per_parent,
            int(job.due_date_override),
            created_at,
            now,
        ),
    )


def _save_traveler_with_connection(
    connection: sqlite3.Connection,
    traveler: JobTraveler,
    entity_id: str,
    step_ids: list[str],
    now: str,
) -> None:
    previous = connection.execute(
        "SELECT created_at FROM job_travelers WHERE id = ?", (entity_id,)
    ).fetchone()
    created_at = previous["created_at"] if previous else now
    connection.execute(
        """
        INSERT INTO job_travelers (
            id, job_id, part_number, revision, quantity, due_date, customer,
            po_number, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            job_id = excluded.job_id,
            part_number = excluded.part_number,
            revision = excluded.revision,
            quantity = excluded.quantity,
            due_date = excluded.due_date,
            customer = excluded.customer,
            po_number = excluded.po_number,
            updated_at = excluded.updated_at
        """,
        (
            entity_id,
            traveler.job_id,
            traveler.part_number,
            traveler.revision,
            traveler.quantity,
            traveler.due_date,
            traveler.customer,
            traveler.po_number,
            created_at,
            now,
        ),
    )
    connection.execute(
        "DELETE FROM job_traveler_operation_steps WHERE traveler_id = ?", (entity_id,)
    )
    connection.executemany(
        """
        INSERT INTO job_traveler_operation_steps
            (id, traveler_id, position, op_type, description, value_add, step_kind)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                step_ids[position],
                entity_id,
                position,
                step.op_type,
                step.description,
                int(step.value_add),
                step.step_kind,
            )
            for position, step in enumerate(traveler.operation_steps)
        ],
    )


def save_job_and_traveler(job: Job, traveler: JobTraveler, as_new: bool = False) -> tuple[str, str]:
    """Persist a Job and its Traveler in one database transaction."""
    job_id = str(uuid4()) if as_new else job.entity_id
    traveler_id = str(uuid4()) if as_new else traveler.entity_id
    step_ids = [
        str(uuid4()) if as_new else step.entity_id for step in traveler.operation_steps
    ]
    original_traveler_job_id = traveler.job_id
    traveler.job_id = job_id
    now = datetime.now(timezone.utc).isoformat()
    try:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            _save_job_with_connection(connection, job, job_id, now)
            _save_traveler_with_connection(connection, traveler, traveler_id, step_ids, now)
    except DatabaseError as error:
        traveler.job_id = original_traveler_job_id
        raise DatabaseError(f"Could not save job and traveler: {error}") from error
    except sqlite3.Error as error:
        traveler.job_id = original_traveler_job_id
        raise DatabaseError(f"Could not save job and traveler: {error}") from error
    job.entity_id = job_id
    traveler.entity_id = traveler_id
    traveler.job_id = job_id
    if as_new:
        for step, step_id in zip(traveler.operation_steps, step_ids):
            step.entity_id = step_id
    return job_id, traveler_id


def _save_job_tree_with_connection(
    connection: sqlite3.Connection, tree: JobTree, *, as_new: bool, allow_component_removal: bool,
    received_overrides: dict[tuple[str, ...], bool] | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    nodes: list[JobTree] = []
    seen: set[int] = set()

    def collect(node: JobTree) -> None:
        if id(node) in seen:
            raise ValueError("A job tree cannot contain a cycle or the same node twice.")
        seen.add(id(node))
        nodes.append(node)
        for child in node.children:
            collect(child)

    collect(tree)
    identities: dict[int, tuple[str, list[str]]] = {}
    job_ids: dict[str, str] = {}
    removals = set() if as_new else {job_id for node in nodes for job_id in node.removed_job_ids}
    if removals and not allow_component_removal:
        raise ValueError("The component list changed. Confirm removal of the obsolete component jobs first.")
    pending = list(removals)
    while pending:
        job_id = pending.pop()
        children = [row["id"] for row in connection.execute(
            "SELECT id FROM jobs WHERE parent_job_id=?", (job_id,),
        )]
        pending.extend(child for child in children if child not in removals)
        removals.update(children)
    if removals.intersection(node.job.entity_id for node in nodes):
        raise ValueError("A retained job cannot also be removed from the component tree.")
    if removals:
        tables = table_names(connection)
        for table in ("shop_board_assignments", "shop_board_steps", "shop_board_cards"):
            if table in tables:
                connection.executemany(f'DELETE FROM "{table}" WHERE line_id=?', [(item,) for item in removals])
        if "shop_board_events" in tables:
            connection.executemany(
                "DELETE FROM shop_board_events WHERE line_id=?", [(item,) for item in removals],
            )
        if "master_schedule_line_notes" in tables:
            connection.executemany(
                "DELETE FROM master_schedule_line_notes WHERE purchase_order_line_item_id=?",
                [(item,) for item in removals],
            )
        if "record_folders" in tables:
            connection.executemany(
                "DELETE FROM record_folders WHERE record_type=? AND record_id=?",
                [(JOB, item) for item in removals],
            )
        connection.executemany("DELETE FROM jobs WHERE id=?", [(item,) for item in removals])
    for node in nodes:
        original_job_id = node.job.entity_id
        job_id = str(uuid4()) if as_new else node.job.entity_id
        traveler_id = str(uuid4()) if as_new else node.traveler.entity_id
        step_ids = [
            str(uuid4()) if as_new else step.entity_id for step in node.traveler.operation_steps
        ]
        identities[id(node)] = (job_id, step_ids)
        job_ids[original_job_id] = job_id
        node.job.entity_id = job_id
        node.traveler.entity_id = traveler_id
        node.traveler.job_id = job_id
        for step, step_id in zip(node.traveler.operation_steps, step_ids):
            step.entity_id = step_id
        for requirement in node.purchased_requirements:
            requirement.parent_job_id = job_id
            if as_new:
                requirement.entity_id = str(uuid4())

    def save_node(connection: sqlite3.Connection, node: JobTree) -> None:
        job_id = node.job.entity_id
        step_ids = identities[id(node)][1]
        _save_job_with_connection(connection, node.job, job_id, now)
        _save_traveler_with_connection(connection, node.traveler, node.traveler.entity_id, step_ids, now)
        existing = {
            row["source_expense_id"]: row for row in connection.execute(
                """SELECT * FROM job_purchased_component_requirements
                   WHERE parent_job_id=?""", (job_id,),
            )
        }
        source_ids = {item.source_expense_id for item in node.purchased_requirements}
        for requirement in node.purchased_requirements:
            previous = existing.get(requirement.source_expense_id)
            requirement_id = previous["id"] if previous else requirement.entity_id
            received = bool(previous["received"]) if previous else requirement.received
            received = (received_overrides or {}).get(
                (*node.component_path, requirement.source_expense_id), received,
            )
            connection.execute(
                """INSERT INTO job_purchased_component_requirements
                   (id,parent_job_id,source_expense_id,name,quantity_per_parent,required_quantity,received)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(parent_job_id,source_expense_id) DO UPDATE SET
                   name=excluded.name,quantity_per_parent=excluded.quantity_per_parent,
                   required_quantity=excluded.required_quantity,received=excluded.received""",
                (requirement_id, job_id, requirement.source_expense_id, requirement.name,
                 requirement.quantity_per_parent, requirement.required_quantity, int(received)),
            )
            requirement.entity_id = requirement_id
            requirement.received = received
        removed = set(existing) - source_ids
        if removed:
            connection.executemany(
                """DELETE FROM job_purchased_component_requirements
                   WHERE parent_job_id=? AND source_expense_id=?""",
                [(job_id, source_id) for source_id in removed],
            )
        for child in node.children:
            save_node(connection, child)

    for node in nodes:
        if node.job.parent_job_id:
            node.job.parent_job_id = job_ids.get(node.job.parent_job_id, node.job.parent_job_id)
    save_node(connection, tree)


def save_job_tree(
    tree: JobTree, as_new: bool = False, *, allow_component_removal: bool = False,
) -> None:
    """Persist a complete job/traveler tree and purchased requirements atomically."""
    saved = deepcopy(tree)
    try:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            _save_job_tree_with_connection(
                connection, saved, as_new=as_new, allow_component_removal=allow_component_removal,
            )
    except (DatabaseError, sqlite3.Error) as error:
        raise DatabaseError(f"Could not save job hierarchy: {error}") from error
    pending = [(tree, saved)]
    while pending:
        original, persisted = pending.pop()
        original.job.entity_id = persisted.job.entity_id
        original.job.parent_job_id = persisted.job.parent_job_id
        original.traveler.entity_id = persisted.traveler.entity_id
        original.traveler.job_id = persisted.traveler.job_id
        for step, saved_step in zip(original.traveler.operation_steps, persisted.traveler.operation_steps):
            step.entity_id = saved_step.entity_id
        for requirement, saved_requirement in zip(original.purchased_requirements, persisted.purchased_requirements):
            requirement.entity_id = saved_requirement.entity_id
            requirement.parent_job_id = saved_requirement.parent_job_id
            requirement.received = saved_requirement.received
        original.removed_job_ids.clear()
        pending.extend(zip(original.children, persisted.children))


class JobStore:
    @staticmethod
    def list_summaries() -> list[dict[str, str]]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT j.*, p.order_type, p.release_number, parent.po_number AS blanket_po_number
                FROM jobs j
                LEFT JOIN purchase_orders p ON p.id=j.purchase_order_id
                LEFT JOIN purchase_orders parent ON parent.id=p.blanket_order_id
                ORDER BY j.part_number COLLATE NOCASE, j.customer COLLATE NOCASE, j.updated_at DESC
                """
            ).fetchall()
        summaries = []
        for row in rows:
            summary = {key: row[key] for key in (
                "id", "part_number", "revision", "customer", "po_number", "quantity", "due_date", "status", "updated_at",
                "parent_job_id", "quantity_per_parent",
            )}
            summary["display_po_number"] = order_display_number(
                row["blanket_po_number"] or row["po_number"],
                row["order_type"] or "Standard", row["release_number"] or 0,
            )
            summaries.append(summary)
        return summaries

    @staticmethod
    def list_for_purchase_order(purchase_order_id: str) -> list[dict[str, str]]:
        """Return job rows already created from lines of ``purchase_order_id``, used to skip
        lines that already have a job/traveler when batch-creating from a PO."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT id, purchase_order_line_item_id FROM jobs WHERE purchase_order_id = ?",
                (purchase_order_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def load(entity_id: str) -> Job | None:
        with open_connection() as connection:
            ensure_schema(connection)
            record = connection.execute("SELECT * FROM jobs WHERE id = ?", (entity_id,)).fetchone()
        if record is None:
            return None
        return Job(
            entity_id=record["id"],
            purchase_order_id=record["purchase_order_id"] or "",
            purchase_order_line_item_id=record["purchase_order_line_item_id"],
            part_build_id=record["part_build_id"] or "",
            part_number=record["part_number"],
            revision=record["revision"],
            quantity=record["quantity"],
            due_date=record["due_date"],
            customer=record["customer"],
            po_number=record["po_number"],
            status=record["status"],
            parent_job_id=record["parent_job_id"],
            quantity_per_parent=record["quantity_per_parent"],
            due_date_override=bool(record["due_date_override"]),
        )

    @staticmethod
    def children(parent_job_id: str) -> list[Job]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT * FROM jobs WHERE parent_job_id=? ORDER BY LOWER(part_number), id",
                (parent_job_id,),
            ).fetchall()
        return [
            Job(
                entity_id=row["id"], purchase_order_id=row["purchase_order_id"] or "",
                purchase_order_line_item_id=row["purchase_order_line_item_id"],
                part_build_id=row["part_build_id"] or "", part_number=row["part_number"],
                revision=row["revision"], quantity=row["quantity"], due_date=row["due_date"],
                customer=row["customer"], po_number=row["po_number"], status=row["status"],
                parent_job_id=row["parent_job_id"], quantity_per_parent=row["quantity_per_parent"],
                due_date_override=bool(row["due_date_override"]),
            )
            for row in rows
        ]

    @staticmethod
    def top_level(entity_id: str) -> Job | None:
        job = JobStore.load(entity_id)
        visited: set[str] = set()
        while job and job.parent_job_id:
            if job.entity_id in visited:
                raise DatabaseError("The saved job hierarchy contains a cycle.")
            visited.add(job.entity_id)
            job = JobStore.load(job.parent_job_id)
        return job

    @staticmethod
    def purchased_requirements(parent_job_id: str) -> list[PurchasedComponentRequirement]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """SELECT * FROM job_purchased_component_requirements
                   WHERE parent_job_id=? ORDER BY LOWER(name), id""",
                (parent_job_id,),
            ).fetchall()
        return [
            PurchasedComponentRequirement(
                entity_id=row["id"], parent_job_id=row["parent_job_id"],
                source_expense_id=row["source_expense_id"], name=row["name"],
                quantity_per_parent=row["quantity_per_parent"],
                required_quantity=row["required_quantity"], received=bool(row["received"]),
            )
            for row in rows
        ]

    @staticmethod
    def save(job: Job, as_new: bool = False) -> str:
        entity_id = str(uuid4()) if as_new else job.entity_id
        now = datetime.now(timezone.utc).isoformat()
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                _save_job_with_connection(connection, job, entity_id, now)
        except DatabaseError as error:
            raise DatabaseError(f"Could not save job: {error}") from error
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save job: {error}") from error
        job.entity_id = entity_id
        return entity_id


class JobTravelerStore:
    @staticmethod
    def list_for_po_line(purchase_order_id: str, line_id: str) -> list[dict[str, str | int]]:
        """Find saved travelers by explicit PO/line identity, not matching display text."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """SELECT t.id, t.part_number, t.revision, t.quantity, t.due_date, t.updated_at
                   FROM job_travelers t JOIN jobs j ON j.id=t.job_id
                   WHERE j.purchase_order_id=? AND j.purchase_order_line_item_id=?
                   ORDER BY t.updated_at DESC, t.id""",
                (purchase_order_id, line_id),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def list_for_job(job_id: str) -> list[JobTraveler]:
        with open_connection() as connection:
            ensure_schema(connection)
            identities = [
                row["id"] for row in connection.execute(
                    "SELECT id FROM job_travelers WHERE job_id=? ORDER BY updated_at DESC,id",
                    (job_id,),
                )
            ]
        return [
            traveler for identity in identities
            if (traveler := JobTravelerStore.load(identity)) is not None
        ]

    @staticmethod
    def list_summaries() -> list[dict[str, str]]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT id, part_number, revision, customer, po_number, quantity, due_date, updated_at
                FROM job_travelers
                ORDER BY part_number COLLATE NOCASE, customer COLLATE NOCASE, updated_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def load(entity_id: str) -> JobTraveler | None:
        with open_connection() as connection:
            ensure_schema(connection)
            record = connection.execute(
                "SELECT * FROM job_travelers WHERE id = ?", (entity_id,)
            ).fetchone()
            if record is None:
                return None
            step_rows = connection.execute(
                """
                SELECT id, op_type, description, value_add, step_kind
                FROM job_traveler_operation_steps WHERE traveler_id = ? ORDER BY position
                """,
                (entity_id,),
            ).fetchall()
        return JobTraveler(
            entity_id=record["id"],
            job_id=record["job_id"],
            part_number=record["part_number"],
            revision=record["revision"],
            quantity=record["quantity"],
            due_date=record["due_date"],
            customer=record["customer"],
            po_number=record["po_number"],
            operation_steps=[
                TravelerOperationStep(
                    entity_id=row["id"],
                    op_type=row["op_type"],
                    description=row["description"],
                    value_add=bool(row["value_add"]),
                    step_kind=row["step_kind"],
                )
                for row in step_rows
            ],
        )

    @staticmethod
    def save(traveler: JobTraveler, as_new: bool = False) -> str:
        entity_id = str(uuid4()) if as_new else traveler.entity_id
        step_ids = [
            str(uuid4()) if as_new else step.entity_id for step in traveler.operation_steps
        ]
        now = datetime.now(timezone.utc).isoformat()
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                _save_traveler_with_connection(connection, traveler, entity_id, step_ids, now)
        except DatabaseError as error:
            raise DatabaseError(f"Could not save job traveler: {error}") from error
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save job traveler: {error}") from error
        traveler.entity_id = entity_id
        if as_new:
            for step, step_id in zip(traveler.operation_steps, step_ids):
                step.entity_id = step_id
        return entity_id
