"""Optional measurement-accessory contract; no drivers, discovery or GUI imports."""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
import math
from typing import TYPE_CHECKING, Callable, Literal, Protocol

if TYPE_CHECKING:
    from tkinter import Misc

API_VERSION = 1
CAPTURE_TIMEOUT_SECONDS = 5.0
Units = Literal["mm", "in"]
AcquisitionMode = Literal["latest", "fresh"]
InputName = Literal["measurement", "a", "b"]


class AccessoryError(RuntimeError):
    """An acquisition or setup failure that must be shown to the operator."""


@dataclass(frozen=True)
class Equipment:
    asset_id: str
    tag: str
    name: str
    category: str


@dataclass(frozen=True)
class CaptureRequest:
    capture_id: str
    asset_id: str
    units: Units
    input_name: InputName
    requested_at: datetime
    timeout_seconds: float = CAPTURE_TIMEOUT_SECONDS


@dataclass(frozen=True)
class Reading:
    capture_id: str
    asset_id: str
    value: float | None
    units: Units
    source_id: str
    received_at: datetime
    acquisition_mode: AcquisitionMode
    status: str = "ok"
    message: str = ""
    sampled_at: datetime | None = None


class MeasurementAccessory(Protocol):
    api_version: int
    accessory_id: str
    name: str
    acquisition_mode: AcquisitionMode

    def capture(self, request: CaptureRequest) -> Future[Reading]:
        """Return promptly; complete the future without calling Tk from a worker."""
        ...

    def cancel(self, capture_id: str) -> None:
        """Return promptly and discard this request, including subsequent responses."""
        ...


@dataclass(frozen=True)
class Registration:
    accessory: MeasurementAccessory
    configure: Callable[[Misc, tuple[Equipment, ...]], None]


_registration: Registration | None = None


def register_accessory(
    accessory: MeasurementAccessory,
    configure: Callable[[Misc, tuple[Equipment, ...]], None],
) -> None:
    """Register one selected provider before building Inspection, on the UI thread."""
    global _registration
    if _registration is not None:
        raise AccessoryError("A measurement accessory is already registered. Unregister it before switching.")
    if accessory.api_version != API_VERSION:
        raise AccessoryError(f"Unsupported measurement accessory API: {accessory.api_version}.")
    if not accessory.accessory_id.strip() or not accessory.name.strip():
        raise AccessoryError("A measurement accessory must provide its identity and display name.")
    if accessory.acquisition_mode not in ("latest", "fresh"):
        raise AccessoryError("The accessory must declare latest-value or supported fresh-trigger capture.")
    if not callable(configure):
        raise AccessoryError("A measurement accessory must provide a setup window.")
    _registration = Registration(accessory, configure)


def unregister_accessory(accessory: MeasurementAccessory) -> None:
    global _registration
    if _registration is None or _registration.accessory is not accessory:
        raise AccessoryError("This measurement accessory is not registered.")
    _registration = None


def get_accessory() -> Registration | None:
    return _registration


def expected_acquisition_mode(accessory: MeasurementAccessory, capture_id: str) -> AcquisitionMode:
    """A provider that routes to several devices may declare the mode per capture."""
    lookup = getattr(accessory, "acquisition_mode_for", None)
    return accessory.acquisition_mode if lookup is None else lookup(capture_id)


def validate_reading(
    request: CaptureRequest, reading: Reading, acquisition_mode: AcquisitionMode, now: datetime,
) -> float:
    """Validate a response, not the age of an unobservable physical measurement."""
    if not isinstance(reading, Reading):
        raise AccessoryError("The accessory returned a malformed reading.")
    source = reading.source_id or request.asset_id
    if reading.capture_id != request.capture_id:
        raise AccessoryError(f"Source {source}: response belongs to a different capture.")
    if reading.asset_id != request.asset_id:
        raise AccessoryError(f"Source {source}: response belongs to a different asset.")
    if reading.status != "ok":
        raise AccessoryError(f"Source {source}: {reading.message or reading.status or 'missing status'}.")
    if not isinstance(reading.source_id, str) or not reading.source_id.strip():
        raise AccessoryError("The accessory did not identify the measurement source.")
    if request.units not in ("mm", "in") or reading.units != request.units:
        raise AccessoryError(f"Source {source}: expected {request.units}, received {reading.units!r}. No units were converted.")
    if type(reading.value) not in (float, int):
        raise AccessoryError(f"Source {source}: a finite numeric reading is required.")
    try:
        value = float(reading.value)
    except OverflowError as error:
        raise AccessoryError(f"Source {source}: the reading is too large.") from error
    if not math.isfinite(value):
        raise AccessoryError(f"Source {source}: a finite numeric reading is required.")
    if reading.acquisition_mode != acquisition_mode:
        raise AccessoryError(f"Source {source}: acquisition mode does not match the accessory's declaration.")
    if not isinstance(reading.received_at, datetime) or reading.received_at.utcoffset() is None:
        raise AccessoryError(f"Source {source}: a timezone-aware PC receipt time is required.")
    if not request.requested_at <= reading.received_at <= now:
        raise AccessoryError(f"Source {source}: receipt time is outside this capture.")
    if reading.sampled_at is not None and (
        not isinstance(reading.sampled_at, datetime) or reading.sampled_at.utcoffset() is None
    ):
        raise AccessoryError(f"Source {source}: device sample time must be timezone-aware or absent.")
    return value
