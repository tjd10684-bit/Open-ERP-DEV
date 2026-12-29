"""Quality Builder > Inspection for the Qt client: one characteristic at a time (port of the Tk InspectionFrame).

Results are written to the job workbook as they are taken; the workbook is held in memory and saved to the
Open ERP server in the background (see job_store), so this PC never needs to see the document folder.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, wait
import copy
from datetime import datetime
import logging
from pathlib import Path
import re

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, InspectionJob
from inspection_front_end.modules.asset_traceability import asset_evidence, same_asset
from inspection_front_end.modules.chimes import play_inspection_chime
from inspection_front_end.modules.excel_storage import (
    TWO_GAUGE_MEASUREMENT_TYPE, VISUAL_MEASUREMENT_TYPE, Batch, Characteristic, ExcelStorageError,
    InspectionPlan, Measurement, Part, plan_from_dict, two_gauge_result, workbook_from_dict,
)
from inspection_front_end.modules.tool_lookup import (
    asset_option_matches, asset_options_for_method, load_asset_tag_options,
)
from master_front_end import __version__
from qms_common.inspection_documents import ProductionCounts, tolerance_text
from qms_common.session_core import DraftStore, SessionSaveResult, jsonable

from . import job_store
from . import result_colors as colors
from .flow_layout import flow_row
from .measurement_devices import show_measurement_devices
from .opening import open_document
from .quality_capture import CaptureControls
from .quality_drawing import DrawingError, DrawingWindow, plan_pdf_path
from .quality_equipment import EquipmentSetupDialog, in_process_categories
from .quality_files import PlanCopies, document_key
from .quality_image import ImagePanel
from .toggle_switch import ToggleSwitch
from .widgets import PageLayout, bold, hint, segmented

logger = logging.getLogger(__name__)
# Plan fields that hold a characteristic's assigned gauges.
ASSET_ASSIGNMENT_FIELDS = ("asset_tag", "asset_id", "indicator_asset_tag", "indicator_asset_id")
READY = ("READY", *colors.PENDING)
PASS = ("PASS", *colors.PASS)
FAIL = ("FAIL", *colors.FAIL)
SKIP = ("SKIP", *colors.SKIP)
COMPLETE = ("COMPLETE", *colors.COMPLETE)
WARNING = colors.WARNING
ADVANCE_MS = 350
NEXT_PART_MS = 2000
CHIME_POLL_MS = 50
SAVE_POLL_MS = 100
WORKBOOK_ERRORS = (ExcelStorageError, OSError, RuntimeError, ValueError)
YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


def is_value_within_tolerance(characteristic: Characteristic, value: float, decimal_places: int = 6) -> bool:
    lower = round(characteristic.nominal - characteristic.minus_tolerance, decimal_places)
    upper = round(characteristic.nominal + characteristic.plus_tolerance, decimal_places)
    return lower <= round(value, decimal_places) <= upper


def measurement_kind(characteristic: Characteristic) -> str:
    return str(characteristic.measurement_type or "").strip().casefold()


def uses_two_readings(characteristic: Characteristic) -> bool:
    return measurement_kind(characteristic) in ("indirect", TWO_GAUGE_MEASUREMENT_TYPE)


def paired_value(characteristic: Characteristic, input_a: float, input_b: float) -> tuple[float, str]:
    """Return (value, calculation) for a characteristic read as A/B or height/indicator."""
    if measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
        return two_gauge_result(input_a, input_b, characteristic.indicator_reversed)
    return abs(input_a - input_b), "ABS(A - B)"


def next_part_id(part_id: str, batch_id: str) -> str:
    match = re.match(r"^(.*?)(\d+)$", part_id)
    if match:
        prefix, number = match.groups()
        return f"{prefix}{int(number) + 1:0{len(number)}d}"
    return f"{part_id}-002" if part_id else f"{batch_id}-002"


def previous_part_id(part_id: str) -> str:
    match = re.match(r"^(.*?)(\d+)$", part_id)
    if not match:
        return part_id
    prefix, number = match.groups()
    value = int(number)
    return part_id if value <= 1 else f"{prefix}{value - 1:0{len(number)}d}"


def changed_from(previous_tag: str, previous_id: str, used) -> str:
    """The earlier asset tag when this batch's previous reading used a different asset, else ""."""
    same = previous_id == used.asset_id if previous_id else same_asset(previous_tag, used.asset_id)
    return "" if same else previous_tag


class AssetCombo(QComboBox):
    """Read-only asset list that refreshes before it opens and can show a saved tag that is not listed."""

    def __init__(self, name: str, before_popup: Callable[[], None]) -> None:
        super().__init__()
        self.before_popup = before_popup
        self.setAccessibleName(name)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(18)

    def showPopup(self) -> None:
        self.before_popup()
        super().showPopup()

    def display_text(self) -> str:
        return self.currentText() if self.currentIndex() >= 0 else self.placeholderText()

    def set_options(self, displays: list[str]) -> None:
        text = self.display_text()
        self.blockSignals(True)
        self.clear()
        self.addItems(displays)
        self.blockSignals(False)
        self.set_display(text)

    def set_display(self, text: str) -> None:
        self.blockSignals(True)
        self.setCurrentIndex(self.findText(text) if text else -1)
        self.setPlaceholderText(text)
        self.blockSignals(False)


class ResultLabel(QLabel):
    def __init__(self) -> None:
        super().__init__()
        self.setAccessibleName("Result")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bold(self, 16)
        metrics = self.fontMetrics()
        self.setMinimumSize(metrics.averageCharWidth() * 18, metrics.height() * 2)
        self.show_result(*READY)

    def show_result(self, text: str, background: str, foreground: str) -> None:
        self.setText(text)
        self.setStyleSheet(f"background: {background}; color: {foreground}; padding: 4px 16px;")


class DecisionDialog(QDialog):
    """Skip / Fail / Remeasure after a failed check; closing it or pressing Esc remeasures, as in Tk."""

    def __init__(self, parent: QWidget, balloon, skip: Callable[[], None], fail: Callable[[], None],
                 remeasure: Callable[[], bool]) -> None:
        super().__init__(parent)
        self.remeasure = remeasure
        self.setWindowTitle("Inspection Decision")
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 15, 20, 15)
        message = QLabel(f"Balloon {balloon} failed.\nChoose how to continue.")
        message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(message)
        buttons = QHBoxLayout()
        self.buttons: dict[str, QPushButton] = {}
        for text, action in (("Skip", skip), ("Fail", fail), ("Remeasure (Ctrl+R)", remeasure)):
            button = QPushButton(text)
            button.clicked.connect(lambda _checked=False, action=action: action())
            buttons.addWidget(button)
            self.buttons[text] = button
        layout.addLayout(buttons)
        self.buttons["Remeasure (Ctrl+R)"].setDefault(True)

    def reject(self) -> None:
        self.remeasure()

    def dismiss(self) -> None:
        super().reject()
        self.deleteLater()


class InspectionPanel(QWidget):
    """Display one characteristic at a time and evaluate its measurement."""

    session_key = "inspection_front_end.inspection"
    requires_asset_category = True

    def __init__(self) -> None:
        super().__init__()
        self.plan: InspectionPlan | None = None
        self.batch: Batch | None = None
        self.characteristics: list[Characteristic] = []
        self.current_index = 0
        self.measurement_records: list[dict] = []
        self.pending_job: tuple[InspectionPlan, Batch] | None = None
        self.equipment_reviewed = False
        self.equipment_setup_open = False
        self.decision_open = False
        self.decision_dialog: DecisionDialog | None = None
        self.remeasure_key_down = False
        self.next_part_key_down = False
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.active = False
        self.client: ApiClient | None = None
        self.copies: PlanCopies | None = None
        self.job_path: str | None = None  # the job's path in the document folder, which names it on the server
        self.local_job_path: Path | None = None  # where this PC sees it, for the plan's drawing and images
        self.state = "Not Loaded"
        self.asset_tag_options: list[dict] = []
        self.indicator_tag_options: list[dict] = []
        self._all_asset_options: list[dict] | None = None
        self._asset_categories: set[str] = set()
        self._chime_results: list[tuple[str, Future[None]]] = []
        self._workbook = None  # the job workbook as last read or queued for writing
        self._workbook_path: str | None = None
        self._workbook_signature: str | None = None  # the server's version (sha256) of that workbook
        self._save_future: Future | None = None
        self._save_error: Exception | None = None
        self._loaded_signature: str | None = None
        self._recovery_pending = False
        self._restored_unsaved = False
        self._recovered_completion_pending = False
        self._hold_recovered_timer = False
        self._pending_decision: dict | None = None
        self.restore_context: Callable[[InspectionPanel, str | None, InspectionJob | None], None] | None = None
        self.restore_finished: Callable[[InspectionPanel], None] | None = None
        self.drawing_window: DrawingWindow | None = None
        self.plan_changed: Callable[[], None] | None = None
        self.advance_timer = self._timer(self._run_scheduled_characteristic_refresh)
        self.next_part_timer = self._timer(self._continue_after_timer)
        self.chime_timer = self._timer(self._check_chime_results)
        self.save_timer = self._timer(self._check_workbook_save)
        self._build()
        app = QApplication.instance()
        app.installEventFilter(self)
        app.focusChanged.connect(self._focus_changed)
        app.applicationStateChanged.connect(self._application_state_changed)

    def _timer(self, slot: Callable[[], None]) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(slot)
        return timer

    # -- layout -------------------------------------------------------------------------

    def _build(self) -> None:
        layout = PageLayout(self)
        layout.setContentsMargins(4, 8, 4, 8)
        layout.setSpacing(8)
        self.part_id = QLineEdit()
        self.part_id.setAccessibleName("Part ID")
        self.part_id.setMinimumWidth(180)
        self.chime = ToggleSwitch("Chime")
        self.chime.setChecked(True)
        self.last_part_button = QPushButton("Last Part")
        self.last_part_button.clicked.connect(self.start_previous_part)
        self.next_part_button = QPushButton("Next Part")
        self.next_part_button.clicked.connect(self.start_next_part)
        self.open_pdf_button = QPushButton("Customer Drawing")
        self.open_pdf_button.clicked.connect(self.open_inspection_pdf)
        self.show_drawing_button = QPushButton("Inspection Drawing")
        self.show_drawing_button.clicked.connect(self.show_drawing)
        for button in (self.last_part_button, self.next_part_button, self.open_pdf_button, self.show_drawing_button):
            button.setEnabled(False)
        layout.addWidget(flow_row(
            QLabel("Part ID:"), self.part_id, self.chime, self.last_part_button, self.next_part_button,
            self.open_pdf_button, self.show_drawing_button,
        ))

        details = QGroupBox("Current Characteristic")
        grid = QGridLayout(details)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        self.values: dict[str, QLabel] = {}
        for row, name in enumerate(("Balloon", "Description", "Nominal", "Tolerance", "Type")):
            grid.addWidget(QLabel(f"{name}:"), row, 0)
            value = QLabel("-")
            value.setAccessibleName(name)
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(value, row, 1)
            self.values[name] = value
        self.asset_tag_label = QLabel("Asset Tag:")
        self.asset_combo = AssetCombo("Asset Tag", self.refresh_asset_tag_options)
        self.asset_combo.activated.connect(self._on_asset_tag_selected)
        self.indicator_label = QLabel("Indicator:")
        self.indicator_combo = AssetCombo("Indicator", self.refresh_asset_tag_options)
        self.indicator_combo.activated.connect(self._on_indicator_tag_selected)
        grid.addWidget(self.asset_tag_label, 5, 0)
        grid.addWidget(self.asset_combo, 5, 1)
        grid.addWidget(self.indicator_label, 6, 0)
        grid.addWidget(self.indicator_combo, 6, 1)
        self.indicator_label.hide()
        self.indicator_combo.hide()
        self.category_hint = hint()
        grid.addWidget(self.category_hint, 7, 0, 1, 2)
        self.image_panel = ImagePanel(on_close=self.focus_current_measurement)
        grid.addWidget(self.image_panel, 0, 2, 8, 1)
        layout.addWidget(details)

        self.progress = QLabel("No job loaded")
        self.progress.setAccessibleName("Progress")
        self.progress.setWordWrap(True)
        layout.addWidget(self.progress)

        measure = QGridLayout()
        measure.setColumnStretch(1, 1)
        self.measurement_label = QLabel("Measurement:")
        measure.addWidget(self.measurement_label, 0, 0, Qt.AlignmentFlag.AlignTop)
        self.measurement_entry = self._big_entry("Measurement")
        measure.addWidget(self.measurement_entry, 0, 1)
        self.indirect_frame = QWidget()
        indirect = QGridLayout(self.indirect_frame)
        indirect.setContentsMargins(0, 0, 0, 0)
        indirect.setColumnStretch(1, 1)
        self.input_a_label = QLabel("Measurement A:")
        self.input_a_entry = self._big_entry("Measurement A")
        self.input_b_label = QLabel("Measurement B:")
        self.input_b_entry = self._big_entry("Measurement B")
        self.calculated_label = QLabel("Calculated Difference:")
        self.calculated = QLabel("-")
        self.calculated.setAccessibleName("Calculated")
        for row, (label, field) in enumerate((
            (self.input_a_label, self.input_a_entry), (self.input_b_label, self.input_b_entry),
            (self.calculated_label, self.calculated),
        )):
            indirect.addWidget(label, row, 0)
            indirect.addWidget(field, row, 1)
        measure.addWidget(self.indirect_frame, 1, 1)
        self.go_nogo_frame = QWidget()
        go_nogo = QHBoxLayout(self.go_nogo_frame)
        go_nogo.setContentsMargins(0, 0, 0, 0)
        self.go_button = QPushButton("GO")
        self.go_button.clicked.connect(self.evaluate_go)
        self.no_go_button = QPushButton("NO-GO")
        self.no_go_button.clicked.connect(self.evaluate_no_go)
        go_nogo.addWidget(self.go_button)
        go_nogo.addWidget(self.no_go_button)
        go_nogo.addStretch(1)
        measure.addWidget(self.go_nogo_frame, 2, 1)
        self.indirect_frame.hide()
        self.go_nogo_frame.hide()
        layout.addLayout(measure)

        self.result_label = ResultLabel()
        layout.addWidget(self.result_label, 0, Qt.AlignmentFlag.AlignHCenter)

        continue_modes = ("Button", "Timer")
        continue_switch, self.continue_buttons = segmented(
            continue_modes, lambda _mode: self._on_continue_mode_changed())
        self.continue_modes = dict(zip(continue_modes, self.continue_buttons.buttons()))
        self.equipment_button = QPushButton("Assign Equipment...")
        self.equipment_button.setEnabled(False)
        self.equipment_button.clicked.connect(self.assign_equipment)
        self.recover_button = QPushButton("Save Recovered Results")
        self.recover_button.clicked.connect(self.save_recovered_results)
        self.recover_button.hide()
        self.keep_draft_button = QPushButton("Keep Recovery Draft")
        self.keep_draft_button.clicked.connect(self.keep_recovered_draft)
        self.keep_draft_button.hide()
        layout.addWidget(flow_row(
            QLabel("Next part:"), continue_switch,
            QLabel("Button: Space / Enter    Timer: 2 seconds"), self.equipment_button, self.recover_button,
            self.keep_draft_button,
        ))
        layout.addWidget(QLabel("Retry current measurement: Ctrl+R    Next completed part: Ctrl+N"))
        self.capture = CaptureControls(self)
        layout.addWidget(self.capture)

        source = QHBoxLayout()
        source.addWidget(QLabel("Source workbook:"))
        self.source = QLineEdit("No job workbook loaded")
        self.source.setAccessibleName("Source workbook")
        self.source.setReadOnly(True)
        source.addWidget(self.source, 1)
        layout.addLayout(source)
        layout.addStretch(1)

        self.part_id.textChanged.connect(self.capture.selection_changed)
        self.pause_widgets = (self.measurement_entry, self.input_a_entry, self.input_b_entry, self.go_button,
                              self.no_go_button)
        self.resume_widgets = (*self.pause_widgets, self.capture.button)
        for entry in (self.measurement_entry, self.input_a_entry, self.input_b_entry):
            entry.setEnabled(False)
        self.capture.refresh()

    def _big_entry(self, name: str) -> QLineEdit:
        entry = QLineEdit()
        entry.setAccessibleName(name)
        font = entry.font()
        font.setPointSize(16)
        entry.setFont(font)
        return entry

    # -- small helpers used by CaptureControls -----------------------------------------

    measurement_kind = staticmethod(measurement_kind)
    paired_value = staticmethod(paired_value)
    asset_option_matches = staticmethod(asset_option_matches)

    @property
    def continue_mode(self) -> str:
        return "Timer" if self.continue_modes["Timer"].isChecked() else "Button"

    @property
    def advance_pending(self) -> bool:
        return self.advance_timer.isActive()

    @staticmethod
    def modal_open() -> bool:
        return QApplication.activeModalWidget() is not None

    @staticmethod
    def set_entry_state(entry: QLineEdit, state: str) -> None:
        entry.setEnabled(state != "disabled")
        entry.setReadOnly(state == "readonly")

    def set_progress(self, text: str) -> None:
        self.progress.setText(text)

    def set_result(self, text: str, background: str, foreground: str) -> None:
        self.result_label.show_result(text, background, foreground)

    def has_unsaved_changes(self) -> bool:
        return bool(
            self.active or self.decision_open or self._save_future is not None or self._save_error is not None
            or any(entry.text() for entry in (self.measurement_entry, self.input_a_entry, self.input_b_entry))
            or (self.batch is not None and self.part_id.text() != f"{self.batch.batch_id}-001")
            or (self.job_path is None and self.measurement_records)
        )

    def session_title(self) -> str:
        batch = self.batch.batch_id if self.batch else "no job"
        return f"Inspection - {batch} / {self.part_id.text().strip() or 'next part'}"

    def session_draft(self) -> dict:
        if self.equipment_setup_open:
            raise RuntimeError("Close equipment setup before keeping the inspection as a draft.")
        if self.plan is None or self.batch is None:
            raise ValueError("There is no inspection to recover.")
        if self.decision_open and self._pending_decision is None:
            raise RuntimeError("The current inspection decision cannot be recovered safely.")
        signature = self._workbook_signature if self._workbook_path == self.job_path else self._loaded_signature
        if self._save_future is not None and self._save_future.done() and not self._save_future.cancelled():
            if self._save_future.exception() is None:
                signature = self._save_future.result() or signature
        if self.job_path is not None and signature is None:
            raise RuntimeError("The original inspection workbook version is unavailable.")
        pending = self._save_future is not None or self._save_error is not None
        if pending and (self._workbook is None or self._workbook_path != self.job_path):
            raise RuntimeError("The pending inspection workbook could not be captured.")
        inputs = {
            "measurement": self.measurement_entry.text(),
            "input_a": self.input_a_entry.text(),
            "input_b": self.input_b_entry.text(),
        }
        capture_cancelled = self.capture.using_capture and bool(
            self.capture.pending or self.capture.first or (
                any(inputs.values()) and not self.advance_pending and not self.decision_open
            )
        )
        if self.capture.using_capture or self.advance_pending:
            inputs = {key: "" for key in inputs}
        if capture_cancelled:
            self.capture.invalidate("Recovery draft kept; capture a new reading.")
        return {
            "plan": jsonable(self.plan),
            "batch": jsonable(self.batch),
            "job_path": self.job_path,
            "source_signature": signature,
            "pending_workbook": jsonable(self._workbook) if pending else None,
            "current_index": self.current_index,
            "active": self.active,
            "state": self.state,
            "equipment_reviewed": self.equipment_reviewed,
            "part_has_failed_result": self.part_has_failed_result,
            "part_has_skipped_result": self.part_has_skipped_result,
            "measurement_records": jsonable(self.measurement_records),
            "part_id": self.part_id.text(),
            "inputs": inputs,
            "chime": self.chime.isChecked(),
            "continue_mode": self.continue_mode,
            "capture_mode": self.capture.mode,
            "capture_cancelled": capture_cancelled,
            "decision": jsonable(self._pending_decision) if self.decision_open else None,
            "completion_pending": self._recovered_completion_pending or (
                self.advance_pending and self.current_index >= len(self.characteristics)
            ),
        }

    def session_restore(self, draft: dict) -> None:
        if self.equipment_setup_open or self._save_future is not None or self._save_error is not None:
            raise RuntimeError("Finish the current inspection workbook save before opening a draft.")
        plan = plan_from_dict(draft["plan"])
        batch = Batch(**draft["batch"])
        key = draft["job_path"]
        signature = draft["source_signature"]
        if isinstance(signature, list):
            raise ValueError(
                "This inspection draft was kept before inspection jobs moved to the Open ERP server, so it "
                "can't be reopened. Open the job and continue from its saved results."
            )
        if (key is not None and not isinstance(key, str)) or (signature is not None and not isinstance(signature, str)):
            raise ValueError("The inspection draft has an invalid workbook version.")
        pending = workbook_from_dict(draft["pending_workbook"]) if draft["pending_workbook"] is not None else None
        if pending is not None and not self.requires_asset_category:
            raise ValueError("A temporary in-process check cannot recover a job workbook write.")
        index, state, active = draft["current_index"], draft["state"], draft["active"]
        flags = (
            active, draft["equipment_reviewed"], draft["part_has_failed_result"],
            draft["part_has_skipped_result"], draft["chime"], draft["completion_pending"],
            draft["capture_cancelled"],
        )
        if not all(isinstance(value, bool) for value in flags):
            raise ValueError("The inspection draft has invalid state flags.")
        if not isinstance(index, int) or not 0 <= index <= len(plan.characteristics):
            raise ValueError("The inspection draft has an invalid characteristic.")
        if state not in {"Not Loaded", "Ready", "In Progress", "Paused", "Complete", "Decision"}:
            raise ValueError("The inspection draft has an invalid state.")
        inputs, records, decision = draft["inputs"], draft["measurement_records"], draft["decision"]
        if not isinstance(inputs, dict) or set(inputs) != {"measurement", "input_a", "input_b"} or not all(
            isinstance(value, str) for value in inputs.values()
        ) or not isinstance(draft["part_id"], str):
            raise ValueError("The inspection draft has invalid input fields.")
        if not isinstance(records, list) or not all(
            isinstance(item, dict) and {"balloon", "result", "value"} <= set(item) for item in records
        ):
            raise ValueError("The inspection draft has invalid measurement records.")
        if draft["continue_mode"] not in self.continue_modes or draft["capture_mode"] not in self.capture.mode_buttons:
            raise ValueError("The inspection draft has an invalid input mode.")
        if decision is not None and (
            not isinstance(decision, dict) or set(decision) != {"value", "input_a", "input_b", "calculation"}
            or not active or index >= len(plan.characteristics)
        ):
            raise ValueError("The inspection draft has an invalid pending decision.")
        if decision is not None and (
            not isinstance(decision["value"], (int, float))
            or not isinstance(decision["calculation"], str)
            or any(value is not None and not isinstance(value, (int, float))
                   for value in (decision["input_a"], decision["input_b"]))
            or ((decision["input_a"] is None) != (decision["input_b"] is None))
        ):
            raise ValueError("The inspection draft has an invalid pending measurement.")
        if (state == "Decision") != (decision is not None):
            raise ValueError("The inspection draft has inconsistent decision information.")
        if (active and state == "Not Loaded") or (
            not active and state not in {"Not Loaded", "Ready"}
        ):
            raise ValueError("The inspection draft has inconsistent activation information.")
        if draft["completion_pending"] and (not active or index != len(plan.characteristics)):
            raise ValueError("The inspection draft has inconsistent completion information.")
        if pending is not None and (key is None or pending.batch.batch_id != batch.batch_id):
            raise ValueError("The pending workbook does not match the inspection draft.")

        job = None
        if key is not None:
            if signature is None:
                raise ValueError("The inspection draft has no original workbook version.")
            if self.client is None:
                raise ValueError("Connect to the workspace that keeps this inspection job, then open the draft.")
            job = job_store.read(self.client, key)
            if job.workbook.batch.batch_id != batch.batch_id:
                raise ValueError("The inspection workbook belongs to a different job.")
            if pending is not None and pending == job.workbook:
                pending = None
            elif job.sha256 != signature:
                raise ValueError("The inspection workbook changed; the draft was kept to avoid overwriting it.")
        elif signature is not None:
            raise ValueError("The inspection draft has inconsistent workbook information.")

        if self.restore_context is not None:
            self.restore_context(self, key, job)
        self.set_job(plan, batch, key, version=job.sha256 if job else None)
        self.active = active
        self.state = state
        self.equipment_reviewed = draft["equipment_reviewed"]
        self.characteristics = sorted(plan.characteristics, key=lambda item: item.balloon)
        self.current_index = index
        self.part_has_failed_result = draft["part_has_failed_result"]
        self.part_has_skipped_result = draft["part_has_skipped_result"]
        self.measurement_records = list(records)
        self.part_id.setText(draft["part_id"])
        self.chime.setChecked(draft["chime"])
        self.continue_modes[draft["continue_mode"]].setChecked(True)
        self.capture.set_mode(draft["capture_mode"])
        self._hold_recovered_timer = True
        self._recovered_completion_pending = draft["completion_pending"]
        if pending is not None:
            self._workbook, self._workbook_path = pending, key
            self._workbook_signature = job.sha256
            self._save_error = RuntimeError("Recovered inspection results have not been saved.")
            self._recovery_pending = True
            self.recover_button.show()
            self.keep_draft_button.show()
        if active and not self._recovered_completion_pending:
            self.show_current_characteristic()
            if self.state in {"Ready", "Paused"}:
                self.next_part_button.setEnabled(True)
                self._update_last_part_button()
        elif self._recovered_completion_pending:
            self.state = "Paused"
            self.next_part_button.setEnabled(True)
            self.set_progress("Recovered result: use Next Part to finish the current part.")
        self.measurement_entry.setText(inputs["measurement"])
        self.input_a_entry.setText(inputs["input_a"])
        self.input_b_entry.setText(inputs["input_b"])
        if decision is not None and pending is not None:
            self.decision_open = True
            self._pending_decision = decision
        elif decision is not None:
            self._fail_current_part(self.characteristics[index], **decision)
        self._restored_unsaved = True
        if pending is not None:
            self.equipment_button.setEnabled(False)
            self.asset_combo.setEnabled(False)
            self.indicator_combo.setEnabled(False)
            self.set_progress("Save recovered results before recording more measurements.")
        elif draft["capture_cancelled"]:
            self.set_progress("Recovered inspection - capture a new reading before continuing.")
        elif not self._recovered_completion_pending:
            self.set_progress("Recovered inspection - check it before continuing.")
        self.capture.refresh()
        if self.restore_finished is not None:
            self.restore_finished(self)

    def clear_inputs(self) -> None:
        for entry in (self.measurement_entry, self.input_a_entry, self.input_b_entry):
            entry.clear()
        self.calculated.setText("-")

    def _set_value(self, name: str, text: str) -> None:
        self.values[name].setText(text)

    def _update_last_part_button(self) -> None:
        part_id = self.part_id.text().strip()
        self.last_part_button.setEnabled(previous_part_id(part_id) != part_id)

    # -- keys, focus and visibility -----------------------------------------------------

    def _owns(self, widget: QObject) -> bool:
        if not isinstance(widget, QWidget):
            return False
        dialog = self.decision_dialog
        return (
            widget is self or self.isAncestorOf(widget)
            or (dialog is not None and (widget is dialog or dialog.isAncestorOf(widget)))
        )

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind == QEvent.Type.KeyRelease and isinstance(event, QKeyEvent) and not event.isAutoRepeat():
            # Releases may arrive anywhere in the window; they only clear held keys.
            if event.key() == Qt.Key.Key_R:
                self.remeasure_key_down = False
            elif event.key() == Qt.Key.Key_N:
                self.next_part_key_down = False
            elif event.key() == Qt.Key.Key_M:
                self.capture.key_down = False
            return False
        if kind != QEvent.Type.KeyPress or not isinstance(event, QKeyEvent):
            return False
        if watched is not (QApplication.focusWidget() or QApplication.activeWindow()) or not self._owns(watched):
            return False
        modifiers = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        key = event.key()
        if modifiers == Qt.KeyboardModifier.ControlModifier:
            if key == Qt.Key.Key_R:
                return self._handle_remeasure_key()
            if key == Qt.Key.Key_N:
                return self._handle_next_part_key(shortcut=True)
            if key == Qt.Key.Key_M:
                return self.capture.key_press()
            return False
        dialog = self.decision_dialog
        if modifiers != Qt.KeyboardModifier.NoModifier or (
            dialog is not None and (watched is dialog or dialog.isAncestorOf(watched))
        ):
            return False
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if watched is self.measurement_entry:
                return self.evaluate_measurement()
            if watched is self.input_a_entry:
                return self.focus_indirect_b()
            if watched is self.input_b_entry:
                return self.evaluate_indirect_measurement()
            return self._handle_next_part_key()
        if key == Qt.Key.Key_Space:
            return self._handle_next_part_key()
        return False

    def _focus_changed(self, old: QWidget | None, new: QWidget | None) -> None:
        if any(old is widget for widget in self.pause_widgets):
            self.pause_inspection()
        if any(new is widget for widget in self.resume_widgets):
            self.resume_inspection()

    def _application_state_changed(self, state: Qt.ApplicationState) -> None:
        if state != Qt.ApplicationState.ApplicationActive:
            self.remeasure_key_down = self.next_part_key_down = self.capture.key_down = False

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.state == "Complete":
            self._update_completion_controls()
        self.capture.refresh()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.remeasure_key_down = self.next_part_key_down = False
        self.next_part_timer.stop()
        self.capture.hidden()

    def _handle_remeasure_key(self) -> bool:
        if not self.active or not self.isVisible():
            return False
        if self.remeasure_key_down:
            return True
        if self.request_remeasure():
            self.remeasure_key_down = True
            return True
        return False

    def _handle_next_part_key(self, shortcut: bool = False) -> bool:
        if not self.active or not self.isVisible():
            return False
        if shortcut:
            if self.next_part_key_down:
                return True
            # A pedal held before completion must be released before it can advance.
            self.next_part_key_down = True
        if (
            self.state != "Complete" or self.decision_open or self.equipment_setup_open
            or self.advance_pending or self.modal_open()
        ):
            return shortcut
        self.start_next_part()
        return True

    def request_capture(self) -> bool:
        """Request one reading for the selected asset; call only from the UI thread."""
        return self.capture.request_capture()

    def request_remeasure(self) -> bool:
        """Retry the current unsaved measurement without advancing or recording a result."""
        if (
            not self.active or self.equipment_setup_open or self._recovery_pending
            or self.state not in ("In Progress", "Paused", "Decision")
            or self.advance_pending
            or not 0 <= self.current_index < len(self.characteristics)
            or measurement_kind(self.characteristics[self.current_index])
            not in ("direct", "indirect", "gonogo", VISUAL_MEASUREMENT_TYPE, TWO_GAUGE_MEASUREMENT_TYPE)
        ):
            return False
        modal = QApplication.activeModalWidget()
        if modal is not None and modal is not self.decision_dialog:
            return False
        self._close_decision_dialog()
        self.resume_inspection()
        self.state = "In Progress"
        self.capture.invalidate("Remeasure requested; capture again.")
        self.clear_inputs()
        self.set_result("REMEASURE", *WARNING)
        self.focus_current_measurement()
        self.capture.refresh()
        return True

    def pause_inspection(self) -> None:
        if self.state != "In Progress":
            return
        self.state = "Paused"
        self.set_progress("Inspection paused. Use Last Part or Next Part, or click the measurement field to resume.")
        self.next_part_button.setEnabled(True)
        self._update_last_part_button()

    def resume_inspection(self) -> None:
        if self.state != "Paused":
            return
        self.state = "In Progress"
        self.next_part_button.setEnabled(False)
        self.last_part_button.setEnabled(False)
        self.set_progress(f"Characteristic {self.current_index + 1} of {len(self.characteristics)}")

    # -- job -----------------------------------------------------------------------------

    def _reset_inputs_for_job(self) -> None:
        self.measurement_entry.setEnabled(False)
        self.indirect_frame.hide()
        self.go_nogo_frame.hide()
        self.input_a_entry.setEnabled(False)
        self.input_b_entry.setEnabled(False)
        self.next_part_button.setEnabled(False)
        self.last_part_button.setEnabled(False)

    def use_plan_copies(self, copies: PlanCopies | None) -> None:
        self.copies = copies
        if copies is not None:
            copies.ready.connect(self._copies_ready)

    def _copies_ready(self) -> None:
        self._sync_drawing()
        if self.active and (item := self._current()) is not None:
            self._show_image(item)

    def set_job(
        self, plan: InspectionPlan, batch: Batch, job_path: str | None = None, *, local_path: Path | None = None,
        version: str | None = None,
    ) -> None:
        """Load a job without starting inspection. Its version and workbook-relative links stay intact."""
        if self._recovery_pending:
            raise RuntimeError("Save the recovered inspection results before changing jobs.")
        self.capture.invalidate("Job changed; capture cancelled.")
        self.finish_workbook_saves()
        self.advance_timer.stop()
        self.next_part_timer.stop()
        self._close_decision_dialog()
        self.pending_job = (plan, batch)
        self.equipment_reviewed = False
        self._all_asset_options = None
        self.plan = plan
        self.batch = batch
        self.job_path = job_path
        self.local_job_path = local_path
        if self.copies is not None:
            self.copies.load(plan, job_path or "")
        self.setEnabled(True)
        self._loaded_signature = version if job_path is not None else None
        self._restored_unsaved = False
        self._recovered_completion_pending = False
        self._hold_recovered_timer = False
        self.source.setText(job_path or "Not specified")
        self.active = False
        self.state = "Ready"
        self.equipment_button.setEnabled(bool(plan.characteristics))
        self.part_id.setText(f"{batch.batch_id}-001" if batch else "")
        self._reset_inputs_for_job()
        self._sync_drawing()
        self.set_progress("Select the Inspection tab to begin")
        self.image_panel.show_image("")
        self.set_result(*READY)
        self.capture.refresh()

    def production_counts_saved(
        self, path: str, counts: ProductionCounts, previous: str, saved: str | None,
    ) -> None:
        """Advance only our own matching draft/cache version, without restarting inspection."""
        if self.job_path != path or self.batch is None:
            return
        self.batch.parts_cut, self.batch.finished_pieces = counts
        if self._loaded_signature == previous:
            self._loaded_signature = saved
        if self._workbook_path == path and self._workbook is not None and self._workbook_signature == previous:
            self._workbook.batch.parts_cut, self._workbook.batch.finished_pieces = counts
            self._workbook_signature = saved

    def clear_job(self) -> None:
        """Clear active job state without changing the inspection plan."""
        if self._recovery_pending:
            raise RuntimeError("Save the recovered inspection results before changing jobs.")
        self.capture.invalidate("Job cleared; capture cancelled.")
        self.finish_workbook_saves()
        self.advance_timer.stop()
        self.next_part_timer.stop()
        self._close_decision_dialog()
        self.pending_job = None
        self.equipment_reviewed = False
        self.plan = None
        self.batch = None
        self.characteristics = []
        self.current_index = 0
        self.measurement_records = []
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.active = False
        self.job_path = None
        self.local_job_path = None
        self.setEnabled(True)
        self._loaded_signature = None
        self._restored_unsaved = False
        self._recovered_completion_pending = False
        self._hold_recovered_timer = False
        self.state = "Not Loaded"
        self.equipment_button.setEnabled(False)
        self.part_id.setText("")
        self.clear_inputs()
        for label in self.values.values():
            label.setText("-")
        self.image_panel.show_image("")
        self.asset_combo.set_display("")
        self.set_progress("No job loaded")
        self.source.setText("No job workbook loaded")
        self._reset_inputs_for_job()
        self.open_pdf_button.setEnabled(False)
        self._sync_drawing()
        self.set_result(*READY)
        self.capture.refresh()

    def _on_continue_mode_changed(self) -> None:
        self.next_part_timer.stop()
        if self.state == "Complete":
            self._update_completion_controls()

    def _update_completion_controls(self) -> None:
        if self._hold_recovered_timer:
            self.set_progress("Recovered inspection complete. Use Next Part when ready.")
        elif self.continue_mode == "Timer":
            self.set_progress(
                "Inspection characteristics complete. Next part starts in 2 seconds "
                "(press Ctrl+N, Space or Enter to start it now)."
            )
            if (not self.next_part_timer.isActive() and self.active and self.isVisible()
                    and not self.equipment_setup_open):
                self.next_part_timer.start(NEXT_PART_MS)
        else:
            self.set_progress(
                "Inspection characteristics complete. Press Ctrl+N, Space or Enter to continue to the next part."
            )

    def _continue_after_timer(self) -> None:
        if self.state == "Complete" and self.active and self.isVisible() and self.continue_mode == "Timer":
            self.start_next_part()

    def _schedule_characteristic_refresh(self) -> None:
        self.advance_timer.start(ADVANCE_MS)

    def _run_scheduled_characteristic_refresh(self) -> None:
        self.show_current_characteristic()

    # -- chimes --------------------------------------------------------------------------

    def play_chime(self, outcome: str) -> None:
        if not self.chime.isChecked():
            return
        try:
            result = play_inspection_chime(outcome, fallback=QApplication.beep)
        except (OSError, RuntimeError, ValueError) as error:
            self._report_chime_error(outcome, error)
            return
        if result is not None:
            self._chime_results.append((outcome, result))
            if not self.chime_timer.isActive():
                self.chime_timer.start(CHIME_POLL_MS)

    def _check_chime_results(self) -> None:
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
            self.chime_timer.start(CHIME_POLL_MS)

    def _report_chime_error(self, outcome: str, error: Exception) -> None:
        logger.error("Inspection chime failed: %s", outcome, exc_info=(type(error), error, error.__traceback__))
        if self.chime.isChecked():
            self.chime.setChecked(False)
            for _outcome, result in self._chime_results:
                result.cancel()
            QMessageBox.warning(
                self, "Inspection Audio",
                f"Could not play the inspection sound:\n{error}\n\n"
                "Chimes have been turned off. Inspection results are still saved normally. "
                "Check the audio output, then check Chime to try again.",
            )

    # -- workbook ------------------------------------------------------------------------
    # The job workbook is kept in memory and saved to the server in the background, since a full save of
    # a large workbook takes about a second. Changes are made to a copy and kept only once queued, so a
    # cancelled entry never reaches the job; every save is the complete workbook, so a failed save is
    # caught up by the next one.

    def _job_workbook(self):
        if self._recovery_pending:
            raise RuntimeError("Save the recovered inspection results before recording more measurements.")
        key = self.job_path
        if self._workbook is not None and self._workbook_path == key:
            if self._save_future is not None and not self._save_future.done():
                return self._workbook
            self._settle_workbook_save()
            # Another PC (such as the Shop Board saving counts) may have saved the job since.
            if self._save_error is not None or job_store.current_version(self.client, key) == self._workbook_signature:
                return self._workbook
        job = job_store.read(self.client, key)
        self._workbook, self._workbook_path, self._workbook_signature = job.workbook, key, job.sha256
        return self._workbook

    def _queue_workbook_save(self, inspection) -> None:
        self._workbook = inspection
        self._workbook_path = self.job_path
        self._save_future = job_store.save_in_background(self.client, self.job_path, inspection)
        if not self.save_timer.isActive():
            self.save_timer.start(SAVE_POLL_MS)

    def _check_workbook_save(self) -> None:
        if self._save_future is not None and not self._save_future.done():
            self.save_timer.start(SAVE_POLL_MS)
            return
        self._settle_workbook_save()

    def _settle_workbook_save(self, *, closing: bool = False) -> None:
        future, self._save_future = self._save_future, None
        if future is None:
            return
        try:
            signature = future.result()
        except Exception as error:  # anything from the writer thread must reach the inspector
            if self._recovery_pending:
                self._save_error = error
                self.recover_button.setEnabled(True)
                self.keep_draft_button.setEnabled(True)
                self.set_progress("Recovered results are still unsaved.")
                QMessageBox.critical(self, "Recover Inspection Results", str(error))
                return
            self._retry_workbook_save(error, closing=closing)
            return
        if self._recovery_pending and signature is None:
            self._save_error = RuntimeError("Another workbook save replaced the recovery request.")
            self.recover_button.setEnabled(True)
            self.keep_draft_button.setEnabled(True)
            self.set_progress("Recovered results are still unsaved.")
            QMessageBox.critical(self, "Recover Inspection Results", str(self._save_error))
            return
        self._save_error = None
        if signature is not None:
            self._workbook_signature = signature
            self._loaded_signature = signature
        if self._recovery_pending:
            self._recovery_pending = False
            self.recover_button.hide()
            self.keep_draft_button.hide()
            self.equipment_button.setEnabled(bool(self.plan and self.plan.characteristics))
            current = self._current()
            self.asset_combo.setEnabled(current is not None and measurement_kind(current) != VISUAL_MEASUREMENT_TYPE)
            self.indicator_combo.setEnabled(True)
            self.set_progress("Recovered results saved. Check the inspection before continuing.")
            self.capture.refresh()
            if self.decision_open and self.decision_dialog is None and self._pending_decision is not None:
                decision, self._pending_decision = self._pending_decision, None
                self.decision_open = False
                self._fail_current_part(self.characteristics[self.current_index], **decision)

    def save_recovered_results(self) -> None:
        if not self._recovery_pending or self._save_future is not None:
            return
        if self._workbook_path is None or self._workbook is None or self._workbook_signature is None:
            QMessageBox.critical(self, "Recover Inspection Results", "The recovered workbook is unavailable.")
            return
        try:
            changed = job_store.current_version(self.client, self._workbook_path) != self._workbook_signature
        except RuntimeError as error:
            QMessageBox.critical(
                self, "Recover Inspection Results",
                f"Could not reach the inspection job:\n{error}\n\nThe recovered results remain in this window.",
            )
            return
        if changed:
            QMessageBox.critical(
                self, "Recover Inspection Results",
                "The inspection workbook changed. The recovered results remain in this window; do not close it.",
            )
            return
        self._save_future = job_store.save_in_background(
            self.client, self._workbook_path, self._workbook, self._workbook_signature,
        )
        self.recover_button.setEnabled(False)
        self.keep_draft_button.setEnabled(False)
        self.set_progress("Saving recovered inspection results...")
        self.save_timer.start(SAVE_POLL_MS)

    def keep_recovered_draft(self) -> None:
        if not self._recovery_pending or self._save_future is not None:
            return
        try:
            path = DraftStore().save("inspection_front_end", SessionSaveResult(
                self.session_key, self.session_title(), "draft",
                "The recovered inspection workbook has not been saved.", self.session_draft(),
            ))
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            QMessageBox.critical(self, "Keep Recovery Draft", str(error))
            return
        self._recovery_pending = False
        self._save_error = None
        self._workbook = self._workbook_path = self._workbook_signature = None
        self._restored_unsaved = False
        self.active = False
        self.state = "Ready"
        self.measurement_records = []
        self.advance_timer.stop()
        self.next_part_timer.stop()
        self.capture.invalidate("Recovery draft kept; capture cancelled.")
        self._close_decision_dialog()
        self.clear_inputs()
        self.recover_button.hide()
        self.keep_draft_button.hide()
        self.setEnabled(False)
        self.set_progress("Recovery draft kept. Use New Job before continuing.")
        QMessageBox.information(self, "Keep Recovery Draft", f"Saved recovery draft:\n{path}")

    def _retry_workbook_save(self, error: Exception, leaving: bool = False, *, closing: bool = False) -> None:
        while True:
            logger.error("Inspection workbook save failed: %s", self._workbook_path, exc_info=error)
            answer = QMessageBox.warning(
                self, "Measurement Save Error",
                f"Could not save the inspection job:\n{error}\n\n"
                "The results are still held in this window. Check the connection to the Open ERP server, "
                "then Retry.\n"
                + ("Cancel keeps Open ERP open with these unsaved results." if closing else
                   "Cancel discards these unsaved results." if leaving else
                   "Cancel keeps them here for now; they are written with the next measurement."),
                QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Retry,
            )
            if answer != QMessageBox.StandardButton.Retry:
                self._save_error = error
                return
            try:
                self._workbook_signature = job_store.save(self.client, self._workbook_path, self._workbook).sha256
            except Exception as retry_error:  # the same writer errors as the background save
                error = retry_error
                continue
            self._save_error = None
            return

    def confirm_workbook_saved(self) -> bool:
        """Settle recorded results before another edit without discarding work in progress."""
        if self._recovery_pending:
            if self._save_future is not None:
                wait([self._save_future])
                self._settle_workbook_save(closing=True)
            if self._recovery_pending:
                QMessageBox.warning(
                    self, "Recover Inspection Results",
                    "Save the recovered inspection results before closing or changing jobs.",
                )
                return False
        if self._save_future is not None:
            wait([self._save_future])
            self._settle_workbook_save(closing=True)
        elif self._save_error is not None:
            self._retry_workbook_save(self._save_error, closing=True)
        return self._save_error is None

    def confirm_close(self) -> bool:
        """Do not close the inspection until recorded results are safely written."""
        if not self.confirm_workbook_saved():
            return False
        raw_input = self.state in {"In Progress", "Paused", "Decision"} and not self.advance_pending and any(
            entry.text() for entry in (self.measurement_entry, self.input_a_entry, self.input_b_entry)
        )
        unsaved = (
            (self._restored_unsaved and self.has_unsaved_changes()) or raw_input or self.decision_open
            or self._recovered_completion_pending or (not self.requires_asset_category and bool(self.measurement_records))
        )
        return not unsaved or QMessageBox.question(
            self, "Inspection", "Discard the unsaved inspection work?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def finish_workbook_saves(self) -> None:
        """Write any queued results before the panel lets go of the workbook."""
        if self._save_future is not None:
            wait([self._save_future])
            self._settle_workbook_save()
        if self._save_error is not None:
            self._retry_workbook_save(self._save_error, leaving=True)
        self._workbook = self._workbook_path = self._workbook_signature = None
        self._save_error = None

    # -- equipment -----------------------------------------------------------------------

    def _current(self) -> Characteristic | None:
        if self.characteristics and self.current_index < len(self.characteristics):
            return self.characteristics[self.current_index]
        return None

    def refresh_asset_tag_options(self, reload: bool = True) -> None:
        """Reload the calibrated assets (or reuse the last list) and narrow them to the current balloon."""
        if reload or self._all_asset_options is None:
            try:
                self._all_asset_options = load_asset_tag_options()
                if not self.requires_asset_category:
                    characteristics = self.plan.characteristics if self.plan else self.characteristics
                    self._asset_categories = in_process_categories(self._all_asset_options, characteristics)
            except (RuntimeError, OSError) as error:
                self._all_asset_options = None
                self._asset_categories.clear()
                self.asset_tag_options = []
                self.indicator_tag_options = []
                self.asset_combo.set_options([])
                self.indicator_combo.set_options([])
                self.category_hint.setText(str(error))
                QMessageBox.critical(self, "Inspection Assets", str(error))
                return
        all_options = self._all_asset_options
        self.asset_tag_options = self.indicator_tag_options = all_options
        current = self._current()
        if current is not None and measurement_kind(current) == VISUAL_MEASUREMENT_TYPE:
            self.category_hint.setText("Visual check - no gauge needed.")
        elif current is not None:
            self.asset_tag_options, text = self._eligible_asset_options(
                all_options, current.inspection_method, current.asset_tag, current.asset_id, "Inspection Method",
            )
            if measurement_kind(current) == TWO_GAUGE_MEASUREMENT_TYPE:
                self.indicator_tag_options, indicator_text = self._eligible_asset_options(
                    all_options, current.indicator_method, current.indicator_asset_tag,
                    current.indicator_asset_id, "Indicator Method",
                )
                text = "\n".join(label + message for label, message in (
                    ("Height gauge: ", text), ("Indicator: ", indicator_text),
                ) if message)
            self.category_hint.setText(text)
        else:
            self.category_hint.setText("")
        self.asset_combo.set_options([option["display"] for option in self.asset_tag_options])
        self.indicator_combo.set_options([option["display"] for option in self.indicator_tag_options])

    def _eligible_asset_options(self, all_options, method, stored_tag, stored_id, method_label):
        """Assets allowed for a plan category, with the hint shown under the asset dropdowns."""
        method = method.strip()
        if not self.requires_asset_category and method.casefold() not in self._asset_categories:
            return all_options, ""
        options = asset_options_for_method(all_options, method)
        text = (
            f"Required category: {method}" + ("" if options else
                " - no eligible assets. Check Metrology category, status and calibration.")
            if method else f"{method_label} is missing. Set a Metrology category in the inspection plan."
        )
        if (stored_tag or stored_id) and not any(
            asset_option_matches(option, stored_tag, stored_id) for option in options
        ):
            text += f" Saved asset {stored_tag or stored_id} is not eligible; choose a matching asset"
            text += " before Pass/Fail." if self.requires_asset_category else "."
        return options, text

    def _asset_tag_display_for(self, asset_tag: str, asset_id: str = "", options=None) -> str:
        """The dropdown text matching a stored asset tag, if any."""
        if not asset_tag and not asset_id:
            return ""
        for option in self.asset_tag_options if options is None else options:
            if asset_option_matches(option, asset_tag, asset_id):
                return option["display"]
        return asset_tag

    def _on_asset_tag_selected(self, index: int) -> None:
        self.capture.selection_changed()
        characteristic = self._current()
        if characteristic is None or not 0 <= index < len(self.asset_tag_options):
            return
        option = self.asset_tag_options[index]
        characteristic.asset_tag, characteristic.asset_id = option["tag"], option.get("id", "")
        self._persist_asset_tags([characteristic])

    def _on_indicator_tag_selected(self, index: int) -> None:
        self.capture.selection_changed()
        characteristic = self._current()
        if characteristic is None or not 0 <= index < len(self.indicator_tag_options):
            return
        option = self.indicator_tag_options[index]
        characteristic.indicator_asset_tag, characteristic.indicator_asset_id = option["tag"], option.get("id", "")
        self._persist_asset_tags([characteristic])

    def _persist_asset_tags(self, characteristics: list[Characteristic], *, wait_for_save: bool = False) -> bool:
        """Write selected equipment back to the job workbook."""
        assignments = {item.balloon: item for item in characteristics}
        try:
            if self.job_path:
                inspection = copy.deepcopy(self._job_workbook())
                for existing in inspection.plan.characteristics:
                    if existing.balloon in assignments:
                        self._copy_asset_assignment(assignments[existing.balloon], existing)
                if wait_for_save:
                    self._workbook_signature = job_store.save(self.client, self.job_path, inspection).sha256
                    self._workbook, self._workbook_path = inspection, self.job_path
                    self._save_future = self._save_error = None
                else:
                    self._queue_workbook_save(inspection)
        except WORKBOOK_ERRORS as error:
            logger.error("Could not save equipment assignments", exc_info=True)
            QMessageBox.critical(self, "Asset Tag Save Error", f"Could not save the selected equipment:\n{error}")
            return False
        self._notify_plan_changed()
        return True

    def _notify_plan_changed(self) -> None:
        if self.plan_changed is not None:
            self.plan_changed()

    @staticmethod
    def _copy_asset_assignment(source: Characteristic, target: Characteristic) -> None:
        for field in ASSET_ASSIGNMENT_FIELDS:
            setattr(target, field, getattr(source, field))

    def configure_devices(self, parent: QWidget) -> None:
        show_measurement_devices(
            parent, host_version=__version__,
            before=lambda: self.capture.invalidate("Device setup opened; capture again after setup."),
            after=self.capture.refresh,
        )

    def start_inspection(self) -> None:
        """Review equipment once for each loaded job before activation."""
        if self.pending_job is None or self.equipment_setup_open:
            return
        if self.active and (self.equipment_reviewed or self._restored_unsaved):
            self.capture.refresh()
            return
        if self._restored_unsaved and not self.active:
            self.set_progress("Recovered inspection - use Assign Equipment to begin.")
            return
        if self.plan.characteristics and not self.equipment_reviewed:
            self.assign_equipment()
        else:
            self.activate_job()

    def assign_equipment(self) -> None:
        if self._recovery_pending or self.plan is None or not self.plan.characteristics or self.equipment_setup_open:
            return
        if self.decision_open:
            QMessageBox.information(self, "Assign Equipment", "Finish the measurement decision first.")
            return
        plan = self.plan
        previous_state = self.state
        had_advance = self.advance_pending
        self.capture.invalidate("Equipment setup opened; capture again after setup.")
        self.advance_timer.stop()
        self.next_part_timer.stop()
        self.equipment_setup_open = True
        self.state = "Equipment Setup"

        def save(assignments: list[Characteristic]) -> bool:
            if self.plan is not plan:
                QMessageBox.critical(self, "Assign Equipment", "The job changed. Reopen equipment setup.")
                return False
            if not self._persist_asset_tags(assignments, wait_for_save=True):
                return False
            by_balloon = {item.balloon: item for item in assignments}
            for characteristic in plan.characteristics:
                self._copy_asset_assignment(by_balloon[characteristic.balloon], characteristic)
            self.equipment_reviewed = True
            self._notify_plan_changed()
            return True

        try:
            saved = EquipmentSetupDialog(
                self, plan.characteristics, requires_category=self.requires_asset_category,
                starting=not self.active, save=save, configure_devices=self.configure_devices,
            ).run()
        finally:
            self.equipment_setup_open = False
            self.state = previous_state
        if saved and not self.active:
            self.activate_job()
        elif self.active:
            if saved or had_advance:
                self.refresh_asset_tag_options()
                self.show_current_characteristic()
            self.focus_current_measurement()
            if self.state == "Complete":
                self._update_completion_controls()
        else:
            self.set_progress("Equipment review cancelled. Use Assign Equipment to begin.")
        self.capture.refresh()

    def activate_job(self) -> None:
        """Resume saved inspection progress after the equipment review."""
        if self.pending_job is None:
            return
        self.refresh_asset_tag_options()
        plan, batch = self.pending_job
        if self.active and self.plan is plan and self.batch is batch:
            self.characteristics = sorted(self.characteristics, key=lambda characteristic: characteristic.balloon)
            if self.current_index < len(self.characteristics):
                self.show_current_characteristic()
            return
        self.active = True
        self.state = "In Progress"
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.plan = plan
        self.batch = batch
        self.characteristics = sorted(plan.characteristics, key=lambda characteristic: characteristic.balloon)
        self.current_index = 0
        self.measurement_records = []
        self.measurement_entry.clear()
        self.set_result(*READY)
        if not self.part_id.text().strip():
            self.part_id.setText(f"{batch.batch_id}-001")
        try:
            self._resume_saved_progress()
        except WORKBOOK_ERRORS as error:
            self.active = False
            self.state = "Ready"
            self.set_progress("Could not resume the saved inspection. Correct the workbook issue and try again.")
            QMessageBox.critical(self, "Resume Inspection", str(error))
            self.capture.refresh()
            return
        self.open_pdf_button.setEnabled(self.inspection_pdf_path() is not None)
        self._remind_two_gauge_zeroing()
        self.show_current_characteristic()

    def _resume_saved_progress(self) -> None:
        if not self.job_path or self.part_id.text().strip() != f"{self.batch.batch_id}-001":
            return
        workbook = job_store.read(self.client, self.job_path).workbook
        measurements = [item for item in workbook.measurements if item.batch_id == self.batch.batch_id]
        if not measurements:
            return
        self.measurement_records = [
            {"balloon": item.balloon, "value": item.raw_measurement, "result": item.result} for item in measurements
        ]
        parts = {part.part_id: part for part in workbook.parts if part.batch_id == self.batch.batch_id}
        part_id = measurements[-1].part_id
        part = parts.get(part_id)
        if part is not None and part.status.upper() in {"PASS", "FAIL", "INCOMPLETE"}:
            used_ids = set(parts) | {item.part_id for item in measurements}
            while part_id in used_ids:
                part_id = next_part_id(part_id, self.batch.batch_id)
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
        self.part_id.setText(part_id)

    def _remind_two_gauge_zeroing(self) -> None:
        balloons = [
            str(item.balloon) for item in self.characteristics if measurement_kind(item) == TWO_GAUGE_MEASUREMENT_TYPE
        ]
        if balloons:
            QMessageBox.information(
                self, "Zero the Two-Gauge Setup",
                "Before measuring, zero the height gauge and the indicator together on the datum.\n\n"
                f"Two-gauge balloons: {', '.join(balloons)}\n\n"
                "Zero them again if either gauge is moved, reset or replaced during the batch.",
            )

    # -- drawings ------------------------------------------------------------------------

    def inspection_pdf_path(self) -> Path | None:
        if self.copies is not None and self.plan is not None:
            return self.copies.path(document_key(self.job_path or "", self.plan.inspection_pdf))
        return plan_pdf_path(self.plan, self.local_job_path)

    def _pdf_problem(self) -> str:
        if self.plan is None or not self.plan.inspection_pdf:
            return "No inspection PDF is stored in the active inspection plan."
        if self.copies is not None:
            return self.copies.problem(document_key(self.job_path or "", self.plan.inspection_pdf))
        return ""

    def open_inspection_pdf(self) -> None:
        """Open the plan PDF with the operating system's default viewer."""
        pdf_path = self.inspection_pdf_path()
        if not pdf_path:
            QMessageBox.warning(self, "Inspection PDF", self._pdf_problem())
            return
        if not pdf_path.is_file():
            QMessageBox.critical(self, "Inspection PDF", f"The inspection PDF could not be found:\n{pdf_path}")
            return
        open_document(self, "Inspection PDF", pdf_path, "the inspection PDF")

    def show_drawing(self) -> None:
        """Open (or bring forward) the drawing window that follows the current balloon."""
        pdf_path = self.inspection_pdf_path()
        if not pdf_path or not pdf_path.is_file():
            QMessageBox.critical(
                self, "Inspection Drawing",
                f"The inspection PDF could not be found:\n{pdf_path}"
                if pdf_path else self._pdf_problem(),
            )
            return
        if self.drawing_window is None:
            plan = self.plan
            title = "Inspection Drawing"
            if plan and plan.part_number:
                title += f" - {plan.part_number}" + (f" rev {plan.revision}" if plan.revision else "")
            # Owned by the main window, so it stays above Open ERP while gauge input goes to the fields.
            window = DrawingWindow(self.window(), title)
            window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            window.destroyed.connect(self._drawing_closed)
            self.drawing_window = window
        self.drawing_window.showNormal()
        self._sync_drawing()
        self.drawing_window.raise_()
        QTimer.singleShot(150, self._return_focus_from_drawing)

    def _drawing_closed(self) -> None:
        self.drawing_window = None

    def _return_focus_from_drawing(self) -> None:
        self.window().activateWindow()
        self.focus_current_measurement()

    def _sync_drawing(self) -> None:
        """Enable Inspection Drawing and move the open drawing window to the current balloon."""
        pdf_path = self.inspection_pdf_path()
        linked = bool(self.plan and self.plan.inspection_pdf)
        self.show_drawing_button.setEnabled(linked)
        self.open_pdf_button.setEnabled(linked)
        window = self.drawing_window
        if window is None:
            return
        if not pdf_path:
            window.show_message(self._pdf_problem())
            return
        try:
            window.show_pdf(pdf_path)
        except DrawingError as error:
            window.show_message(str(error))
            return
        window.highlight(self._current() if self.active else None)

    # -- the current characteristic -----------------------------------------------------

    def _show_image(self, characteristic: Characteristic) -> None:
        if self.copies is not None:
            key = document_key(self.job_path or "", characteristic.image)
            self.image_panel.show_image(self.copies.path(key) or "", problem=self.copies.problem(key))
            return
        image = Path(characteristic.image) if characteristic.image else None
        if image is not None and not image.is_absolute() and self.local_job_path:
            image = self.local_job_path.parent / image
        self.image_panel.show_image(image or "")

    def show_current_characteristic(self) -> None:
        self.capture.invalidate("Characteristic changed; capture again.")
        self._sync_drawing()
        if not self.characteristics:
            for label in self.values.values():
                label.setText("-")
            self.asset_combo.set_display("")
            self.indicator_combo.set_display("")
            self.indicator_label.hide()
            self.indicator_combo.hide()
            self.image_panel.show_image("")
            self.set_progress("No characteristics defined")
            self.measurement_entry.setEnabled(False)
            self.indirect_frame.hide()
            self.go_nogo_frame.hide()
            self.capture.refresh()
            return

        if self.current_index >= len(self.characteristics):
            newly_complete = self.state != "Complete"
            part_status = "INCOMPLETE" if self.part_has_skipped_result else "PASS"
            if newly_complete and not self._complete_current_part(part_status):
                return
            self.image_panel.show_image("")
            self.measurement_entry.setEnabled(False)
            self.set_result(*COMPLETE)
            self.state = "Complete"
            self._update_completion_controls()
            if newly_complete and not self.part_has_failed_result:
                self.play_chime("part_complete")
            self.next_part_button.setEnabled(True)
            self._update_last_part_button()
            self.capture.refresh()
            return

        characteristic = self.characteristics[self.current_index]
        self._show_image(characteristic)
        self.refresh_asset_tag_options(reload=False)
        self._set_value("Balloon", str(characteristic.balloon))
        self._set_value("Description", characteristic.description or "-")
        self._set_value("Nominal", "-" if characteristic.nominal is None else str(characteristic.nominal))
        self._set_value("Tolerance", tolerance_text(characteristic))
        self._set_value("Type", characteristic.measurement_type)
        self.asset_combo.set_display(self._asset_tag_display_for(characteristic.asset_tag, characteristic.asset_id))
        kind = measurement_kind(characteristic)
        two_gauge = kind == TWO_GAUGE_MEASUREMENT_TYPE
        self.indicator_combo.set_display(self._asset_tag_display_for(
            characteristic.indicator_asset_tag, characteristic.indicator_asset_id, self.indicator_tag_options,
        ) if two_gauge else "")
        self.asset_tag_label.setText("Height Gauge:" if two_gauge else "Asset Tag:")
        self.indicator_label.setVisible(two_gauge)
        self.indicator_combo.setVisible(two_gauge)
        sign = "-" if characteristic.indicator_reversed else "+"
        self.input_a_label.setText("Height gauge (H):" if two_gauge else "Measurement A:")
        self.input_b_label.setText("Indicator (I):" if two_gauge else "Measurement B:")
        self.calculated_label.setText(f"Result (H {sign} I):" if two_gauge else "Calculated Difference:")
        self.set_progress(f"Characteristic {self.current_index + 1} of {len(self.characteristics)}")
        self.clear_inputs()
        self.set_result(*READY)
        self.asset_combo.setEnabled(kind != VISUAL_MEASUREMENT_TYPE)
        if kind == "direct":
            self.indirect_frame.hide()
            self.go_nogo_frame.hide()
            self.measurement_label.setText("Measurement:")
            self.measurement_entry.show()
            self.set_entry_state(self.measurement_entry, "normal")
            self.measurement_entry.setFocus()
        elif uses_two_readings(characteristic):
            self.go_nogo_frame.hide()
            self.measurement_label.setText("Two-gauge measurement:" if two_gauge else "Indirect measurement:")
            self.measurement_entry.setEnabled(False)
            self.measurement_entry.hide()
            self.indirect_frame.show()
            self.set_entry_state(self.input_a_entry, "normal")
            self.set_entry_state(self.input_b_entry, "normal")
            self.input_a_entry.setFocus()
        elif kind in ("gonogo", VISUAL_MEASUREMENT_TYPE):
            visual = kind == VISUAL_MEASUREMENT_TYPE
            self.measurement_label.setText("Visual check:" if visual else "Go/No-Go:")
            self.go_button.setText("Accept" if visual else "GO")
            self.no_go_button.setText("Reject" if visual else "NO-GO")
            self.measurement_entry.setEnabled(False)
            self.measurement_entry.hide()
            self.indirect_frame.hide()
            self.go_nogo_frame.show()
            self.go_button.setFocus()
        else:
            self.go_nogo_frame.hide()
            self.indirect_frame.hide()
            self.measurement_entry.show()
            self.measurement_label.setText("This measurement type is not implemented yet.")
            self.measurement_entry.setEnabled(False)
            self.state = "Paused"
            self.set_progress("Unsupported measurement type")
            QMessageBox.critical(
                self, "Inspection Type Error",
                f"Balloon {characteristic.balloon} has an unsupported measurement type: "
                f"{characteristic.measurement_type}",
            )
        self.capture.refresh()

    def focus_current_measurement(self) -> None:
        current = self._current()
        if current is None:
            return
        if uses_two_readings(current):
            self.input_a_entry.setFocus()
        elif measurement_kind(current) in ("gonogo", VISUAL_MEASUREMENT_TYPE):
            self.go_button.setFocus()
        else:
            self.measurement_entry.setFocus()

    def _is_current_type(self, *measurement_types: str) -> bool:
        current = self._current()
        return bool(
            self.active and self.state == "In Progress" and not self.advance_pending
            and not self._recovery_pending
            and current is not None and measurement_kind(current) in measurement_types
        )

    # -- evaluation ----------------------------------------------------------------------

    def evaluate_go(self) -> None:
        if not self._is_current_type("gonogo", VISUAL_MEASUREMENT_TYPE):
            return
        characteristic = self.characteristics[self.current_index]
        if not self.record_measurement(characteristic, 1.0, "PASS"):
            return
        if self.current_index + 1 < len(self.characteristics):
            self.play_chime("characteristic_pass")
        self.set_result(*PASS)
        self.current_index += 1
        self._schedule_characteristic_refresh()

    def evaluate_no_go(self) -> None:
        if not self._is_current_type("gonogo", VISUAL_MEASUREMENT_TYPE):
            return
        characteristic = self.characteristics[self.current_index]
        self.play_chime("failure")
        self._fail_current_part(characteristic, 0.0)

    def focus_indirect_b(self) -> bool:
        if self.state == "Complete":
            return self._handle_next_part_key()
        if self.capture.using_capture:
            return True
        if self.input_a_entry.text().strip():
            self.input_b_entry.setFocus()
        return True

    def _can_evaluate(self) -> bool:
        return bool(
            self.active and self.state == "In Progress" and not self.advance_pending
            and not self._recovery_pending
            and self.characteristics and self.current_index < len(self.characteristics)
        )

    def evaluate_indirect_measurement(self) -> bool:
        if self.state == "Complete":
            return self._handle_next_part_key()
        if self.capture.using_capture or not self._can_evaluate():
            return True
        characteristic = self.characteristics[self.current_index]
        try:
            input_a = float(self.input_a_entry.text().strip())
            input_b = float(self.input_b_entry.text().strip())
        except ValueError:
            self.set_result("ENTER BOTH NUMBERS", *WARNING)
            self.input_b_entry.setFocus()
            return True
        value, _calculation = paired_value(characteristic, input_a, input_b)
        self.calculated.setText(str(value))
        self.evaluate_value(characteristic, value, input_a=input_a, input_b=input_b)
        return True

    def evaluate_measurement(self) -> bool:
        if self.state == "Complete":
            return self._handle_next_part_key()
        if self.capture.using_capture or not self._can_evaluate():
            return True
        characteristic = self.characteristics[self.current_index]
        if measurement_kind(characteristic) != "direct":
            return True
        try:
            value = float(self.measurement_entry.text().strip())
        except ValueError:
            self.set_result("ENTER A NUMBER", *WARNING)
            self.measurement_entry.setFocus()
            return True
        self.evaluate_value(characteristic, value)
        return True

    def evaluate_value(self, characteristic: Characteristic, value: float, input_a: float | None = None,
                       input_b: float | None = None) -> None:
        calculation = paired_value(characteristic, input_a, input_b)[1] if input_a is not None else ""
        if is_value_within_tolerance(characteristic, value):
            if not self.record_measurement(characteristic, value, "PASS", input_a, input_b, calculation):
                return
            if self.current_index + 1 < len(self.characteristics):
                self.play_chime("characteristic_pass")
            self.set_result(*PASS)
            self.current_index += 1
            self._schedule_characteristic_refresh()
        else:
            self.play_chime("failure")
            self._fail_current_part(characteristic, value, input_a, input_b, calculation)

    def _fail_current_part(self, characteristic: Characteristic, value: float, input_a: float | None = None,
                           input_b: float | None = None, calculation: str = "") -> None:
        if self.decision_open:
            return
        self._pending_decision = {
            "value": value, "input_a": input_a, "input_b": input_b, "calculation": calculation,
        }
        self.decision_open = True
        self.state = "Decision"

        def skip() -> None:
            if not self.record_measurement(characteristic, None, "SKIP"):
                self.state = "In Progress"
                self.set_progress("Could not save the skipped characteristic. Correct the workbook issue and try again.")
                return
            self._close_decision_dialog()
            self.part_has_skipped_result = True
            self.state = "In Progress"
            self.current_index += 1
            self.set_result(*SKIP)
            self._schedule_characteristic_refresh()

        def fail() -> None:
            if self._recovery_pending:
                self.set_progress("Save recovered results before deciding this measurement.")
                return
            self._close_decision_dialog()
            self.state = "In Progress"
            self._record_failed_part(characteristic, value, input_a, input_b, calculation)

        dialog = DecisionDialog(self.window(), characteristic.balloon, skip, fail, self.request_remeasure)
        self.decision_dialog = dialog
        dialog.show()
        dialog.buttons["Remeasure (Ctrl+R)"].setFocus()

    def _close_decision_dialog(self) -> None:
        self.decision_open = False
        self._pending_decision = None
        if self.decision_dialog is not None:
            dialog, self.decision_dialog = self.decision_dialog, None
            dialog.dismiss()

    def _record_failed_part(self, characteristic: Characteristic, value: float, input_a: float | None = None,
                            input_b: float | None = None, calculation: str = "") -> None:
        records = [{
            "characteristic": characteristic, "value": value, "result": "FAIL",
            "input_a": input_a, "input_b": input_b, "calculation": calculation,
        }]
        records.extend(
            {"characteristic": remaining, "value": None, "result": "SKIP", "input_a": None, "input_b": None,
             "calculation": ""}
            for remaining in self.characteristics[self.current_index + 1:]
        )
        if not self._record_measurements(records, part_status="FAIL"):
            self.state = "Paused"
            self.set_progress("Could not save the failed part. Correct the workbook issue before continuing.")
            return
        self.set_result(*FAIL)
        self.part_id.setText(next_part_id(self.part_id.text().strip(), self.batch.batch_id if self.batch else ""))
        self.current_index = 0
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.state = "In Progress"
        self._schedule_characteristic_refresh()

    # -- parts ---------------------------------------------------------------------------

    def start_next_part(self) -> None:
        """Begin the same inspection sequence for the next part."""
        if self._recovery_pending:
            self.set_progress("Save recovered results before continuing.")
            return
        if self.state not in ("Ready", "Paused", "Complete"):
            return
        if self._recovered_completion_pending:
            status = "INCOMPLETE" if self.part_has_skipped_result else "PASS"
            if not self._complete_current_part(status):
                return
            self._recovered_completion_pending = False
        self._hold_recovered_timer = False
        self.next_part_timer.stop()
        self.advance_timer.stop()
        self.part_id.setText(next_part_id(self.part_id.text().strip(), self.batch.batch_id if self.batch else ""))
        self.current_index = 0
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.measurement_entry.clear()
        self.state = "In Progress"
        self.next_part_button.setEnabled(False)
        self.set_result(*READY)
        self.show_current_characteristic()

    def start_previous_part(self) -> None:
        """Move to the previous part before inspection begins or after completion."""
        if self._recovery_pending or self._recovered_completion_pending:
            self.set_progress("Finish the recovered current part before changing parts.")
            return
        if self.state not in ("Ready", "Paused", "Complete"):
            return
        self.next_part_timer.stop()
        self.advance_timer.stop()
        current = self.part_id.text().strip()
        previous = previous_part_id(current)
        if previous == current:
            return
        self.part_id.setText(previous)
        self.current_index = 0
        self.part_has_failed_result = False
        self.part_has_skipped_result = False
        self.measurement_entry.clear()
        self.state = "Ready"
        self.next_part_button.setEnabled(True)
        self._update_last_part_button()
        self.set_result(*READY)
        self.show_current_characteristic()

    # -- recording -----------------------------------------------------------------------

    def record_measurement(self, characteristic: Characteristic, value: float | None, result: str,
                           input_a: float | None = None, input_b: float | None = None,
                           calculation: str = "") -> bool:
        """Persist one result immediately when a job workbook is available."""
        return self._record_measurements([{
            "characteristic": characteristic, "value": value, "result": result,
            "input_a": input_a, "input_b": input_b, "calculation": calculation,
        }])

    def _ask_asset_change(self, text: str) -> bool:
        return QMessageBox.question(self, "Inspection Asset Changed", text, YES | NO, NO) == YES

    def _record_measurements(self, records: list[dict], part_status: str | None = None) -> bool:
        """Persist a set of measurements together to keep part outcomes consistent."""
        if self._recovery_pending:
            self.set_progress("Save recovered results before recording more measurements.")
            return False
        part_id = self.part_id.text().strip()
        if not part_id and self.batch:
            part_id = f"{self.batch.batch_id}-001"
            self.part_id.setText(part_id)
        if not part_id:
            QMessageBox.critical(self, "Measurement Save Error", "A Part ID is required before recording a measurement.")
            return False

        timestamp = datetime.now().isoformat(timespec="seconds")
        evidence = {}
        indicator_evidence = {}
        try:
            for item in records:
                characteristic = item["characteristic"]
                if item["result"] in {"PASS", "FAIL"} and measurement_kind(characteristic) != VISUAL_MEASUREMENT_TYPE:
                    evidence[characteristic.balloon] = asset_evidence(
                        characteristic.asset_tag, timestamp, characteristic.inspection_method,
                        asset_id=characteristic.asset_id,
                    )
                    if measurement_kind(characteristic) == TWO_GAUGE_MEASUREMENT_TYPE:
                        indicator_evidence[characteristic.balloon] = asset_evidence(
                            characteristic.indicator_asset_tag, timestamp, characteristic.indicator_method,
                            asset_id=characteristic.indicator_asset_id,
                        )
        except (RuntimeError, OSError, ValueError) as error:
            QMessageBox.critical(self, "Inspection Asset", str(error))
            return False
        pending_records = [
            {"balloon": item["characteristic"].balloon, "value": item["value"], "result": item["result"]}
            for item in records
        ]
        if self.job_path and self.batch:
            try:
                if not self._write_measurements(records, part_id, part_status, timestamp, evidence,
                                                indicator_evidence):
                    return False
            except WORKBOOK_ERRORS as error:
                QMessageBox.critical(
                    self, "Measurement Save Error", f"Could not save measurements for {part_id}:\n{error}",
                )
                return False
        self.measurement_records.extend(pending_records)
        return True

    def _write_measurements(self, records, part_id, part_status, timestamp, evidence, indicator_evidence) -> bool:
        batch = self.batch
        inspection = copy.deepcopy(self._job_workbook())
        part = next((existing for existing in inspection.parts if existing.part_id == part_id), None)
        if part is None:
            part = Part(
                part_id=part_id, batch_id=batch.batch_id, part_sequence=1, status=part_status or "In Progress",
                inspector=batch.inspector, started_at=timestamp,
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
                if measurement.batch_id == batch.batch_id and measurement.balloon == characteristic.balloon
                and measurement.result.upper() in {"PASS", "FAIL"} and measurement.gauge_equipment
            ), None)
            asset_changed = changed_from(previous.gauge_equipment, previous.asset_id, used) if used and previous else ""
            if asset_changed and not self._ask_asset_change(
                f"Characteristic {characteristic.balloon} was measured using {asset_changed}.\n"
                f"This measurement will use {tag} for part {part_id}.\n\n"
                "Continue and mark this record as an asset change? Earlier records will not change."
            ):
                return False
            indicator = indicator_evidence.get(characteristic.balloon)
            previous_indicator = next((
                measurement for measurement in reversed(inspection.measurements)
                if measurement.batch_id == batch.batch_id and measurement.balloon == characteristic.balloon
                and measurement.result.upper() in {"PASS", "FAIL"} and measurement.indicator_asset_tag
            ), None)
            indicator_changed = changed_from(
                previous_indicator.indicator_asset_tag, previous_indicator.indicator_asset_id, indicator,
            ) if indicator and previous_indicator else ""
            if indicator_changed and not self._ask_asset_change(
                f"The indicator for characteristic {characteristic.balloon} was {indicator_changed}.\n"
                f"This measurement will use {indicator.current_tag} for part {part_id}.\n\n"
                "Continue and mark this record as an asset change? Earlier records will not change."
            ):
                return False
            visual_result = measurement_kind(characteristic) == VISUAL_MEASUREMENT_TYPE and item["result"] in {
                "PASS", "FAIL",
            }
            inspection.measurements.append(Measurement(
                measurement_id=f"M-{next_measurement_number + offset:04d}",
                batch_id=batch.batch_id,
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
                inspector=batch.inspector,
                measured_at=timestamp,
                gauge_equipment=tag,
                equipment_name=used.name if used else ("Visual inspection" if visual_result else ""),
                calibration_event_id=used.event_id if used else "",
                calibration_certificate_number=used.certificate_number if used else "",
                calibration_certificate_path=used.certificate_path if used else "",
                previous_asset_tag=asset_changed,
                asset_id=used.asset_id if used else "",
                indicator_asset_tag=indicator.current_tag if indicator else "",
                indicator_asset_id=indicator.asset_id if indicator else "",
                indicator_equipment_name=indicator.name if indicator else "",
                indicator_calibration_event_id=indicator.event_id if indicator else "",
                indicator_calibration_certificate_number=indicator.certificate_number if indicator else "",
                indicator_calibration_certificate_path=indicator.certificate_path if indicator else "",
                indicator_previous_asset_tag=indicator_changed,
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
        changed = False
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
                changed = True
        if changed:
            self._notify_plan_changed()
        return True

    def _complete_current_part(self, part_status: str) -> bool:
        if not self.job_path or not self.batch:
            return True
        part_id = self.part_id.text().strip()
        if not part_id:
            return True
        timestamp = datetime.now().isoformat(timespec="seconds")
        try:
            inspection = copy.deepcopy(self._job_workbook())
            part = next((existing for existing in inspection.parts if existing.part_id == part_id), None)
            if part is None:
                inspection.parts.append(Part(
                    part_id=part_id, batch_id=self.batch.batch_id, part_sequence=1, status=part_status,
                    inspector=self.batch.inspector, started_at=timestamp, completed_at=timestamp,
                ))
            else:
                part.status = part_status
                part.completed_at = timestamp
            self._queue_workbook_save(inspection)
        except WORKBOOK_ERRORS as error:
            self.state = "Paused"
            self.set_progress("Could not mark the part complete. Correct the workbook issue before continuing.")
            QMessageBox.critical(self, "Part Save Error", f"Could not mark {part_id} {part_status}:\n{error}")
            return False
        return True
