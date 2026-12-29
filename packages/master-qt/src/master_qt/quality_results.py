"""Results tab for Quality Builder: statistics, per-part measurements and the generated reports."""

from __future__ import annotations

from collections.abc import Callable
import math
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSplitter, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, GeneratedFile, InspectionJob
from inspection_front_end.modules.excel_storage import attribute_result_text, input_labels, tolerance_limits
from qms_common.inspection_documents import default_asset_report_path, default_report_path, default_summary_report_path

from . import job_store
from .flow_layout import flow_row
from .generated_files import Delivered, generate_documents, show_generated
from .requests import RequestOwner
from .result_colors import result_colors
from .widgets import bold, tree

SUMMARY_COLUMNS = (
    ("balloon", "Balloon", 90), ("nominal", "Nominal", 130), ("max_limit", "Max Tol", 130),
    ("min_limit", "Min Tol", 130), ("average", "Average", 130), ("std_dev", "Std. Deviation", 130),
)
DETAIL_COLUMNS = (
    ("balloon", "Balloon", 70), ("type", "Type", 110), ("nominal", "Nominal", 90), ("max_limit", "Max Tol", 90),
    ("min_limit", "Min Tol", 90), ("inputs", "Inputs", 170), ("measurement", "Measurement", 110),
    ("result", "Result", 90), ("asset", "Asset", 320),
)
DOWNLOADS = "Open ERP - Inspection Reports"
NO_JOB = "No job workbook loaded"


def format_number(value) -> str:
    return "" if value is None else f"{value:.6f}".rstrip("0").rstrip(".")


def standard_deviation(values: list[float]) -> float | None:
    if len(values) < 2:
        return 0.0 if values else None
    average = sum(values) / len(values)
    return math.sqrt(sum((value - average) ** 2 for value in values) / (len(values) - 1))


def asset_text(measurement) -> str:
    asset = measurement.gauge_equipment if measurement else ""
    if measurement and measurement.previous_asset_tag:
        asset += f" (CHANGED from {measurement.previous_asset_tag})"
    if measurement and measurement.indicator_asset_tag:
        asset += f"   Indicator: {measurement.indicator_asset_tag}"
        if measurement.indicator_previous_asset_tag:
            asset += f" (CHANGED from {measurement.indicator_previous_asset_tag})"
    return asset or "-"


def _centred_tree(columns) -> QTreeWidget:
    view = tree(columns)
    view.setSortingEnabled(False)
    view.setMinimumHeight(90)
    for index in range(len(columns)):
        view.headerItem().setTextAlignment(index, Qt.AlignmentFlag.AlignCenter)
    return view


class ResultsPanel(RequestOwner, QWidget):
    """Display characteristic statistics from the active job workbook."""

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.job_path: str | None = None  # the job's path in the document folder, which names it on the server
        self._job: InspectionJob | None = None
        self.part_ids: list[str] = []
        self.current_part_index = 0
        self._measurements = []
        self._characteristics = []
        # The Inspection tab writes the workbook in the background; the page sets this to wait for it.
        self.before_read: Callable[[], bool] | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.addWidget(QLabel("Source workbook:"))
        self.source = QLineEdit(NO_JOB)
        self.source.setReadOnly(True)
        self.source.setAccessibleName("Source workbook")
        header.addWidget(self.source, 1)
        layout.addLayout(header)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.report_button = QPushButton("Generate Report")
        self.report_button.clicked.connect(self.generate_report)
        self.asset_button = QPushButton("Asset List...")
        self.asset_button.clicked.connect(self.generate_asset_list)
        layout.addWidget(flow_row(self.refresh_button, self.report_button, self.asset_button))

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        summary_box = QGroupBox("Characteristic Summary")
        summary_layout = QVBoxLayout(summary_box)
        self.summary = _centred_tree(SUMMARY_COLUMNS)
        self.summary.setAccessibleName("Characteristic Summary")
        summary_layout.addWidget(self.summary)
        splitter.addWidget(summary_box)

        detail_box = QWidget()
        detail_layout = QVBoxLayout(detail_box)
        detail_layout.setContentsMargins(0, 4, 0, 0)
        part_row = QHBoxLayout()
        self.part_label = bold(QLabel("Part Number: -"), 11)
        self.part_label.setAccessibleName("Part Number")
        part_row.addWidget(self.part_label, 1)
        self.previous_part_button = QPushButton("Last Part")
        self.previous_part_button.clicked.connect(self.show_previous_part)
        self.next_part_button = QPushButton("Next Part")
        self.next_part_button.clicked.connect(self.show_next_part)
        part_row.addWidget(self.previous_part_button)
        part_row.addWidget(self.next_part_button)
        detail_layout.addLayout(part_row)
        recorded = QGroupBox("Recorded Measurements")
        recorded_layout = QVBoxLayout(recorded)
        self.detail = _centred_tree(DETAIL_COLUMNS)
        self.detail.setAccessibleName("Recorded Measurements")
        recorded_layout.addWidget(self.detail)
        detail_layout.addWidget(recorded, 1)
        splitter.addWidget(detail_box)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        self.status = QLabel("Load or create a job to view results.")
        self.status.setAccessibleName("Results status")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self._set_part_buttons()

    def set_job(self, job: InspectionJob | None) -> None:
        self.job_path = job.path if job is not None else None
        self.source.setText(self.job_path or NO_JOB)
        self._clear_results()
        if job is not None:
            self._show_results(job)

    def _saved(self) -> bool:
        if self.before_read is not None and not self.before_read():
            self._clear_results()
            self.status.setText("Save the inspection results, then refresh before generating reports.")
            return False
        return True

    # -- display -------------------------------------------------------------------------

    def _clear_results(self) -> None:
        self._job = None
        self.summary.clear()
        self.detail.clear()
        self.part_ids = []
        self.current_part_index = 0
        self._measurements = []
        self._characteristics = []
        self.part_label.setText("Part Number: -")
        self._set_part_buttons()
        self.status.setText("Load or create a job to view results.")

    def refresh(self) -> None:
        self._clear_results()
        if not self.job_path or self.client is None or not self._saved():
            return
        try:
            job = job_store.read(self.client, self.job_path)
        except (OSError, RuntimeError, ValueError) as error:
            self.status.setText("Unable to load results.")
            QMessageBox.critical(self, "Results Error", str(error))
            return
        self._show_results(job)

    def _show_results(self, job: InspectionJob) -> None:
        self._job = job
        workbook = job.workbook
        by_balloon: dict[int, list[float]] = {}
        for measurement in workbook.measurements:
            if measurement.final_measurement is not None:
                by_balloon.setdefault(measurement.balloon, []).append(float(measurement.final_measurement))
        characteristics = sorted(workbook.plan.characteristics, key=lambda item: item.balloon)
        for characteristic in characteristics:
            values = by_balloon.get(characteristic.balloon, [])
            maximum, minimum = tolerance_limits(characteristic)
            self._add_row(self.summary, (
                str(characteristic.balloon), format_number(characteristic.nominal), format_number(maximum),
                format_number(minimum), format_number(sum(values) / len(values) if values else None),
                format_number(standard_deviation(values)),
            ))
        self.part_ids = sorted(
            {part.part_id for part in workbook.parts} | {measurement.part_id for measurement in workbook.measurements}
        )
        self._measurements = workbook.measurements
        self._characteristics = characteristics
        if self.part_ids:
            self._show_part()
        self.status.setText(
            f"{len(workbook.plan.characteristics)} characteristics; "
            f"{len(workbook.measurements)} measurements recorded."
        )

    @staticmethod
    def _add_row(view: QTreeWidget, values) -> QTreeWidgetItem:
        item = QTreeWidgetItem(view, list(values))
        for column in range(len(values)):
            item.setTextAlignment(column, Qt.AlignmentFlag.AlignCenter)
        return item

    def show_previous_part(self) -> None:
        if self.current_part_index > 0:
            self.current_part_index -= 1
            self._show_part()

    def show_next_part(self) -> None:
        if self.current_part_index < len(self.part_ids) - 1:
            self.current_part_index += 1
            self._show_part()

    def _set_part_buttons(self) -> None:
        self.previous_part_button.setEnabled(self.current_part_index > 0)
        self.next_part_button.setEnabled(self.current_part_index < len(self.part_ids) - 1)

    def _show_part(self) -> None:
        self.detail.clear()
        self._set_part_buttons()
        if not self.part_ids:
            self.part_label.setText("Part Number: -")
            return
        part_id = self.part_ids[self.current_part_index]
        self.part_label.setText(f"Part Number: {part_id} ({self.current_part_index + 1} of {len(self.part_ids)})")
        measurements = {item.balloon: item for item in self._measurements if item.part_id == part_id}
        bold_font = QFont(self.detail.font())
        bold_font.setBold(True)
        for characteristic in self._characteristics:
            measurement = measurements.get(characteristic.balloon)
            if measurement is None:
                kind, inputs, recorded, result = characteristic.measurement_type, "-", "-", "PENDING"
            else:
                kind = measurement.measurement_type
                inputs = "-"
                if measurement.input_a is not None or measurement.input_b is not None:
                    label_a, label_b = input_labels(measurement.measurement_type)
                    inputs = (f"{label_a}: {format_number(measurement.input_a)}  "
                              f"{label_b}: {format_number(measurement.input_b)}")
                recorded = (attribute_result_text(measurement.measurement_type, measurement.result)
                            or format_number(measurement.final_measurement))
                result = measurement.result.upper() or "PENDING"
            maximum, minimum = tolerance_limits(characteristic)
            item = self._add_row(self.detail, (
                str(characteristic.balloon), kind, format_number(characteristic.nominal), format_number(maximum),
                format_number(minimum), inputs, recorded, result, asset_text(measurement),
            ))
            column = 7
            background, foreground = result_colors(result)
            item.setBackground(column, QBrush(QColor(background)))
            item.setForeground(column, QBrush(QColor(foreground)))
            item.setFont(column, bold_font)
            item.setTextAlignment(8, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            item.setToolTip(8, item.text(8))

    # -- reports -------------------------------------------------------------------------

    def _set_busy(self, busy: bool, status: str) -> None:
        for button in (self.refresh_button, self.report_button, self.asset_button):
            button.setEnabled(not busy)
        self.status.setText(status)

    def generate_report(self) -> None:
        self._generate(asset_list_only=False)

    def generate_asset_list(self) -> None:
        self._generate(asset_list_only=True)

    def _generate(self, *, asset_list_only: bool) -> None:
        if self.busy:
            return
        title = "Asset List" if asset_list_only else "Generate Report"
        job, client = self._job, self.client
        if job is None or client is None:
            message = "Refresh Results first." if self.job_path else "Load or create a job before generating reports."
            QMessageBox.warning(self, title, message)
            return
        if not self._saved():
            return
        source = Path(job.path)
        try:
            if asset_list_only:
                filename = default_asset_report_path(source, job.workbook).name
                summary = ""
            else:
                filename = default_report_path(source, job.workbook).name
                summary = default_summary_report_path(source, job.workbook).name
        except ValueError as error:
            QMessageBox.critical(self, title, str(error))
            return

        previous = self.status.text()
        warnings: list[str] = []

        def file(replace: bool) -> list[GeneratedFile]:
            made = client.generate_inspection_reports(
                job.path, job.sha256, asset_list_only=asset_list_only, replace=replace,
            )
            warnings.extend(made.warnings)
            return made.files

        def outside(path: Path) -> None:
            if asset_list_only:
                client.inspection_asset_pdf(job.path, job.sha256, path)
            else:
                warnings.extend(client.inspection_report_pdfs(job.path, job.sha256, path, path.with_name(summary)))

        def reset() -> None:
            self._set_busy(False, previous if self._job is job else self.status.text())

        def failed(error: Exception) -> None:
            reset()
            QMessageBox.critical(self, title, str(error))

        def run(action, done) -> None:
            self.launch(action, done, failed)

        def finished(delivered: Delivered[tuple[str, ...]]) -> None:
            reset()
            details = "" if asset_list_only else (
                "Full and Summary reports. Regenerate after changing inspection results."
            )
            if delivered.extra:
                QMessageBox.warning(
                    self, "Report Generated",
                    "The full report notes these calibration certificate gaps:\n\n" + "\n".join(delivered.extra),
                )
                details += "\nCalibration certificate gaps are noted in the Full report."
            show_generated(
                self, "Asset List Generated" if asset_list_only else "Inspection Reports Generated",
                delivered, downloads_subfolder=DOWNLOADS, details=details,
            )

        working = "Generating the asset list..." if asset_list_only else "Generating the inspection reports..."
        self._set_busy(True, working)
        generate_documents(
            self, client, run, title=title,
            replace_title="Replace Asset List" if asset_list_only else "Replace Inspection Report",
            filename=filename, companion=summary, file=file, outside=outside, after=lambda: tuple(warnings),
            finished=finished, failed=failed, cancelled=reset,
        )
