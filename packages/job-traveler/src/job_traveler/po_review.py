"""PO-sourced traveler synchronization, independent of the review screen."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import sqlite3
from typing import Protocol

from part_builder.part_model import PartBuild, component_quantity
from part_builder.persistence import PartBuildStore
from part_builder.operation_rates import OperationRates
from po_builder.persistence import PurchaseOrderStore, closeout_line_quantities, require_active_line
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.database import open_connection, begin_write, table_names

from .job_model import Job, JobTraveler, JobTree, PurchasedComponentRequirement
from .traveler_factory import build_job_tree, validate_due_date
from .persistence import (
    JobStore, JobTravelerStore, ensure_schema,
    _save_job_tree_with_connection,
)

HEADER_FIELDS = ("po_number", "customer", "part_number", "revision", "quantity", "due_date")


@dataclass
class OrderReview:
    order: PurchaseOrder
    covered_lines: set[str]
    out_of_sync: set[str]
    selected_line_id: str = ""
    component_job_id: str = ""


@dataclass
class LineReview:
    order: PurchaseOrder
    version: str
    build: PartBuild | None
    choices: list[dict[str, str | int]]
    relink_candidates: list[dict[str, str]]
    tree: JobTree | None = None
    job: Job | None = None
    traveler: JobTraveler | None = None
    changes: list[str] = field(default_factory=list)


CREATE, UPDATE, PDF_ONLY, SKIP = "Create traveler", "Update traveler", "PDF only", "Skip"


@dataclass
class BatchLine:
    line_id: str
    label: str
    action: str
    reason: str
    version: str = ""
    traveler_id: str | None = None
    job: Job | None = None


@dataclass
class BatchPlan:
    order: PurchaseOrder
    lines: list[BatchLine]


class ReviewStore(Protocol):
    def production_order_summaries(self) -> list[dict[str, str]]: ...
    def newest_order_id(self) -> str | None: ...
    def review_order(self, po_id: str, *, target_id: str = "") -> OrderReview: ...
    def review_batch(self, po_id: str) -> BatchPlan: ...
    def review_line(
        self, po_id: str, line_id: str, traveler_id: str | None = None, *,
        reviewed_version: str | None = None, due_date_overrides: dict[tuple[str, ...], str] | None = None,
        received_overrides: dict[tuple[str, ...], bool] | None = None,
    ) -> LineReview: ...
    def save_reviewed(
        self, po_id: str, line_id: str, traveler_id: str | None = None, *, reviewed_version: str,
        due_date_overrides: dict[tuple[str, ...], str] | None = None,
        received_overrides: dict[tuple[str, ...], bool] | None = None, allow_component_removal: bool = False,
    ) -> tuple[Job, JobTraveler]: ...
    def relink_build(self, po_id: str, line_id: str, build_id: str, *, reviewed_version: str) -> None: ...


def expected_header(po: PurchaseOrder, line: PurchaseOrderLineItem) -> dict[str, object]:
    return {
        "po_number": po.po_number, "customer": po.customer, "part_number": line.part_number,
        "revision": line.revision, "quantity": line.quantity, "due_date": line.due_date,
    }


def differences(po: PurchaseOrder, line: PurchaseOrderLineItem, job: Job, traveler: JobTraveler) -> list[str]:
    expected = expected_header(po, line)
    result = [
        name for name, value in expected.items()
        if getattr(job, name) != value or getattr(traveler, name) != value
    ]
    if job.part_build_id != line.part_build_id:
        result.append("part build")
    if job.purchase_order_id != po.entity_id or job.purchase_order_line_item_id != line.entity_id:
        result.append("PO line link")
    if traveler.job_id != job.entity_id:
        result.append("job link")
    return result


def production_order_summaries() -> list[dict[str, str]]:
    summaries = PurchaseOrderStore.list_summaries(exclude_fully_closed=True)
    with open_connection() as connection:
        return [
            row for row in summaries
            if row["order_type"] != "Blanket" or closeout_line_quantities(connection, row["id"])
        ]


def newest_order_id() -> str | None:
    return PurchaseOrderStore.newest_id(exclude_prefix="INT", exclude_blankets=True, exclude_fully_closed=True)


def load_production_order(po_id: str) -> PurchaseOrder:
    po = PurchaseOrderStore.load(po_id)
    if po is None:
        raise ValueError("The selected PO no longer exists. Refresh the PO list.")
    with open_connection() as connection:
        quantities = closeout_line_quantities(connection, po_id)
    if po.order_type == "Blanket" and not quantities:
        raise ValueError("Choose a Standard PO or a Release, not a Blanket commitment.")
    return replace(po, line_items=[
        replace(line, quantity=quantities.get(line.entity_id, line.quantity))
        for line in po.line_items if po.order_type != "Blanket" or line.entity_id in quantities
    ])


def load_line(po_id: str, line_id: str) -> tuple[PurchaseOrder, PurchaseOrderLineItem]:
    po = load_production_order(po_id)
    line = next((line for line in po.line_items if line.entity_id == line_id), None)
    if line is None:
        raise ValueError("This PO line was removed. Refresh the PO before continuing.")
    with open_connection() as connection:
        require_active_line(connection, line_id)
    return po, line


def review_order(po_id: str, *, target_id: str = "") -> OrderReview:
    order = load_production_order(po_id)
    selected_line_id, component_job_id = target_id, ""
    if target_id and all(line.entity_id != target_id for line in order.line_items):
        component = JobStore.load(target_id)
        if component is not None and component.parent_job_id:
            root = JobStore.top_level(component.entity_id)
            if root is None or root.purchase_order_id != po_id:
                raise ValueError("This component no longer belongs to the selected order.")
            selected_line_id, component_job_id = root.purchase_order_line_item_id, component.entity_id
    with open_connection() as connection:
        ensure_schema(connection)
        mismatches = out_of_sync_lines(connection, po_id)
    covered = {row["purchase_order_line_item_id"] for row in JobStore.list_for_purchase_order(po_id)}
    return OrderReview(order, covered, mismatches, selected_line_id, component_job_id)


@dataclass
class CloseoutJobPlan:
    tree: JobTree
    source_version: tuple


def _closeout_source(connection: sqlite3.Connection, po_id: str, line_id: str) -> tuple:
    releases = tuple(tuple(row) for row in connection.execute(
        """SELECT p.id,p.updated_at,l.id,l.part_number,l.revision,l.quantity
           FROM purchase_orders p JOIN purchase_order_line_items l ON l.purchase_order_id=p.id
           WHERE p.blanket_order_id=? ORDER BY p.id,l.id""", (po_id,),
    ))
    invoices = tuple(tuple(row) for row in connection.execute(
        """SELECT i.id,i.updated_at,l.id,l.purchase_order_line_item_id,l.quantity_invoiced
           FROM invoices i JOIN invoice_line_items l ON l.invoice_id=i.id
           JOIN purchase_orders p ON p.id=i.purchase_order_id
           WHERE p.id=? OR p.blanket_order_id=? ORDER BY i.id,l.id""", (po_id, po_id),
    ))
    return _source(connection, po_id, line_id), releases, invoices


def prepare_closeout_jobs(po_id: str, quantities: dict[str, int]) -> list[CloseoutJobPlan]:
    """Preview normal job trees for only the quantities billed by a new closeout."""
    versions: dict[str, tuple] = {}
    for line_id in quantities:
        source_version(po_id, line_id)
        with open_connection() as connection:
            connection.execute("BEGIN")
            versions[line_id] = _closeout_source(connection, po_id, line_id)
    po = PurchaseOrderStore.load(po_id)
    if po is None:
        raise ValueError("The blanket PO no longer exists.")
    plans: list[CloseoutJobPlan] = []
    for line_id, quantity in quantities.items():
        line = next((item for item in po.line_items if item.entity_id == line_id), None)
        if line is None or quantity <= 0 or quantity > line.quantity:
            raise ValueError("The blanket quantities changed. Refresh before closing out.")
        if any(row["purchase_order_line_item_id"] == line_id for row in JobStore.list_for_purchase_order(po_id)):
            raise ValueError(f"{line.part_number} already has a job on its blanket balance. Review it before closing out.")
        try:
            build = build_for_line(line)
            if build.customer.strip() and build.customer.strip().casefold() != po.customer.strip().casefold():
                raise ValueError("The linked build belongs to a different customer. Correct the PO build link first.")
            tree = build_review_tree(po, replace(line, quantity=quantity), build)
        except ValueError as error:
            raise ValueError(f"Closeout job for {line.part_number} Rev {line.revision or '-'}: {error}") from error
        plans.append(CloseoutJobPlan(tree, versions[line_id]))
    return plans


def validate_closeout_jobs(connection: sqlite3.Connection, plans: list[CloseoutJobPlan]) -> None:
    for plan in plans:
        job = plan.tree.job
        if _closeout_source(connection, job.purchase_order_id, job.purchase_order_line_item_id) != plan.source_version:
            raise ValueError(
                "The blanket PO, releases, invoices, part build or job changed since preview. "
                "Refresh and close out again."
            )


def save_closeout_jobs(connection: sqlite3.Connection, plans: list[CloseoutJobPlan]) -> None:
    for plan in plans:
        _save_job_tree_with_connection(
            connection, plan.tree, as_new=False, allow_component_removal=False,
        )


def build_for_line(line: PurchaseOrderLineItem, *, store=PartBuildStore) -> PartBuild:
    build = store.load(line.part_build_id) if line.part_build_id else None
    if build is None:
        raise ValueError("This PO line has no available part build. Link a saved build in PO Builder first.")
    if (build.part_number, build.revision) != (line.part_number, line.revision):
        raise ValueError("The linked build's part/revision differs from the PO line. Correct the PO line first.")
    return build


def matching_builds(line: PurchaseOrderLineItem) -> list[dict[str, str]]:
    return [
        build for build in PartBuildStore.list_summaries(include_obsolete=False)
        if (build["part_number"], build["revision"]) == (line.part_number, line.revision)
    ]


def relink_build(po_id: str, line_id: str, build_id: str, *, reviewed_version: str | tuple) -> None:
    """Repair a production line's build link, including billed blanket closeout lines."""
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        begin_write(connection)
        if not _matches_version(_source(connection, po_id, line_id), reviewed_version):
            raise ValueError("Records changed since review. Refresh before relinking.")
        require_active_line(connection, line_id)
        line = connection.execute(
            """SELECT l.*, p.order_type FROM purchase_order_line_items l JOIN purchase_orders p
               ON p.id=l.purchase_order_id WHERE l.id=? AND p.id=?""",
            (line_id, po_id),
        ).fetchone()
        if line is None or (
            line["order_type"] == "Blanket"
            and line_id not in closeout_line_quantities(connection, po_id)
        ):
            raise ValueError("The selected production PO line no longer exists.")
        existing = connection.execute(
            "SELECT part_number, revision FROM part_builds WHERE id=?", (line["part_build_id"],),
        ).fetchone()
        if existing and (existing["part_number"], existing["revision"]) == (line["part_number"], line["revision"]):
            raise ValueError("This PO line already has an available matching build. Refresh to review it.")
        build = connection.execute(
            "SELECT part_number, revision, status FROM part_builds WHERE id=?", (build_id,),
        ).fetchone()
        if (build is None or build["status"] != "Active"
                or (build["part_number"], build["revision"]) != (line["part_number"], line["revision"])):
            raise ValueError("The selected build is no longer an active exact part/revision match. Refresh and choose again.")
        connection.execute(
            "UPDATE purchase_order_line_items SET part_build_id=? WHERE id=? AND purchase_order_id=?",
            (build_id, line_id, po_id),
        )
        connection.execute(
            "UPDATE purchase_orders SET updated_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), po_id),
        )


def needs_rebuild(line: PurchaseOrderLineItem, job: Job, traveler: JobTraveler) -> bool:
    return (
        job.part_build_id != line.part_build_id
        or any((item.part_number, item.revision) != (line.part_number, line.revision)
               for item in (job, traveler))
    )


def _source(connection: sqlite3.Connection, po_id: str, line_id: str) -> tuple:
    """Capture the entire relevant source so concurrent edits cannot be acknowledged blindly."""
    result = []
    job_tree = """WITH RECURSIVE tree(id) AS (
        SELECT id FROM jobs WHERE purchase_order_id=? AND purchase_order_line_item_id=?
        UNION SELECT child.id FROM jobs child JOIN tree parent ON child.parent_job_id=parent.id
    )"""
    build_tree = """WITH RECURSIVE tree(id) AS (
        SELECT part_build_id FROM purchase_order_line_items WHERE id=? AND part_build_id IS NOT NULL
        UNION SELECT e.component_build_id FROM part_build_expenses e
        JOIN tree parent ON e.part_build_id=parent.id WHERE e.component_build_id IS NOT NULL
    )"""
    for query, parameters in (
        ("SELECT * FROM purchase_orders WHERE id=?", (po_id,)),
        ("SELECT * FROM purchase_order_line_items WHERE id=? AND purchase_order_id=?", (line_id, po_id)),
        (f"{job_tree} SELECT * FROM jobs WHERE id IN (SELECT id FROM tree)", (po_id, line_id)),
        (f"{job_tree} SELECT * FROM job_travelers WHERE job_id IN (SELECT id FROM tree)", (po_id, line_id)),
        (f"{job_tree} SELECT * FROM job_traveler_operation_steps WHERE traveler_id IN "
         "(SELECT id FROM job_travelers WHERE job_id IN (SELECT id FROM tree))", (po_id, line_id)),
        (f"{job_tree} SELECT * FROM job_purchased_component_requirements WHERE parent_job_id IN (SELECT id FROM tree)",
         (po_id, line_id)),
        (f"{build_tree} SELECT * FROM part_builds WHERE id IN (SELECT id FROM tree)", (line_id,)),
        (f"{build_tree} SELECT * FROM part_build_steps WHERE part_build_id IN (SELECT id FROM tree)", (line_id,)),
        (f"{build_tree} SELECT * FROM part_build_expenses WHERE part_build_id IN (SELECT id FROM tree)", (line_id,)),
    ):
        result.append(tuple(tuple(row) for row in connection.execute(
            query + " ORDER BY id", parameters,
        )))
    result.append(tuple(tuple(row) for row in connection.execute(
        """SELECT parent.id, parent.po_number FROM purchase_orders parent
        JOIN purchase_orders release ON release.blanket_order_id=parent.id
        WHERE release.id=?""", (po_id,),
    )))
    result.append(tuple(tuple(row) for row in connection.execute(
        "SELECT name, value_add FROM operation_rates ORDER BY name",
    )))
    return tuple(result)


def reuse_component_jobs(
    tree: JobTree, existing_root: Job, *,
    received_overrides: dict[tuple[str, ...], bool] | None = None,
) -> None:
    tree.job.entity_id = existing_root.entity_id
    tree.job.status = existing_root.status

    def reuse_node(node: JobTree, old_job: Job, *, preserve_steps: bool) -> None:
        old_children = JobStore.children(old_job.entity_id)
        unmatched = {child.part_build_id: child for child in old_children}
        node.job.entity_id = old_job.entity_id
        node.job.status = old_job.status
        node.traveler.job_id = old_job.entity_id
        saved_travelers = JobTravelerStore.list_for_job(old_job.entity_id)
        if len(saved_travelers) == 1:
            node.traveler.entity_id = saved_travelers[0].entity_id
            if preserve_steps:
                node.traveler.operation_steps = saved_travelers[0].operation_steps
        received = {
            item.source_expense_id: item
            for item in JobStore.purchased_requirements(old_job.entity_id)
        }
        for requirement in node.purchased_requirements:
            requirement.parent_job_id = old_job.entity_id
            saved = received.get(requirement.source_expense_id)
            if saved:
                requirement.entity_id = saved.entity_id
                requirement.received = saved.received
            requirement.received = (received_overrides or {}).get(
                (*node.component_path, requirement.source_expense_id), requirement.received,
            )
        kept: set[str] = set()
        for child_node in node.children:
            old_child = unmatched.pop(child_node.job.part_build_id, None)
            child_node.job.parent_job_id = node.job.entity_id
            if old_child is None:
                continue
            kept.add(old_child.entity_id)
            reuse_node(child_node, old_child, preserve_steps=(
                (child_node.job.part_number, child_node.job.revision) == (old_child.part_number, old_child.revision)
            ))
        node.removed_job_ids.extend(
            child.entity_id for child in old_children if child.entity_id not in kept
        )

    reuse_node(tree, existing_root, preserve_steps=False)


def build_review_tree(
    po: PurchaseOrder, line: PurchaseOrderLineItem, build: PartBuild, *,
    existing_job: Job | None = None, existing_traveler: JobTraveler | None = None,
    due_date_overrides: dict[tuple[str, ...], str] | None = None,
    received_overrides: dict[tuple[str, ...], bool] | None = None,
) -> JobTree:
    overrides: dict[tuple[str, ...], str] = {}
    if existing_job is not None:
        with open_connection() as connection:
            ensure_schema(connection)
            saved = connection.execute(
                """WITH RECURSIVE tree(id) AS (
                       SELECT id FROM jobs WHERE id=?
                       UNION SELECT child.id FROM jobs child JOIN tree ON child.parent_job_id=tree.id
                   ) SELECT * FROM jobs WHERE id IN (SELECT id FROM tree)""",
                (existing_job.entity_id,),
            ).fetchall()
        children: dict[str, list[sqlite3.Row]] = {}
        for row in saved:
            children.setdefault(row["parent_job_id"], []).append(row)
        pending = [(existing_job.entity_id, ())]
        visited: set[str] = set()
        while pending:
            job_id, path = pending.pop()
            if job_id in visited:
                raise ValueError("The saved job hierarchy contains a cycle.")
            visited.add(job_id)
            for child in children.get(job_id, []):
                child_path = (*path, child["part_build_id"])
                if child["due_date_override"]:
                    overrides[child_path] = child["due_date"]
                pending.append((child["id"], child_path))
    overrides.update(due_date_overrides or {})
    tree = build_job_tree(
        build, line.quantity, line.due_date, po.customer, po.po_number, po.entity_id, line.entity_id,
        due_date_overrides=overrides, received_overrides=received_overrides,
    )
    if existing_job is not None and existing_traveler is not None:
        if not needs_rebuild(line, existing_job, existing_traveler):
            tree.traveler.operation_steps = existing_traveler.operation_steps
        reuse_component_jobs(tree, existing_job, received_overrides=received_overrides)
        tree.traveler.entity_id = existing_traveler.entity_id
    return tree


def tree_changes(po_id: str, line_id: str) -> list[str]:
    return _order_tree_changes(po_id).get(line_id, [])


def _order_tree_changes(po_id: str) -> dict[str, list[str]]:
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        connection.execute("BEGIN")
        return _sync_issues(connection, po_id)


def source_version(po_id: str, line_id: str) -> tuple:
    # Initialize legacy/default classifications before capturing the reviewed snapshot.
    with open_connection() as connection:
        ensure_schema(connection)
        initialized = connection.execute(
            "SELECT 1 FROM operation_rate_settings WHERE id=1",
        ).fetchone() is not None
        connection.commit()
        if initialized:
            connection.execute("BEGIN")
            return _source(connection, po_id, line_id)
    OperationRates().load()
    with open_connection() as connection:
        connection.execute("BEGIN")
        return _source(connection, po_id, line_id)


def review_stamp(version: tuple | list) -> str:
    """Keep the internal row snapshot off the wire and out of new drafts."""
    return sha256(json.dumps(version, allow_nan=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _matches_version(current: tuple, reviewed: str | tuple) -> bool:
    return review_stamp(current) == reviewed if isinstance(reviewed, str) else current == reviewed


def review_line(
    po_id: str, line_id: str, traveler_id: str | None = None, *,
    reviewed_version: str | None = None, due_date_overrides: dict[tuple[str, ...], str] | None = None,
    received_overrides: dict[tuple[str, ...], bool] | None = None,
) -> LineReview:
    before = source_version(po_id, line_id)
    version = review_stamp(before)
    if reviewed_version is not None and version != reviewed_version:
        raise ValueError("The PO, part build or traveler changed since review. Refresh and review it again.")
    po, line = load_line(po_id, line_id)
    result = _review_details(po, line, version, traveler_id, due_date_overrides, received_overrides)
    if source_version(po_id, line_id) != before:
        raise ValueError("Records changed while loading. Refresh to review the latest data.")
    return result


def _review_details(
    po: PurchaseOrder, line: PurchaseOrderLineItem, version: str, traveler_id: str | None = None,
    due_date_overrides: dict[tuple[str, ...], str] | None = None,
    received_overrides: dict[tuple[str, ...], bool] | None = None, *, batch_changes: list[str] | None = None,
    job_lines: set[str] | None = None,
) -> LineReview:
    po_id, line_id = po.entity_id, line.entity_id
    try:
        build = build_for_line(line)
    except ValueError:
        # A missing or mismatched build can be repaired from the review screen.
        build = None
    choices = JobTravelerStore.list_for_po_line(po_id, line_id)
    candidates = matching_builds(line) if build is None and batch_changes is None else []
    result = LineReview(po, version, build, choices, candidates)
    if traveler_id is None and len(choices) == 1:
        traveler_id = str(choices[0]["id"])
    if traveler_id is not None:
        if traveler_id not in {row["id"] for row in choices}:
            raise ValueError("The requested traveler is not linked to this PO line.")
        traveler = JobTravelerStore.load(traveler_id)
        job = JobStore.load(traveler.job_id) if traveler else None
        if traveler is None or job is None:
            raise ValueError("The saved job/traveler is no longer available.")
        result.job, result.traveler = job, traveler
        changes = tree_changes(po_id, line_id) if batch_changes is None else batch_changes
        result.changes = sorted(set(differences(po, line, job, traveler) + changes))
    elif not choices and (
        line_id in job_lines if job_lines is not None else any(
            row["purchase_order_line_item_id"] == line_id for row in JobStore.list_for_purchase_order(po_id)
        )
    ):
        raise ValueError("This line has a saved job but no traveler. Repair the record before creating another job.")
    if build is not None and (not choices or result.job is not None):
        result.tree = build_review_tree(
            po, line, build, existing_job=result.job, existing_traveler=result.traveler,
            due_date_overrides=due_date_overrides, received_overrides=received_overrides,
        )
    return result


def _component_structure_changed(tree: JobTree) -> bool:
    """Compare per-assembly requirements, not totals or dates inherited from the PO."""
    def manufactured(job: Job) -> tuple:
        return job.entity_id, job.part_build_id, job.part_number, job.revision, job.quantity_per_parent

    def purchased(item: PurchasedComponentRequirement) -> tuple:
        return item.source_expense_id, item.name, item.quantity_per_parent

    pending = [tree]
    while pending:
        node = pending.pop()
        if node.removed_job_ids:
            return True
        children = JobStore.children(node.job.entity_id)
        if sorted(map(manufactured, children)) != sorted(manufactured(child.job) for child in node.children):
            return True
        requirements = JobStore.purchased_requirements(node.job.entity_id)
        if sorted(map(purchased, requirements)) != sorted(map(purchased, node.purchased_requirements)):
            return True
        pending.extend(node.children)
    return False


def _batch_line(line: PurchaseOrderLineItem, label: str, review: LineReview) -> BatchLine:
    def skip(reason: str) -> BatchLine:
        return BatchLine(line.entity_id, label, SKIP, reason)

    if review.job is None and len(review.choices) > 1:
        return skip("Several saved travelers - choose one in Job Builder.")
    if review.build is None or review.tree is None:
        return skip("No usable part build - open the line and use Relink Part Build.")
    if review.traveler is None:
        obsolete = [build for build, _ in review.build.component_requirements() if build.is_obsolete]
        if obsolete:
            parts = ", ".join(f"{build.part_number} Rev {build.revision or '-'}" for build in obsolete)
            return skip(f"Uses obsolete {parts} - create it by hand.")
        return BatchLine(line.entity_id, label, CREATE, "No traveler yet.", review.version)
    if not review.changes:
        return BatchLine(line.entity_id, label, PDF_ONLY, "Traveler matches the PO.", review.version, job=review.job)
    if review.job is None or needs_rebuild(line, review.job, review.traveler):
        return skip("Part, revision or part build changed - review and update it by hand.")
    if _component_structure_changed(review.tree):
        return skip("Manufactured or purchased components changed - review and update it by hand.")
    return BatchLine(line.entity_id, label, UPDATE, "Out of sync: " + ", ".join(review.changes) + ".",
                     review.version, review.traveler.entity_id)


def review_batch(po_id: str) -> BatchPlan:
    """Bracket the shared sync scan and each line decision with the same source checks as manual review."""
    order = load_production_order(po_id)
    versions: dict[str, str] = {}
    unavailable: dict[str, str] = {}
    for line in order.line_items:
        try:
            versions[line.entity_id] = review_stamp(source_version(po_id, line.entity_id))
        except (OSError, RuntimeError, ValueError) as error:
            unavailable[line.entity_id] = str(error)
    changes = _order_tree_changes(po_id)
    job_lines = {row["purchase_order_line_item_id"] for row in JobStore.list_for_purchase_order(po_id)}
    plan = []
    for line in order.line_items:
        key = line.entity_id
        label = f"{line.part_number} Rev {line.revision or '-'}  x{line.quantity}  due {line.due_date}"
        if key in unavailable:
            plan.append(BatchLine(key, label, SKIP, unavailable[key]))
            continue
        try:
            with open_connection() as connection:
                require_active_line(connection, key)
            review = _review_details(
                order, line, versions[key], batch_changes=changes.get(key, []), job_lines=job_lines,
            )
            item = _batch_line(line, label, review)
            if review_stamp(source_version(po_id, key)) != versions[key]:
                raise ValueError("Records changed while loading. Refresh to review the latest data.")
        except (OSError, RuntimeError, ValueError) as error:
            item = BatchLine(key, label, SKIP, str(error))
        plan.append(item)
    if load_production_order(po_id) != order:
        reason = "The PO changed during preview. Refresh and run the batch again."
        plan = [BatchLine(item.line_id, item.label, SKIP, reason) for item in plan]
    return BatchPlan(order, plan)


def save_reviewed(
    po_id: str, line_id: str, traveler_id: str | None = None, *, reviewed_version: str | tuple,
    due_date_overrides: dict[tuple[str, ...], str] | None = None,
    received_overrides: dict[tuple[str, ...], bool] | None = None,
    allow_component_removal: bool = False,
) -> tuple[Job, JobTraveler]:
    """Create once or update the explicitly reviewed saved traveler under a write lock."""
    before = source_version(po_id, line_id)
    if not _matches_version(before, reviewed_version):
        raise ValueError("The PO, part build or traveler changed since review. Refresh and review it again.")
    po, line = load_line(po_id, line_id)
    if line.quantity <= 0:
        raise ValueError("The PO line must have a positive quantity.")
    validate_due_date(line.due_date)
    build = build_for_line(line)
    job = traveler = None
    if traveler_id:
        traveler = JobTravelerStore.load(traveler_id)
        job = JobStore.load(traveler.job_id) if traveler else None
        if traveler is None or job is None:
            raise ValueError("The saved job/traveler no longer exists.")
        if (job.purchase_order_id, job.purchase_order_line_item_id) != (po_id, line_id):
            raise ValueError("This traveler belongs to a different PO line.")
    else:
        if JobTravelerStore.list_for_po_line(po_id, line_id) or any(
            row["purchase_order_line_item_id"] == line_id for row in JobStore.list_for_purchase_order(po_id)
        ):
            raise ValueError("A job already exists for this PO line. Refresh and review it instead of creating a copy.")
    tree = build_review_tree(
        po, line, build, existing_job=job, existing_traveler=traveler,
        due_date_overrides=due_date_overrides, received_overrides=received_overrides,
    )
    if traveler is not None:
        tree.traveler.entity_id = traveler.entity_id
    job, traveler = tree.job, tree.traveler
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        begin_write(connection)
        if _source(connection, po_id, line_id) != before:
            raise ValueError("The PO, part build or traveler changed during this action. Refresh and try again.")
        _save_job_tree_with_connection(
            connection, tree, as_new=not bool(traveler_id),
            allow_component_removal=allow_component_removal,
            received_overrides=received_overrides,
        )
    return job, traveler


def require_current(traveler_id: str) -> tuple[Job, JobTraveler]:
    traveler = JobTravelerStore.load(traveler_id)
    job = JobStore.load(traveler.job_id) if traveler else None
    if traveler is None or job is None:
        raise ValueError("Create a saved traveler for this job before printing.")
    if job.parent_job_id:
        parent = JobStore.load(job.parent_job_id)
        root = JobStore.top_level(job.entity_id)
        if parent is None or root is None or not root.purchase_order_line_item_id:
            raise ValueError("This component job has no valid assembly PO-line relationship.")
        root_travelers = JobTravelerStore.list_for_job(root.entity_id)
        if len(root_travelers) != 1:
            raise ValueError("The assembly needs exactly one saved traveler before its component can be used.")
        po, line = load_line(root.purchase_order_id, root.purchase_order_line_item_id)
        changes = differences(po, line, root, root_travelers[0])
        build_for_line(line)
        changes.extend(tree_changes(po.entity_id, line.entity_id))
        build = PartBuildStore.load(job.part_build_id) if job.part_build_id else None
        if job.purchase_order_line_item_id or job.purchase_order_id != root.purchase_order_id:
            changes.append("component order link")
        if job.quantity != parent.quantity * job.quantity_per_parent:
            changes.append("component quantity")
        if (job.part_number, job.revision) != (traveler.part_number, traveler.revision):
            changes.append("component traveler part/revision")
        if (job.quantity, job.due_date, job.customer, job.po_number) != (
            traveler.quantity, traveler.due_date, traveler.customer, traveler.po_number,
        ):
            changes.append("component traveler header")
        if build is None or (job.part_number, job.revision) != (build.part_number, build.revision):
            changes.append("component part build")
        if changes:
            raise ValueError("Component traveler is OUT OF SYNC: " + ", ".join(changes)
                             + ". Update the assembly traveler before using it.")
        return job, traveler
    po, line = load_line(job.purchase_order_id, job.purchase_order_line_item_id)
    changes = differences(po, line, job, traveler)
    build_for_line(line)
    changes.extend(tree_changes(po.entity_id, line.entity_id))
    if changes:
        raise ValueError("Traveler is OUT OF SYNC with the PO: " + ", ".join(changes)
                         + ". Review and Update Traveler before printing.")
    return job, traveler


def require_invoiceable(job: Job, *, top_level_job: Callable[[str], Job | None] | None = None) -> None:
    if not job.parent_job_id:
        return
    find_assembly = JobStore.top_level if top_level_job is None else top_level_job
    assembly = find_assembly(job.entity_id)
    if assembly is None:
        raise ValueError("This component job has no valid assembly job.")
    raise ValueError(
        f"{job.part_number} Rev {job.revision} is a component of assembly "
        f"{assembly.part_number} Rev {assembly.revision}. Scan the assembly traveler to invoice the PO line."
    )


def out_of_sync_lines(connection: sqlite3.Connection, po_id: str | None = None) -> set[str]:
    """Use the caller's read snapshot; no schema writes or per-line store calls."""
    return set(_sync_issues(connection, po_id))


def _sync_issues(connection: sqlite3.Connection, po_id: str | None) -> dict[str, list[str]]:
    tables = table_names(connection)
    if not {"jobs", "job_travelers"}.issubset(tables):
        return {}

    def grouped(table: str, key: str) -> dict[str, list[sqlite3.Row]]:
        result: dict[str, list[sqlite3.Row]] = {}
        for row in connection.execute(f"SELECT * FROM {table}"):
            result.setdefault(row[key], []).append(row)
        return result

    jobs = connection.execute("SELECT * FROM jobs").fetchall()
    roots: dict[str, list[sqlite3.Row]] = {}
    children: dict[str, list[sqlite3.Row]] = {}
    for job in jobs:
        roots.setdefault(job["purchase_order_line_item_id"], []).append(job)
        children.setdefault(job["parent_job_id"], []).append(job)
    travelers = grouped("job_travelers", "job_id")
    builds = {row["id"]: row for row in connection.execute("SELECT id,part_number,revision FROM part_builds")}
    expenses = grouped("part_build_expenses", "part_build_id")
    requirements = grouped("job_purchased_component_requirements", "parent_job_id")
    closeout_quantities = closeout_line_quantities(connection, po_id)
    result: dict[str, list[str]] = {}
    for line in connection.execute(
        """SELECT l.*,p.customer,p.po_number FROM purchase_order_line_items l
           JOIN purchase_orders p ON p.id=l.purchase_order_id
           WHERE (CAST(? AS TEXT) IS NULL OR p.id=?)""",
        (po_id, po_id),
    ):
        issues: set[str] = set()

        def compare(job: sqlite3.Row, build_id: str, quantity: int, units: int,
                    parent_id: str, due: str, ancestors: tuple[str, ...]) -> None:
            build = builds.get(build_id)
            if build is None or build_id in ancestors:
                issues.add("component part build")
                return
            expected = {
                "part_build_id": build_id, "part_number": build["part_number"], "revision": build["revision"],
                "quantity": quantity, "quantity_per_parent": units, "parent_job_id": parent_id,
                "purchase_order_id": line["purchase_order_id"],
                "purchase_order_line_item_id": "" if parent_id else line["id"],
                "customer": line["customer"], "po_number": line["po_number"],
            }
            if any(job[key] != value for key, value in expected.items()):
                issues.add("component job structure")
            if parent_id and job["due_date_override"]:
                due = job["due_date"]
            if job["due_date"] != due:
                issues.add("component due dates")
            saved_travelers = travelers.get(job["id"], [])
            if len(saved_travelers) != 1 or any(
                any(traveler[key] != job[key] for key in HEADER_FIELDS) for traveler in saved_travelers
            ):
                issues.add("component travelers")
            expected_children: dict[str, int] = {}
            expected_requirements = {}
            for expense in expenses.get(build_id, []):
                if expense["component_build_id"] is not None:
                    try:
                        count = component_quantity(expense["component_quantity"])
                    except ValueError:
                        issues.add("component job structure")
                        continue
                    child_id = expense["component_build_id"]
                    expected_children[child_id] = expected_children.get(child_id, 0) + count
                if expense["package_quantity"] > 0 and expense["assembly_quantity"] > 0:
                    expected_requirements[expense["id"]] = (
                        expense["name"], expense["assembly_quantity"], quantity * expense["assembly_quantity"],
                    )
            actual_requirements = {
                item["source_expense_id"]: (item["name"], item["quantity_per_parent"], item["required_quantity"])
                for item in requirements.get(job["id"], [])
            }
            if expected_requirements != actual_requirements:
                issues.add("purchased component requirements")
            actual_children = children.get(job["id"], [])
            if len(actual_children) != len(expected_children) or {
                child["part_build_id"] for child in actual_children
            } != set(expected_children):
                issues.add("component job structure")
            for child in actual_children:
                child_units = expected_children.get(child["part_build_id"])
                if child_units is None:
                    continue
                try:
                    child_due = (date.fromisoformat(due) - timedelta(days=5)).isoformat()
                except (ValueError, OverflowError):
                    issues.add("component due dates")
                    continue
                compare(child, child["part_build_id"], quantity * child_units, child_units,
                        job["id"], child_due, (*ancestors, build_id))

        for job in roots.get(line["id"], []):
            quantity = closeout_quantities.get(line["id"], line["quantity"])
            if any(job[name] != (quantity if name == "quantity" else line[name]) for name in HEADER_FIELDS):
                issues.add("PO header")
            compare(job, line["part_build_id"], quantity, 1, "", line["due_date"], ())
        if issues:
            result[line["id"]] = sorted(issues)
    return result
