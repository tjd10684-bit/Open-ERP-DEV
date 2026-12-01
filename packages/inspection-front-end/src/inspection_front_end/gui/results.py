"""Results summary for the active inspection job."""

from __future__ import annotations

import math
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.document_store import DocumentStoreError
from qms_common.generated_files import (
    complete_generated_files, confirm_generated_replacement, generated_destination,
)

from ..modules.excel_storage import (
    ExcelStorageError, attribute_result_text, input_labels, load_workbook_data, tolerance_limits,
)
from ..modules.report_generator import (
    default_report_path, default_summary_report_path, generate_report, generate_summary_report,
)
from ..modules.asset_report import default_asset_report_path, generate_asset_report


class ResultsFrame(ttk.Frame):
    """Display characteristic statistics from the active job workbook."""

    COLUMNS = (
        "balloon",
        "nominal",
        "max_limit",
        "min_limit",
        "average",
        "std_dev",
    )

    def __init__(self, parent):
        super().__init__(parent)
        self.job_path: Path | None = None
        self.part_ids = []
        self.current_part_index = 0
        self.source_var = tk.StringVar(value="No job workbook loaded")
        self.status_var = tk.StringVar(value="Load or create a job to view results.")
        self.part_var = tk.StringVar(value="Part Number: -")
        self._build_ui()

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=3)
        self.rowconfigure(3, weight=2)

        header = ttk.Frame(self)
        header.grid(row=0, column=0, sticky="ew", padx=10, pady=10)
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text="Source workbook:").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        ttk.Entry(
            header, textvariable=self.source_var, state="readonly"
        ).grid(row=0, column=1, sticky="ew")
        ttk.Button(header, text="Refresh", command=self.refresh).grid(
            row=0, column=2, padx=(8, 0)
        )
        ttk.Button(
            header,
            text="Generate Report",
            command=self.generate_report,
        ).grid(row=0, column=3, padx=(8, 0))
        ttk.Button(header, text="Asset List...", command=self.generate_asset_list).grid(
            row=1, column=3, padx=(8, 0), pady=(6, 0),
        )

        table_frame = ttk.LabelFrame(self, text="Characteristic Summary")
        table_frame.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 5))
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            table_frame, columns=self.COLUMNS, show="headings"
        )
        headings = {
            "balloon": "Balloon",
            "nominal": "Nominal",
            "max_limit": "Max Tol",
            "min_limit": "Min Tol",
            "average": "Average",
            "std_dev": "Std. Deviation",
        }
        for column in self.COLUMNS:
            self.tree.heading(column, text=headings[column])
        self.tree.column("balloon", width=90, anchor="center")
        for column in self.COLUMNS[1:]:
            self.tree.column(column, width=130, anchor="center")
        self.tree.grid(row=0, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(
            table_frame, orient="vertical", command=self.tree.yview
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)

        detail_header = ttk.Frame(self)
        detail_header.grid(
            row=2, column=0, sticky="ew", padx=10, pady=(5, 0)
        )
        detail_header.columnconfigure(0, weight=1)
        ttk.Label(
            detail_header, textvariable=self.part_var, font=("TkDefaultFont", 11, "bold")
        ).grid(row=0, column=0, sticky="w")
        self.previous_part_button = ttk.Button(
            detail_header, text="Last Part", command=self.show_previous_part
        )
        self.previous_part_button.grid(row=0, column=1, padx=(8, 4))
        self.next_part_button = ttk.Button(
            detail_header, text="Next Part", command=self.show_next_part
        )
        self.next_part_button.grid(row=0, column=2)

        detail_frame = ttk.LabelFrame(self, text="Recorded Measurements")
        detail_frame.grid(
            row=3, column=0, sticky="nsew", padx=10, pady=(3, 5)
        )
        detail_frame.columnconfigure(0, weight=1)
        detail_frame.rowconfigure(0, weight=1)
        detail_background = ttk.Style().lookup("TFrame", "background")
        self.detail_canvas = tk.Canvas(
            detail_frame,
            highlightthickness=0,
            background=detail_background or self.cget("background"),
        )
        self.detail_canvas.grid(row=0, column=0, sticky="nsew")
        self.detail_content = ttk.Frame(self.detail_canvas)
        self.detail_window = self.detail_canvas.create_window(
            (0, 0), window=self.detail_content, anchor="nw"
        )
        self.detail_content.bind(
            "<Configure>",
            lambda _event: self.detail_canvas.configure(
                scrollregion=self.detail_canvas.bbox("all")
            ),
        )
        self.detail_canvas.bind(
            "<Configure>",
            lambda event: self.detail_canvas.itemconfigure(
                self.detail_window, width=event.width
            ),
        )
        detail_scrollbar = ttk.Scrollbar(
            detail_frame,
            orient="vertical",
            command=self.detail_canvas.yview,
        )
        detail_scrollbar.grid(row=0, column=1, sticky="ns")
        self.detail_canvas.configure(yscrollcommand=detail_scrollbar.set)

        ttk.Label(self, textvariable=self.status_var).grid(
            row=4, column=0, sticky="w", padx=10, pady=8
        )

    def set_job(self, job_path):
        self.job_path = Path(job_path) if job_path else None
        self.source_var.set(
            str(self.job_path) if self.job_path else "No job workbook loaded"
        )
        self.refresh()

    def generate_report(self):
        if not self.job_path:
            messagebox.showwarning(
                "Generate Report",
                "Load or create a job before generating a report.",
            )
            return
        try:
            inspection = load_workbook_data(self.job_path)
            destination = default_report_path(self.job_path, inspection)
            summary_destination = default_summary_report_path(self.job_path, inspection)
            result = self._report_destination("Generate Inspection Reports", destination)
            if result is None:
                return
            destination, managed = result
            summary_destination = destination.parent / summary_destination.name
            if destination.resolve() == summary_destination.resolve():
                raise ValueError("The Full and Summary inspection reports need different filenames.")
            if not confirm_generated_replacement(
                self, "Replace Inspection Report", [destination, summary_destination],
            ):
                return
            warnings: list[str] = []
            report_path = generate_report(self.job_path, destination, warnings=warnings)
            summary_path = generate_summary_report(self.job_path, summary_destination)
        except (ExcelStorageError, DocumentStoreError, OSError, ValueError) as error:
            messagebox.showerror("Generate Report Error", str(error))
            return
        if warnings:
            messagebox.showwarning(
                "Report Generated",
                "The full report notes these calibration certificate gaps:\n\n"
                + "\n".join(warnings),
                parent=self,
            )
        complete_generated_files(
            self, "Inspection Reports Generated", [report_path, summary_path],
            downloads_subfolder="Open ERP - Inspection Reports",
            erp_message=("ERP copies saved beside the inspection job workbook." if managed else
                         f"Saved at the chosen location (not ERP copies):\n{destination.parent}"),
            details="Full and Summary reports. Regenerate after changing inspection results."
            + ("\nCalibration certificate gaps are noted in the Full report." if warnings else ""),
        )

    def _report_destination(self, title: str, destination: Path) -> tuple[Path, bool] | None:
        def folder(root: Path) -> Path:
            target = destination.parent.resolve()
            if not target.is_relative_to(root.resolve()):
                raise DocumentStoreError(
                    "The inspection workbook is outside the ERP document folder. "
                    "Choose another location or load the managed inspection job."
                )
            return target

        return generated_destination(
            self, title, folder, destination.name, extension=".pdf", filetypes=[("PDF Document", "*.pdf")],
        )

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        self._clear_detail_form()
        self.part_ids = []
        self.current_part_index = 0
        self.part_var.set("Part Number: -")
        self.previous_part_button.configure(state="disabled")
        self.next_part_button.configure(state="disabled")
        if not self.job_path:
            self.status_var.set("Load or create a job to view results.")
            return

        try:
            workbook = load_workbook_data(self.job_path)
        except (ExcelStorageError, OSError) as error:
            self.status_var.set("Unable to load results.")
            messagebox.showerror("Results Error", str(error))
            return

        measurements_by_balloon = {}
        for measurement in workbook.measurements:
            value = measurement.final_measurement
            if value is not None:
                measurements_by_balloon.setdefault(
                    measurement.balloon, []
                ).append(float(value))

        for characteristic in sorted(
            workbook.plan.characteristics,
            key=lambda item: item.balloon,
        ):
            values = measurements_by_balloon.get(characteristic.balloon, [])
            average = (
                sum(values) / len(values)
                if values
                else None
            )
            standard_deviation = self._standard_deviation(values)
            maximum, minimum = tolerance_limits(characteristic)
            self.tree.insert(
                "",
                "end",
                values=(
                    characteristic.balloon,
                    self._format_number(characteristic.nominal),
                    self._format_number(maximum),
                    self._format_number(minimum),
                    self._format_number(average),
                    self._format_number(standard_deviation),
                ),
            )

        self.part_ids = sorted({
            part.part_id for part in workbook.parts
        } | {
            measurement.part_id for measurement in workbook.measurements
        })
        self._measurements = workbook.measurements
        self._plan_characteristics = workbook.plan.characteristics
        if self.part_ids:
            self._show_part()

        self.status_var.set(
            f"{len(workbook.plan.characteristics)} characteristics; "
            f"{len(workbook.measurements)} measurements recorded."
        )

    def generate_asset_list(self):
        if not self.job_path:
            messagebox.showwarning("Asset List", "Load a job before generating its asset list.", parent=self)
            return
        try:
            inspection = load_workbook_data(self.job_path)
            destination = default_asset_report_path(self.job_path, inspection)
            result = self._report_destination("Generate Asset List", destination)
            if result is None:
                return
            destination, managed = result
            if not confirm_generated_replacement(self, "Replace Asset List", [destination]):
                return
            report = generate_asset_report(self.job_path, destination)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Asset List", str(error), parent=self)
            return
        complete_generated_files(
            self, "Asset List Generated", [report], downloads_subfolder="Open ERP - Inspection Reports",
            erp_message=("ERP copy saved beside the inspection job workbook." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{report}"),
        )

    def show_previous_part(self):
        if self.current_part_index > 0:
            self.current_part_index -= 1
            self._show_part()

    def show_next_part(self):
        if self.current_part_index < len(self.part_ids) - 1:
            self.current_part_index += 1
            self._show_part()

    def _show_part(self):
        self._clear_detail_form()
        if not self.part_ids:
            self.part_var.set("Part Number: -")
            return

        part_id = self.part_ids[self.current_part_index]
        self.part_var.set(
            f"Part Number: {part_id} "
            f"({self.current_part_index + 1} of {len(self.part_ids)})"
        )
        self.previous_part_button.configure(
            state="normal" if self.current_part_index > 0 else "disabled"
        )
        self.next_part_button.configure(
            state=(
                "normal"
                if self.current_part_index < len(self.part_ids) - 1
                else "disabled"
            )
        )

        measurements = {
            measurement.balloon: measurement
            for measurement in self._measurements
            if measurement.part_id == part_id
        }
        headings = (
            "Balloon",
            "Type",
            "Nominal",
            "Max Tol",
            "Min Tol",
            "Inputs",
            "Measurement",
            "Result",
        )
        for column, heading in enumerate(headings):
            ttk.Label(
                self.detail_content,
                text=heading,
                font=("TkDefaultFont", 10, "bold"),
            ).grid(row=0, column=column, sticky="w", padx=8, pady=(6, 4))

        for index, characteristic in enumerate(
            sorted(self._plan_characteristics, key=lambda item: item.balloon),
            start=1,
        ):
            row = index * 2 - 1
            measurement = measurements.get(characteristic.balloon)
            if measurement is None:
                measurement_type = characteristic.measurement_type
                inputs = "-"
                recorded = "-"
                result = "PENDING"
            else:
                measurement_type = measurement.measurement_type
                if (
                    measurement.input_a is not None
                    or measurement.input_b is not None
                ):
                    label_a, label_b = input_labels(measurement.measurement_type)
                    inputs = (
                        f"{label_a}: {self._format_number(measurement.input_a)}  "
                        f"{label_b}: {self._format_number(measurement.input_b)}"
                    )
                else:
                    inputs = "-"
                recorded = attribute_result_text(
                    measurement.measurement_type, measurement.result
                ) or self._format_number(measurement.final_measurement)
                result = measurement.result.upper() or "PENDING"

            ttk.Label(
                self.detail_content,
                text=str(characteristic.balloon),
            ).grid(row=row, column=0, sticky="w", padx=8, pady=3)
            ttk.Label(
                self.detail_content,
                text=measurement_type,
            ).grid(row=row, column=1, sticky="w", padx=8, pady=3)
            ttk.Label(
                self.detail_content,
                text=self._format_number(characteristic.nominal),
            ).grid(row=row, column=2, sticky="w", padx=8, pady=3)
            maximum, minimum = tolerance_limits(characteristic)
            ttk.Label(
                self.detail_content,
                text=self._format_number(maximum),
            ).grid(row=row, column=3, sticky="w", padx=8, pady=3)
            ttk.Label(
                self.detail_content,
                text=self._format_number(minimum),
            ).grid(row=row, column=4, sticky="w", padx=8, pady=3)
            ttk.Label(
                self.detail_content,
                text=inputs,
            ).grid(row=row, column=5, sticky="w", padx=8, pady=3)
            ttk.Label(
                self.detail_content,
                text=recorded,
            ).grid(row=row, column=6, sticky="w", padx=8, pady=3)
            self._add_result_label(row, result, column=7)
            asset = measurement.gauge_equipment if measurement else ""
            if measurement and measurement.previous_asset_tag:
                asset += f" (CHANGED from {measurement.previous_asset_tag})"
            if measurement and measurement.indicator_asset_tag:
                asset += f"   Indicator: {measurement.indicator_asset_tag}"
                if measurement.indicator_previous_asset_tag:
                    asset += f" (CHANGED from {measurement.indicator_previous_asset_tag})"
            ttk.Label(self.detail_content, text=f"Asset: {asset or '-'}", wraplength=600).grid(
                row=row + 1, column=0, columnspan=8, sticky="w", padx=8, pady=(0, 5),
            )

    def _clear_detail_form(self):
        for child in self.detail_content.winfo_children():
            child.destroy()

    def _add_result_label(self, row, result, column=4):
        colors = {
            "PASS": ("#39b54a", "white"),
            "FAIL": ("#d93636", "white"),
            "SKIP": ("#f6d365", "black"),
            "PENDING": ("#d9d9d9", "black"),
        }
        background, foreground = colors.get(result, ("#d9d9d9", "black"))
        tk.Label(
            self.detail_content,
            text=result,
            width=12,
            height=1,
            font=("TkDefaultFont", 10, "bold"),
            bg=background,
            fg=foreground,
        ).grid(row=row, column=column, sticky="w", padx=8, pady=2)

    @staticmethod
    def _standard_deviation(values):
        if len(values) < 2:
            return 0.0 if values else None
        average = sum(values) / len(values)
        return math.sqrt(
            sum((value - average) ** 2 for value in values)
            / (len(values) - 1)
        )

    @staticmethod
    def _format_number(value):
        return "" if value is None else f"{value:.6f}".rstrip("0").rstrip(".")
