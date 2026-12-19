"""Native measurement capture for the Qt Inspection tab (a port of the Tk CaptureControls).

One press requests a reading from the measurement accessory for the selected asset. Indirect checks
take A then B from the same instrument; two-gauge checks read the height gauge, then the indicator.
"""

from __future__ import annotations

from concurrent.futures import CancelledError, Future
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QLabel, QPushButton, QRadioButton, QWidget

from qms_common.inspection_documents import TWO_GAUGE_MEASUREMENT_TYPE
from qms_common.measurement_accessory import (
    AccessoryError, AcquisitionMode, CAPTURE_TIMEOUT_SECONDS, CaptureRequest, InputName, Reading,
    Registration, expected_acquisition_mode, get_accessory, validate_reading,
)

if TYPE_CHECKING:
    from .quality_inspection import InspectionPanel

logger = logging.getLogger(__name__)
CAPTURE_ERRORS = (OSError, RuntimeError, ValueError, TypeError, CancelledError)
GAUGE_BUTTON, CAPTURE = "Gauge button", "Capture"
POLL_MS = 25


@dataclass
class PendingCapture:
    request: CaptureRequest
    future: Future[Reading]
    registration: Registration
    context: tuple
    deadline: float
    acquisition_mode: AcquisitionMode
    # (asset id, asset tag) captured automatically as B once this A reading arrives.
    follow_up: tuple[str, str] | None = None


class CaptureControls(QWidget):
    def __init__(self, owner: InspectionPanel) -> None:
        super().__init__()
        self.owner = owner
        self.registration = get_accessory()
        self.pending: PendingCapture | None = None
        self.first: tuple[tuple, Reading, float] | None = None
        self.key_down = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel("Input:"))
        self.modes = QButtonGroup(self)
        self.mode_buttons: dict[str, QRadioButton] = {}
        for mode in (GAUGE_BUTTON, CAPTURE):
            button = QRadioButton(mode)
            self.modes.addButton(button)
            self.mode_buttons[mode] = button
            layout.addWidget(button)
        self.mode_buttons[CAPTURE].setChecked(True)
        self.modes.buttonClicked.connect(lambda _button: self._change_mode())
        self.button = QPushButton("Capture (Ctrl+M)")
        self.button.clicked.connect(self.request_capture)
        layout.addWidget(self.button)
        layout.addStretch(1)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._poll)

    @property
    def mode(self) -> str:
        return CAPTURE if self.mode_buttons[CAPTURE].isChecked() else GAUGE_BUTTON

    def set_mode(self, mode: str) -> None:
        self.mode_buttons[mode].setChecked(True)

    @property
    def using_capture(self) -> bool:
        return self.registration is not None and self.mode == CAPTURE

    def _context(self) -> tuple:
        panel = self.owner
        if not panel.characteristics or panel.current_index >= len(panel.characteristics):
            return ()
        characteristic = panel.characteristics[panel.current_index]
        return (
            id(panel.plan), id(panel.batch), str(panel.job_path), panel.part_id.text().strip(),
            panel.current_index, id(characteristic), characteristic.balloon,
            characteristic.measurement_type, characteristic.asset_id, characteristic.asset_tag,
            characteristic.units, characteristic.nominal, characteristic.plus_tolerance,
            characteristic.minus_tolerance, characteristic.indicator_asset_id, characteristic.indicator_asset_tag,
            characteristic.indicator_reversed,
        )

    def _ready(self) -> bool:
        panel = self.owner
        return bool(
            self.using_capture and panel.active and panel.isVisible()
            and not panel.modal_open() and panel.state in ("In Progress", "Paused")
            and not panel.advance_pending and not panel.decision_open
            and self._context()
            and panel.measurement_kind(panel.characteristics[panel.current_index])
            in ("direct", "indirect", TWO_GAUGE_MEASUREMENT_TYPE)
        )

    def refresh(self) -> None:
        registration = get_accessory()
        if registration is not self.registration:
            self.invalidate("Measurement accessory changed; capture again.")
            self.registration = registration
            self.set_mode(CAPTURE)
        self.setVisible(self.registration is not None)
        self.button.setEnabled(self._ready() and self.pending is None)
        panel = self.owner
        if panel.active and panel.state in ("In Progress", "Paused") and self._context():
            state = "readonly" if self.using_capture else "normal"
            kind = panel.measurement_kind(panel.characteristics[panel.current_index])
            if kind == "direct":
                panel.set_entry_state(panel.measurement_entry, state)
            elif kind in ("indirect", TWO_GAUGE_MEASUREMENT_TYPE):
                panel.set_entry_state(panel.input_a_entry, state)
                panel.set_entry_state(panel.input_b_entry, state)

    def _change_mode(self) -> None:
        self.invalidate("Input mode changed; capture again.")
        self._clear_inputs()
        self.refresh()
        self.owner.focus_current_measurement()

    def _clear_inputs(self) -> None:
        self.owner.clear_inputs()

    def selection_changed(self, *_args) -> None:
        self.invalidate("Part or asset selection changed; capture again.")

    def hidden(self) -> None:
        self.key_down = False
        self.invalidate("Capture cancelled because Inspection is no longer visible.")

    def key_press(self) -> bool:
        """Ctrl+M: True when the key was used. A held key or pedal captures once until it is released."""
        self.refresh()
        if not self._ready():
            return False
        if not self.key_down:
            self.key_down = True
            self.request_capture()
        return True

    def request_capture(self) -> bool:
        """One explicit action; safe to call from the on-screen button or a UI-thread pedal."""
        self.refresh()
        if self.pending is not None or not self._ready():
            return False
        panel = self.owner
        characteristic = panel.characteristics[panel.current_index]
        context = self._context()
        if self.first is not None and self.first[0] != context:
            self.invalidate("Inspection changed; capture A again.")
        units = characteristic.units
        if units not in ("mm", "in"):
            self._error("Set this characteristic's Units to mm or in before capturing.")
            return False
        panel.refresh_asset_tag_options()
        asset_id = self._eligible_asset_id(panel.asset_tag_options, characteristic.asset_tag, characteristic.asset_id)
        if panel.measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
            indicator_id = self._eligible_asset_id(
                panel.indicator_tag_options, characteristic.indicator_asset_tag, characteristic.indicator_asset_id,
            )
            if not asset_id or not indicator_id:
                self._error(
                    "Select an eligible Metrology asset for both the height gauge and the indicator before capturing."
                )
                return False
            # One press reads the height gauge, then the indicator, at the same position.
            return self._start(
                characteristic, asset_id, characteristic.asset_tag, "a",
                follow_up=(indicator_id, characteristic.indicator_asset_tag),
            )
        if not asset_id:
            self._error("Select an eligible Metrology asset before capturing.")
            return False
        input_name: InputName = "measurement"
        if panel.measurement_kind(characteristic) == "indirect":
            input_name = "b" if self.first is not None else "a"
        return self._start(characteristic, asset_id, characteristic.asset_tag, input_name)

    def _eligible_asset_id(self, options, tag, asset_id) -> str:
        matches = [option for option in options if self.owner.asset_option_matches(option, tag, asset_id)]
        return matches[0].get("id", "") if len(matches) == 1 else ""

    def _start(self, characteristic, asset_id, asset_tag, input_name: InputName, follow_up=None) -> bool:
        panel = self.owner
        request = CaptureRequest(str(uuid4()), asset_id, characteristic.units, input_name, datetime.now(timezone.utc))
        registration = self.registration
        if registration is None:
            return False
        deadline = monotonic() + CAPTURE_TIMEOUT_SECONDS
        try:
            future = registration.accessory.capture(request)
            if not isinstance(future, Future):
                raise AccessoryError("The measurement accessory must return a Future.")
            mode = expected_acquisition_mode(registration.accessory, request.capture_id)
        except CAPTURE_ERRORS as error:
            self._error(f"Asset {asset_tag}: {error}")
            return False
        panel.resume_inspection()
        self.pending = PendingCapture(request, future, registration, self._context(), deadline, mode, follow_up)
        self.button.setEnabled(False)
        label = input_name.upper()
        if panel.measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
            label = "height" if input_name == "a" else "indicator"
        panel.set_progress(f"Capturing {label} from {asset_tag} (5 second timeout)...")
        self.timer.start(POLL_MS)
        return True

    def _poll(self) -> None:
        pending = self.pending
        if pending is None:
            return
        if pending.context != self._context() or get_accessory() is not pending.registration or not self._ready():
            self.invalidate("Inspection changed; capture cancelled.")
            self.refresh()
            return
        if monotonic() >= pending.deadline:
            self.invalidate("Capture timed out.")
            self._error(f"No reading from asset {pending.request.asset_id} within 5 seconds.")
            return
        if not pending.future.done():
            self.timer.start(POLL_MS)
            return
        self.pending = None
        panel = self.owner
        characteristic = panel.characteristics[panel.current_index]
        two_gauge = panel.measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE
        try:
            reading = pending.future.result()
            value = validate_reading(pending.request, reading, pending.acquisition_mode, datetime.now(timezone.utc))
            if self.first is not None:
                same_source = reading.source_id == self.first[1].source_id
                if two_gauge and same_source:
                    raise AccessoryError(
                        "The height gauge and indicator readings came from the same source. Check which "
                        "measurement device each asset uses, then capture again."
                    )
                if not two_gauge and not same_source:
                    raise AccessoryError("The source changed between A and B. Capture both again using one instrument.")
        except CAPTURE_ERRORS as error:
            self._error(f"Asset {pending.request.asset_id}: {error}")
            return
        if pending.request.input_name == "a":
            self.first = (pending.context, reading, value)
            panel.input_a_entry.setText(str(value))
            if pending.follow_up is not None:
                self._start(characteristic, *pending.follow_up, "b")
            else:
                panel.set_progress("A captured. Reposition the same instrument, then Capture B (Ctrl+M).")
                panel.input_b_entry.setFocus()
        else:
            first = self.first
            self.first = None
            panel.state = "In Progress"
            if pending.request.input_name == "b" and first is not None:
                panel.input_b_entry.setText(str(value))
                result, _calculation = panel.paired_value(characteristic, first[2], value)
                panel.calculated.setText(str(result))
                panel.evaluate_value(characteristic, result, input_a=first[2], input_b=value)
            elif pending.request.input_name == "measurement":
                panel.measurement_entry.setText(str(value))
                panel.evaluate_value(characteristic, value)
        self.refresh()

    def _error(self, message: str) -> None:
        self.invalidate(message)
        self._clear_inputs()
        logger.error("Measurement capture: %s", message)
        self.owner.set_progress(message)
        self.owner.set_result("CAPTURE ERROR", "#f6d365", "black")
        self.refresh()

    def invalidate(self, reason: str = "Capture reset.") -> None:
        pending, self.pending = self.pending, None
        had_capture = pending is not None or self.first is not None
        self.first = None
        self.timer.stop()
        if pending is not None:
            pending.future.cancel()
            try:
                pending.registration.accessory.cancel(pending.request.capture_id)
            except CAPTURE_ERRORS as error:
                logger.error("Measurement capture cancellation failed: %s", error, exc_info=True)
                reason += f" Accessory cancellation failed: {error}"
        if had_capture:
            self._clear_inputs()
            self.owner.set_progress(reason)
            logger.info("Measurement capture: %s", reason)
        self.button.setEnabled(self._ready())
