"""Excel workbook storage for inspection plans and batch results.

The workbook is intentionally organized as human-editable tables.  The GUI
should work with the data classes in this module instead of writing cells
directly, so the workbook format can remain stable if the UI changes.

Requires the ``openpyxl`` package.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field, replace
from functools import partial
import os
import threading
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Optional

from qms_common import inspection_documents as _reader
from qms_common.inspection_documents import (
    BATCH_HEADERS, CHARACTERISTIC_HEADERS, DOCUMENT_HEADERS, MEASUREMENT_HEADERS,
    PART_HEADERS, PLAN_FIELDS, PRODUCTION_HEADERS, SHEET_BATCH, SHEET_CHARACTERISTICS, SHEET_DOCUMENTS,
    SHEET_MEASUREMENTS, SHEET_NAMES, SHEET_PARTS, SHEET_PLAN, SHEET_SUMMARY,
    ExcelStorageError, ProductionCounts, loaded_plan as _loaded_plan, require_sheet as _require_sheet,
)
# Re-exported: callers import these through excel_storage.
from qms_common.inspection_documents import VALID_MEASUREMENT_TYPES as VALID_MEASUREMENT_TYPES
from qms_common.inspection_documents import ATTRIBUTE_MEASUREMENT_TYPES as ATTRIBUTE_MEASUREMENT_TYPES
from qms_common.inspection_documents import VISUAL_MEASUREMENT_TYPE as VISUAL_MEASUREMENT_TYPE
from qms_common.inspection_documents import TWO_GAUGE_MEASUREMENT_TYPE as TWO_GAUGE_MEASUREMENT_TYPE
from qms_common.inspection_documents import attribute_result_text as attribute_result_text
from qms_common.inspection_documents import input_labels as input_labels
from qms_common.inspection_documents import two_gauge_result as two_gauge_result
from qms_common.inspection_documents import linked_pdf_paths as linked_pdf_paths
from qms_common.inspection_documents import tolerance_limits as tolerance_limits


@dataclass
class Characteristic:
    balloon: int
    description: str = ""
    measurement_type: str = "direct"
    # None only for go/no-go and visual checks whose plan leaves the value blank.
    nominal: Optional[float] = 0.0
    plus_tolerance: Optional[float] = 0.0
    minus_tolerance: Optional[float] = 0.0
    units: str = ""
    inspection_method: str = ""
    pdf_page: int = 0
    pdf_x: float = 0.0
    pdf_y: float = 0.0
    pdf_width: float = 0.0
    pdf_height: float = 0.0
    asset_tag: str = ""
    asset_id: str = ""
    image: str = ""
    # Second gauge for a two-gauge check (normally the indicator on the height gauge).
    indicator_method: str = ""
    indicator_asset_tag: str = ""
    indicator_asset_id: str = ""
    indicator_reversed: bool = False
    drawing_callout: str = ""
    manual_limits: bool = False


@dataclass
class InspectionPlan:
    part_number: str = ""
    revision: str = ""
    customer: str = ""
    inspection_pdf: str = ""
    units: str = ""
    plan_created: str = ""
    plan_notes: str = ""
    characteristics: list[Characteristic] = field(default_factory=list)


@dataclass
class Batch:
    batch_id: str
    part_number: str = ""
    revision: str = ""
    po_number: str = ""
    expected_quantity: int = 0
    inspection_date: str = ""
    inspector: str = ""
    material_certificate: str = ""
    status: str = "In Progress"
    notes: str = ""
    parts_cut: int | None = None
    finished_pieces: int | None = None

    @property
    def counts(self) -> ProductionCounts:
        return ProductionCounts(self.parts_cut, self.finished_pieces)


@dataclass
class Part:
    part_id: str
    batch_id: str
    serial_number: str = ""
    part_sequence: int = 0
    status: str = "PENDING"
    inspector: str = ""
    started_at: str = ""
    completed_at: str = ""
    notes: str = ""


@dataclass
class Measurement:
    measurement_id: str
    batch_id: str
    part_id: str
    balloon: int
    measurement_type: str = "direct"
    input_a: Optional[float] = None
    input_b: Optional[float] = None
    calculation: str = ""
    raw_measurement: Optional[float] = None
    final_measurement: Optional[float] = None
    nominal: Optional[float] = None
    plus_tolerance: Optional[float] = None
    minus_tolerance: Optional[float] = None
    result: str = ""
    inspector: str = ""
    measured_at: str = ""
    gauge_equipment: str = ""
    comments: str = ""
    equipment_name: str = ""
    calibration_event_id: str = ""
    calibration_certificate_number: str = ""
    calibration_certificate_path: str = ""
    previous_asset_tag: str = ""
    asset_id: str = ""
    indicator_asset_tag: str = ""
    indicator_asset_id: str = ""
    indicator_equipment_name: str = ""
    indicator_calibration_event_id: str = ""
    indicator_calibration_certificate_number: str = ""
    indicator_calibration_certificate_path: str = ""
    indicator_previous_asset_tag: str = ""


@dataclass
class Document:
    document_id: str
    batch_id: str
    document_type: str
    file_name: str
    relative_path: str = ""
    description: str = ""
    supplier: str = ""
    material_class: str = ""
    material_subclass: str = ""
    material: str = ""
    heat_number: str = ""
    material_tag: str = ""


@dataclass
class InspectionWorkbook:
    plan: InspectionPlan
    batch: Batch
    parts: list[Part] = field(default_factory=list)
    measurements: list[Measurement] = field(default_factory=list)
    documents: list[Document] = field(default_factory=list)


def plan_from_dict(data: dict[str, Any]) -> InspectionPlan:
    """A plan sent as JSON, such as in a recovery draft or an API request."""
    values = dict(data)
    characteristics = [Characteristic(**item) for item in values.pop("characteristics")]
    return InspectionPlan(**values, characteristics=characteristics)


def workbook_from_dict(data: dict[str, Any]) -> InspectionWorkbook:
    return InspectionWorkbook(
        plan=plan_from_dict(data["plan"]),
        batch=Batch(**data["batch"]),
        parts=[Part(**item) for item in data["parts"]],
        measurements=[Measurement(**item) for item in data["measurements"]],
        documents=[Document(**item) for item in data["documents"]],
    )


def workbook_to_dict(inspection: InspectionWorkbook) -> dict[str, Any]:
    return asdict(inspection)


_MODEL_TYPES = SimpleNamespace(
    InspectionPlan=InspectionPlan, Characteristic=Characteristic, Batch=Batch,
    Part=Part, Measurement=Measurement, Document=Document, InspectionWorkbook=InspectionWorkbook,
)
_read_plan_metadata = partial(_reader.read_plan_metadata, factory=InspectionPlan)
_read_characteristics = partial(_reader.read_characteristics, factory=Characteristic)
_read_plan = partial(_reader.read_plan, types=_MODEL_TYPES)
_read_batch = partial(_reader.read_batch, factory=Batch)
_read_parts = partial(_reader.read_parts, factory=Part)
_read_measurements = partial(_reader.read_measurements, factory=Measurement)
_read_documents = partial(_reader.read_documents, factory=Document)


def _openpyxl():
    """Import openpyxl with an actionable error message."""
    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.worksheet.table import Table, TableStyleInfo
    except ImportError as exc:
        raise ExcelStorageError(
            "Excel workbook support requires openpyxl. "
            f"Running interpreter: {sys.executable}. "
            "Install it with: python -m pip install openpyxl"
        ) from exc
    return Workbook, load_workbook, Table, TableStyleInfo


def _value(value: Any) -> Any:
    """Convert empty strings to blank cells while preserving useful values."""
    return None if value == "" else value


def _write_row(sheet: Any, row: int, values: Iterable[Any]) -> None:
    for column, value in enumerate(values, start=1):
        sheet.cell(row, column).value = _value(value)


def _add_table(sheet: Any, reference: str, name: str, Table: Any, TableStyleInfo: Any) -> None:
    if name in sheet.tables:
        del sheet.tables[name]
    table = Table(displayName=name, ref=reference)
    table.tableStyleInfo = TableStyleInfo(
        name="TableStyleMedium2",
        showFirstColumn=False,
        showLastColumn=False,
        showRowStripes=True,
        showColumnStripes=False,
    )
    sheet.add_table(table)


def map_plan_links(plan: InspectionPlan, link: Callable[[str], str]) -> InspectionPlan:
    """Copy a plan with its drawing and image links expressed from a different base."""
    return replace(
        plan,
        inspection_pdf=link(plan.inspection_pdf) if plan.inspection_pdf else "",
        characteristics=[
            replace(item, image=link(item.image) if item.image else "") for item in plan.characteristics
        ],
    )


def _stored_plan(plan: InspectionPlan, workbook_path: Path) -> InspectionPlan:
    """Workbook-relative links travel with both the plan and its PO inspections."""
    def relative_link(value: str) -> str:
        if not value or not Path(value).is_absolute():
            return value
        try:
            return Path(os.path.relpath(value, workbook_path.parent)).as_posix()
        except ValueError:
            # External files on another drive cannot have a workbook-relative link.
            return value

    return map_plan_links(plan, relative_link)


def write_erp_link(workbook: Any, line_id: str) -> None:
    link = workbook["ERP Link"] if "ERP Link" in workbook.sheetnames else workbook.create_sheet("ERP Link")
    link["A1"], link["B1"] = "PO Line ID", line_id
    link.sheet_state = "hidden"


def create_workbook(path: str | Path, inspection: InspectionWorkbook, *, line_id: str = "") -> Path:
    """Create an inspection workbook, including the PO line or component link on the first save."""
    Workbook, _, Table, TableStyleInfo = _openpyxl()
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook()
    workbook.remove(workbook.active)
    for name in SHEET_NAMES:
        workbook.create_sheet(name)

    stored = _stored_plan(inspection.plan, output_path)
    _write_plan_metadata(workbook[SHEET_PLAN], stored)
    _write_characteristics(workbook[SHEET_CHARACTERISTICS], stored.characteristics, Table, TableStyleInfo)
    _write_batch(workbook[SHEET_BATCH], inspection.batch, Table, TableStyleInfo)
    _write_parts(workbook[SHEET_PARTS], inspection.parts, Table, TableStyleInfo)
    _write_measurements(
        workbook[SHEET_MEASUREMENTS],
        inspection.measurements,
        Table,
        TableStyleInfo,
    )
    _write_summary(workbook[SHEET_SUMMARY])
    _write_documents(workbook[SHEET_DOCUMENTS], inspection.documents, Table, TableStyleInfo)
    if line_id:
        write_erp_link(workbook, line_id)

    workbook.save(output_path)
    return output_path


def create_plan_workbook(path: str | Path, plan: InspectionPlan) -> Path:
    """Create one Excel workbook containing reusable plan data."""
    Workbook, _, Table, TableStyleInfo = _openpyxl()
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    workbook.active.title = SHEET_PLAN
    workbook.create_sheet(SHEET_CHARACTERISTICS)
    stored = _stored_plan(plan, output_path)
    _write_plan_metadata(workbook[SHEET_PLAN], stored)
    _write_characteristics(
        workbook[SHEET_CHARACTERISTICS],
        stored.characteristics,
        Table,
        TableStyleInfo,
    )
    workbook.save(output_path)
    return output_path


def load_plan_workbook(path: str | Path, *, reusable_only: bool = False) -> InspectionPlan:
    """Load reusable plan metadata and characteristics from one workbook."""
    _, load_workbook, _, _ = _openpyxl()
    workbook_path = Path(path)
    if not workbook_path.is_file():
        raise ExcelStorageError(f"Excel plan workbook does not exist: {workbook_path}")
    workbook = load_workbook(workbook_path, data_only=False)
    try:
        if reusable_only and (SHEET_BATCH in workbook.sheetnames or "ERP Link" in workbook.sheetnames):
            raise ExcelStorageError("This is an inspection job. Choose a reusable plan or use Load Job.")
        plan_sheet = _require_sheet(workbook, SHEET_PLAN)
        characteristics_sheet = _require_sheet(workbook, SHEET_CHARACTERISTICS)
        return _loaded_plan(
            _read_plan_metadata(plan_sheet, _read_characteristics(characteristics_sheet)), workbook_path
        )
    finally:
        workbook.close()


def save_plan_workbook(path: str | Path, plan: InspectionPlan) -> Path:
    """Save reusable plan data while preserving unrelated workbook sheets."""
    _, load_workbook, _, _ = _openpyxl()
    workbook_path = Path(path)
    if not workbook_path.is_file():
        return create_plan_workbook(workbook_path, plan)
    workbook = load_workbook(workbook_path)
    try:
        write_plan_sheets(workbook, workbook_path, plan)
        workbook.save(workbook_path)
    finally:
        workbook.close()
    return workbook_path


def write_plan_sheets(workbook: Any, workbook_path: Path, plan: InspectionPlan) -> None:
    """Update only the plan and characteristics, leaving job data untouched."""
    _, _, Table, TableStyleInfo = _openpyxl()
    if SHEET_PLAN not in workbook.sheetnames:
        workbook.create_sheet(SHEET_PLAN)
    if SHEET_CHARACTERISTICS not in workbook.sheetnames:
        workbook.create_sheet(SHEET_CHARACTERISTICS)
    stored = _stored_plan(plan, workbook_path)
    _write_plan_metadata(workbook[SHEET_PLAN], stored)
    _write_characteristics(
        workbook[SHEET_CHARACTERISTICS],
        stored.characteristics,
        Table,
        TableStyleInfo,
    )


# Saving a large job workbook takes about a second, so Inspection writes in the background. One
# worker keeps writes in order; every read or foreground save of a workbook first waits for that
# workbook's queued write, so nothing in this process ever sees an out-of-date file.
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inspection-workbook")
_queued: dict[str, Future] = {}
_queued_lock = threading.Lock()


def _queue_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def file_signature(path: str | Path) -> tuple[int, int] | None:
    """Modification time and size, to tell whether a workbook changed since it was read."""
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


def save_workbook_in_background(
    path: str | Path, inspection: InspectionWorkbook, *, expected_signature: tuple[int, int] | None = None,
) -> Future:
    """Queue a complete write of ``inspection``, which the caller must not change afterwards.

    The future's result is the written file's :func:`file_signature`, or ``None`` when a newer
    write of the same workbook was queued first and replaced this one (each write is complete).
    """
    key = _queue_key(path)
    holder: list[Future] = []

    def write() -> tuple[int, int] | None:
        with _queued_lock:
            if _queued.get(key) is not holder[0]:
                return None
        if expected_signature is not None and file_signature(path) != expected_signature:
            raise ExcelStorageError("The inspection workbook changed. Reopen it before recovering results.")
        _save_workbook_now(path, inspection)
        return file_signature(path)

    with _queued_lock:  # held until ``holder`` is filled, so ``write`` can't run ahead of it
        future = _writer.submit(write)
        holder.append(future)
        _queued[key] = future
    return future


def wait_for_background_save(path: str | Path) -> None:
    """Block until the queued write of ``path`` (if any) has finished; failures are reported
    to whoever queued the write."""
    with _queued_lock:
        future = _queued.get(_queue_key(path))
    if future is not None:
        wait([future])


def load_batch_if_present(path: str | Path) -> InspectionWorkbook | None:
    """Distinguish batch workbooks from reusable plans and unrelated spreadsheets."""
    wait_for_background_save(path)
    return _reader.load_batch_if_present(path, types=_MODEL_TYPES)


def load_workbook_data(path: str | Path) -> InspectionWorkbook:
    """Load the structured inspection data from an existing workbook."""
    wait_for_background_save(path)
    return _reader.load_workbook_data(path, types=_MODEL_TYPES)


def save_workbook_data(path: str | Path, inspection: InspectionWorkbook) -> Path:
    """Update structured sheets in an existing workbook and preserve other sheets."""
    wait_for_background_save(path)
    return _save_workbook_now(path, inspection)


def _save_workbook_now(path: str | Path, inspection: InspectionWorkbook) -> Path:
    _, load_workbook, Table, TableStyleInfo = _openpyxl()
    workbook_path = Path(path)
    if not workbook_path.is_file():
        return create_workbook(workbook_path, inspection)

    workbook = load_workbook(workbook_path)
    for name in SHEET_NAMES:
        if name not in workbook.sheetnames:
            workbook.create_sheet(name)

    stored = _stored_plan(inspection.plan, workbook_path)
    _write_plan_metadata(workbook[SHEET_PLAN], stored)
    _write_characteristics(workbook[SHEET_CHARACTERISTICS], stored.characteristics, Table, TableStyleInfo)
    _write_batch(workbook[SHEET_BATCH], inspection.batch, Table, TableStyleInfo)
    _write_parts(workbook[SHEET_PARTS], inspection.parts, Table, TableStyleInfo)
    _write_measurements(
        workbook[SHEET_MEASUREMENTS],
        inspection.measurements,
        Table,
        TableStyleInfo,
    )
    _write_summary(workbook[SHEET_SUMMARY])
    _write_documents(workbook[SHEET_DOCUMENTS], inspection.documents, Table, TableStyleInfo)
    workbook.save(workbook_path)
    return workbook_path


def _style_header(sheet: Any, columns: int) -> None:
    for cell in sheet[1][:columns]:
        cell.font = cell.font.copy(bold=True, color="FFFFFF")
        cell.fill = cell.fill.copy(fill_type="solid", fgColor="1F4E78")
    sheet.freeze_panes = "A2"


def _write_plan_metadata(sheet: Any, plan: InspectionPlan) -> None:
    sheet.delete_rows(1, sheet.max_row)
    sheet["A1"] = "INSPECTION PLAN"
    _write_row(sheet, 3, ("Field", "Value"))
    values = (
        plan.part_number,
        plan.revision,
        plan.customer,
        plan.inspection_pdf,
        plan.units,
        plan.plan_created,
        plan.plan_notes,
    )
    for row, (field_name, value) in enumerate(zip(PLAN_FIELDS, values), start=4):
        sheet.cell(row, 1).value = field_name
        sheet.cell(row, 2).value = _value(value)
    _style_header(sheet, 2)
    sheet.column_dimensions["A"].width = 24
    sheet.column_dimensions["B"].width = 32


def _write_characteristics(
    sheet: Any,
    characteristics: list[Characteristic],
    Table: Any,
    TableStyleInfo: Any,
) -> None:
    if "Characteristics" in sheet.tables:
        del sheet.tables["Characteristics"]
    sheet.delete_rows(1, sheet.max_row)
    _write_row(sheet, 1, CHARACTERISTIC_HEADERS)
    for row, characteristic in enumerate(characteristics, start=2):
        _write_row(sheet, row, (
            characteristic.balloon,
            characteristic.description,
            characteristic.measurement_type,
            characteristic.nominal,
            characteristic.plus_tolerance,
            characteristic.minus_tolerance,
            characteristic.units,
            characteristic.inspection_method,
            characteristic.pdf_page,
            characteristic.pdf_x,
            characteristic.pdf_y,
            characteristic.pdf_width,
            characteristic.pdf_height,
            characteristic.asset_tag,
            characteristic.asset_id,
            characteristic.image,
            characteristic.indicator_method,
            characteristic.indicator_asset_tag,
            characteristic.indicator_asset_id,
            "Yes" if characteristic.indicator_reversed else "",
            characteristic.drawing_callout,
            "Yes" if characteristic.manual_limits else "",
        ))
        if characteristic.drawing_callout:
            sheet.cell(row, CHARACTERISTIC_HEADERS.index("Drawing Callout") + 1).data_type = "s"
    _style_header(sheet, len(CHARACTERISTIC_HEADERS))
    end = max(2, len(characteristics) + 1)
    _add_table(sheet, f"A1:{_column_letter(len(CHARACTERISTIC_HEADERS))}{end}", "Characteristics", Table, TableStyleInfo)


def _write_batch(sheet: Any, batch: Batch, Table: Any, TableStyleInfo: Any) -> None:
    sheet.delete_rows(1, sheet.max_row)
    _write_row(sheet, 1, BATCH_HEADERS)
    _write_row(sheet, 2, (
        batch.batch_id,
        batch.part_number,
        batch.revision,
        batch.po_number,
        batch.expected_quantity,
        batch.inspection_date,
        batch.inspector,
        batch.material_certificate,
        batch.status,
        batch.notes,
        *_reader.workbook_counts(*batch.counts),
    ))
    _batch_table(sheet, Table, TableStyleInfo)


def _batch_table(sheet: Any, Table: Any, TableStyleInfo: Any) -> None:
    _style_header(sheet, len(BATCH_HEADERS))
    _add_table(sheet, f"A1:{_column_letter(len(BATCH_HEADERS))}2", "BatchInfo", Table, TableStyleInfo)


def write_production_counts(sheet: Any, counts: ProductionCounts) -> None:
    """Patch the two Batch cells only, extending the table on pre-count workbooks."""
    values = _reader.workbook_counts(*counts)
    if sheet.max_column <= 10:
        _, _, Table, TableStyleInfo = _openpyxl()
        for column, label in enumerate(PRODUCTION_HEADERS, start=11):
            sheet.cell(1, column, label)
        _batch_table(sheet, Table, TableStyleInfo)
    headings = {cell.value: cell.column for cell in sheet[1][10:]}
    for label, value in zip(PRODUCTION_HEADERS, values):
        if label not in headings:
            raise ExcelStorageError("Unexpected Batch columns. Review the workbook before saving counts.")
        sheet.cell(2, headings[label]).value = value


def _write_parts(sheet: Any, parts: list[Part], Table: Any, TableStyleInfo: Any) -> None:
    if "Parts" in sheet.tables:
        del sheet.tables["Parts"]
    sheet.delete_rows(1, sheet.max_row)
    _write_row(sheet, 1, PART_HEADERS)
    for row, part in enumerate(parts, start=2):
        _write_row(sheet, row, (
            part.part_id,
            part.batch_id,
            part.serial_number,
            part.part_sequence,
            part.status,
            part.inspector,
            part.started_at,
            part.completed_at,
            part.notes,
        ))
    end = max(2, len(parts) + 1)
    _style_header(sheet, len(PART_HEADERS))
    _add_table(sheet, f"A1:I{end}", "Parts", Table, TableStyleInfo)


def _write_measurements(
    sheet: Any,
    measurements: list[Measurement],
    Table: Any,
    TableStyleInfo: Any,
) -> None:
    if "Measurements" in sheet.tables:
        del sheet.tables["Measurements"]
    sheet.delete_rows(1, sheet.max_row)
    _write_row(sheet, 1, MEASUREMENT_HEADERS)
    for row, measurement in enumerate(measurements, start=2):
        lower = None
        upper = None
        if measurement.nominal is not None and measurement.minus_tolerance is not None:
            lower = measurement.nominal - measurement.minus_tolerance
        if measurement.nominal is not None and measurement.plus_tolerance is not None:
            upper = measurement.nominal + measurement.plus_tolerance
        _write_row(sheet, row, (
            measurement.measurement_id,
            measurement.batch_id,
            measurement.part_id,
            measurement.balloon,
            measurement.measurement_type,
            measurement.input_a,
            measurement.input_b,
            measurement.calculation,
            measurement.raw_measurement,
            measurement.final_measurement,
            measurement.nominal,
            measurement.plus_tolerance,
            measurement.minus_tolerance,
            lower,
            upper,
            measurement.result,
            measurement.inspector,
            measurement.measured_at,
            measurement.gauge_equipment,
            measurement.comments,
            measurement.equipment_name,
            measurement.calibration_event_id,
            measurement.calibration_certificate_number,
            measurement.calibration_certificate_path,
            measurement.previous_asset_tag,
            measurement.asset_id,
            measurement.indicator_asset_tag,
            measurement.indicator_asset_id,
            measurement.indicator_equipment_name,
            measurement.indicator_calibration_event_id,
            measurement.indicator_calibration_certificate_number,
            measurement.indicator_calibration_certificate_path,
            measurement.indicator_previous_asset_tag,
        ))
    end = max(2, len(measurements) + 1)
    _style_header(sheet, len(MEASUREMENT_HEADERS))
    _add_table(sheet, f"A1:{_column_letter(len(MEASUREMENT_HEADERS))}{end}", "Measurements", Table, TableStyleInfo)


def _write_summary(sheet: Any) -> None:
    sheet.delete_rows(1, sheet.max_row)
    sheet["A1"] = "BATCH INSPECTION SUMMARY"
    _write_row(sheet, 3, ("Metric", "Value"))
    result_column = _column_letter(MEASUREMENT_HEADERS.index("Result") + 1)
    rows = (
        ("Batch ID", "=Batch!A2"),
        ("Expected Quantity", "=Batch!E2"),
        ("Parts Registered", '=COUNTA(Parts!A2:A1000)'),
        ("Parts Passed", '=COUNTIF(Parts!E2:E1000,"PASS")'),
        ("Parts Failed", '=COUNTIF(Parts!E2:E1000,"FAIL")'),
        ("Parts Pending", '=COUNTIF(Parts!E2:E1000,"PENDING")'),
        ("Measurements Recorded", "=COUNTA(Measurements!A2:A1000)"),
        ("Measurements Passed", f'=COUNTIF(Measurements!{result_column}2:{result_column}1000,"PASS")'),
        ("Measurements Failed", f'=COUNTIF(Measurements!{result_column}2:{result_column}1000,"FAIL")'),
        ("Scrap Rate", "=IFERROR(B8/B6,0)"),
    )
    for row, (label, value) in enumerate(rows, start=4):
        sheet.cell(row, 1).value = label
        sheet.cell(row, 2).value = value
    sheet["B13"].number_format = "0.00%"
    _style_header(sheet, 2)


def _column_letter(index: int) -> str:
    letters = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _write_documents(
    sheet: Any,
    documents: list[Document],
    Table: Any,
    TableStyleInfo: Any,
) -> None:
    if "Documents" in sheet.tables:
        del sheet.tables["Documents"]
    sheet.delete_rows(1, sheet.max_row)
    _write_row(sheet, 1, DOCUMENT_HEADERS)
    for row, document in enumerate(documents, start=2):
        _write_row(sheet, row, (
            document.document_id,
            document.batch_id,
            document.document_type,
            document.file_name,
            document.relative_path,
            document.description,
        ))
        # Preserve the exact library text, even when a specification looks like an Excel formula.
        snapshot = (
            document.supplier, document.material_class, document.material_subclass,
            document.material, document.heat_number, document.material_tag,
        )
        for column, value in enumerate(snapshot, start=7):
            if len(value) > 32767:
                raise ExcelStorageError(f"{DOCUMENT_HEADERS[column - 1]} exceeds Excel's 32,767 character limit.")
            if value:
                cell = sheet.cell(row, column, value)
                cell.data_type = "s"
    end = max(2, len(documents) + 1)
    _style_header(sheet, len(DOCUMENT_HEADERS))
    _add_table(sheet, f"A1:{_column_letter(len(DOCUMENT_HEADERS))}{end}", "Documents", Table, TableStyleInfo)
