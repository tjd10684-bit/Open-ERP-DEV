"""Persist reviewed board routes without rewriting travelers, POs or invoices."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

from qms_common.database import Connection, DatabaseError
from job_traveler.po_review import out_of_sync_lines
from part_builder.operation_rates import default_routing_minutes, validate_routing_minutes
from part_builder.part_model import SUB_COMPONENT_OP_TYPE

from .board_model import (
    FINISHED_STAGES, FIXED_STAGES, INVOICE_STAGES, BoardCard, BoardStep, STAGES, estimated_minutes, suggested_station,
)
from po_builder.persistence import require_active_line

from .schedule_model import ScheduleRow
from .capacity import Machine, machine_from_record
from .board_schema import board_stages as _stages
from .board_schema import migrate_board_stages
from .persistence import board_connection as _connection, component_schedule_rows

TABLES = ("shop_board_stages", "shop_board_cards", "shop_board_steps", "shop_board_events")


class BoardStoreActions(Protocol):
    def load_state(
        self, rows: list[ScheduleRow],
    ) -> tuple[tuple[str, ...], list[BoardCard], list[Machine]]: ...
    def proposal(self, card: BoardCard) -> tuple[str, list[BoardStep], str]: ...
    def review(self, card: BoardCard, source: str, steps: list[BoardStep]) -> None: ...
    def advance(self, card: BoardCard, through: int | None = None) -> None: ...
    def relocate(self, card: BoardCard, station: str) -> None: ...
    def undo(self, card: BoardCard) -> None: ...
    def assign_machines(self, card: BoardCard, choices: dict[int, str]) -> None: ...
    def add_station(self, name: str) -> None: ...
    def history(self, card: BoardCard) -> list[str]: ...


def validate_restored_board(connection: sqlite3.Connection) -> None:
    migrate_board_stages(connection)
    stages = _stages(connection)
    for record in connection.execute("SELECT * FROM shop_board_machines"):
        try:
            machine = machine_from_record(record)
            if machine.station and (machine.station not in stages or machine.station in FIXED_STAGES):
                raise ValueError("Machine must belong to an existing work-center type.")
        except ValueError as error:
            raise DatabaseError(f"Machine capacity export: {error}") from error
    if not set(STAGES).issubset(stages):
        raise DatabaseError("Shop board export is missing required columns.")
    if len({stage.casefold() for stage in stages}) != len(stages) or any(
        not stage.strip() or stage != stage.strip() or len(stage) > 40 for stage in stages
    ):
        raise DatabaseError("Shop board export contains invalid or duplicate column names.")
    cards = {row["line_id"]: row for row in connection.execute("SELECT * FROM shop_board_cards")}
    steps_by_card = {}
    for step in connection.execute("SELECT * FROM shop_board_steps ORDER BY line_id,position"):
        if step["line_id"] not in cards or step["station"] not in stages or step["station"] in FIXED_STAGES:
            raise DatabaseError("Shop board export has an invalid operation/card/work-center relationship.")
        steps_by_card.setdefault(step["line_id"], []).append(step)
    for line_id, card in cards.items():
        steps = steps_by_card.get(line_id, [])
        if (card["location"] not in stages or len(card["source"]) != 64
                or any(char not in "0123456789abcdef" for char in card["source"])
                or not steps or [step["position"] for step in steps] != list(range(len(steps)))):
            raise DatabaseError("Shop board export contains an invalid card or operation sequence.")
        unfinished = False
        for step in steps:
            if unfinished and step["completed"]:
                raise DatabaseError("Shop board export has completed operations after unfinished operations.")
            unfinished = unfinished or not step["completed"]
        if unfinished and card["location"] in FINISHED_STAGES:
            raise DatabaseError("Shop board export marks unfinished work Complete, Invoiced or Delivered.")
    stations = {(step["line_id"], step["position"]): step["station"]
                for steps in steps_by_card.values() for step in steps}
    machine_stations = {row["id"]: row["station"] for row in connection.execute(
        "SELECT id,station FROM shop_board_machines")}
    for assignment in connection.execute("SELECT * FROM shop_board_assignments"):
        station = stations.get((assignment["line_id"], assignment["position"]))
        if station is None or machine_stations.get(assignment["machine_id"]) != station:
            raise DatabaseError("Shop board export assigns an operation to a missing or wrong-type machine.")


ASSIGNMENT_TABLE = "shop_board_assignments"


@dataclass
class _BoardSnapshot:
    lines: dict[str, sqlite3.Row]
    jobs: dict[str, list[sqlite3.Row]]
    component_jobs: dict[str, sqlite3.Row]
    job_ids: set[str]
    root_line_by_job: dict[str, str]
    out_of_sync: set[str]
    builds: dict[str, sqlite3.Row]
    build_steps: dict[str, list[sqlite3.Row]]
    travelers: dict[str, list[sqlite3.Row]]
    operations: dict[str, list[sqlite3.Row]]
    centers: dict[str, str]
    routing_minutes: dict[str, float]
    cards: dict[str, sqlite3.Row]
    steps: dict[str, list[sqlite3.Row]]
    assignments: dict[str, dict[int, str]]

    @classmethod
    def load(
        cls, connection: sqlite3.Connection, line_ids: list[str], rows: list[ScheduleRow],
    ) -> "_BoardSnapshot":
        def fetch(sql, identities):
            result = []
            for start in range(0, len(identities), 400):
                batch = identities[start:start + 400]
                result.extend(connection.execute(sql.format(",".join("?" for _ in batch)), batch).fetchall())
            return result

        def grouped(rows, key):
            result = {}
            for row in rows:
                result.setdefault(row[key], []).append(row)
            return result

        lines = fetch("""SELECT l.*,p.customer,p.po_number,p.order_type FROM purchase_order_line_items l
                         JOIN purchase_orders p ON p.id=l.purchase_order_id WHERE l.id IN ({})""", line_ids)
        jobs = fetch("""SELECT id,quantity,part_number,revision,customer,po_number,due_date,part_build_id,
                        purchase_order_id,purchase_order_line_item_id FROM jobs
                        WHERE purchase_order_line_item_id IN ({}) ORDER BY id""", line_ids)
        component_ids = [row.job_id for row in rows if row.is_component_job]
        component_jobs = fetch("SELECT * FROM jobs WHERE id IN ({})", component_ids)
        parents = fetch("SELECT id FROM jobs WHERE id IN ({})", list({job["parent_job_id"] for job in component_jobs}))
        build_ids = list({line["part_build_id"] for line in lines if line["part_build_id"]}
                         | {job["part_build_id"] for job in component_jobs if job["part_build_id"]})
        builds = fetch("SELECT id,part_number,revision FROM part_builds WHERE id IN ({})", build_ids)
        build_steps = fetch("SELECT * FROM part_build_steps WHERE part_build_id IN ({}) ORDER BY position", build_ids)
        travelers = fetch("SELECT * FROM job_travelers WHERE job_id IN ({}) ORDER BY id",
                          list({job["id"] for job in (*jobs, *component_jobs)}))
        operations = fetch("""SELECT * FROM job_traveler_operation_steps
                              WHERE traveler_id IN ({}) AND step_kind='operation' ORDER BY position""",
                           [traveler["id"] for traveler in travelers])
        cards = fetch("SELECT * FROM shop_board_cards WHERE line_id IN ({})", line_ids)
        steps = fetch("SELECT * FROM shop_board_steps WHERE line_id IN ({}) ORDER BY position", line_ids)
        assignments: dict[str, dict[int, str]] = {}
        for row in fetch("SELECT * FROM shop_board_assignments WHERE line_id IN ({})", line_ids):
            assignments.setdefault(row["line_id"], {})[row["position"]] = row["machine_id"]
        rates = connection.execute("SELECT name,work_center,routing_minutes FROM operation_rates").fetchall()
        centers = {row["name"].strip().casefold(): row["work_center"] for row in rates}
        routing_minutes = {row["name"].strip().casefold(): validate_routing_minutes(row["routing_minutes"]) for row in rates}
        return cls({row["id"]: row for row in lines}, grouped(jobs, "purchase_order_line_item_id"),
                   {row["id"]: row for row in component_jobs},
                   {row["id"] for row in (*jobs, *component_jobs, *parents)},
                   {row.job_id: row.root_line_id for row in rows if row.is_component_job},
                   out_of_sync_lines(connection),
                   {row["id"]: row for row in builds}, grouped(build_steps, "part_build_id"),
                   grouped(travelers, "job_id"), grouped(operations, "traveler_id"), centers, routing_minutes,
                   {row["line_id"]: row for row in cards}, grouped(steps, "line_id"), assignments)


def _source(connection: sqlite3.Connection, line_id: str,
            snapshot: _BoardSnapshot | None = None) -> tuple[str, list[BoardStep], str]:
    if snapshot and line_id not in snapshot.lines:
        component = snapshot.component_jobs.get(line_id)
    else:
        component = None
    if component is not None:
        return _component_source(connection, line_id, component, snapshot)
    if snapshot is None:
        component = connection.execute(
            "SELECT * FROM jobs WHERE id=? AND parent_job_id!=''", (line_id,),
        ).fetchone()
        if component is not None:
            return _component_source(connection, line_id, component, snapshot)
    line = snapshot.lines.get(line_id) if snapshot else connection.execute(
        """SELECT l.*, p.customer, p.po_number, p.order_type FROM purchase_order_line_items l
           JOIN purchase_orders p ON p.id=l.purchase_order_id WHERE l.id=?""", (line_id,),
    ).fetchone()
    if line is None or line["order_type"] == "Blanket":
        raise ValueError("This production PO line no longer exists. Refresh the board.")
    jobs = snapshot.jobs.get(line_id, []) if snapshot else connection.execute(
        """SELECT id, quantity, part_number, revision, customer, po_number, due_date, part_build_id, purchase_order_id
           FROM jobs WHERE purchase_order_line_item_id=? ORDER BY id""",
        (line_id,),
    ).fetchall()
    source_kind = "Part Build"
    build_steps = snapshot.build_steps.get(line["part_build_id"], []) if snapshot else connection.execute(
        "SELECT * FROM part_build_steps WHERE part_build_id=? ORDER BY position", (line["part_build_id"],),
    ).fetchall()
    build_ops = [step for step in build_steps if step["op_type"].strip()
                 and step["op_type"].strip().casefold() != SUB_COMPONENT_OP_TYPE.casefold()]
    operations = build_ops
    traveler_id = ""
    warning = ""
    build = snapshot.builds.get(line["part_build_id"]) if snapshot else connection.execute(
        "SELECT part_number,revision FROM part_builds WHERE id=?", (line["part_build_id"],),
    ).fetchone()
    if build is not None and (build["part_number"], build["revision"]) != (line["part_number"], line["revision"]):
        warning = "The linked Part Build has a different part/revision. Correct the link in Job Builder first."
    if len(jobs) > 1:
        warning = "Multiple jobs on this PO line: review in Job Builder; one route cannot represent separate runs."
    elif jobs:
        job = jobs[0]
        travelers = snapshot.travelers.get(job["id"], []) if snapshot else connection.execute(
            "SELECT * FROM job_travelers WHERE job_id=? ORDER BY id", (job["id"],),
        ).fetchall()
        if len(travelers) != 1:
            warning = "This job needs exactly one saved traveler before its route can be reviewed."
        else:
            traveler = travelers[0]
            traveler_id = traveler["id"]
            source_kind = "Traveler"
            operations = snapshot.operations.get(traveler_id, []) if snapshot else connection.execute(
                """SELECT * FROM job_traveler_operation_steps
                   WHERE traveler_id=? AND step_kind='operation' ORDER BY position""", (traveler_id,),
            ).fetchall()
            if any((item["part_number"], item["revision"], item["quantity"]) != (
                line["part_number"], line["revision"], line["quantity"],
            ) for item in (job, traveler)):
                warning = "Traveler header differs from the PO line. Update it in Job Builder first."
            if any((item["customer"], item["po_number"], item["due_date"]) != (
                line["customer"], line["po_number"], line["due_date"],
            ) for item in (job, traveler)) or job["part_build_id"] != line["part_build_id"] or (
                job["purchase_order_id"] != line["purchase_order_id"]
            ):
                warning = "Traveler is out of sync with the PO line. Update it in Job Builder first."
    mismatches = snapshot.out_of_sync if snapshot else out_of_sync_lines(connection, line["purchase_order_id"])
    if line_id in mismatches:
        warning = warning or "Assembly job tree is out of sync. Update the traveler in Job Builder first."
    signature = [(op["position"], op["op_type"], op["description"]) for op in operations]
    timing_matches = [(op["op_type"], op["description"]) for op in operations] == [
        (op["op_type"], op["description"]) for op in build_ops
    ]
    if not timing_matches and any(op["work_center"] for op in build_ops) and not warning:
        warning = ("Traveler route differs from Part Build; operation work-center overrides cannot be matched. "
                   "Reconcile the routes in Job Builder before review.")
    if snapshot:
        centers, routing_minutes = snapshot.centers, snapshot.routing_minutes
    else:
        rates = connection.execute("SELECT name,work_center,routing_minutes FROM operation_rates").fetchall()
        centers = {row["name"].strip().casefold(): row["work_center"] for row in rates}
        routing_minutes = {row["name"].strip().casefold(): validate_routing_minutes(row["routing_minutes"]) for row in rates}
    steps = []
    for index, op in enumerate(operations):
        override = build_ops[index]["work_center"] if timing_matches else ""
        station = override or centers.get(op["op_type"].strip().casefold(), suggested_station(op["op_type"]))
        minutes = None
        if timing_matches:
            raw = estimated_minutes(build_ops[index]["total_minutes"])
            minutes = raw if raw else routing_minutes.get(
                op["op_type"].strip().casefold(), default_routing_minutes(op["op_type"], station)
            )
        steps.append(BoardStep(
            station, op["op_type"], op["description"], minutes,
            operation_number=op["position"] + 1,
        ))
    payload = [line["purchase_order_id"], line["part_number"], line["revision"], line["quantity"],
               line["part_build_id"], line["customer"], source_kind, traveler_id, signature,
               [tuple(job[key] for key in (
                   "id", "quantity", "part_number", "revision", "customer", "po_number", "due_date",
                   "part_build_id", "purchase_order_id",
               )) for job in jobs], warning]
    # Type defaults affect new reviews, not already reviewed production routes.
    if timing_matches and any(op["work_center"] for op in build_ops):
        payload.append([op["work_center"] for op in build_ops])
    source = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    if not operations and not warning:
        warning = "No saved operations. Add a Part Build or traveler route first."
    return source, steps, warning


def _component_source(
    connection: sqlite3.Connection, job_id: str, job: sqlite3.Row,
    snapshot: _BoardSnapshot | None,
) -> tuple[str, list[BoardStep], str]:
    parent_exists = job["parent_job_id"] in snapshot.job_ids if snapshot else connection.execute(
        "SELECT id FROM jobs WHERE id=?", (job["parent_job_id"],),
    ).fetchone() is not None
    warning = ""
    if not parent_exists or job["purchase_order_line_item_id"]:
        warning = "This component job has no valid parent job or is incorrectly linked to a PO line."
    build_steps = snapshot.build_steps.get(job["part_build_id"], []) if snapshot else connection.execute(
        "SELECT * FROM part_build_steps WHERE part_build_id=? ORDER BY position", (job["part_build_id"],),
    ).fetchall()
    build_ops = [step for step in build_steps if step["op_type"].strip()
                 and step["op_type"].strip().casefold() != SUB_COMPONENT_OP_TYPE.casefold()]
    build = snapshot.builds.get(job["part_build_id"]) if snapshot else connection.execute(
        "SELECT part_number,revision FROM part_builds WHERE id=?", (job["part_build_id"],),
    ).fetchone()
    if build is None or (build["part_number"], build["revision"]) != (job["part_number"], job["revision"]):
        warning = "Component job differs from its Part Build. Update the assembly traveler first."
    if snapshot:
        root_line_id = snapshot.root_line_by_job.get(job_id, "")
        mismatches = snapshot.out_of_sync
    else:
        root = connection.execute(
            """WITH RECURSIVE ancestors(id,parent_job_id,purchase_order_line_item_id) AS (
                   SELECT id,parent_job_id,purchase_order_line_item_id FROM jobs WHERE id=?
                   UNION SELECT j.id,j.parent_job_id,j.purchase_order_line_item_id
                   FROM jobs j JOIN ancestors child ON j.id=child.parent_job_id
               ) SELECT purchase_order_line_item_id FROM ancestors WHERE parent_job_id=''""",
            (job_id,),
        ).fetchone()
        root_line_id = root["purchase_order_line_item_id"] if root else ""
        mismatches = out_of_sync_lines(connection, job["purchase_order_id"])
    if not root_line_id or root_line_id in mismatches:
        warning = warning or "Assembly job tree is out of sync. Update the traveler in Job Builder first."
    travelers = snapshot.travelers.get(job_id, []) if snapshot else connection.execute(
        "SELECT * FROM job_travelers WHERE job_id=? ORDER BY id", (job_id,),
    ).fetchall()
    operations = build_ops
    traveler_id = ""
    source_kind = "Part Build"
    if len(travelers) != 1:
        warning = warning or "This component job needs exactly one saved traveler before its route can be reviewed."
    else:
        traveler = travelers[0]
        traveler_id = traveler["id"]
        source_kind = "Traveler"
        operations = snapshot.operations.get(traveler_id, []) if snapshot else connection.execute(
            """SELECT * FROM job_traveler_operation_steps
               WHERE traveler_id=? AND step_kind='operation' ORDER BY position""", (traveler_id,),
        ).fetchall()
        if any((item["part_number"], item["revision"], item["quantity"]) != (
            job["part_number"], job["revision"], job["quantity"],
        ) for item in (job, traveler)):
            warning = "Component job and traveler headers differ. Update the assembly traveler first."
        if any((item["customer"], item["po_number"], item["due_date"]) != (
            job["customer"], job["po_number"], job["due_date"],
        ) for item in (job, traveler)):
            warning = "Component traveler is out of sync. Update the assembly traveler first."
    timing_matches = [(op["op_type"], op["description"]) for op in operations] == [
        (op["op_type"], op["description"]) for op in build_ops
    ]
    if not timing_matches and any(op["work_center"] for op in build_ops) and not warning:
        warning = ("Component traveler route differs from Part Build; operation work-center overrides "
                   "cannot be matched. Reconcile the route in Job Builder first.")
    if snapshot:
        centers, routing_minutes = snapshot.centers, snapshot.routing_minutes
    else:
        rates = connection.execute("SELECT name,work_center,routing_minutes FROM operation_rates").fetchall()
        centers = {row["name"].strip().casefold(): row["work_center"] for row in rates}
        routing_minutes = {
            row["name"].strip().casefold(): validate_routing_minutes(row["routing_minutes"]) for row in rates
        }
    steps = []
    for index, op in enumerate(operations):
        override = build_ops[index]["work_center"] if timing_matches else ""
        station = override or centers.get(op["op_type"].strip().casefold(), suggested_station(op["op_type"]))
        minutes = None
        if timing_matches:
            raw = estimated_minutes(build_ops[index]["total_minutes"])
            minutes = raw if raw else routing_minutes.get(
                op["op_type"].strip().casefold(), default_routing_minutes(op["op_type"], station)
            )
        steps.append(BoardStep(
            station, op["op_type"], op["description"], minutes, operation_number=op["position"] + 1,
        ))
    payload = [
        job_id, job["parent_job_id"], job["purchase_order_id"], job["part_build_id"],
        job["part_number"], job["revision"], job["quantity"], job["due_date"],
        source_kind, traveler_id,
        [(op["position"], op["op_type"], op["description"]) for op in operations],
        warning,
    ]
    if timing_matches and any(op["work_center"] for op in build_ops):
        payload.append([op["work_center"] for op in build_ops])
    source = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    if not operations and not warning:
        warning = "No saved operations. Add a Part Build or traveler route first."
    return source, steps, warning


def _route_warning(steps: list[BoardStep], stages: tuple[str, ...]) -> str:
    if not steps:
        return "No saved operations. Add a Part Build or traveler route first."
    if any(step.station not in stages or step.station in FIXED_STAGES for step in steps):
        return "Review Route: choose a valid work center for every operation."
    if any(step.minutes_each is None for step in steps):
        return "Review Route: traveler and Part Build times cannot be matched, or estimates are blank."
    return ""


def _card(connection: sqlite3.Connection, row: ScheduleRow, snapshot: _BoardSnapshot | None = None,
          stages: tuple[str, ...] | None = None) -> BoardCard:
    if stages is None:
        stages = _stages(connection)
    source, suggested, warning = _source(connection, row.line_id, snapshot)
    saved = snapshot.cards.get(row.line_id) if snapshot else connection.execute(
        "SELECT * FROM shop_board_cards WHERE line_id=?", (row.line_id,),
    ).fetchone()
    if saved is None:
        return BoardCard(row, source=source, steps=suggested,
                         warning=warning or _route_warning(suggested, stages))
    saved_steps = snapshot.steps.get(row.line_id, []) if snapshot else connection.execute(
        "SELECT * FROM shop_board_steps WHERE line_id=? ORDER BY position", (row.line_id,),
    )
    assignments = snapshot.assignments.get(row.line_id, {}) if snapshot else {
        item["position"]: item["machine_id"] for item in connection.execute(
            "SELECT * FROM shop_board_assignments WHERE line_id=?", (row.line_id,),
        )
    }
    steps = [BoardStep(
        step["station"], step["op_type"], step["description"], step["minutes_each"], bool(step["completed"]),
        step["operation_number"], assignments.get(step["position"], ""),
    ) for step in saved_steps]
    if saved["source"] != source:
        warning = "Route source changed. Review Route before advancing; saved progress has not been reset."
    warning = warning or _route_warning(steps, stages)
    return BoardCard(row, saved["location"], saved["version"], saved["source"], steps, warning, True)


def _check(connection: sqlite3.Connection, card: BoardCard) -> BoardCard:
    require_active_line(connection, card.row.root_line_id if card.row.is_component_job else card.row.line_id)
    if card.row.is_component_job:
        job = connection.execute(
            """SELECT * FROM jobs WHERE id=? AND parent_job_id=? AND purchase_order_line_item_id=''""",
            (card.row.job_id, card.row.parent_job_id),
        ).fetchone()
        root_id = connection.execute(
            """WITH RECURSIVE ancestors(id,parent_job_id) AS (
                   SELECT id,parent_job_id FROM jobs WHERE id=?
                   UNION SELECT parent.id,parent.parent_job_id FROM jobs parent
                   JOIN ancestors child ON parent.id=child.parent_job_id
               )
               SELECT id FROM ancestors WHERE parent_job_id='' LIMIT 1""",
            (card.row.job_id,),
        ).fetchone()
        root = connection.execute(
            """SELECT j.* FROM jobs j JOIN purchase_order_line_items l
               ON l.id=j.purchase_order_line_item_id JOIN purchase_orders p ON p.id=l.purchase_order_id
               WHERE j.id=? AND l.id=? AND l.id NOT IN
               (SELECT purchase_order_line_item_id FROM purchase_order_line_closures)""",
            (root_id["id"] if root_id else "", card.row.root_line_id),
        ).fetchone()
        if job is None or root is None:
            raise ValueError("This component job or its assembly PO line was removed or closed. Refresh the board.")
        if any(job[key] != getattr(card.row, key) for key in (
            "purchase_order_id", "part_number", "revision", "quantity", "due_date", "customer", "po_number",
        )) or root["purchase_order_id"] != card.row.purchase_order_id:
            raise ValueError("This component job changed since it was displayed. Refresh the board.")
    else:
        line = connection.execute(
            """SELECT l.*,p.customer,p.po_number FROM purchase_order_line_items l
               JOIN purchase_orders p ON p.id=l.purchase_order_id
               WHERE l.id=? AND l.id NOT IN (SELECT purchase_order_line_item_id FROM purchase_order_line_closures)""",
            (card.row.line_id,),
        ).fetchone()
        if line is None:
            raise ValueError("This PO line was removed or closed. Refresh the board.")
        if any(line[key] != getattr(card.row, key) for key in (
            "purchase_order_id", "part_number", "revision", "quantity", "due_date", "customer", "po_number",
        )):
            raise ValueError("This PO line changed since it was displayed. Refresh the board.")
    current = _card(connection, card.row)
    if (current.version != card.version or current.source != card.source
            or not current.reviewed and current.steps != card.steps):
        raise ValueError("This card changed since it was displayed. Refresh before trying again.")
    return current


def _record(connection: sqlite3.Connection, line_id: str, action: str, detail: str) -> None:
    connection.execute(
        "INSERT INTO shop_board_events(line_id,happened_at,action,detail) VALUES (?,?,?,?)",
        (line_id, datetime.now(timezone.utc).isoformat(), action, detail),
    )


def _update(connection: sqlite3.Connection, card: BoardCard, location: str) -> None:
    connection.execute(
        """UPDATE shop_board_cards SET location=?,version=version+1,updated_at=? WHERE line_id=?""",
        (location, datetime.now(timezone.utc).isoformat(), card.row.line_id),
    )


def _machine_names(connection: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    return {row["id"]: (row["name"], row["station"])
            for row in connection.execute("SELECT id,name,station FROM shop_board_machines")}


def _check_machines(connection: sqlite3.Connection, steps: list[BoardStep]) -> dict[str, tuple[str, str]]:
    machines = _machine_names(connection)
    for step in steps:
        if step.machine_id and machines.get(step.machine_id, ("", ""))[1] != step.station:
            raise ValueError(f"Op {step.operation_number}: the chosen machine was removed or is not a "
                             f"{step.station} machine. Reopen the dialog and choose again.")
    return machines


def _save_assignments(connection: sqlite3.Connection, line_id: str, steps: list[BoardStep]) -> None:
    connection.execute("DELETE FROM shop_board_assignments WHERE line_id=?", (line_id,))
    connection.executemany(
        "INSERT INTO shop_board_assignments(line_id,position,machine_id) VALUES (?,?,?)",
        [(line_id, index, step.machine_id) for index, step in enumerate(steps) if step.machine_id],
    )


def _save_route(connection: sqlite3.Connection, card: BoardCard, source: str,
                steps: list[BoardStep], *, automatic: bool = False) -> BoardCard:
    stages = _stages(connection)
    if not steps or any(step.station not in stages or step.station in FIXED_STAGES for step in steps):
        raise ValueError("Choose a work center for every operation, not a start/end column.")
    _check_machines(connection, steps)
    checked = [replace(step, minutes_each=estimated_minutes(step.minutes_each), completed=False) for step in steps]
    if not math.isfinite(sum((step.minutes_each or 0) * card.row.quantity for step in checked)):
        raise ValueError("The estimated route hours are too large for this quantity.")
    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """INSERT INTO shop_board_cards VALUES (?,?,?,?,?)
           ON CONFLICT(line_id) DO UPDATE SET location=excluded.location,
           version=excluded.version,source=excluded.source,updated_at=excluded.updated_at""",
        (card.row.line_id, "New", card.version + 1, source, now),
    )
    if card.row.is_component_job:
        connection.execute("UPDATE jobs SET status='Open' WHERE id=?", (card.row.job_id,))
    connection.execute("DELETE FROM shop_board_steps WHERE line_id=?", (card.row.line_id,))
    connection.executemany(
        "INSERT INTO shop_board_steps VALUES (?,?,?,?,?,?,0,?)",
        [(card.row.line_id, index, step.station, step.op_type, step.description, step.minutes_each, step.operation_number)
         for index, step in enumerate(checked)],
    )
    _save_assignments(connection, card.row.line_id, checked)
    _record(connection, card.row.line_id, "Auto route" if automatic else "Review route",
            f"{len(steps)} operations; " + ("source estimates frozen on first move" if automatic else "progress reset to New"))
    return replace(card, location="New", version=card.version + 1, source=source, steps=checked, reviewed=True)


class BoardStore:
    @staticmethod
    def load(rows: list[ScheduleRow]) -> tuple[tuple[str, ...], list[BoardCard]]:
        stages, cards, _machines = BoardStore.load_state(rows)
        return stages, cards

    @staticmethod
    def load_state(
        rows: list[ScheduleRow], *, snapshot_connection: Connection | None = None,
    ) -> tuple[tuple[str, ...], list[BoardCard], list[Machine]]:
        """A supplied schedule snapshot already includes its role-filtered component rows."""
        with nullcontext(snapshot_connection) if snapshot_connection is not None else _connection() as connection:
            active_rows = [
                row for row in rows
                if not row.closed and not row.cancellation_state and not row.is_blanket_balance and not row.is_component_job
            ]
            component_rows = component_schedule_rows(connection, active_rows) if snapshot_connection is None else []
            all_rows = list({row.line_id: row for row in [
                *active_rows, *(row for row in rows if row.is_component_job and not row.closed
                                and not row.cancellation_state), *component_rows,
            ]}.values())
            snapshot = _BoardSnapshot.load(
                connection, list({row.line_id for row in all_rows}), all_rows,
            )
            stages = _stages(connection)
            return stages, [
                _card(connection, row, snapshot, stages) for row in all_rows
            ], [machine_from_record(row) for row in connection.execute("SELECT * FROM shop_board_machines")]

    @staticmethod
    def proposal(card: BoardCard) -> tuple[str, list[BoardStep], str]:
        with _connection() as connection:
            _check(connection, card)
            return _source(connection, card.row.line_id)

    @staticmethod
    def review(
        card: BoardCard, source: str, steps: list[BoardStep], *,
        before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        with _connection(write=True, before_commit=before_commit) as connection:
            _check(connection, card)
            actual_source, operations, warning = _source(connection, card.row.line_id)
            if actual_source != source or warning:
                raise ValueError(warning or "The route changed during review. Refresh and review again.")
            if [(step.op_type, step.description, step.operation_number) for step in steps] != [
                (step.op_type, step.description, step.operation_number) for step in operations
            ]:
                raise ValueError("The reviewed operations do not match the saved source route.")
            _save_route(connection, card, source, steps)

    @staticmethod
    def advance(
        card: BoardCard, through: int | None = None, *,
        before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        with _connection(write=True, before_commit=before_commit) as connection:
            current = _check(connection, card)
            if not current.can_advance:
                raise ValueError(current.warning or "No unfinished operation with a complete route.")
            if not current.reviewed:
                current = _save_route(connection, current, current.source, current.steps, automatic=True)
            index = current.current_index
            if current.location != current.current.station:
                if through is not None:
                    raise ValueError("Move to the current operation's work center before completing work.")
                _update(connection, current, current.current.station)
                _record(connection, card.row.line_id, "Start / return", current.current.station)
                return
            last = index if through is None else through
            if last < index or last >= len(current.steps):
                raise ValueError("Choose an unfinished operation in this route.")
            connection.execute(
                "UPDATE shop_board_steps SET completed=1 WHERE line_id=? AND position BETWEEN ? AND ?",
                (card.row.line_id, index, last),
            )
            location = current.steps[last + 1].station if last + 1 < len(current.steps) else "Complete"
            _update(connection, current, location)
            if card.row.is_component_job and location == "Complete":
                connection.execute("UPDATE jobs SET status='Complete' WHERE id=?", (card.row.job_id,))
            _record(connection, card.row.line_id, "Finish operations",
                    f"Op {current.steps[index].operation_number} through {current.steps[last].operation_number}; moved to {location}")

    @staticmethod
    def relocate(
        card: BoardCard, station: str, *, before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        with _connection(write=True, before_commit=before_commit) as connection:
            current = _check(connection, card)
            if card.row.is_component_job and station in INVOICE_STAGES:
                raise ValueError(f"Component jobs are not customer PO lines and cannot be marked {station}.")
            if not current.route_ready:
                raise ValueError(current.warning or "Review Route before relocating this card.")
            if station not in _stages(connection):
                raise ValueError("That column no longer exists.")
            if station in FINISHED_STAGES and current.current is not None:
                raise ValueError(f"Finish the route before marking {station}. Use Finish through... if appropriate.")
            if station == "New" and any(step.completed for step in current.steps):
                raise ValueError("New means no operations completed. Reopen completed operations or review/reset the route first.")
            if station in INVOICE_STAGES:
                invoiced = connection.execute(
                    """SELECT COALESCE(SUM(il.quantity_invoiced),0) FROM invoice_line_items il
                       JOIN invoices i ON i.id=il.invoice_id WHERE il.purchase_order_line_item_id=?
                       AND i.purchase_order_id=?""",
                    (card.row.line_id, card.row.purchase_order_id),
                ).fetchone()[0]
                if current.row.quantity <= 0 or invoiced < current.row.quantity:
                    action = "Delivery requires" if station == "Delivered" else "Invoiced requires"
                    raise ValueError(
                        f"{action} saved invoices covering the full ordered quantity "
                        f"({invoiced}/{current.row.quantity} invoiced). Create or update the invoice, then refresh."
                    )
            if not current.reviewed:
                current = _save_route(connection, current, current.source, current.steps, automatic=True)
            _update(connection, current, station)
            if card.row.is_component_job:
                connection.execute(
                    "UPDATE jobs SET status=? WHERE id=?",
                    ("Complete" if station == "Complete" else "Open", card.row.job_id),
                )
            _record(connection, card.row.line_id, "Relocate only",
                    f"{current.location} -> {station}; operation completion unchanged")

    @staticmethod
    def undo(card: BoardCard, *, before_commit: Callable[[Connection], None] | None = None) -> None:
        with _connection(write=True, before_commit=before_commit) as connection:
            current = _check(connection, card)
            if current.warning:
                raise ValueError(current.warning)
            done = [i for i, step in enumerate(current.steps) if step.completed]
            if not done:
                raise ValueError("No completed operation to reopen.")
            index = done[-1]
            connection.execute(
                "UPDATE shop_board_steps SET completed=0 WHERE line_id=? AND position=?", (card.row.line_id, index),
            )
            _update(connection, current, current.steps[index].station)
            if card.row.is_component_job:
                connection.execute("UPDATE jobs SET status='Open' WHERE id=?", (card.row.job_id,))
            _record(connection, card.row.line_id, "Reopen operation", f"Op {current.steps[index].operation_number}")

    @staticmethod
    def assign_machines(
        card: BoardCard, choices: dict[int, str], *, before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        """Set machines ({step index: machine id or ""}) on unfinished steps without resetting progress."""
        with _connection(write=True, before_commit=before_commit) as connection:
            current = _check(connection, card)
            if not current.route_ready:
                raise ValueError(current.warning or "Review Route before assigning machines.")
            if not current.reviewed:
                current = _save_route(connection, current, current.source, current.steps, automatic=True)
            steps = list(current.steps)
            changes = []
            for index, machine_id in choices.items():
                if not 0 <= index < len(steps):
                    raise ValueError("That operation is no longer in this route. Refresh the board.")
                if steps[index].machine_id == machine_id:
                    continue
                if steps[index].completed:
                    raise ValueError(f"Op {steps[index].operation_number} is already finished.")
                steps[index] = replace(steps[index], machine_id=machine_id)
                changes.append(index)
            if not changes:
                return
            machines = _check_machines(connection, [steps[index] for index in changes])
            _save_assignments(connection, card.row.line_id, steps)
            _update(connection, current, current.location)
            _record(connection, card.row.line_id, "Assign machine", "; ".join(
                f"Op {steps[index].operation_number} -> "
                f"{machines[steps[index].machine_id][0] if steps[index].machine_id else 'any machine'}"
                for index in changes
            ))

    @staticmethod
    def add_station(name: str, *, before_commit: Callable[[Connection], None] | None = None) -> None:
        name = name.strip()
        if not name or len(name) > 40:
            raise ValueError("Enter a work center name between 1 and 40 characters.")
        if name.casefold() in ("not started", "shipped"):
            raise ValueError("That name is a legacy board status, not a work center. Use New or Delivered.")
        if name.casefold() == "paid":
            raise ValueError("Paid is an automatic Qt board view, not a work center.")
        with _connection(write=True, before_commit=before_commit) as connection:
            if any(stage.casefold() == name.casefold() for stage in _stages(connection)):
                raise ValueError("That column already exists.")
            end = connection.execute("SELECT position FROM shop_board_stages WHERE name='Complete'").fetchone()[0]
            positions = connection.execute(
                "SELECT name,position FROM shop_board_stages WHERE position>=? ORDER BY position DESC", (end,),
            ).fetchall()
            for row in positions:
                connection.execute("UPDATE shop_board_stages SET position=? WHERE name=?", (row["position"] + 1, row["name"]))
            connection.execute("INSERT INTO shop_board_stages VALUES (?,?)", (name, end))

    @staticmethod
    def history(card: BoardCard) -> list[str]:
        with _connection() as connection:
            return [f"{row['happened_at']}  {row['action']}: {row['detail']}" for row in connection.execute(
                "SELECT * FROM shop_board_events WHERE line_id=? ORDER BY id DESC LIMIT 100", (card.row.line_id,),
            )]
