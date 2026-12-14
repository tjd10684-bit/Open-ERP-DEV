"""Interactive inspection entry for the currently loaded job."""

from __future__ import annotations

import copy
import os
import logging
from concurrent.futures import Future, wait
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk
import re
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from qms_common.gui_helpers import application_has_focus, bind_within, center_window
from qms_common.session import jsonable, read_variables, write_variables

from datetime import datetime
from ..modules.excel_storage import (
    TWO_GAUGE_MEASUREMENT_TYPE,
    VISUAL_MEASUREMENT_TYPE,
    Batch,
    Characteristic,
    ExcelStorageError,
    InspectionPlan,
    Measurement,
    Part,
    file_signature,
    load_workbook_data,
    save_workbook_data,
    save_workbook_in_background,
    two_gauge_result,
)
from ..modules.chimes import play_inspection_chime
from ..modules.tool_lookup import asset_option_matches, asset_options_for_method, load_asset_tag_options
from ..modules.asset_traceability import asset_evidence, same_asset
from .drawing_view import DrawingError, DrawingWindow
from .characteristic_image import ImagePanel
from .measurement_capture import CaptureControls
from .equipment_setup import EquipmentSetup


logger = logging.getLogger("open_erp")
# Plan fields (and Plan Setup columns) that hold a characteristic's assigned gauges.
ASSET_ASSIGNMENT_FIELDS = ("asset_tag", "asset_id", "indicator_asset_tag", "indicator_asset_id")


def is_value_within_tolerance(characteristic, value, decimal_places=6):
    lower = round(characteristic.nominal - characteristic.minus_tolerance, decimal_places)
    upper = round(characteristic.nominal + characteristic.plus_tolerance, decimal_places)
    reading = round(value, decimal_places)
    return lower <= reading <= upper


class InspectionFrame(ttk.Frame):
    """Display one characteristic at a time and evaluate direct measurements."""

    def __init__(self, parent):
        super().__init__(parent)
        self.plan: InspectionPlan | None = None
        self.batch: Batch | None = None
        self.characteristics = []
        self.current_index = 0
        self.measurement_records = []
        self.pending_job = None
        self._equipment_reviewed = False
        self._equipment_setup_open = False
        self.advance_callback_id = None
        self.next_part_callback_id = None
        self.decision_open = False
        self._decision_dialog: tk.Toplevel | None = None
        self._remeasure_key_down = False
        self._next_part_key_down = False
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.active = False
        self.job_path = None
        self.state = "Not Loaded"

        self.part_id_var = tk.StringVar()
        self.input_var = tk.StringVar()
        self.input_a_var = tk.StringVar()
        self.input_b_var = tk.StringVar()
        self.calculated_var = tk.StringVar(value="-")
        self.balloon_var = tk.StringVar(value="-")
        self.description_var = tk.StringVar(value="-")
        self.nominal_var = tk.StringVar(value="-")
        self.tolerance_var = tk.StringVar(value="-")
        self.type_var = tk.StringVar(value="-")
        self.asset_tag_var = tk.StringVar(value="")
        self.asset_tag_options = []
        self.indicator_tag_var = tk.StringVar(value="")
        self.indicator_tag_options = []
        self.plan_frame = None
        self.progress_var = tk.StringVar(value="No job loaded")
        self.source_var = tk.StringVar(value="No job workbook loaded")
        self.chime_enabled_var = tk.BooleanVar(value=True)
        self.continue_mode_var = tk.StringVar(value="Button")
        self._chime_results: list[tuple[str, Future[None]]] = []
        self._chime_poll_id = None
        self._workbook = None  # the job workbook as last read or queued for writing
        self._workbook_path = None
        self._workbook_signature = None
        self._save_future: Future | None = None
        self._save_poll_id = None
        self._save_error: Exception | None = None
        self.drawing_window: DrawingWindow | None = None

        self.build_ui()
        self.continue_mode_var.trace_add("write", self._on_continue_mode_changed)
        self.bind("<Map>", self._on_inspection_visibility_changed, add="+")
        self.bind("<Unmap>", self._on_inspection_visibility_changed, add="+")
        self.bind("<Destroy>", self._cancel_chimes_on_destroy, add="+")
        self._session_saved = self._session_snapshot()

    def build_ui(self):
        self.columnconfigure(1, weight=1)

        ttk.Label(self, text="Part ID:").grid(
            row=0, column=0, sticky="w", padx=10, pady=8
        )
        part_id_frame = ttk.Frame(self)
        part_id_frame.grid(
            row=0, column=1, columnspan=2, sticky="w", padx=10, pady=8
        )
        ttk.Entry(
            part_id_frame,
            textvariable=self.part_id_var,
            width=25,
        ).pack(side="left")
        ttk.Checkbutton(
            part_id_frame,
            text="Chime",
            variable=self.chime_enabled_var,
        ).pack(side="left", padx=(10, 0))
        self.last_part_button = ttk.Button(
            part_id_frame,
            text="Last Part",
            command=self.start_previous_part,
            state="disabled",
        )
        self.last_part_button.pack(side="left", padx=(10, 0))
        self.next_part_button = ttk.Button(
            part_id_frame,
            text="Next Part",
            command=self.start_next_part,
            state="disabled",
        )
        self.next_part_button.pack(side="left", padx=(10, 0))
        self.open_pdf_button = ttk.Button(
            part_id_frame,
            text="Customer Drawing",
            command=self.open_inspection_pdf,
            state="disabled",
        )
        self.open_pdf_button.pack(side="left", padx=(10, 0))
        self.show_drawing_button = ttk.Button(
            part_id_frame,
            text="Inspection Drawing",
            command=self.show_drawing,
            state="disabled",
        )
        self.show_drawing_button.pack(side="left", padx=(10, 0))
        continue_area = ttk.Frame(self)
        continue_area.grid(row=5, column=0, columnspan=2, sticky="w", padx=10, pady=5)
        continue_frame = ttk.Frame(continue_area)
        continue_frame.pack(anchor="w")
        ttk.Label(continue_frame, text="Next part:").pack(side="left")
        for mode in ("Button", "Timer"):
            ttk.Radiobutton(
                continue_frame, text=mode, variable=self.continue_mode_var, value=mode,
            ).pack(side="left", padx=(8, 0))
        ttk.Label(continue_frame, text="Button: Space / Enter    Timer: 2 seconds").pack(
            side="left", padx=(12, 0),
        )
        self.equipment_button = ttk.Button(
            continue_frame, text="Assign Equipment...", command=self.assign_equipment, state="disabled",
        )
        self.equipment_button.pack(side="left", padx=(12, 0))
        ttk.Label(
            continue_area, text="Retry current measurement: Ctrl+R    Next completed part: Ctrl+N",
        ).pack(anchor="w")

        details = ttk.LabelFrame(self, text="Current Characteristic")
        details.grid(
            row=1, column=0, columnspan=2,
            sticky="ew", padx=10, pady=10
        )
        details.columnconfigure(1, weight=1)
        details.columnconfigure(2, weight=1)

        rows = (
            ("Balloon:", self.balloon_var),
            ("Description:", self.description_var),
            ("Nominal:", self.nominal_var),
            ("Tolerance:", self.tolerance_var),
            ("Type:", self.type_var),
        )
        for row, (label, variable) in enumerate(rows):
            ttk.Label(details, text=label).grid(
                row=row, column=0, sticky="w", padx=10, pady=5
            )
            value = ttk.Label(details, textvariable=variable, wraplength=360)
            value.grid(row=row, column=1, sticky="ew", padx=10, pady=5)
            if variable is self.description_var:
                value.bind("<Configure>", lambda event: event.widget.configure(wraplength=max(1, event.width)))

        asset_tag_row = len(rows)
        self.asset_category_var = tk.StringVar()
        self.asset_tag_label = ttk.Label(details, text="Asset Tag:")
        self.asset_tag_label.grid(
            row=asset_tag_row, column=0, sticky="w", padx=10, pady=5
        )
        self.asset_tag_combo = ttk.Combobox(
            details,
            textvariable=self.asset_tag_var,
            state="readonly",
            values=(),
            postcommand=self._refresh_asset_tag_options,
        )
        self.asset_tag_combo.grid(
            row=asset_tag_row, column=1, sticky="ew", padx=10, pady=5
        )
        self.asset_tag_combo.bind(
            "<<ComboboxSelected>>", self._on_asset_tag_selected
        )
        self.indicator_tag_label = ttk.Label(details, text="Indicator:")
        self.indicator_tag_label.grid(row=asset_tag_row + 1, column=0, sticky="w", padx=10, pady=5)
        self.indicator_tag_combo = ttk.Combobox(
            details, textvariable=self.indicator_tag_var, state="readonly", values=(),
            postcommand=self._refresh_asset_tag_options,
        )
        self.indicator_tag_combo.grid(row=asset_tag_row + 1, column=1, sticky="ew", padx=10, pady=5)
        self.indicator_tag_combo.bind("<<ComboboxSelected>>", self._on_indicator_tag_selected)
        self.indicator_tag_label.grid_remove()
        self.indicator_tag_combo.grid_remove()
        category_hint = ttk.Label(details, textvariable=self.asset_category_var, wraplength=360, style="Hint.TLabel")
        category_hint.grid(row=asset_tag_row + 2, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 5))
        category_hint.bind("<Configure>", lambda event: event.widget.configure(wraplength=max(1, event.width)))
        self.image_panel = ImagePanel(details, on_close=self._focus_current_measurement)
        self.image_panel.grid(
            row=0, column=2, rowspan=asset_tag_row + 3, sticky="nsew", padx=10, pady=5,
        )

        ttk.Label(self, textvariable=self.progress_var).grid(
            row=2, column=0, columnspan=2, sticky="w", padx=10, pady=5
        )
        self.measurement_label = ttk.Label(self, text="Measurement:")
        self.measurement_label.grid(
            row=3, column=0, sticky="w", padx=10, pady=10
        )
        self.measurement_entry = ttk.Entry(
            self,
            textvariable=self.input_var,
            font=("TkDefaultFont", 16),
        )
        self.measurement_entry.grid(
            row=3, column=1, sticky="ew", padx=10, pady=10
        )
        self.measurement_entry.bind("<Return>", self.evaluate_measurement)
        self.measurement_entry.bind("<FocusOut>", self.pause_inspection)
        self.measurement_entry.bind("<FocusIn>", self.resume_inspection)
        self.indirect_frame = ttk.Frame(self)
        self.indirect_frame.grid(
            row=3, column=0, columnspan=2, sticky="ew", padx=10, pady=10
        )
        self.indirect_frame.columnconfigure(1, weight=1)
        self.input_a_label = ttk.Label(self.indirect_frame, text="Measurement A:")
        self.input_a_label.grid(
            row=0, column=0, sticky="w", padx=5, pady=4
        )
        self.input_a_entry = ttk.Entry(
            self.indirect_frame, textvariable=self.input_a_var,
            font=("TkDefaultFont", 16),
        )
        self.input_a_entry.grid(row=0, column=1, sticky="ew", padx=5, pady=4)
        self.input_a_entry.bind("<Return>", self._focus_indirect_b)
        self.input_a_entry.bind("<FocusOut>", self.pause_inspection)
        self.input_a_entry.bind("<FocusIn>", self.resume_inspection)
        self.input_b_label = ttk.Label(self.indirect_frame, text="Measurement B:")
        self.input_b_label.grid(
            row=1, column=0, sticky="w", padx=5, pady=4
        )
        self.input_b_entry = ttk.Entry(
            self.indirect_frame, textvariable=self.input_b_var,
            font=("TkDefaultFont", 16),
        )
        self.input_b_entry.grid(row=1, column=1, sticky="ew", padx=5, pady=4)
        self.input_b_entry.bind("<Return>", self.evaluate_indirect_measurement)
        self.input_b_entry.bind("<FocusOut>", self.pause_inspection)
        self.input_b_entry.bind("<FocusIn>", self.resume_inspection)
        self.calculated_label = ttk.Label(self.indirect_frame, text="Calculated Difference:")
        self.calculated_label.grid(
            row=2, column=0, sticky="w", padx=5, pady=4
        )
        ttk.Label(
            self.indirect_frame, textvariable=self.calculated_var
        ).grid(row=2, column=1, sticky="w", padx=5, pady=4)
        self.indirect_frame.grid_remove()
        self.go_nogo_frame = ttk.Frame(self)
        self.go_nogo_frame.grid(
            row=3, column=0, columnspan=2, sticky="w", padx=10, pady=10
        )
        self.go_button = ttk.Button(
            self.go_nogo_frame,
            text="GO",
            command=self.evaluate_go,
        )
        self.go_button.pack(side="left", padx=(0, 10))
        self.go_button.bind("<FocusOut>", self.pause_inspection)
        self.go_button.bind("<FocusIn>", self.resume_inspection)
        self.no_go_button = ttk.Button(
            self.go_nogo_frame,
            text="NO-GO",
            command=self.evaluate_no_go,
        )
        self.no_go_button.pack(side="left")
        self.no_go_button.bind("<FocusOut>", self.pause_inspection)
        self.no_go_button.bind("<FocusIn>", self.resume_inspection)
        self.go_nogo_frame.grid_remove()

        self.result_label = tk.Label(
            self,
            text="READY",
            width=18,
            height=2,
            font=("TkDefaultFont", 16, "bold"),
            bg="#d9d9d9",
        )
        self.result_label.grid(
            row=4, column=0, columnspan=2, padx=10, pady=15
        )
        ttk.Label(self, text="Source workbook:").grid(
            row=6, column=0, sticky="w", padx=10, pady=(20, 5)
        )
        self.source_entry = ttk.Entry(
            self,
            textvariable=self.source_var,
            state="readonly",
        )
        self.source_entry.grid(
            row=6, column=1, sticky="ew", padx=10, pady=(20, 5)
        )
        self._key_bindings = {
            sequence: bind_within(self, sequence, self._handle_next_part_key)
            for sequence in ("<Return>", "<space>")
        }
        self._key_bindings.update(self._bind_inspection_keys(self.winfo_toplevel()))
        self.capture_controls = CaptureControls(continue_area, self)

    def request_capture(self) -> bool:
        """Request one reading for the selected asset; call only from the UI thread."""
        return self.capture_controls.request_capture()

    def _bind_inspection_keys(self, window):
        bindings = {
            sequence: bind_within(self, sequence, callback, window)
            for sequence, callback in (
                ("<Control-r>", self._handle_remeasure_key),
                ("<Control-R>", self._handle_remeasure_key),
                ("<Control-n>", self._handle_next_part_key),
                ("<Control-N>", self._handle_next_part_key),
            )
        }
        # Releases and focus loss may arrive elsewhere in the window; they only clear held keys.
        bindings.update({
            sequence: window.bind(sequence, callback, add="+")
            for sequence, callback in (
                ("<KeyRelease-r>", self._release_remeasure_key),
                ("<KeyRelease-R>", self._release_remeasure_key),
                ("<KeyRelease-n>", self._release_next_part_key),
                ("<KeyRelease-N>", self._release_next_part_key),
                ("<FocusOut>", self._inspection_focus_out),
            )
        })
        return bindings

    def _handle_remeasure_key(self, _event):
        if not self.active or not self.winfo_ismapped():
            return
        if self._remeasure_key_down:
            return "break"
        if self.request_remeasure():
            self._remeasure_key_down = True
            return "break"

    def _release_remeasure_key(self, _event):
        self._remeasure_key_down = False

    def _release_next_part_key(self, _event):
        self._next_part_key_down = False

    def _inspection_focus_out(self, _event):
        if not application_has_focus(self):
            self._remeasure_key_down = False
            self._next_part_key_down = False

    def request_remeasure(self) -> bool:
        """Retry the current unsaved measurement without advancing or recording a result."""
        if (
            not self.active
            or self._equipment_setup_open
            or self.state not in ("In Progress", "Paused", "Decision")
            or self.advance_callback_id is not None
            or not 0 <= self.current_index < len(self.characteristics)
            or self._measurement_kind(self.characteristics[self.current_index])
            not in ("direct", "indirect", "gonogo", VISUAL_MEASUREMENT_TYPE, TWO_GAUGE_MEASUREMENT_TYPE)
        ):
            return False
        grab = self.grab_current()
        if grab is not None and grab is not self._decision_dialog:
            return False
        self._close_decision_dialog()
        self.resume_inspection()
        self.state = "In Progress"
        self.capture_controls.invalidate("Remeasure requested; capture again.")
        self.input_var.set("")
        self.input_a_var.set("")
        self.input_b_var.set("")
        self.calculated_var.set("-")
        self.result_label.configure(text="REMEASURE", bg="#f6d365", fg="black")
        self._focus_current_measurement()
        self.capture_controls.refresh()
        return True

    @staticmethod
    def _measurement_kind(characteristic):
        return str(characteristic.measurement_type or "").strip().casefold()

    @classmethod
    def _uses_two_readings(cls, characteristic):
        return cls._measurement_kind(characteristic) in ("indirect", TWO_GAUGE_MEASUREMENT_TYPE)

    @classmethod
    def _paired_value(cls, characteristic, input_a, input_b):
        """Return (value, calculation) for a characteristic read as A/B or height/indicator."""
        if cls._measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
            return two_gauge_result(input_a, input_b, characteristic.indicator_reversed)
        return abs(input_a - input_b), "ABS(A - B)"

    def _session_variables(self):
        return {
            "part_id": self.part_id_var,
            "input": self.input_var,
            "input_a": self.input_a_var,
            "input_b": self.input_b_var,
            "asset_tag": self.asset_tag_var,
            "indicator_tag": self.indicator_tag_var,
            "chime": self.chime_enabled_var,
            "continue_mode": self.continue_mode_var,
        }

    def _session_snapshot(self):
        return (
            str(self.job_path) if self.job_path else "",
            self.batch.batch_id if self.batch else "",
            self.current_index,
            self.part_has_failed_result,
            self.part_has_skipped_result,
            read_variables(self._session_variables()),
        )

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "inspection_front_end.inspection"

    def has_unsaved_changes(self) -> bool:
        return self._session_snapshot() != self._session_saved or self._save_error is not None

    def session_title(self) -> str:
        if not self.batch:
            return "Inspection results - no job loaded"
        part = self.part_id_var.get().strip() or "next part"
        return f"Inspection results - {self.batch.batch_id} / {part}"

    def session_save(self) -> None:
        if self.capture_controls.using_capture:
            self.capture_controls.invalidate("Session save cancelled the capture; request a new reading.")
        if self._save_error is not None:
            try:
                self._workbook_signature = file_signature(save_workbook_data(self._workbook_path, self._workbook))
                self._save_error = None
            except (ExcelStorageError, OSError, RuntimeError, ValueError):
                pass
        if (
            not self.active
            or self._equipment_setup_open
            or self.capture_controls.using_capture
            or self.state not in {"In Progress", "Paused"}
            or self.advance_callback_id is not None
            or not self.characteristics
            or self.current_index >= len(self.characteristics)
        ):
            self._session_saved = self._session_snapshot()
            return

        if self.state == "Paused":
            self.resume_inspection()
        characteristic = self.characteristics[self.current_index]
        measurement_kind = self._measurement_kind(characteristic)
        try:
            if measurement_kind == "direct":
                text = self.input_var.get().strip()
                if not text:
                    self._session_saved = self._session_snapshot()
                    return
                value = float(text)
                input_a = input_b = None
                calculation = ""
            elif self._uses_two_readings(characteristic):
                text_a = self.input_a_var.get().strip()
                text_b = self.input_b_var.get().strip()
                if not text_a and not text_b:
                    self._session_saved = self._session_snapshot()
                    return
                input_a = float(text_a)
                input_b = float(text_b)
                value, calculation = self._paired_value(characteristic, input_a, input_b)
            else:
                self._session_saved = self._session_snapshot()
                return
        except ValueError:
            return

        if not is_value_within_tolerance(characteristic, value):
            return
        if self.record_measurement(characteristic, value, "PASS", input_a, input_b, calculation):
            self.current_index += 1
            self.show_current_characteristic()
            self._session_saved = self._session_snapshot()

    def session_draft(self) -> dict:
        fields = read_variables(self._session_variables())
        if self.capture_controls.using_capture:
            fields.update(input="", input_a="", input_b="")
        return {
            "plan": jsonable(self.plan),
            "batch": jsonable(self.batch),
            "job_path": str(self.job_path) if self.job_path else None,
            "current_index": self.current_index,
            "state": self.state,
            "part_has_failed_result": self.part_has_failed_result,
            "part_has_skipped_result": self.part_has_skipped_result,
            "measurement_records": jsonable(self.measurement_records),
            "fields": fields,
        }

    def session_restore(self, draft: dict) -> None:
        self._cancel_next_part_timer()
        plan = self._session_plan_from_draft(draft.get("plan"))
        batch = self._session_batch_from_draft(draft.get("batch"))
        job_path = Path(draft["job_path"]) if draft.get("job_path") else None
        if plan and batch:
            self.set_job(plan, batch, job_path)
            self.active = True
            self.pending_job = (plan, batch)
            self.characteristics = sorted(plan.characteristics, key=lambda characteristic: characteristic.balloon)
            self.current_index = min(int(draft.get("current_index", 0)), len(self.characteristics))
            self.part_has_failed_result = bool(draft.get("part_has_failed_result"))
            self.part_has_skipped_result = bool(draft.get("part_has_skipped_result"))
            self.measurement_records = list(draft.get("measurement_records", []))
            self.state = "In Progress"
            if self.current_index < len(self.characteristics):
                self.show_current_characteristic()
        else:
            self.clear_job()
        write_variables(self._session_variables(), draft.get("fields", {}))
        restored_state = draft.get("state")
        if restored_state in {"Ready", "In Progress", "Paused", "Complete"}:
            self.state = restored_state
        self.capture_controls.invalidate("Recovered draft; capture a new reading.")
        if self.capture_controls.using_capture:
            self.input_var.set("")
            self.input_a_var.set("")
            self.input_b_var.set("")
            self.calculated_var.set("-")
        self.capture_controls.refresh()
        self._session_saved = None
        self.progress_var.set("Recovered draft - check it, then Save")

    @staticmethod
    def _session_plan_from_draft(data):
        if not data:
            return None
        characteristics = [Characteristic(**item) for item in data.get("characteristics", [])]
        payload = dict(data)
        payload["characteristics"] = characteristics
        return InspectionPlan(**payload)

    @staticmethod
    def _session_batch_from_draft(data):
        return Batch(**data) if data else None

    def pause_inspection(self, _event=None):
        if self.state != "In Progress":
            return
        self.state = "Paused"
        self.progress_var.set(
            "Inspection paused. Use Last Part or Next Part, "
            "or click the measurement field to resume."
        )
        self.next_part_button.configure(state="normal")
        self.last_part_button.configure(
            state=(
                "normal"
                if self._previous_part_id(self.part_id_var.get().strip())
                != self.part_id_var.get().strip()
                else "disabled"
            )
        )

    def resume_inspection(self, _event=None):
        if self.state != "Paused":
            return
        self.state = "In Progress"
        self.next_part_button.configure(state="disabled")
        self.last_part_button.configure(state="disabled")
        self.progress_var.set(
            f"Characteristic {self.current_index + 1} of "
            f"{len(self.characteristics)}"
        )

    def set_job(self, plan: InspectionPlan, batch: Batch, job_path=None):
        """Load a job without starting inspection until the tab is selected."""
        self.capture_controls.invalidate("Job changed; capture cancelled.")
        self._finish_workbook_saves()
        self._cancel_scheduled_advance()
        self._cancel_next_part_timer()
        self._close_decision_dialog()
        self.pending_job = (plan, batch)
        self._equipment_reviewed = False
        self.plan = plan
        self.batch = batch
        self.job_path = job_path
        self.source_var.set(
            str(job_path)
            if job_path
            else "Not specified"
        )
        self.active = False
        self.state = "Ready"
        self.equipment_button.configure(state="normal" if plan.characteristics else "disabled")
        self.part_id_var.set(f"{batch.batch_id}-001" if batch else "")
        self.measurement_entry.configure(state="disabled")
        self.indirect_frame.grid_remove()
        self.go_nogo_frame.grid_remove()
        self.input_a_entry.configure(state="disabled")
        self.input_b_entry.configure(state="disabled")
        self.next_part_button.configure(state="disabled")
        self.last_part_button.configure(state="disabled")
        self.open_pdf_button.configure(
            state="normal" if self._inspection_pdf_path() else "disabled"
        )
        self._sync_drawing()
        self.progress_var.set("Select the Inspection tab to begin")
        self.image_panel.show_image("")
        self.result_label.configure(text="READY", bg="#d9d9d9", fg="black")
        self.capture_controls.refresh()
        self._session_saved = self._session_snapshot()

    def clear_job(self):
        """Clear active job state without changing the inspection plan editor."""
        self.capture_controls.invalidate("Job cleared; capture cancelled.")
        self._finish_workbook_saves()
        self._cancel_scheduled_advance()
        self._cancel_next_part_timer()
        self._close_decision_dialog()
        self.pending_job = None
        self._equipment_reviewed = False
        self.plan = None
        self.batch = None
        self.characteristics = []
        self.current_index = 0
        self.measurement_records = []
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.active = False
        self.job_path = None
        self.state = "Not Loaded"
        self.equipment_button.configure(state="disabled")
        self.part_id_var.set("")
        self.input_var.set("")
        self.input_a_var.set("")
        self.input_b_var.set("")
        self.calculated_var.set("-")
        self.balloon_var.set("-")
        self.description_var.set("-")
        self.nominal_var.set("-")
        self.tolerance_var.set("-")
        self.type_var.set("-")
        self.image_panel.show_image("")
        self.asset_tag_var.set("")
        self.progress_var.set("No job loaded")
        self.source_var.set("No job workbook loaded")
        self.measurement_entry.configure(state="disabled")
        self.indirect_frame.grid_remove()
        self.go_nogo_frame.grid_remove()
        self.input_a_entry.configure(state="disabled")
        self.input_b_entry.configure(state="disabled")
        self.next_part_button.configure(state="disabled")
        self.last_part_button.configure(state="disabled")
        self.open_pdf_button.configure(state="disabled")
        self._sync_drawing()
        self.result_label.configure(text="READY", bg="#d9d9d9", fg="black")
        self.capture_controls.refresh()
        self._session_saved = self._session_snapshot()

    def _cancel_scheduled_advance(self):
        if self.advance_callback_id is not None:
            self.after_cancel(self.advance_callback_id)
            self.advance_callback_id = None

    def _cancel_next_part_timer(self):
        if self.next_part_callback_id is not None:
            self.after_cancel(self.next_part_callback_id)
            self.next_part_callback_id = None

    def _on_continue_mode_changed(self, *_args):
        self._cancel_next_part_timer()
        if self.state == "Complete":
            self._update_completion_controls()

    def _on_inspection_visibility_changed(self, event):
        if event.widget is self:
            if not self.winfo_ismapped():
                self._remeasure_key_down = False
                self._next_part_key_down = False
                self._cancel_next_part_timer()
            elif self.state == "Complete":
                self._update_completion_controls()

    def _update_completion_controls(self):
        if self.continue_mode_var.get() == "Timer":
            self.progress_var.set(
                "Inspection characteristics complete. Next part starts in 2 seconds "
                "(press Ctrl+N, Space or Enter to start it now)."
            )
            if (self.next_part_callback_id is None and self.active and self.winfo_ismapped()
                    and not self._equipment_setup_open):
                self.next_part_callback_id = self.after(2000, self._continue_after_timer)
        else:
            self.progress_var.set(
                "Inspection characteristics complete. Press Ctrl+N, Space or Enter to continue to the next part."
            )

    def _continue_after_timer(self):
        self.next_part_callback_id = None
        if (
            self.state == "Complete" and self.active and self.winfo_ismapped()
            and self.continue_mode_var.get() == "Timer"
        ):
            self.start_next_part()

    def _schedule_characteristic_refresh(self):
        self._cancel_scheduled_advance()
        self.advance_callback_id = self.after(
            350,
            self._run_scheduled_characteristic_refresh,
        )

    def _run_scheduled_characteristic_refresh(self):
        self.advance_callback_id = None
        self.show_current_characteristic()
        self._session_saved = self._session_snapshot()

    def _play_chime(self, outcome):
        if self.chime_enabled_var.get():
            try:
                result = play_inspection_chime(
                    outcome,
                    fallback=self.winfo_toplevel().bell,
                )
            except (OSError, RuntimeError, ValueError, tk.TclError) as error:
                self._report_chime_error(outcome, error)
                return
            if result is not None:
                self._chime_results.append((outcome, result))
                if self._chime_poll_id is None:
                    self._chime_poll_id = self.after(50, self._check_chime_results)

    def _check_chime_results(self):
        self._chime_poll_id = None
        pending = []
        for outcome, result in self._chime_results:
            if result.cancelled():
                continue
            if not result.done():
                pending.append((outcome, result))
                continue
            try:
                result.result()
            except (OSError, RuntimeError, ValueError) as error:
                self._report_chime_error(outcome, error)
        self._chime_results = pending
        if pending:
            self._chime_poll_id = self.after(50, self._check_chime_results)

    def _report_chime_error(self, outcome, error):
        logger.error("Inspection chime failed: %s", outcome, exc_info=(type(error), error, error.__traceback__))
        if self.chime_enabled_var.get():
            self.chime_enabled_var.set(False)
            for _, result in self._chime_results:
                result.cancel()
            messagebox.showwarning(
                "Inspection Audio",
                f"Could not play the inspection sound:\n{error}\n\n"
                "Chimes have been turned off. Inspection results are still saved normally. "
                "Check the audio output, then check Chime to try again.",
                parent=self,
            )

    def _cancel_chimes_on_destroy(self, event):
        if event.widget is self:
            self._cancel_scheduled_advance()
            self._cancel_next_part_timer()
            for sequence, binding in self._key_bindings.items():
                self.winfo_toplevel().unbind(sequence, binding)
            if self._chime_poll_id is not None:
                self.after_cancel(self._chime_poll_id)
                self._chime_poll_id = None
            if self._save_poll_id is not None:
                self.after_cancel(self._save_poll_id)
                self._save_poll_id = None
            for _, result in self._chime_results:
                result.cancel()
            self._chime_results.clear()

    # The job workbook is kept in memory and written in the background, since a full save of a
    # large workbook takes about a second. Changes are made to a copy and kept only once queued,
    # so a cancelled entry never reaches the file; every write is the complete workbook, so a
    # failed write is caught up by the next one.
    def _job_workbook(self):
        path = self.job_path
        if self._workbook is not None and self._workbook_path == path:
            if self._save_future is not None and not self._save_future.done():
                return self._workbook
            self._settle_workbook_save()
            if self._save_error is not None or file_signature(path) == self._workbook_signature:
                return self._workbook
        self._workbook = load_workbook_data(path)
        self._workbook_path = path
        self._workbook_signature = file_signature(path)
        return self._workbook

    def _queue_workbook_save(self, inspection):
        self._workbook = inspection
        self._workbook_path = self.job_path
        self._save_future = save_workbook_in_background(self.job_path, inspection)
        if self._save_poll_id is None:
            self._save_poll_id = self.after(100, self._check_workbook_save)

    def _check_workbook_save(self):
        self._save_poll_id = None
        if self._save_future is not None and not self._save_future.done():
            self._save_poll_id = self.after(100, self._check_workbook_save)
            return
        self._settle_workbook_save()

    def _settle_workbook_save(self, *, closing=False):
        future, self._save_future = self._save_future, None
        if future is None:
            return
        try:
            signature = future.result()
        except Exception as error:  # anything from the writer thread must reach the inspector
            self._retry_workbook_save(error, closing=closing)
            return
        self._save_error = None
        if signature is not None:
            self._workbook_signature = signature

    def _retry_workbook_save(self, error, leaving=False, *, closing=False):
        while True:
            logger.error("Inspection workbook save failed: %s", self._workbook_path, exc_info=error)
            if not messagebox.askretrycancel(
                "Measurement Save Error",
                f"Could not save the inspection workbook:\n{error}\n\n"
                "The results are still held in this window. If the workbook is open in Excel, "
                "close it, then Retry.\n"
                + ("Cancel keeps Open ERP open with these unsaved results." if closing else
                   "Cancel discards these unsaved results." if leaving else
                   "Cancel keeps them here for now; they are written with the next measurement."),
                parent=self,
            ):
                self._save_error = error
                return
            try:
                self._workbook_signature = file_signature(save_workbook_data(self._workbook_path, self._workbook))
            except Exception as retry_error:
                error = retry_error
                continue
            self._save_error = None
            return

    def confirm_close(self) -> bool:
        """Do not close the inspection until recorded results are safely written."""
        if self._save_future is not None:
            wait([self._save_future])
            self._settle_workbook_save(closing=True)
        elif self._save_error is not None:
            self._retry_workbook_save(self._save_error, closing=True)
        return self._save_error is None

    def _finish_workbook_saves(self):
        """Write any queued results before the frame lets go of the workbook."""
        if self._save_future is not None:
            wait([self._save_future])
            self._settle_workbook_save()
        if self._save_error is not None:
            self._retry_workbook_save(self._save_error, leaving=True)
        self._workbook = self._workbook_path = self._workbook_signature = None
        self._save_error = None

    def _refresh_asset_tag_options(self):
        try:
            all_options = load_asset_tag_options()
        except (RuntimeError, OSError) as error:
            self.asset_tag_options = []
            self.indicator_tag_options = []
            self.asset_tag_combo.configure(values=())
            self.indicator_tag_combo.configure(values=())
            self.asset_category_var.set(str(error))
            messagebox.showerror("Inspection Assets", str(error), parent=self)
            return
        self.asset_tag_options = self.indicator_tag_options = all_options
        current = (
            self.characteristics[self.current_index]
            if self.characteristics and self.current_index < len(self.characteristics) else None
        )
        if current is not None and self._measurement_kind(current) == VISUAL_MEASUREMENT_TYPE:
            self.asset_category_var.set("Visual check - no gauge needed.")
        elif self.requires_asset_category and current is not None:
            self.asset_tag_options, hint = self._eligible_asset_options(
                all_options, current.inspection_method, current.asset_tag, current.asset_id, "Inspection Method",
            )
            if self._measurement_kind(current) == TWO_GAUGE_MEASUREMENT_TYPE:
                self.indicator_tag_options, indicator_hint = self._eligible_asset_options(
                    all_options, current.indicator_method, current.indicator_asset_tag,
                    current.indicator_asset_id, "Indicator Method",
                )
                hint = f"Height gauge: {hint}\nIndicator: {indicator_hint}"
            self.asset_category_var.set(hint)
        else:
            self.asset_category_var.set("")
        self.asset_tag_combo.configure(
            values=[option["display"] for option in self.asset_tag_options]
        )
        self.indicator_tag_combo.configure(
            values=[option["display"] for option in self.indicator_tag_options]
        )

    def _eligible_asset_options(self, all_options, method, stored_tag, stored_id, method_label):
        """Assets allowed for a plan category, with the hint shown under the asset dropdowns."""
        method = method.strip()
        options = asset_options_for_method(all_options, method)
        hint = (
            f"Required category: {method}" + ("" if options else
                " - no eligible assets. Check Metrology category, status and calibration.")
            if method else f"{method_label} is missing. Set a Metrology category in the inspection plan."
        )
        if (stored_tag or stored_id) and not any(
            self._asset_option_matches(option, stored_tag, stored_id) for option in options
        ):
            hint += f" Saved asset {stored_tag} is not eligible; choose a matching asset before Pass/Fail."
        return options, hint

    requires_asset_category = True

    _asset_option_matches = staticmethod(asset_option_matches)

    def _asset_tag_display_for(self, asset_tag, asset_id="", options=None):
        """Look up the dropdown text matching a stored asset tag, if any."""
        if not asset_tag and not asset_id:
            return ""
        for option in self.asset_tag_options if options is None else options:
            if self._asset_option_matches(option, asset_tag, asset_id):
                return option["display"]
        return asset_tag

    def _selected_option(self, display, options):
        return next(
            ((option["tag"], option.get("id", "")) for option in options if option["display"] == display), ("", ""),
        )

    def _on_asset_tag_selected(self, _event=None):
        if not self.characteristics or self.current_index >= len(self.characteristics):
            return
        characteristic = self.characteristics[self.current_index]
        characteristic.asset_tag, characteristic.asset_id = self._selected_option(
            self.asset_tag_var.get(), self.asset_tag_options,
        )
        self._persist_asset_tag(characteristic)

    def _on_indicator_tag_selected(self, _event=None):
        if not self.characteristics or self.current_index >= len(self.characteristics):
            return
        characteristic = self.characteristics[self.current_index]
        characteristic.indicator_asset_tag, characteristic.indicator_asset_id = self._selected_option(
            self.indicator_tag_var.get(), self.indicator_tag_options,
        )
        self._persist_asset_tag(characteristic)

    def _persist_asset_tag(self, characteristic):
        """Write a selected asset tag back to the plan editor and the workbook."""
        return self._persist_asset_tags([characteristic])

    def _persist_asset_tags(self, characteristics, *, wait_for_save=False):
        assignments = {item.balloon: item for item in characteristics}
        try:
            if self.job_path:
                inspection = copy.deepcopy(self._job_workbook())
                for existing in inspection.plan.characteristics:
                    if existing.balloon in assignments:
                        self._copy_asset_assignment(assignments[existing.balloon], existing)
                if wait_for_save:
                    path = save_workbook_data(self.job_path, inspection)
                    self._workbook_signature = file_signature(path)
                    self._workbook, self._workbook_path = inspection, self.job_path
                    self._save_future = self._save_error = None
                else:
                    self._queue_workbook_save(inspection)
        except (ExcelStorageError, OSError, RuntimeError, ValueError) as error:
            logger.error("Could not save equipment assignments", exc_info=True)
            messagebox.showerror(
                "Asset Tag Save Error",
                f"Could not save the selected equipment:\n{error}", parent=self,
            )
            return False
        if self.plan_frame is not None:
            for item in self.plan_frame.tree.get_children():
                assigned = next((
                    value for value in characteristics
                    if str(value.balloon) == str(self.plan_frame.tree.set(item, "number"))
                ), None)
                if assigned is not None:
                    for column in ASSET_ASSIGNMENT_FIELDS:
                        self.plan_frame.tree.set(item, column, getattr(assigned, column))
        return True

    @staticmethod
    def _copy_asset_assignment(source, target):
        for field in ASSET_ASSIGNMENT_FIELDS:
            setattr(target, field, getattr(source, field))

    def start_inspection(self):
        """UI entry point: review equipment once for each loaded job before activation."""
        if self.pending_job is None or self._equipment_setup_open:
            return
        if self.plan.characteristics and not self._equipment_reviewed:
            self.assign_equipment()
        else:
            self.activate_job()

    def assign_equipment(self):
        if self.plan is None or not self.plan.characteristics or self._equipment_setup_open:
            return
        if self.decision_open:
            messagebox.showinfo("Assign Equipment", "Finish the measurement decision first.", parent=self)
            return
        from ..app import show_measurement_devices

        plan = self.plan
        previous_state = self.state
        had_advance = self.advance_callback_id is not None
        self.capture_controls.invalidate("Equipment setup opened; capture again after setup.")
        self._cancel_scheduled_advance()
        self._cancel_next_part_timer()
        self._equipment_setup_open = True
        self.state = "Equipment Setup"

        def save(assignments):
            if self.plan is not plan:
                messagebox.showerror("Assign Equipment", "The job changed. Reopen equipment setup.", parent=self)
                return False
            if not self._persist_asset_tags(assignments, wait_for_save=True):
                return False
            by_balloon = {item.balloon: item for item in assignments}
            for characteristic in plan.characteristics:
                self._copy_asset_assignment(by_balloon[characteristic.balloon], characteristic)
            self._equipment_reviewed = True
            return True

        try:
            saved = EquipmentSetup(
                self, plan.characteristics, requires_category=self.requires_asset_category,
                starting=not self.active, save=save, configure_devices=show_measurement_devices,
            ).run()
        finally:
            self._equipment_setup_open = False
            self.state = previous_state
        if saved and not self.active:
            self.activate_job()
        elif self.active:
            if saved or had_advance:
                self.show_current_characteristic()
            self._focus_current_measurement()
            if self.state == "Complete":
                self._update_completion_controls()
        else:
            self.progress_var.set("Equipment review cancelled. Use Assign Equipment to begin.")
        self.capture_controls.refresh()

    def activate_job(self):
        """Resume saved inspection progress after the equipment review."""
        if self.pending_job is None:
            return
        self._refresh_asset_tag_options()
        plan, batch = self.pending_job
        if self.active and self.plan is plan and self.batch is batch:
            self.characteristics = sorted(
                self.characteristics,
                key=lambda characteristic: characteristic.balloon,
            )
            if self.current_index < len(self.characteristics):
                self.show_current_characteristic()
            return

        self.active = True
        self.state = "In Progress"
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.plan = plan
        self.batch = batch
        self.characteristics = sorted(
            plan.characteristics,
            key=lambda characteristic: characteristic.balloon,
        )
        self.current_index = 0
        self.measurement_records = []
        self.input_var.set("")
        self.result_label.configure(text="READY", bg="#d9d9d9", fg="black")
        if not self.part_id_var.get().strip():
            self.part_id_var.set(f"{batch.batch_id}-001")
        try:
            self._resume_saved_progress()
        except (ExcelStorageError, OSError, RuntimeError, ValueError, BadZipFile, ParseError) as error:
            self.active = False
            self.state = "Ready"
            self.progress_var.set("Could not resume the saved inspection. Correct the workbook issue and try again.")
            messagebox.showerror("Resume Inspection", str(error), parent=self)
            self.capture_controls.refresh()
            return
        self.open_pdf_button.configure(
            state="normal" if self._inspection_pdf_path() else "disabled"
        )
        self._remind_two_gauge_zeroing()
        self.show_current_characteristic()
        self._session_saved = self._session_snapshot()

    def _resume_saved_progress(self):
        if not self.job_path or self.part_id_var.get().strip() != f"{self.batch.batch_id}-001":
            return
        workbook = load_workbook_data(self.job_path)
        measurements = [item for item in workbook.measurements if item.batch_id == self.batch.batch_id]
        if not measurements:
            return
        self.measurement_records = [
            {"balloon": item.balloon, "value": item.raw_measurement, "result": item.result}
            for item in measurements
        ]
        parts = {part.part_id: part for part in workbook.parts if part.batch_id == self.batch.batch_id}
        part_id = measurements[-1].part_id
        part = parts.get(part_id)
        if part is not None and part.status.upper() in {"PASS", "FAIL", "INCOMPLETE"}:
            used_ids = set(parts) | {item.part_id for item in measurements}
            while part_id in used_ids:
                part_id = self._next_part_id(part_id)
        else:
            latest = {
                item.balloon: item.result.upper() for item in measurements
                if item.part_id == part_id and item.result.upper() in {"PASS", "FAIL", "SKIP"}
            }
            self.current_index = next(
                (index for index, item in enumerate(self.characteristics) if item.balloon not in latest),
                len(self.characteristics),
            )
            self.part_has_failed_result = "FAIL" in latest.values()
            self.part_has_skipped_result = "SKIP" in latest.values()
        self.part_id_var.set(part_id)

    def _remind_two_gauge_zeroing(self):
        balloons = [
            str(item.balloon) for item in self.characteristics
            if self._measurement_kind(item) == TWO_GAUGE_MEASUREMENT_TYPE
        ]
        if balloons:
            messagebox.showinfo(
                "Zero the Two-Gauge Setup",
                "Before measuring, zero the height gauge and the indicator together on the datum.\n\n"
                f"Two-gauge balloons: {', '.join(balloons)}\n\n"
                "Zero them again if either gauge is moved, reset or replaced during the batch.",
                parent=self,
            )

    def _inspection_pdf_path(self):
        if not self.plan or not self.plan.inspection_pdf:
            return None
        pdf_path = Path(self.plan.inspection_pdf)
        if not pdf_path.is_absolute() and self.job_path:
            pdf_path = Path(self.job_path).parent / pdf_path
        return pdf_path

    def open_inspection_pdf(self):
        """Open the plan PDF with the operating system's default viewer."""
        pdf_path = self._inspection_pdf_path()
        if not pdf_path:
            messagebox.showwarning(
                "Inspection PDF",
                "No inspection PDF is stored in the active inspection plan.",
            )
            return
        if not pdf_path.is_file():
            messagebox.showerror(
                "Inspection PDF",
                f"The inspection PDF could not be found:\n{pdf_path}",
            )
            return
        try:
            if os.name == "nt":
                os.startfile(str(pdf_path))
            else:
                raise OSError(
                    "Opening the default PDF viewer is only implemented for Windows."
                )
        except OSError as error:
            messagebox.showerror(
                "Inspection PDF",
                f"Could not open the inspection PDF:\n{error}",
            )

    def show_drawing(self):
        """Open (or bring forward) the drawing window that follows the current balloon."""
        pdf_path = self._inspection_pdf_path()
        if not pdf_path or not pdf_path.is_file():
            messagebox.showerror(
                "Inspection Drawing",
                f"The inspection PDF could not be found:\n{pdf_path}"
                if pdf_path else "No inspection PDF is stored in the active inspection plan.",
                parent=self.winfo_toplevel(),
            )
            return
        if self.drawing_window is not None and self.drawing_window.winfo_exists():
            self.drawing_window.deiconify()
            self.drawing_window.lift()
        else:
            plan = self.plan
            title = "Inspection Drawing"
            if plan and plan.part_number:
                title += f" - {plan.part_number}" + (f" rev {plan.revision}" if plan.revision else "")
            self.drawing_window = DrawingWindow(self.winfo_toplevel(), title)
            # Owned by the main window, so Windows keeps it above the ERP even when
            # keyboard/gauge focus returns to the measurement fields.
            self.drawing_window.transient(self.winfo_toplevel())
        self._sync_drawing()
        self.drawing_window.lift()
        self.after(150, self._return_focus_from_drawing)

    def _return_focus_from_drawing(self):
        if self.winfo_exists():
            self.winfo_toplevel().focus_force()
            self._focus_current_measurement()

    def _sync_drawing(self):
        """Enable Show Drawing and move the open drawing window to the current balloon."""
        pdf_path = self._inspection_pdf_path()
        self.show_drawing_button.configure(state="normal" if pdf_path else "disabled")
        window = self.drawing_window
        if window is None or not window.winfo_exists():
            self.drawing_window = None
            return
        if not pdf_path:
            window.show_message("No inspection drawing for the loaded job.")
            return
        try:
            window.show_pdf(pdf_path)
        except DrawingError as error:
            window.show_message(str(error))
            return
        current = (
            self.characteristics[self.current_index]
            if self.active and self.current_index < len(self.characteristics)
            else None
        )
        window.highlight(current)

    def show_current_characteristic(self):
        self.capture_controls.invalidate("Characteristic changed; capture again.")
        self._sync_drawing()
        if not self.characteristics:
            self.balloon_var.set("-")
            self.description_var.set("-")
            self.nominal_var.set("-")
            self.tolerance_var.set("-")
            self.type_var.set("-")
            self.asset_tag_var.set("")
            self.indicator_tag_var.set("")
            self.indicator_tag_label.grid_remove()
            self.indicator_tag_combo.grid_remove()
            self.image_panel.show_image("")
            self.progress_var.set("No characteristics defined")
            self.measurement_entry.configure(state="disabled")
            self.indirect_frame.grid_remove()
            self.go_nogo_frame.grid_remove()
            self.capture_controls.refresh()
            return

        if self.current_index >= len(self.characteristics):
            newly_complete = self.state != "Complete"
            part_status = "INCOMPLETE" if self.part_has_skipped_result else "PASS"
            if newly_complete and not self._complete_current_part(part_status):
                return
            self.image_panel.show_image("")
            self.measurement_entry.configure(state="disabled")
            self.result_label.configure(text="COMPLETE", bg="#9be39b", fg="black")
            self.state = "Complete"
            self._update_completion_controls()
            if newly_complete and not self.part_has_failed_result:
                self._play_chime("part_complete")
            self.next_part_button.configure(state="normal")
            self.last_part_button.configure(
                state=(
                    "normal"
                    if self._previous_part_id(self.part_id_var.get().strip())
                    != self.part_id_var.get().strip()
                    else "disabled"
                )
            )
            self.capture_controls.refresh()
            return

        characteristic = self.characteristics[self.current_index]
        image = Path(characteristic.image) if characteristic.image else None
        if image is not None and not image.is_absolute() and self.job_path:
            image = Path(self.job_path).parent / image
        self.image_panel.show_image(image or "")
        self._refresh_asset_tag_options()
        self.balloon_var.set(str(characteristic.balloon))
        self.description_var.set(characteristic.description or "-")
        if characteristic.nominal is None:
            self.nominal_var.set("-")
        else:
            self.nominal_var.set(str(characteristic.nominal))
        if characteristic.plus_tolerance is None or characteristic.minus_tolerance is None:
            self.tolerance_var.set("-")
        else:
            self.tolerance_var.set(
                f"+{characteristic.plus_tolerance} / -{characteristic.minus_tolerance}"
            )
        self.type_var.set(characteristic.measurement_type)
        self.asset_tag_var.set(
            self._asset_tag_display_for(characteristic.asset_tag, characteristic.asset_id)
        )
        two_gauge = self._measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE
        self.indicator_tag_var.set(self._asset_tag_display_for(
            characteristic.indicator_asset_tag, characteristic.indicator_asset_id, self.indicator_tag_options,
        ) if two_gauge else "")
        self.asset_tag_label.configure(text="Height Gauge:" if two_gauge else "Asset Tag:")
        for widget in (self.indicator_tag_label, self.indicator_tag_combo):
            if two_gauge:
                widget.grid()
            else:
                widget.grid_remove()
        sign = "-" if characteristic.indicator_reversed else "+"
        self.input_a_label.configure(text="Height gauge (H):" if two_gauge else "Measurement A:")
        self.input_b_label.configure(text="Indicator (I):" if two_gauge else "Measurement B:")
        self.calculated_label.configure(text=f"Result (H {sign} I):" if two_gauge else "Calculated Difference:")
        self.progress_var.set(
            f"Characteristic {self.current_index + 1} of "
            f"{len(self.characteristics)}"
        )
        self.input_var.set("")
        self.input_a_var.set("")
        self.input_b_var.set("")
        self.calculated_var.set("-")
        self.result_label.configure(text="READY", bg="#d9d9d9", fg="black")

        measurement_kind = self._measurement_kind(characteristic)
        self.asset_tag_combo.configure(
            state="disabled" if measurement_kind == VISUAL_MEASUREMENT_TYPE else "readonly"
        )
        if measurement_kind == "direct":
            self.indirect_frame.grid_remove()
            self.go_nogo_frame.grid_remove()
            self.measurement_label.configure(text="Measurement:")
            self.measurement_entry.configure(state="normal")
            self.measurement_entry.focus_set()
        elif self._uses_two_readings(characteristic):
            self.go_nogo_frame.grid_remove()
            self.measurement_label.configure(
                text="Two-gauge measurement:" if two_gauge else "Indirect measurement:"
            )
            self.measurement_entry.configure(state="disabled")
            self.indirect_frame.grid()
            self.input_a_entry.configure(state="normal")
            self.input_b_entry.configure(state="normal")
            self.input_a_entry.focus_set()
        elif measurement_kind in ("gonogo", VISUAL_MEASUREMENT_TYPE):
            visual = measurement_kind == VISUAL_MEASUREMENT_TYPE
            self.measurement_label.configure(text="Visual check:" if visual else "Go/No-Go:")
            self.go_button.configure(text="Accept" if visual else "GO")
            self.no_go_button.configure(text="Reject" if visual else "NO-GO")
            self.measurement_entry.configure(state="disabled")
            self.indirect_frame.grid_remove()
            self.go_nogo_frame.grid()
            self.go_button.focus_set()
        else:
            self.go_nogo_frame.grid_remove()
            self.measurement_label.configure(
                text="This measurement type is not implemented yet."
            )
            self.measurement_entry.configure(state="disabled")
            self.state = "Paused"
            self.progress_var.set("Unsupported measurement type")
            messagebox.showerror(
                "Inspection Type Error",
                f"Balloon {characteristic.balloon} has an unsupported "
                f"measurement type: {characteristic.measurement_type}",
            )
        self.capture_controls.refresh()

    def evaluate_go(self):
        if not self._is_current_type("gonogo", VISUAL_MEASUREMENT_TYPE):
            return
        characteristic = self.characteristics[self.current_index]
        if not self.record_measurement(characteristic, 1.0, "PASS"):
            return
        if self.current_index + 1 < len(self.characteristics):
            self._play_chime("characteristic_pass")
        self.result_label.configure(text="PASS", bg="#39b54a", fg="white")
        self.current_index += 1
        self._schedule_characteristic_refresh()

    def evaluate_no_go(self):
        if not self._is_current_type("gonogo", VISUAL_MEASUREMENT_TYPE):
            return
        characteristic = self.characteristics[self.current_index]
        self._play_chime("failure")
        self._fail_current_part(characteristic, 0.0)

    def _is_current_type(self, *measurement_types):
        return (
            self.active
            and self.state == "In Progress"
            and self.advance_callback_id is None
            and self.characteristics
            and self.current_index < len(self.characteristics)
            and self._measurement_kind(self.characteristics[self.current_index])
            in measurement_types
        )

    def _focus_indirect_b(self, _event=None):
        if self.state == "Complete":
            return self._handle_next_part_key(_event)
        if self.capture_controls.using_capture:
            return "break"
        if self.input_a_var.get().strip():
            self.input_b_entry.focus_set()
        return "break"

    def evaluate_indirect_measurement(self, _event=None):
        if self.state == "Complete":
            return self._handle_next_part_key(_event)
        if self.capture_controls.using_capture:
            return "break"
        if (
            not self.active
            or self.state != "In Progress"
            or self.advance_callback_id is not None
            or not self.characteristics
            or self.current_index >= len(self.characteristics)
        ):
            return "break"
        characteristic = self.characteristics[self.current_index]
        try:
            input_a = float(self.input_a_var.get().strip())
            input_b = float(self.input_b_var.get().strip())
        except ValueError:
            self.result_label.configure(
                text="ENTER BOTH NUMBERS", bg="#f6d365", fg="black"
            )
            self.input_b_entry.focus_set()
            return "break"

        value, _calculation = self._paired_value(characteristic, input_a, input_b)
        self.calculated_var.set(str(value))
        self._evaluate_value(
            characteristic,
            value,
            input_a=input_a,
            input_b=input_b,
        )
        return "break"

    def _evaluate_value(self, characteristic, value, input_a=None, input_b=None):
        calculation = self._paired_value(characteristic, input_a, input_b)[1] if input_a is not None else ""
        if is_value_within_tolerance(characteristic, value):
            if not self.record_measurement(
                characteristic, value, "PASS", input_a, input_b, calculation
            ):
                return
            if self.current_index + 1 < len(self.characteristics):
                self._play_chime("characteristic_pass")
            self.result_label.configure(text="PASS", bg="#39b54a", fg="white")
            self.current_index += 1
            self._schedule_characteristic_refresh()
        else:
            self._play_chime("failure")
            self._fail_current_part(
                characteristic,
                value,
                input_a,
                input_b,
                calculation,
            )

    def _handle_next_part_key(self, event):
        if not self.active or not self.winfo_ismapped():
            return
        if event is not None:
            widget = event.widget
            while widget is not None and widget is not self:
                widget = getattr(widget, "master", None)
            if widget is not self:
                return
        shortcut = getattr(event, "keysym", "").lower() == "n"
        if shortcut:
            if self._next_part_key_down:
                return "break"
            # A pedal held before completion must be released before it can advance.
            self._next_part_key_down = True
        if (
            self.state != "Complete"
            or self.decision_open
            or self._equipment_setup_open
            or self.advance_callback_id is not None
            or self.tk.call("grab", "current", self)
        ):
            return "break" if shortcut else None
        self.start_next_part()
        return "break"

    def start_next_part(self):
        """Begin the same inspection sequence for the next part."""
        if self.state not in ("Ready", "Paused", "Complete"):
            return

        self._cancel_next_part_timer()
        self._cancel_scheduled_advance()
        self.part_id_var.set(self._next_part_id(self.part_id_var.get().strip()))
        self.current_index = 0
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.input_var.set("")
        self.state = "In Progress"
        self.next_part_button.configure(state="disabled")
        self.result_label.configure(text="READY", bg="#d9d9d9", fg="black")
        self.show_current_characteristic()

    def start_previous_part(self):
        """Move to the previous part before inspection begins or after completion."""
        if self.state not in ("Ready", "Paused", "Complete"):
            return

        self._cancel_next_part_timer()
        self._cancel_scheduled_advance()
        current_part_id = self.part_id_var.get().strip()
        previous_part_id = self._previous_part_id(current_part_id)
        if previous_part_id == current_part_id:
            return
        self.part_id_var.set(previous_part_id)
        self.current_index = 0
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.input_var.set("")
        self.state = "Ready"
        self.next_part_button.configure(state="normal")
        self.last_part_button.configure(
            state=(
                "normal"
                if self._previous_part_id(previous_part_id) != previous_part_id
                else "disabled"
            )
        )
        self.result_label.configure(text="READY", bg="#d9d9d9", fg="black")
        self.show_current_characteristic()

    def _next_part_id(self, part_id):
        match = re.match(r"^(.*?)(\d+)$", part_id)
        if match:
            prefix, number = match.groups()
            return f"{prefix}{int(number) + 1:0{len(number)}d}"
        return f"{part_id}-002" if part_id else f"{self.batch.batch_id}-002"

    def _previous_part_id(self, part_id):
        match = re.match(r"^(.*?)(\d+)$", part_id)
        if not match:
            return part_id
        prefix, number = match.groups()
        value = int(number)
        if value <= 1:
            return part_id
        return f"{prefix}{value - 1:0{len(number)}d}"

    def evaluate_measurement(self, _event=None):
        if self.state == "Complete":
            return self._handle_next_part_key(_event)
        if self.capture_controls.using_capture:
            return "break"
        if (
            not self.active
            or self.state != "In Progress"
            or self.advance_callback_id is not None
            or not self.characteristics
            or self.current_index >= len(self.characteristics)
        ):
            return "break"

        characteristic = self.characteristics[self.current_index]
        if self._measurement_kind(characteristic) != "direct":
            return "break"

        try:
            value = float(self.input_var.get().strip())
        except ValueError:
            self.result_label.configure(text="ENTER A NUMBER", bg="#f6d365", fg="black")
            self.measurement_entry.focus_set()
            return "break"

        if is_value_within_tolerance(characteristic, value):
            if not self.record_measurement(characteristic, value, "PASS"):
                return "break"
            if self.current_index + 1 < len(self.characteristics):
                self._play_chime("characteristic_pass")
            self.result_label.configure(text="PASS", bg="#39b54a", fg="white")
            self.current_index += 1
            self._schedule_characteristic_refresh()
        else:
            self._play_chime("failure")
            self._fail_current_part(characteristic, value)
        return "break"

    def _fail_current_part(
        self,
        characteristic,
        value,
        input_a=None,
        input_b=None,
        calculation="",
    ):
        if self.decision_open:
            return

        self.decision_open = True
        self.state = "Decision"
        dialog = tk.Toplevel(self)
        self._decision_dialog = dialog
        dialog.title("Inspection Decision")
        dialog.transient(self.winfo_toplevel())
        center_window(dialog, self)
        dialog.grab_set()
        ttk.Label(
            dialog,
            text=(
                f"Balloon {characteristic.balloon} failed.\n"
                "Choose how to continue."
            ),
            justify="center",
        ).pack(padx=20, pady=15)
        buttons = ttk.Frame(dialog)
        buttons.pack(padx=15, pady=(0, 15))

        dialog.update_idletasks()
        owner = self.winfo_toplevel()
        owner.update_idletasks()
        dialog.geometry(
            f"+{owner.winfo_rootx() + (owner.winfo_width() - dialog.winfo_width()) // 2}"
            f"+{owner.winfo_rooty() + (owner.winfo_height() - dialog.winfo_height()) // 2}"
        )

        def skip():
            if not self.record_measurement(characteristic, None, "SKIP"):
                self.state = "In Progress"
                self.progress_var.set(
                    "Could not save the skipped characteristic. "
                    "Correct the workbook issue and try again."
                )
                return
            self._close_decision_dialog()
            self.part_has_skipped_result = True
            self.state = "In Progress"
            self.current_index += 1
            self.result_label.configure(
                text="SKIP",
                bg="#f6d365",
                fg="black",
            )
            self._schedule_characteristic_refresh()

        def fail():
            self._close_decision_dialog()
            self.state = "In Progress"
            self._record_failed_part(
                characteristic,
                value,
                input_a,
                input_b,
                calculation,
            )

        dialog.protocol("WM_DELETE_WINDOW", self.request_remeasure)
        self._bind_inspection_keys(dialog)
        ttk.Button(buttons, text="Skip", command=skip).pack(
            side="left", padx=5
        )
        ttk.Button(buttons, text="Fail", command=fail).pack(
            side="left", padx=5
        )
        remeasure_button = ttk.Button(
            buttons, text="Remeasure (Ctrl+R)", command=self.request_remeasure,
        )
        remeasure_button.pack(side="left", padx=5)
        remeasure_button.focus_set()

    def _close_decision_dialog(self):
        self.decision_open = False
        if self._decision_dialog is not None:
            dialog, self._decision_dialog = self._decision_dialog, None
            dialog.grab_release()
            dialog.destroy()

    def _focus_current_measurement(self):
        if self.current_index >= len(self.characteristics):
            return
        measurement_type = self._measurement_kind(
            self.characteristics[self.current_index]
        )
        if self._uses_two_readings(self.characteristics[self.current_index]):
            self.input_a_entry.focus_set()
        elif measurement_type in ("gonogo", VISUAL_MEASUREMENT_TYPE):
            self.go_button.focus_set()
        else:
            self.measurement_entry.focus_set()

    def _record_failed_part(
        self,
        characteristic,
        value,
        input_a=None,
        input_b=None,
        calculation="",
    ):
        records = [{
            "characteristic": characteristic,
            "value": value,
            "result": "FAIL",
            "input_a": input_a,
            "input_b": input_b,
            "calculation": calculation,
        }]
        records.extend(
            {
                "characteristic": remaining,
                "value": None,
                "result": "SKIP",
                "input_a": None,
                "input_b": None,
                "calculation": "",
            }
            for remaining in self.characteristics[self.current_index + 1:]
        )
        if not self._record_measurements(records, part_status="FAIL"):
            self.state = "Paused"
            self.progress_var.set(
                "Could not save the failed part. Correct the workbook issue "
                "before continuing."
            )
            return

        self.part_has_failed_result = True
        self.result_label.configure(text="FAIL", bg="#d93636", fg="white")
        self.part_id_var.set(self._next_part_id(self.part_id_var.get().strip()))
        self.current_index = 0
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.state = "In Progress"
        self._schedule_characteristic_refresh()

    def record_measurement(
        self,
        characteristic,
        value,
        result,
        input_a=None,
        input_b=None,
        calculation="",
    ):
        """Persist one result immediately when a job workbook is available."""
        return self._record_measurements([{
            "characteristic": characteristic,
            "value": value,
            "result": result,
            "input_a": input_a,
            "input_b": input_b,
            "calculation": calculation,
        }])

    def _record_measurements(self, records, part_status=None):
        """Persist a set of measurements together to keep part outcomes consistent."""
        part_id = self.part_id_var.get().strip()
        if not part_id and self.batch:
            part_id = f"{self.batch.batch_id}-001"
            self.part_id_var.set(part_id)
        if not part_id:
            messagebox.showerror(
                "Measurement Save Error",
                "A Part ID is required before recording a measurement.",
            )
            return False

        timestamp = datetime.now().isoformat(timespec="seconds")
        evidence = {}
        indicator_evidence = {}
        try:
            for item in records:
                characteristic = item["characteristic"]
                if (
                    item["result"] in {"PASS", "FAIL"}
                    and self._measurement_kind(characteristic) != VISUAL_MEASUREMENT_TYPE
                ):
                    evidence[characteristic.balloon] = asset_evidence(
                        characteristic.asset_tag, timestamp, characteristic.inspection_method,
                        asset_id=characteristic.asset_id,
                    )
                    if self._measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
                        indicator_evidence[characteristic.balloon] = asset_evidence(
                            characteristic.indicator_asset_tag, timestamp, characteristic.indicator_method,
                            asset_id=characteristic.indicator_asset_id,
                        )
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Inspection Asset", str(error), parent=self)
            return False
        pending_records = [
            {
                "balloon": item["characteristic"].balloon,
                "value": item["value"],
                "result": item["result"],
            }
            for item in records
        ]
        if self.job_path and self.batch:
            try:
                inspection = copy.deepcopy(self._job_workbook())
                part = next(
                    (
                        existing
                        for existing in inspection.parts
                        if existing.part_id == part_id
                    ),
                    None,
                )
                if part is None:
                    part = Part(
                        part_id=part_id,
                        batch_id=self.batch.batch_id,
                        part_sequence=1,
                        status=part_status or "In Progress",
                        inspector=self.batch.inspector,
                        started_at=timestamp,
                    )
                    inspection.parts.append(part)
                elif part_status:
                    part.status = part_status
                if part_status in {"PASS", "FAIL"}:
                    part.completed_at = timestamp

                next_measurement_number = len(inspection.measurements) + 1
                for offset, item in enumerate(records):
                    characteristic = item["characteristic"]
                    value = item["value"]
                    used = evidence.get(characteristic.balloon)
                    tag = used.current_tag if used else ""
                    previous = next((
                        measurement for measurement in reversed(inspection.measurements)
                        if measurement.batch_id == self.batch.batch_id
                        and measurement.balloon == characteristic.balloon
                        and measurement.result.upper() in {"PASS", "FAIL"} and measurement.gauge_equipment
                    ), None)
                    changed_from = self._changed_from(
                        previous.gauge_equipment, previous.asset_id, used,
                    ) if used and previous else ""
                    if changed_from and not messagebox.askyesno(
                        "Inspection Asset Changed",
                        f"Characteristic {characteristic.balloon} was measured using {changed_from}.\n"
                        f"This measurement will use {tag} for part {part_id}.\n\n"
                        "Continue and mark this record as an asset change? Earlier records will not change.",
                        parent=self, default="no",
                    ):
                        return False
                    indicator = indicator_evidence.get(characteristic.balloon)
                    previous_indicator = next((
                        measurement for measurement in reversed(inspection.measurements)
                        if measurement.batch_id == self.batch.batch_id
                        and measurement.balloon == characteristic.balloon
                        and measurement.result.upper() in {"PASS", "FAIL"} and measurement.indicator_asset_tag
                    ), None)
                    indicator_changed_from = self._changed_from(
                        previous_indicator.indicator_asset_tag, previous_indicator.indicator_asset_id, indicator,
                    ) if indicator and previous_indicator else ""
                    if indicator_changed_from and not messagebox.askyesno(
                        "Inspection Asset Changed",
                        f"The indicator for characteristic {characteristic.balloon} was {indicator_changed_from}.\n"
                        f"This measurement will use {indicator.current_tag} for part {part_id}.\n\n"
                        "Continue and mark this record as an asset change? Earlier records will not change.",
                        parent=self, default="no",
                    ):
                        return False
                    inspection.measurements.append(Measurement(
                        measurement_id=(
                            f"M-{next_measurement_number + offset:04d}"
                        ),
                        batch_id=self.batch.batch_id,
                        part_id=part_id,
                        balloon=characteristic.balloon,
                        measurement_type=characteristic.measurement_type,
                        input_a=item["input_a"],
                        input_b=item["input_b"],
                        calculation=item["calculation"],
                        raw_measurement=value,
                        final_measurement=value,
                        nominal=characteristic.nominal,
                        plus_tolerance=characteristic.plus_tolerance,
                        minus_tolerance=characteristic.minus_tolerance,
                        result=item["result"],
                        inspector=self.batch.inspector,
                        measured_at=timestamp,
                        gauge_equipment=tag,
                        equipment_name=used.name if used else (
                            "Visual inspection"
                            if self._measurement_kind(characteristic) == VISUAL_MEASUREMENT_TYPE
                            and item["result"] in {"PASS", "FAIL"} else ""
                        ),
                        calibration_event_id=used.event_id if used else "",
                        calibration_certificate_number=used.certificate_number if used else "",
                        calibration_certificate_path=used.certificate_path if used else "",
                        previous_asset_tag=changed_from,
                        asset_id=used.asset_id if used else "",
                        indicator_asset_tag=indicator.current_tag if indicator else "",
                        indicator_asset_id=indicator.asset_id if indicator else "",
                        indicator_equipment_name=indicator.name if indicator else "",
                        indicator_calibration_event_id=indicator.event_id if indicator else "",
                        indicator_calibration_certificate_number=indicator.certificate_number if indicator else "",
                        indicator_calibration_certificate_path=indicator.certificate_path if indicator else "",
                        indicator_previous_asset_tag=indicator_changed_from,
                    ))
                    if used:
                        for existing in inspection.plan.characteristics:
                            if existing.balloon == characteristic.balloon:
                                existing.asset_id = used.asset_id
                                existing.asset_tag = tag
                                if indicator:
                                    existing.indicator_asset_id = indicator.asset_id
                                    existing.indicator_asset_tag = indicator.current_tag
                                break
                self._queue_workbook_save(inspection)
                for item in records:
                    characteristic = item["characteristic"]
                    used = evidence.get(characteristic.balloon)
                    if used:
                        characteristic.asset_id = used.asset_id
                        characteristic.asset_tag = used.current_tag
                        indicator = indicator_evidence.get(characteristic.balloon)
                        if indicator:
                            characteristic.indicator_asset_id = indicator.asset_id
                            characteristic.indicator_asset_tag = indicator.current_tag
                        if self.plan_frame is not None:
                            for row in self.plan_frame.tree.get_children():
                                if self.plan_frame.tree.set(row, "number") == str(characteristic.balloon):
                                    for column in ASSET_ASSIGNMENT_FIELDS:
                                        self.plan_frame.tree.set(row, column, getattr(characteristic, column))
                                    break
            except (ExcelStorageError, OSError, RuntimeError, ValueError) as error:
                messagebox.showerror(
                    "Measurement Save Error",
                    f"Could not save measurements for {part_id}:\n{error}",
                )
                return False

        self.measurement_records.extend(pending_records)
        self._session_saved = self._session_snapshot()
        return True

    @staticmethod
    def _changed_from(previous_tag, previous_id, used):
        """The earlier asset tag when this batch's previous reading used a different asset, else ""."""
        same = previous_id == used.asset_id if previous_id else same_asset(previous_tag, used.asset_id)
        return "" if same else previous_tag

    def _complete_current_part(self, part_status):
        if not self.job_path or not self.batch:
            return True

        part_id = self.part_id_var.get().strip()
        if not part_id:
            return True

        timestamp = datetime.now().isoformat(timespec="seconds")
        try:
            inspection = copy.deepcopy(self._job_workbook())
            part = next(
                (
                    existing
                    for existing in inspection.parts
                    if existing.part_id == part_id
                ),
                None,
            )
            if part is None:
                part = Part(
                    part_id=part_id,
                    batch_id=self.batch.batch_id,
                    part_sequence=1,
                    status=part_status,
                    inspector=self.batch.inspector,
                    started_at=timestamp,
                    completed_at=timestamp,
                )
                inspection.parts.append(part)
            else:
                part.status = part_status
                part.completed_at = timestamp
            self._queue_workbook_save(inspection)
        except (ExcelStorageError, OSError) as error:
            self.state = "Paused"
            self.progress_var.set(
                "Could not mark the part complete. Correct the workbook issue "
                "before continuing."
            )
            messagebox.showerror(
                "Part Save Error",
                f"Could not mark {part_id} {part_status}:\n{error}",
            )
            return False
        self._session_saved = self._session_snapshot()
        return True
