"""In-process inspection with transient, current-part results."""

from __future__ import annotations

import copy
import tkinter as tk
from tkinter import ttk

from ..modules.excel_storage import (
    ATTRIBUTE_MEASUREMENT_TYPES, Batch, attribute_result_text, input_labels, tolerance_limits,
)
from .inspection import InspectionFrame

_IDLE_MESSAGE = "Load a job, or select an inspection plan for a temporary stock check."


class InProcessFrame(ttk.Frame):
    """Combine inspection entry with a non-persistent current-part results form."""

    def __init__(self, parent, plan_provider=None):
        super().__init__(parent)
        self.plan_provider = plan_provider
        self._job_loaded = False
        self._stock_plan = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=3)
        self.rowconfigure(2, weight=2)

        self.mode_var = tk.StringVar(self, value=_IDLE_MESSAGE)
        ttk.Label(self, textvariable=self.mode_var).grid(
            row=0, column=0, sticky="w", padx=10, pady=(5, 0)
        )

        self.inspection_area = ttk.LabelFrame(self, text="In Process Inspection")
        self.inspection_area.grid(row=1, column=0, sticky="nsew", padx=8, pady=5)
        self.inspection_area.columnconfigure(0, weight=1)
        self.inspection_area.rowconfigure(0, weight=1)

        self.results_area = ttk.LabelFrame(self, text="Current Part Results")
        self.results_area.grid(row=2, column=0, sticky="nsew", padx=8, pady=5)
        self.results_area.columnconfigure(0, weight=1)
        self.results_area.rowconfigure(0, weight=1)

        self.current_part_results = {}
        self.inspection = _InProcessInspectionFrame(
            self.inspection_area,
            results_callback=self._update_part_results,
        )
        self.inspection.grid(row=0, column=0, sticky="nsew")

        self._build_results_form()

    def _build_results_form(self):
        canvas = tk.Canvas(
            self.results_area,
            highlightthickness=0,
            background=ttk.Style().lookup("TFrame", "background") or "white",
        )
        canvas.grid(row=0, column=0, sticky="nsew")
        self.results_content = ttk.Frame(canvas)
        self.results_window = canvas.create_window(
            (0, 0),
            window=self.results_content,
            anchor="nw",
        )
        self.results_content.bind(
            "<Configure>",
            lambda _event: canvas.configure(
                scrollregion=canvas.bbox("all")
            ),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(
                self.results_window,
                width=event.width,
            ),
        )
        scrollbar = ttk.Scrollbar(
            self.results_area,
            orient="vertical",
            command=canvas.yview,
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)
        self.results_canvas = canvas

    def set_job(self, plan, batch, job_path=None):
        self._job_loaded = True
        self._stock_plan = None
        self.mode_var.set("Job check - results are temporary and are not saved.")
        self.current_part_results.clear()
        # A private copy: asset tags picked here must not leak into the real inspection's plan.
        self.inspection.set_job(copy.deepcopy(plan), copy.deepcopy(batch), job_path)
        self._render_part_results()

    def clear_job(self):
        self._job_loaded = False
        self._clear_inspection()

    def _clear_inspection(self):
        self._stock_plan = None
        self.mode_var.set(_IDLE_MESSAGE)
        self.current_part_results.clear()
        self.inspection.clear_job()
        self._render_part_results()

    def activate_job(self):
        if not self._job_loaded:
            self._sync_stock_check()
        self.inspection.activate_job()

    def start_inspection(self):
        if not self._job_loaded:
            self._sync_stock_check()
        self.inspection.start_inspection()
        self._render_part_results()

    def _sync_stock_check(self):
        current_batch = self.inspection.batch
        if current_batch is not None and current_batch.batch_id != "STOCK":
            self._job_loaded = True
            self.mode_var.set("Job check - results are temporary and are not saved.")
            return
        if current_batch is not None and self._stock_plan is None:
            self._stock_plan = self.inspection.plan
            self.mode_var.set("Stock check - results are temporary and are not saved.")
        plan = self.plan_provider() if self.plan_provider else None
        if plan is None or not plan.part_number or not plan.characteristics:
            if self._stock_plan is not None:
                self._clear_inspection()
            return
        if plan == self._stock_plan:
            return
        self._stock_plan = copy.deepcopy(plan)
        self.current_part_results.clear()
        self.inspection.set_job(
            copy.deepcopy(plan),
            Batch(batch_id="STOCK", part_number=plan.part_number, revision=plan.revision),
        )
        self.inspection.source_var.set("Stock check from the selected inspection plan - not saved")
        self.mode_var.set("Stock check - results are temporary and are not saved.")

    def _update_part_results(self, records):
        self.current_part_results = {
            record["balloon"]: record
            for record in records
        }
        self._render_part_results()

    def _render_part_results(self):
        for child in self.results_content.winfo_children():
            child.destroy()

        characteristics = sorted(
            self.inspection.characteristics,
            key=lambda item: item.balloon,
        )
        if not characteristics:
            ttk.Label(
                self.results_content,
                text="Load a job, or select an inspection plan with balloons for a stock check.",
            ).grid(row=0, column=0, sticky="w", padx=8, pady=8)
            return

        headings = (
            "Balloon",
            "Type",
            "Nominal",
            "Max Tol",
            "Min Tol",
            "Inputs",
            "Measurement",
            "Tol Midpoint",
            "Δ Midpoint",
            "Result",
        )
        for column, heading in enumerate(headings):
            ttk.Label(
                self.results_content,
                text=heading,
                font=("TkDefaultFont", 9, "bold"),
            ).grid(row=0, column=column, sticky="w", padx=5, pady=(5, 3))

        for row, characteristic in enumerate(characteristics, start=1):
            result = self.current_part_results.get(characteristic.balloon)
            status = "PENDING"
            deviation = "-"
            if result is None:
                inputs = "-"
                measurement = "-"
            else:
                input_a = result.get("input_a")
                input_b = result.get("input_b")
                label_a, label_b = input_labels(characteristic.measurement_type)
                inputs = (
                    f"{label_a}: {self._format_value(input_a)}  "
                    f"{label_b}: {self._format_value(input_b)}"
                    if input_a is not None or input_b is not None
                    else "-"
                )
                measurement = attribute_result_text(
                    characteristic.measurement_type, result["result"]
                ) or self._format_value(result.get("value"))
                status = result["result"].upper()
                if (
                    result.get("value") is not None
                    and characteristic.measurement_type not in ATTRIBUTE_MEASUREMENT_TYPES
                ):
                    deviation = self._format_value(
                        result["value"] - self._tolerance_midpoint(characteristic)
                    )

            midpoint = (
                self._format_value(self._tolerance_midpoint(characteristic))
                if characteristic.measurement_type not in ATTRIBUTE_MEASUREMENT_TYPES
                else "-"
            )
            maximum, minimum = tolerance_limits(characteristic)
            values = (
                str(characteristic.balloon),
                characteristic.measurement_type,
                self._format_value(characteristic.nominal),
                self._format_value(maximum),
                self._format_value(minimum),
                inputs,
                measurement,
                midpoint,
                deviation,
            )
            for column, value in enumerate(values):
                ttk.Label(
                    self.results_content,
                    text=value,
                ).grid(row=row, column=column, sticky="w", padx=5, pady=2)
            self._add_result_label(row, status)

    def _add_result_label(self, row, result):
        colors = {
            "PASS": ("#39b54a", "white"),
            "FAIL": ("#d93636", "white"),
            "SKIP": ("#f6d365", "black"),
            "PENDING": ("#d9d9d9", "black"),
        }
        background, foreground = colors.get(
            result,
            colors["PENDING"],
        )
        tk.Label(
            self.results_content,
            text=result,
            width=12,
            height=1,
            font=("TkDefaultFont", 9, "bold"),
            bg=background,
            fg=foreground,
        ).grid(row=row, column=9, sticky="w", padx=5, pady=2)

    @staticmethod
    def _format_value(value):
        if value is None:
            return "-"
        if isinstance(value, float):
            return f"{value:.6f}".rstrip("0").rstrip(".")
        return str(value)

    @staticmethod
    def _tolerance_midpoint(characteristic):
        maximum = characteristic.nominal + characteristic.plus_tolerance
        minimum = characteristic.nominal - characteristic.minus_tolerance
        return (maximum + minimum) / 2


class _InProcessInspectionFrame(InspectionFrame):
    """Use the standard inspection controls without writing measurements."""

    session_key = "inspection_front_end.in_process"
    requires_asset_category = False

    def __init__(self, parent, results_callback):
        self.results_callback = results_callback
        super().__init__(parent)

    def session_save(self) -> None:
        self.capture_controls.invalidate("Session save cancelled the capture; request a new reading.")

    def activate_job(self):
        super().activate_job()
        self.results_callback(self.measurement_records)

    def _resume_saved_progress(self):
        # Temporary checks must not inherit the final inspection's progress or results.
        return

    def _persist_asset_tags(self, characteristics, *, wait_for_save=False):
        # Equipment belongs to this temporary plan copy, never the job workbook or plan editor.
        return True

    def _complete_current_part(self, part_status):
        # The job workbook is only read here; a temporary check must never mark real parts.
        del part_status
        return True
    def _record_measurements(self, records, part_status=None):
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
        self.results_callback(self.measurement_records)
        return True

    def _record_failed_part(
        self,
        characteristic,
        value,
        input_a=None,
        input_b=None,
        calculation="",
    ):
        if not self.record_measurement(
            characteristic,
            value,
            "FAIL",
            input_a,
            input_b,
            calculation,
        ):
            self.state = "Paused"
            self.progress_var.set(
                "Could not record the failed measurement. "
                "Correct the issue before continuing."
            )
            return

        self.part_has_failed_result = True
        self.result_label.configure(text="FAIL", bg="#d93636", fg="white")
        self.current_index += 1
        self.state = "In Progress"
        self._schedule_characteristic_refresh()

    def start_next_part(self):
        previous_part_id = self.part_id_var.get()
        super().start_next_part()
        if self.part_id_var.get() != previous_part_id:
            self.measurement_records.clear()
            self.results_callback(self.measurement_records)
