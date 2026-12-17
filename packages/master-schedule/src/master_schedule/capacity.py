"""Recurring machine availability, aggregated independently from job assignments."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from qms_common.database import Connection
from qms_common.machines import (
    Machine, delete_machine, load_machines, save_machine,
)
from qms_common.machines import daily_hours as daily_hours
from qms_common.machines import machine_from_record as machine_from_record

from .board_model import StationLoad
from .persistence import board_connection

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class MachineCapacityActions(Protocol):
    def load(self) -> list[Machine]: ...
    def save(self, machine: Machine) -> None: ...
    def assigned_operations(self, entity_id: str) -> int: ...
    def delete(self, entity_id: str) -> None: ...


class CapacityStore:
    @staticmethod
    def load() -> list[Machine]:
        with board_connection() as connection:
            return load_machines(connection)

    @staticmethod
    def save(machine: Machine, *, before_commit: Callable[[Connection], None] | None = None) -> None:
        with board_connection(write=True, before_commit=before_commit) as connection:
            save_machine(connection, machine)

    @staticmethod
    def assigned_operations(entity_id: str) -> int:
        """Unfinished route steps assigned to a machine."""
        with board_connection() as connection:
            return connection.execute("""
                SELECT COUNT(*) FROM shop_board_assignments a JOIN shop_board_steps s
                ON s.line_id=a.line_id AND s.position=a.position
                WHERE a.machine_id=? AND s.completed=0
            """, (entity_id,)).fetchone()[0]

    @staticmethod
    def delete(entity_id: str, *, before_commit: Callable[[Connection], None] | None = None) -> None:
        with board_connection(write=True, before_commit=before_commit) as connection:
            delete_machine(connection, entity_id)


def capacity_text(machines: list[Machine], station: str, today: date) -> str:
    selected = [machine for machine in machines if machine.station == station]
    if not selected:
        return "Capacity: not configured"
    today_hours = sum(machine.hours_on(today) for machine in selected)
    weekly_hours = sum(machine.weekly_hours for machine in selected)
    return f"Capacity: {today_hours:g} h today | {weekly_hours:g} h/week"


@dataclass(frozen=True)
class CapacityIndicator:
    fraction: float
    status: str
    text: str


def capacity_indicator(machines: list[Machine], station: str, load: StationLoad) -> CapacityIndicator:
    selected = [machine for machine in machines if machine.station == station]
    hours = (load.here_minutes + load.upcoming_minutes) / 60
    unknown = load.here_unknown + load.upcoming_unknown
    suffix = f" + {unknown} unknown ops" if unknown else ""
    if not selected:
        return CapacityIndicator(0, "unknown", f"Queued {hours:g} h{suffix}\nWeekly capacity not configured")
    capacity = sum(machine.weekly_hours for machine in selected)
    if capacity == 0:
        return CapacityIndicator(1 if hours else 0, "over" if hours else "unknown",
                                 f"Queued {hours:g} h / 0 h per week{suffix}\nNo available capacity")
    ratio = hours / capacity
    status = _status(ratio, unknown)
    qualifier = "at least " if unknown else ""
    return CapacityIndicator(min(ratio, 1), status,
                             f"Queue / week capacity: {qualifier}{ratio:.0%}\n"
                             f"{hours:g} h / {capacity:g} h{suffix}")


def _status(ratio: float, unknown: int) -> str:
    return "over" if ratio > 1 else "near" if ratio >= 0.8 or unknown else "available"


# ==================================================
# Machine assignments (optional, per route step)
# ==================================================


def station_machines(machines: list[Machine], station: str) -> list[Machine]:
    return sorted((machine for machine in machines if machine.station == station),
                  key=lambda machine: machine.name.casefold())


def has_machine_choice(machines: list[Machine], station: str) -> bool:
    """Only types with two or more machines offer a choice; one machine is implied."""
    return len(station_machines(machines, station)) > 1


def assigned_machine(step, machines: list[Machine]) -> Machine | None:
    """The machine a step will run on: its assignment, or the type's only machine.

    Assignments to a removed machine or a machine of another type count as unassigned.
    """
    same = station_machines(machines, step.station)
    if step.machine_id:
        found = next((machine for machine in same if machine.entity_id == step.machine_id), None)
        if found is not None:
            return found
    return same[0] if len(same) == 1 else None


@dataclass
class MachineLoad:
    minutes: float = 0
    unknown: int = 0


def machine_loads(cards, machines: list[Machine]) -> dict[str, dict[str, MachineLoad]]:
    """Unfinished queued work per work-center type, split by machine id ("" = unassigned)."""
    result: dict[str, dict[str, MachineLoad]] = {}
    for card in cards:
        for step in card.steps:
            if step.completed:
                continue
            machine = assigned_machine(step, machines)
            load = result.setdefault(step.station, {}).setdefault(
                machine.entity_id if machine else "", MachineLoad(),
            )
            if card.warning or step.minutes_each is None:
                load.unknown += 1
            else:
                load.minutes += step.minutes_each * card.row.quantity
    return result


def machine_indicator(machine: Machine, load: MachineLoad) -> CapacityIndicator:
    hours = load.minutes / 60
    shown = round(hours, 1)
    suffix = f" + {load.unknown} unknown" if load.unknown else ""
    capacity = machine.weekly_hours
    if capacity == 0:
        return CapacityIndicator(1 if hours or load.unknown else 0,
                                 "over" if hours or load.unknown else "unknown",
                                 f"{machine.name}: {shown:g} h / 0 h per week{suffix}")
    ratio = hours / capacity
    qualifier = "at least " if load.unknown else ""
    return CapacityIndicator(min(ratio, 1), _status(ratio, load.unknown),
                             f"{machine.name}: {qualifier}{ratio:.0%} ({shown:g} / {capacity:g} h){suffix}")
