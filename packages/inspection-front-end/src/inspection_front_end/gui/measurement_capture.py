"""UI-thread capture coordinator shared by Inspection and In Process."""

from __future__ import annotations

from concurrent.futures import CancelledError, Future
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from time import monotonic
import tkinter as tk
from tkinter import ttk
from typing import TYPE_CHECKING
from uuid import uuid4

from qms_common.gui_helpers import bind_within
from qms_common.inspection_documents import TWO_GAUGE_MEASUREMENT_TYPE
from qms_common.measurement_accessory import (
    AccessoryError, AcquisitionMode, CAPTURE_TIMEOUT_SECONDS, CaptureRequest, InputName, Reading,
    Registration, expected_acquisition_mode, get_accessory, validate_reading,
)

if TYPE_CHECKING:
    from .inspection import InspectionFrame

logger = logging.getLogger("open_erp")
_CAPTURE_ERRORS = (OSError, RuntimeError, ValueError, TypeError, CancelledError)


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


class CaptureControls(ttk.Frame):
    def __init__(self, parent, owner: InspectionFrame):
        super().__init__(parent)
        self.owner = owner
        self.registration = get_accessory()
        self.mode = tk.StringVar(self, value="Capture")
        self.pending: PendingCapture | None = None
        self.first: tuple[tuple, Reading, float] | None = None
        self._poll_id = None
        self._key_down = False
        ttk.Label(self, text="Input:").pack(side="left")
        for mode in ("Gauge button", "Capture"):
            ttk.Radiobutton(
                self, text=mode, variable=self.mode, value=mode, command=self._change_mode,
            ).pack(side="left", padx=(6, 0))
        self.button = ttk.Button(self, text="Capture (Ctrl+M)", command=self.request_capture)
        self.button.pack(side="left", padx=(8, 0))
        self.button.bind("<FocusIn>", owner.resume_inspection)
        window = owner.winfo_toplevel()
        self._bindings = {
            sequence: bind_within(owner, sequence, self._key_press, window)
            for sequence in ("<Control-m>", "<Control-M>")
        }
        # Releases and focus loss may arrive elsewhere in the window; they only clear held keys.
        self._bindings.update({
            sequence: window.bind(sequence, callback, add="+")
            for sequence, callback in (
                ("<KeyRelease-m>", self._key_release), ("<KeyRelease-M>", self._key_release),
                ("<FocusOut>", self._window_focus_out),
            )
        })
        self._traces = [
            (variable, variable.trace_add("write", self._selection_changed))
            for variable in (owner.part_id_var, owner.asset_tag_var, owner.indicator_tag_var)
        ]
        owner.bind("<Unmap>", self._hidden, add="+")
        owner.bind("<Map>", self._shown, add="+")
        owner.bind("<Destroy>", self._destroyed, add="+")
        self.refresh()

    @property
    def using_capture(self) -> bool:
        return self.registration is not None and self.mode.get() == "Capture"

    def _context(self) -> tuple:
        frame = self.owner
        if not frame.characteristics or frame.current_index >= len(frame.characteristics):
            return ()
        characteristic = frame.characteristics[frame.current_index]
        return (
            id(frame.plan), id(frame.batch), str(frame.job_path), frame.part_id_var.get().strip(),
            frame.current_index, id(characteristic), characteristic.balloon,
            characteristic.measurement_type, characteristic.asset_id, characteristic.asset_tag,
            characteristic.units, characteristic.nominal, characteristic.plus_tolerance,
            characteristic.minus_tolerance, characteristic.indicator_asset_id, characteristic.indicator_asset_tag,
            characteristic.indicator_reversed,
        )

    def _ready(self) -> bool:
        frame = self.owner
        return bool(
            self.using_capture and frame.active and frame.winfo_ismapped()
            and not frame.tk.call("grab", "current", frame) and frame.state in ("In Progress", "Paused")
            and frame.advance_callback_id is None and not frame.decision_open
            and self._context()
            and frame._measurement_kind(frame.characteristics[frame.current_index])
            in ("direct", "indirect", TWO_GAUGE_MEASUREMENT_TYPE)
        )

    def refresh(self):
        registration = get_accessory()
        if registration is not self.registration:
            self.invalidate("Measurement accessory changed; capture again.")
            self.registration = registration
            self.mode.set("Capture")
        if self.registration is None:
            self.pack_forget()
        else:
            self.pack(anchor="w", pady=(6, 0))
        self.button.configure(state="normal" if self._ready() and self.pending is None else "disabled")
        frame = self.owner
        if frame.active and frame.state in ("In Progress", "Paused") and self._context():
            state = "readonly" if self.using_capture else "normal"
            kind = frame._measurement_kind(frame.characteristics[frame.current_index])
            if kind == "direct":
                frame.measurement_entry.configure(state=state)
            elif kind in ("indirect", TWO_GAUGE_MEASUREMENT_TYPE):
                frame.input_a_entry.configure(state=state)
                frame.input_b_entry.configure(state=state)

    def _change_mode(self):
        self.invalidate("Input mode changed; capture again.")
        self._clear_inputs()
        self.refresh()
        self.owner._focus_current_measurement()

    def _clear_inputs(self):
        self.owner.input_var.set("")
        self.owner.input_a_var.set("")
        self.owner.input_b_var.set("")
        self.owner.calculated_var.set("-")

    def _selection_changed(self, *_args):
        self.invalidate("Part or asset selection changed; capture again.")

    def _shown(self, event):
        if event.widget is self.owner:
            self.refresh()

    def _hidden(self, event):
        if event.widget is self.owner:
            self._key_down = False
            self.invalidate("Capture cancelled because Inspection is no longer visible.")

    def _key_press(self, _event):
        self.refresh()
        if not self._ready():
            return
        if not self._key_down:
            self._key_down = True
            self.request_capture()
        return "break"

    def _key_release(self, _event):
        self._key_down = False

    def _window_focus_out(self, event):
        if event.widget is self.owner.winfo_toplevel():
            self._key_down = False

    def request_capture(self) -> bool:
        """One explicit action; safe to call from an on-screen button or UI-thread pedal."""
        self.refresh()
        if self.pending is not None or not self._ready():
            return False
        frame = self.owner
        characteristic = frame.characteristics[frame.current_index]
        context = self._context()
        if self.first is not None and self.first[0] != context:
            self.invalidate("Inspection changed; capture A again.")
        units = characteristic.units
        if units not in ("mm", "in"):
            self._error("Set this characteristic's Units to mm or in before capturing.")
            return False
        frame._refresh_asset_tag_options()
        asset_id = self._eligible_asset_id(frame.asset_tag_options, characteristic.asset_tag, characteristic.asset_id)
        if frame._measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
            indicator_id = self._eligible_asset_id(
                frame.indicator_tag_options, characteristic.indicator_asset_tag, characteristic.indicator_asset_id,
            )
            if not asset_id or not indicator_id:
                self._error("Select an eligible Metrology asset for both the height gauge and the indicator before capturing.")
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
        if frame._measurement_kind(characteristic) == "indirect":
            input_name = "b" if self.first is not None else "a"
        return self._start(characteristic, asset_id, characteristic.asset_tag, input_name)

    def _eligible_asset_id(self, options, tag, asset_id) -> str:
        matches = [option for option in options if self.owner._asset_option_matches(option, tag, asset_id)]
        return matches[0].get("id", "") if len(matches) == 1 else ""

    def _start(self, characteristic, asset_id, asset_tag, input_name: InputName, follow_up=None) -> bool:
        frame = self.owner
        request = CaptureRequest(
            str(uuid4()), asset_id, characteristic.units, input_name, datetime.now(timezone.utc),
        )
        registration = self.registration
        if registration is None:
            return False
        deadline = monotonic() + CAPTURE_TIMEOUT_SECONDS
        try:
            future = registration.accessory.capture(request)
            if not isinstance(future, Future):
                raise AccessoryError("The measurement accessory must return a Future.")
            mode = expected_acquisition_mode(registration.accessory, request.capture_id)
        except _CAPTURE_ERRORS as error:
            self._error(f"Asset {asset_tag}: {error}")
            return False
        frame.resume_inspection()
        self.pending = PendingCapture(request, future, registration, self._context(), deadline, mode, follow_up)
        self.button.configure(state="disabled")
        label = input_name.upper()
        if frame._measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
            label = "height" if input_name == "a" else "indicator"
        frame.progress_var.set(f"Capturing {label} from {asset_tag} (5 second timeout)...")
        self._poll_id = self.after(25, self._poll)
        return True

    def _poll(self):
        self._poll_id = None
        pending = self.pending
        if pending is None:
            return
        if (
            pending.context != self._context() or get_accessory() is not pending.registration
            or not self._ready()
        ):
            self.invalidate("Inspection changed; capture cancelled.")
            self.refresh()
            return
        if monotonic() >= pending.deadline:
            self.invalidate("Capture timed out.")
            self._error(f"No reading from asset {pending.request.asset_id} within 5 seconds.")
            return
        if not pending.future.done():
            self._poll_id = self.after(25, self._poll)
            return
        self.pending = None
        frame = self.owner
        characteristic = frame.characteristics[frame.current_index]
        two_gauge = frame._measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE
        try:
            reading = pending.future.result()
            value = validate_reading(
                pending.request, reading, pending.acquisition_mode, datetime.now(timezone.utc),
            )
            if self.first is not None:
                same_source = reading.source_id == self.first[1].source_id
                if two_gauge and same_source:
                    raise AccessoryError(
                        "The height gauge and indicator readings came from the same source. Check which "
                        "measurement device each asset uses, then capture again."
                    )
                if not two_gauge and not same_source:
                    raise AccessoryError("The source changed between A and B. Capture both again using one instrument.")
        except _CAPTURE_ERRORS as error:
            self._error(f"Asset {pending.request.asset_id}: {error}")
            return
        if pending.request.input_name == "a":
            self.first = (pending.context, reading, value)
            frame.input_a_var.set(str(value))
            if pending.follow_up is not None:
                self._start(characteristic, *pending.follow_up, "b")
            else:
                frame.progress_var.set("A captured. Reposition the same instrument, then Capture B (Ctrl+M).")
                frame.input_b_entry.focus_set()
        else:
            first = self.first
            self.first = None
            frame.state = "In Progress"
            if pending.request.input_name == "b" and first is not None:
                frame.input_b_var.set(str(value))
                result, _calculation = frame._paired_value(characteristic, first[2], value)
                frame.calculated_var.set(str(result))
                frame._evaluate_value(characteristic, result, input_a=first[2], input_b=value)
            elif pending.request.input_name == "measurement":
                frame.input_var.set(str(value))
                frame._evaluate_value(characteristic, value)
        self.refresh()

    def _error(self, message):
        self.invalidate(message)
        self._clear_inputs()
        logger.error("Measurement capture: %s", message)
        self.owner.progress_var.set(message)
        self.owner.result_label.configure(text="CAPTURE ERROR", bg="#f6d365", fg="black")
        self.refresh()

    def invalidate(self, reason="Capture reset."):
        pending, self.pending = self.pending, None
        had_capture = pending is not None or self.first is not None
        self.first = None
        if self._poll_id is not None:
            self.after_cancel(self._poll_id)
            self._poll_id = None
        if pending is not None:
            pending.future.cancel()
            try:
                pending.registration.accessory.cancel(pending.request.capture_id)
            except _CAPTURE_ERRORS as error:
                logger.error("Measurement capture cancellation failed: %s", error, exc_info=True)
                reason += f" Accessory cancellation failed: {error}"
        if had_capture:
            self._clear_inputs()
            self.owner.progress_var.set(reason)
            logger.info("Measurement capture: %s", reason)
        if self.button.winfo_exists():
            self.button.configure(state="normal" if self._ready() else "disabled")

    def _destroyed(self, event):
        if event.widget is self.owner:
            self.invalidate("Inspection closed; capture cancelled.")
            for variable, trace in self._traces:
                variable.trace_remove("write", trace)
            for sequence, binding in self._bindings.items():
                self.owner.winfo_toplevel().unbind(sequence, binding)
