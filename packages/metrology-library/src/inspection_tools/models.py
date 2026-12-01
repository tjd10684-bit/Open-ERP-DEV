from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class InspectionTool:
    id: UUID
    name: str
    category: str
    manufacturer: str | None
    model: str | None
    serial_number: str | None
    asset_tag: str | None
    description: str | None
    calibration_interval_days: int | None
    last_calibrated_on: date | None
    next_calibration_due_on: date | None
    status: str
    range_min: float | None
    range_max: float | None
    range_unit: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> InspectionTool:
        values = dict(record)
        values["id"] = UUID(str(values["id"]))
        for name in ("last_calibrated_on", "next_calibration_due_on"):
            value = values[name]
            if isinstance(value, str):
                values[name] = date.fromisoformat(value)
        for name in ("created_at", "updated_at"):
            value = values[name]
            if isinstance(value, str):
                values[name] = datetime.fromisoformat(value)
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return {
            key: value.isoformat() if isinstance(value, (date, datetime)) else str(value) if isinstance(value, UUID) else value
            for key, value in asdict(self).items()
        }


@dataclass(frozen=True)
class CalibrationEvent:
    """A single calibration/qualification round performed on a tool.

    Rows are append-only: recording a new calibration never edits or removes
    earlier events, so the full history remains available for audits. A first
    certificate may be attached later without changing the historical details.
    """

    id: UUID
    tool_id: UUID
    performed_on: date
    next_due_on: date | None
    performed_by: str | None
    certificate_number: str | None
    offset_notes: str | None
    notes: str | None
    created_at: datetime
    certificate_path: str = ""

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> CalibrationEvent:
        values = dict(record)
        values["id"] = UUID(str(values["id"]))
        values["tool_id"] = UUID(str(values["tool_id"]))
        for name in ("performed_on", "next_due_on"):
            value = values[name]
            if isinstance(value, str):
                values[name] = date.fromisoformat(value)
        value = values["created_at"]
        if isinstance(value, str):
            values["created_at"] = datetime.fromisoformat(value)
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return {
            key: value.isoformat() if isinstance(value, (date, datetime)) else str(value) if isinstance(value, UUID) else value
            for key, value in asdict(self).items()
        }
