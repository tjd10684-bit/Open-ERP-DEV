"""Temporary in-process inspection checks for the Qt Quality Builder."""

from __future__ import annotations

import copy
from pathlib import Path

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHeaderView, QScrollArea, QTreeWidgetItem, QVBoxLayout, QWidget

from inspection_front_end.modules.excel_storage import (
    ATTRIBUTE_MEASUREMENT_TYPES,
    Batch,
    InspectionPlan,
    attribute_result_text,
    input_labels,
    tolerance_limits,
)

from .quality_inspection import InspectionPanel
from .quality_results import format_number
from .result_colors import result_colors
from .widgets import hint, tree


IDLE_MESSAGE = "Load a job, or select an inspection plan for a temporary stock check."
RESULT_COLUMNS = (
    ("balloon", "Balloon", 70),
    ("type", "Type", 95),
    ("nominal", "Nominal", 85),
    ("max", "Max Tol", 85),
    ("min", "Min Tol", 85),
    ("inputs", "Inputs", 180),
    ("measurement", "Measurement", 130),
    ("midpoint", "Tol Midpoint", 115),
    ("deviation", "Δ Midpoint", 105),
    ("result", "Result", 100),
)


class TemporaryInspectionPanel(InspectionPanel):
    """Keep inspection mechanics while suppressing all workbook writes."""

    requires_asset_category = False
    session_key = "inspection_front_end.in_process"

    def __init__(self, results_changed) -> None:
        self.results_changed = results_changed
        super().__init__()

    def _resume_saved_progress(self) -> None:
        return

    def session_title(self) -> str:
        batch = self.batch.batch_id if self.batch else "no job"
        return f"In-process check - {batch} / {self.part_id.text().strip() or 'next part'}"

    def _persist_asset_tags(self, characteristics, *, wait_for_save: bool = False) -> bool:
        del characteristics, wait_for_save
        return True

    def _complete_current_part(self, part_status: str) -> bool:
        del part_status
        return True

    def _record_measurements(self, records: list[dict], part_status: str | None = None) -> bool:
        del part_status
        self.measurement_records.extend(
            {
                "balloon": item["characteristic"].balloon,
                "value": item["value"],
                "result": item["result"],
                "input_a": item["input_a"],
                "input_b": item["input_b"],
            }
            for item in records
        )
        self.results_changed(self.measurement_records)
        return True

    def start_next_part(self) -> None:
        previous = self.part_id.text()
        super().start_next_part()
        if self.part_id.text() != previous:
            self.measurement_records.clear()
            self.results_changed(self.measurement_records)


class InProcessPanel(QWidget):
    """Job or stock checks with current-part results that are never persisted."""

    def __init__(self, plan_provider) -> None:
        super().__init__()
        self.plan_provider = plan_provider
        self._job_loaded = False
        self._stock_plan: InspectionPlan | None = None
        self._restored_provider: InspectionPlan | None = None
        self._restored_stock = False
        self.current_part_results: dict[int, dict] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        self.mode = hint(IDLE_MESSAGE)
        self.mode.setAccessibleName("In Process mode")
        layout.addWidget(self.mode)

        self.inspection = TemporaryInspectionPanel(self._update_part_results)
        self.inspection_scroll = QScrollArea()
        self.inspection_scroll.setWidgetResizable(True)
        self.inspection_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.inspection_scroll.setMinimumHeight(300)
        self.inspection_scroll.setWidget(self.inspection)
        layout.addWidget(self.inspection_scroll, 3)

        self.results = tree(RESULT_COLUMNS)
        self.results.setAccessibleName("Current Part Results")
        self.results.setMinimumHeight(150)
        self.results.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.results.header().setStretchLastSection(True)
        layout.addWidget(self.results, 2)

    def set_job(
        self, plan: InspectionPlan, batch: Batch, job_path: str | None = None, *, local_path: Path | None = None,
        version: str | None = None,
    ) -> None:
        self._job_loaded = True
        self._stock_plan = None
        self._restored_stock = False
        self.current_part_results.clear()
        self.mode.setText("Job check - results are temporary and are not saved.")
        self.inspection.set_job(
            copy.deepcopy(plan), copy.deepcopy(batch), job_path, local_path=local_path, version=version,
        )
        self._render_results()

    def clear_job(self) -> None:
        self._job_loaded = False
        self._stock_plan = None
        self._restored_stock = False
        self.current_part_results.clear()
        self.mode.setText(IDLE_MESSAGE)
        self.inspection.clear_job()
        self._render_results()

    def start_inspection(self) -> None:
        if not self._job_loaded:
            plan = self.plan_provider()
            changed = plan != (self._restored_provider if self._restored_stock else self._stock_plan)
            if changed:
                if (self._restored_stock or self._stock_plan is not None) and not self.inspection.confirm_close():
                    return
                self._restored_stock = False
                self._sync_stock_check()
        self.inspection.start_inspection()
        self._render_results()

    def restored(self) -> None:
        if not self._job_loaded:
            self._restored_stock = True
            self._restored_provider = copy.deepcopy(self.plan_provider())
            self._stock_plan = copy.deepcopy(self.inspection.plan)
            self.mode.setText("Recovered stock check - results are temporary and are not saved to a job.")
        self._update_part_results(self.inspection.measurement_records)

    def _sync_stock_check(self) -> None:
        plan = self.plan_provider()
        if plan is None or not plan.part_number or not plan.characteristics:
            if self._stock_plan is not None:
                self._stock_plan = None
                self.current_part_results.clear()
                self.mode.setText(IDLE_MESSAGE)
                self.inspection.clear_job()
                self._render_results()
            return
        if plan == self._stock_plan:
            return
        self._stock_plan = copy.deepcopy(plan)
        self.current_part_results.clear()
        self.inspection.set_job(
            copy.deepcopy(plan),
            Batch(batch_id="STOCK", part_number=plan.part_number, revision=plan.revision),
        )
        self.inspection.source.setText("Stock check from the selected inspection plan - not saved")
        self.mode.setText("Stock check - results are temporary and are not saved.")
        self._render_results()

    def _update_part_results(self, records: list[dict]) -> None:
        self.current_part_results = {record["balloon"]: record for record in records}
        self._render_results()

    def _render_results(self) -> None:
        self.results.clear()
        plan = self.inspection.plan
        if plan is None or not plan.characteristics:
            self.results.addTopLevelItem(QTreeWidgetItem(["Load a job, or select an inspection plan with balloons."]))
            return

        for characteristic in sorted(plan.characteristics, key=lambda item: item.balloon):
            result = self.current_part_results.get(characteristic.balloon)
            status = result["result"].upper() if result else "PENDING"
            input_a = result.get("input_a") if result else None
            input_b = result.get("input_b") if result else None
            label_a, label_b = input_labels(characteristic.measurement_type)
            inputs = (
                f"{label_a}: {format_number(input_a)}  {label_b}: {format_number(input_b)}"
                if input_a is not None or input_b is not None else "-"
            )
            value = result.get("value") if result else None
            measurement = (
                attribute_result_text(characteristic.measurement_type, status)
                or format_number(value)
            )
            maximum, minimum = tolerance_limits(characteristic)
            attribute = characteristic.measurement_type in ATTRIBUTE_MEASUREMENT_TYPES
            midpoint = (
                format_number((maximum + minimum) / 2)
                if not attribute and maximum is not None and minimum is not None else "-"
            )
            deviation = (
                format_number(value - (maximum + minimum) / 2)
                if value is not None and not attribute and maximum is not None and minimum is not None else "-"
            )
            item = QTreeWidgetItem([
                str(characteristic.balloon),
                characteristic.measurement_type,
                format_number(characteristic.nominal),
                format_number(maximum),
                format_number(minimum),
                inputs,
                measurement,
                midpoint,
                deviation,
                status,
            ])
            background, foreground = result_colors(status)
            item.setBackground(9, QColor(background))
            item.setForeground(9, QColor(foreground))
            self.results.addTopLevelItem(item)
