"""Operation-aware production status, with invoice coverage required for delivery."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field

from part_builder.operation_rates import default_work_center

from .schedule_model import ScheduleRow

STAGES = ("New", "Material", "Saw", "Lathe", "Mill", "Outsource",
          "Inspection", "Complete", "Invoiced", "Delivered")
# Start/end columns: never a work center, so routes cannot run through them.
FIXED_STAGES = ("New", "Complete", "Invoiced", "Delivered")
# Columns that mean the route is finished.
FINISHED_STAGES = ("Complete", "Invoiced", "Delivered")
# Columns that need saved invoices covering the full ordered quantity (never component jobs).
INVOICE_STAGES = ("Invoiced", "Delivered")


def work_center_color(station: str) -> str:
    colors = {
        "New": "#526170", "Material": "#76551b", "Saw": "#246b45",
        "Lathe": "#235fa0", "Mill": "#7546a0", "Outsource": "#9a451c",
        "Inspection": "#126b75", "Complete": "#356331", "Invoiced": "#2c4f86", "Delivered": "#575757",
    }
    if station in colors:
        return colors[station]
    custom = ("#8a365b", "#435b94", "#626821", "#7d4a36", "#376d61", "#64508c")
    index = int.from_bytes(hashlib.sha256(station.casefold().encode("utf-8")).digest()[:2], "big")
    return custom[index % len(custom)]


def suggested_station(op_type: str) -> str:
    return default_work_center(op_type)


def estimated_minutes(value: str | float | None) -> float | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("Minutes per piece must be finite and nonnegative, or blank for unknown.") from error
    if not math.isfinite(result) or result < 0:
        raise ValueError("Minutes per piece must be finite and nonnegative, or blank for unknown.")
    return result


@dataclass(frozen=True)
class BoardStep:
    station: str
    op_type: str
    description: str
    minutes_each: float | None = None
    completed: bool = False
    operation_number: int = 0
    machine_id: str = ""  # "" = any machine of the work-center type


@dataclass(frozen=True)
class BoardDocumentKey:
    """Which documents a card refers to, independent of progress, prices and comments."""

    purchase_order_id: str
    line_id: str
    customer: str
    order_reference: str
    part_number: str
    revision: str
    part_build_id: str
    job_id: str
    root_line_id: str
    is_component_job: bool

    @classmethod
    def from_row(cls, row: ScheduleRow) -> BoardDocumentKey:
        return cls(
            row.purchase_order_id, row.line_id, row.customer, row.display_number, row.part_number,
            row.revision, row.part_build_id, row.job_id, row.root_line_id, row.is_component_job,
        )


@dataclass
class BoardCard:
    row: ScheduleRow
    location: str = "New"
    version: int = 0
    source: str = ""
    steps: list[BoardStep] = field(default_factory=list)
    warning: str = ""
    reviewed: bool = False

    @property
    def delivery_ready(self) -> bool:
        return (self.reviewed and not self.warning and bool(self.steps)
                and self.current is None and self.row.delivery_ready)

    @property
    def invoice_text(self) -> str:
        if self.row.is_component_job:
            return "Component job complete - not a customer PO line"
        if self.location in INVOICE_STAGES and self.row.delivery_ready:
            return f"{self.location} - full invoice coverage"
        if self.row.delivery_ready:
            return ("Invoice ready - eligible for delivery" if self.delivery_ready
                    else "Invoice ready - finish/review route before delivery")
        if self.row.invoices:
            return f"Partially invoiced: {self.row.quantity_invoiced}/{self.row.quantity} - not eligible for delivery"
        return "No invoice - not eligible for delivery"

    @property
    def current_index(self) -> int | None:
        return next((i for i, step in enumerate(self.steps) if not step.completed), None)

    @property
    def current(self) -> BoardStep | None:
        index = self.current_index
        return None if index is None else self.steps[index]

    @property
    def can_advance(self) -> bool:
        return self.route_ready and self.current is not None

    @property
    def route_ready(self) -> bool:
        return (not self.warning and bool(self.steps)
                and all(step.station and step.minutes_each is not None for step in self.steps))

    @property
    def next_location(self) -> str:
        index = self.current_index
        if index is None:
            return "Complete"
        if self.location != self.current.station:
            return self.current.station
        return self.steps[index + 1].station if index + 1 < len(self.steps) else "Complete"

    def production_count_steps(self, finished: int) -> tuple[bool, bool]:
        """Does finishing this many operations include Saw or the last Inspection?"""
        index = self.current_index
        if not finished or index is None:
            return False, False

        def stage(step: BoardStep) -> str:
            if step.station in ("Saw", "Inspection"):
                return step.station
            if step.op_type.strip().casefold() == "final inspection":
                return "Inspection"
            return suggested_station(step.op_type)

        stages = [stage(step) for step in self.steps[index:]]
        done = stages[:finished]
        return "Saw" in done, "Inspection" in done and "Inspection" not in stages[finished:]


@dataclass
class StationLoad:
    here_minutes: float = 0
    upcoming_minutes: float = 0
    here_unknown: int = 0
    upcoming_unknown: int = 0


def station_loads(cards: list[BoardCard], stages: tuple[str, ...]) -> dict[str, StationLoad]:
    loads = {stage: StationLoad() for stage in stages}
    for card in cards:
        for index, step in enumerate(card.steps):
            if step.completed or step.station not in loads:
                continue
            here = index == card.current_index and card.location == step.station
            load = loads[step.station]
            if card.warning or step.minutes_each is None:
                name = "here_unknown" if here else "upcoming_unknown"
                setattr(load, name, getattr(load, name) + 1)
            else:
                name = "here_minutes" if here else "upcoming_minutes"
                setattr(load, name, getattr(load, name) + step.minutes_each * card.row.quantity)
    return loads
