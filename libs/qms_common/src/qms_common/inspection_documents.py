"""Shared read-only inspection workbook/document contract, with caller-owned model factories."""

from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

from . import desktop_api
from .database import open_connection, table_columns
from .number_input import whole_number
from .workbook_reader import open_workbook, text


PLAN_NEEDED = "Inspection plan needed"
SHEET_PLAN = "Inspection Plan"
SHEET_CHARACTERISTICS = "Characteristics"
SHEET_BATCH = "Batch"
SHEET_PARTS = "Parts"
SHEET_MEASUREMENTS = "Measurements"
SHEET_SUMMARY = "Summary"
SHEET_DOCUMENTS = "Documents"
SHEET_NAMES = (
    SHEET_PLAN, SHEET_CHARACTERISTICS, SHEET_BATCH, SHEET_PARTS,
    SHEET_MEASUREMENTS, SHEET_SUMMARY, SHEET_DOCUMENTS,
)
PLAN_FIELDS = (
    "Part Number", "Revision", "Customer", "Inspection PDF", "Units", "Plan Created", "Plan Notes",
)
CHARACTERISTIC_HEADERS = (
    "Balloon", "Description", "Measurement Type", "Nominal", "Plus Tolerance", "Minus Tolerance",
    "Units", "Inspection Method", "PDF Page", "PDF X", "PDF Y", "PDF Width", "PDF Height", "Asset Tag",
    "Asset ID", "Image", "Indicator Method", "Indicator Asset Tag", "Indicator Asset ID", "Reverse Indicator",
    "Drawing Callout", "Manual Limits",
)
VALID_MEASUREMENT_TYPES = ("direct", "indirect", "gonogo", "visual", "twogauge")
# Pass/fail checks with no reading, so nominal and tolerances are optional.
ATTRIBUTE_MEASUREMENT_TYPES = ("gonogo", "visual")
# Checked by eye: no gauge or calibrated asset is involved.
VISUAL_MEASUREMENT_TYPE = "visual"
# A height gauge positions an indicator; both are zeroed together on the datum once per setup,
# then the result at the feature is height + indicator (or minus, when the plan reverses the indicator).
TWO_GAUGE_MEASUREMENT_TYPE = "twogauge"
INDICATOR_EVIDENCE_FIELDS = {
    "gauge_equipment": "indicator_asset_tag", "asset_id": "indicator_asset_id",
    "equipment_name": "indicator_equipment_name", "calibration_event_id": "indicator_calibration_event_id",
    "calibration_certificate_number": "indicator_calibration_certificate_number",
    "calibration_certificate_path": "indicator_calibration_certificate_path",
    "previous_asset_tag": "indicator_previous_asset_tag",
}
PRODUCTION_HEADERS = ("Parts Cut", "Finished Pieces")
BATCH_HEADERS = (
    "Batch ID", "Part Number", "Revision", "PO Number", "Expected Quantity",
    "Inspection Date", "Inspector", "Material Certificate", "Status", "Notes",
    *PRODUCTION_HEADERS,
)
PART_HEADERS = (
    "Part ID", "Batch ID", "Serial Number", "Part Sequence", "Status",
    "Inspector", "Started At", "Completed At", "Notes",
)
MEASUREMENT_HEADERS = (
    "Measurement ID", "Batch ID", "Part ID", "Balloon", "Measurement Type",
    "Input A", "Input B", "Calculation", "Raw Measurement", "Final Measurement",
    "Nominal", "Plus Tol", "Minus Tol", "Lower Limit", "Upper Limit", "Result",
    "Inspector", "Measured At", "Gauge / Equipment", "Comments", "Equipment Name",
    "Calibration Event ID", "Calibration Certificate #", "Calibration Certificate Path", "Previous Asset Tag",
    "Asset ID", "Indicator Asset Tag", "Indicator Asset ID", "Indicator Equipment Name",
    "Indicator Calibration Event ID", "Indicator Calibration Certificate #",
    "Indicator Calibration Certificate Path", "Indicator Previous Asset Tag",
)
DOCUMENT_HEADERS = (
    "Document ID", "Batch ID", "Document Type", "File Name", "Relative Path", "Description",
    "Supplier", "Material Class", "Material Subclass", "Material / Spec", "Heat / Lot", "Material Tag Line",
)
FULL_REPORT_SUBJECT = "Open ERP full inspection report"
SUMMARY_REPORT_SUBJECT = "Open ERP summary inspection report"
DEFAULT_TYPES = SimpleNamespace(**{
    name: SimpleNamespace for name in (
        "InspectionPlan", "Characteristic", "Batch", "Part", "Measurement", "Document", "InspectionWorkbook",
    )
})


def inspection_ready(path: Path | None, note: str) -> bool:
    """A linked workbook can still be waiting for its own plan or a component's plan."""
    return path is not None and PLAN_NEEDED not in note and "setup needed" not in note.casefold()


class ExcelStorageError(RuntimeError):
    """Raised when an inspection workbook cannot be read or written."""


class ProductionCounts(NamedTuple):
    """Production hand counts, independent of the parts sampled for inspection."""

    parts_cut: int | None = None
    finished_pieces: int | None = None

    @classmethod
    def parse(cls, parts_cut: object, finished_pieces: object) -> "ProductionCounts":
        def count(value: object, label: str) -> int | None:
            if value is None or not str(value).strip():
                return None
            number = whole_number(str(value), label)
            if number < 0:
                raise ValueError(f"{label} cannot be negative.")
            if number >= 10**15:
                raise ValueError(f"{label} exceeds Excel's 15-digit precision.")
            return number

        cut = count(parts_cut, "Parts cut")
        finished = count(finished_pieces, "Finished pieces")
        if cut is not None and finished is not None and finished > cut:
            raise ValueError("Finished pieces cannot exceed parts cut. Correct the counts before saving.")
        return cls(cut, finished)

    @property
    def scrap(self) -> int | None:
        if self.parts_cut is None or self.finished_pieces is None:
            return None
        return self.parts_cut - self.finished_pieces

    @property
    def scrap_percent(self) -> float | None:
        scrap = self.scrap
        return 100 * scrap / self.parts_cut if self.parts_cut and scrap is not None else None

    def stock_change(self, ordered: int | None) -> int | None:
        if self.finished_pieces is None or ordered is None:
            return None
        return self.finished_pieces - ordered


def workbook_counts(parts_cut: object, finished_pieces: object) -> ProductionCounts:
    try:
        return ProductionCounts.parse(parts_cut, finished_pieces)
    except ValueError as error:
        raise ExcelStorageError(str(error)) from error


def as_int(value, field_name, default=0):
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ExcelStorageError(f"Invalid integer in '{field_name}': {value!r}") from exc


def as_float(value, field_name):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ExcelStorageError(f"Invalid number in '{field_name}': {value!r}") from exc


def tolerance_limits(characteristic):
    """Return (maximum, minimum), or (None, None) when a pass/fail check leaves the limits blank."""
    nominal = characteristic.nominal
    plus, minus = characteristic.plus_tolerance, characteristic.minus_tolerance
    if nominal is None or plus is None or minus is None:
        return None, None
    return nominal + plus, nominal - minus


def tolerance_text(characteristic) -> str:
    plus, minus = characteristic.plus_tolerance, characteristic.minus_tolerance
    if plus is None or minus is None:
        return "-"
    # An offset fit can put both deviations on the same side of nominal.
    return f"{plus:+} / {-minus:+}"


def two_gauge_result(height, indicator, reversed_indicator):
    """Return (value, calculation) for a height gauge reading corrected by its indicator."""
    if reversed_indicator:
        return round(height - indicator, 6), "H - I"
    return round(height + indicator, 6), "H + I"


def input_labels(measurement_type):
    """Short names for the two recorded readings."""
    return ("H", "I") if str(measurement_type or "").strip().casefold() == TWO_GAUGE_MEASUREMENT_TYPE else ("A", "B")


def attribute_result_text(measurement_type, result):
    """Words recorded for a go/no-go or visual result; None for numeric measurements."""
    return {
        ("gonogo", "PASS"): "GO", ("gonogo", "FAIL"): "NO-GO",
        ("visual", "PASS"): "ACCEPT", ("visual", "FAIL"): "REJECT",
    }.get((str(measurement_type or "").strip().casefold(), str(result or "").strip().upper()))


def require_sheet(workbook, name):
    if name not in workbook.sheetnames:
        raise ExcelStorageError(f"Workbook is missing required sheet: {name}")
    return workbook[name]


def loaded_plan(plan, workbook_path):
    if plan.inspection_pdf:
        pdf = Path(plan.inspection_pdf)
        if not pdf.is_absolute():
            plan.inspection_pdf = str((workbook_path.parent / pdf).resolve())
    for characteristic in plan.characteristics:
        if characteristic.image:
            image = Path(characteristic.image)
            if not image.is_absolute():
                characteristic.image = str((workbook_path.parent / image).resolve())
    return plan


def read_plan_metadata(sheet, characteristics, *, factory=SimpleNamespace):
    values = {sheet.cell(row, 1).value: sheet.cell(row, 2).value for row in range(4, 11)}
    return factory(
        part_number=text(values.get("Part Number")), revision=text(values.get("Revision")),
        customer=text(values.get("Customer")), inspection_pdf=text(values.get("Inspection PDF")),
        units=text(values.get("Units")), plan_created=text(values.get("Plan Created")),
        plan_notes=text(values.get("Plan Notes")), characteristics=characteristics,
    )


def read_characteristics(sheet, *, factory=SimpleNamespace, start=2):
    characteristics = []
    header_row = start - 1
    headers = {text(sheet.cell(header_row, column).value): column for column in range(1, sheet.max_column + 1)}
    for row in range(start, sheet.max_row + 1):
        values = [sheet.cell(row, column).value for column in range(1, 15)]
        if values[0] in (None, ""):
            continue
        measurement_type = text(values[2]) if text(values[2]) in VALID_MEASUREMENT_TYPES else ""
        blank = None if measurement_type in ATTRIBUTE_MEASUREMENT_TYPES else 0.0

        def limit(value, field_name):
            number = as_float(value, field_name)
            return blank if number is None else number

        def optional(name, row=row):
            return text(sheet.cell(row, headers[name]).value) if name in headers else ""

        characteristics.append(factory(
            balloon=as_int(values[0], "Balloon"), description=text(values[1]),
            measurement_type=measurement_type,
            nominal=limit(values[3], "Nominal"),
            plus_tolerance=limit(values[4], "Plus Tolerance"),
            minus_tolerance=limit(values[5], "Minus Tolerance"),
            units=text(values[6]), inspection_method=text(values[7]), pdf_page=as_int(values[8], "PDF Page"),
            pdf_x=as_float(values[9], "PDF X") or 0.0, pdf_y=as_float(values[10], "PDF Y") or 0.0,
            pdf_width=as_float(values[11], "PDF Width") or 0.0,
            pdf_height=as_float(values[12], "PDF Height") or 0.0, asset_tag=text(values[13]),
            asset_id=optional("Asset ID"), image=optional("Image"),
            indicator_method=optional("Indicator Method"), indicator_asset_tag=optional("Indicator Asset Tag"),
            indicator_asset_id=optional("Indicator Asset ID"),
            indicator_reversed=optional("Reverse Indicator").casefold() in ("yes", "true", "1"),
            drawing_callout=optional("Drawing Callout"),
            manual_limits=optional("Manual Limits").casefold() in ("yes", "true", "1"),
        ))
    return characteristics


def read_plan(sheet, *, types=DEFAULT_TYPES):
    return read_plan_metadata(
        sheet, read_characteristics(sheet, factory=types.Characteristic, start=14),
        factory=types.InspectionPlan,
    )


def read_batch(sheet, *, factory=SimpleNamespace):
    values = [sheet.cell(2, column).value for column in range(1, 11)]
    if not values[0]:
        raise ExcelStorageError("Batch sheet must contain a Batch ID in row 2.")
    extra = {sheet.cell(1, col).value: sheet.cell(2, col).value for col in range(11, sheet.max_column + 1)}
    counts = workbook_counts(*(extra.get(name) for name in PRODUCTION_HEADERS))
    return factory(
        batch_id=text(values[0]), part_number=text(values[1]), revision=text(values[2]),
        po_number=text(values[3]), expected_quantity=as_int(values[4], "Expected Quantity"),
        inspection_date=text(values[5]), inspector=text(values[6]), material_certificate=text(values[7]),
        status=text(values[8]), notes=text(values[9]),
        parts_cut=counts.parts_cut, finished_pieces=counts.finished_pieces,
    )


def read_parts(sheet, *, factory=SimpleNamespace):
    parts = []
    for row in range(2, sheet.max_row + 1):
        values = [sheet.cell(row, column).value for column in range(1, 10)]
        if not values[0]:
            continue
        parts.append(factory(
            part_id=text(values[0]), batch_id=text(values[1]), serial_number=text(values[2]),
            part_sequence=as_int(values[3], "Part Sequence"), status=text(values[4]),
            inspector=text(values[5]), started_at=text(values[6]), completed_at=text(values[7]),
            notes=text(values[8]),
        ))
    return parts


def read_measurements(sheet, *, factory=SimpleNamespace):
    measurements = []
    headers = {text(sheet.cell(1, column).value): column for column in range(1, sheet.max_column + 1)}
    is_new_format = "Input A" in headers
    for row in range(2, sheet.max_row + 1):
        if not sheet.cell(row, 1).value:
            continue

        def cell(name, old_column):
            column = headers.get(name, old_column) if is_new_format else old_column
            return sheet.cell(row, column).value

        def optional(name):
            return text(sheet.cell(row, headers[name]).value) if name in headers else ""

        measurements.append(factory(
            measurement_id=text(cell("Measurement ID", 1)), batch_id=text(cell("Batch ID", 2)),
            part_id=text(cell("Part ID", 3)), balloon=as_int(cell("Balloon", 4), "Balloon"),
            measurement_type=text(cell("Measurement Type", 5)).strip().casefold() or "direct",
            input_a=as_float(cell("Input A", 6), "Input A") if is_new_format else None,
            input_b=as_float(cell("Input B", 7), "Input B") if is_new_format else None,
            calculation=text(cell("Calculation", 8)) if is_new_format else "",
            raw_measurement=as_float(cell("Raw Measurement", 9 if is_new_format else 6), "Raw Measurement"),
            final_measurement=as_float(cell("Final Measurement", 10 if is_new_format else 7), "Final Measurement"),
            nominal=as_float(cell("Nominal", 11 if is_new_format else 8), "Nominal"),
            plus_tolerance=as_float(cell("Plus Tol", 12 if is_new_format else 9), "Plus Tol"),
            minus_tolerance=as_float(cell("Minus Tol", 13 if is_new_format else 10), "Minus Tol"),
            result=text(cell("Result", 16 if is_new_format else 13)),
            inspector=text(cell("Inspector", 17 if is_new_format else 14)),
            measured_at=text(cell("Measured At", 18 if is_new_format else 15)),
            gauge_equipment=text(cell("Gauge / Equipment", 19 if is_new_format else 16)),
            comments=text(cell("Comments", 20 if is_new_format else 17)),
            equipment_name=optional("Equipment Name"), calibration_event_id=optional("Calibration Event ID"),
            calibration_certificate_number=optional("Calibration Certificate #"),
            calibration_certificate_path=optional("Calibration Certificate Path"),
            previous_asset_tag=optional("Previous Asset Tag"),
            asset_id=optional("Asset ID"),
            indicator_asset_tag=optional("Indicator Asset Tag"), indicator_asset_id=optional("Indicator Asset ID"),
            indicator_equipment_name=optional("Indicator Equipment Name"),
            indicator_calibration_event_id=optional("Indicator Calibration Event ID"),
            indicator_calibration_certificate_number=optional("Indicator Calibration Certificate #"),
            indicator_calibration_certificate_path=optional("Indicator Calibration Certificate Path"),
            indicator_previous_asset_tag=optional("Indicator Previous Asset Tag"),
        ))
    return measurements


def read_documents(sheet, *, factory=SimpleNamespace):
    documents = []
    headers = {text(sheet.cell(1, column).value): column for column in range(7, sheet.max_column + 1)}
    for row in range(2, sheet.max_row + 1):
        values = [sheet.cell(row, column).value for column in range(1, 7)]
        if not values[0]:
            continue

        def optional(name):
            return text(sheet.cell(row, headers[name]).value) if name in headers else ""

        documents.append(factory(
            document_id=text(values[0]), batch_id=text(values[1]), document_type=text(values[2]),
            file_name=text(values[3]), relative_path=text(values[4]), description=text(values[5]),
            supplier=optional("Supplier"), material_class=optional("Material Class"),
            material_subclass=optional("Material Subclass"), material=optional("Material / Spec"),
            heat_number=optional("Heat / Lot"), material_tag=optional("Material Tag Line"),
        ))
    return documents


def linked_pdf_paths(path):
    workbook_path = Path(path)
    with open_workbook(workbook_path, data_only=True, error_type=ExcelStorageError) as workbook:
        if SHEET_PLAN not in workbook.sheetnames:
            return []
        plan = loaded_plan(read_plan_metadata(workbook[SHEET_PLAN], []), workbook_path)
        links = [plan.inspection_pdf] if plan.inspection_pdf else []
        if SHEET_DOCUMENTS in workbook.sheetnames:
            links.extend(
                document.relative_path or document.file_name
                for document in read_documents(workbook[SHEET_DOCUMENTS])
            )
        return [
            (workbook_path.parent / link).resolve()
            for link in links if link and Path(link).suffix.lower() == ".pdf"
        ]


def load_batch_if_present(path, *, types=DEFAULT_TYPES):
    with open_workbook(path, error_type=ExcelStorageError) as workbook:
        has_batch = SHEET_BATCH in workbook.sheetnames and SHEET_PLAN in workbook.sheetnames
    return load_workbook_data(path, types=types) if has_batch else None


def load_workbook_data(path, *, types=DEFAULT_TYPES):
    workbook_path = Path(path)
    if not workbook_path.is_file():
        raise ExcelStorageError(f"Excel workbook does not exist: {workbook_path}")
    with open_workbook(workbook_path, read_only=False, error_type=ExcelStorageError) as workbook:
        sheets = {
            name: require_sheet(workbook, name) for name in (
                SHEET_PLAN, SHEET_CHARACTERISTICS, SHEET_BATCH, SHEET_PARTS, SHEET_MEASUREMENTS, SHEET_DOCUMENTS,
            )
        }
        characteristics = read_characteristics(sheets[SHEET_CHARACTERISTICS], factory=types.Characteristic)
        if not characteristics:
            characteristics = read_plan(sheets[SHEET_PLAN], types=types).characteristics
        plan = loaded_plan(
            read_plan_metadata(sheets[SHEET_PLAN], characteristics, factory=types.InspectionPlan), workbook_path,
        )
        return types.InspectionWorkbook(
            plan=plan, batch=read_batch(sheets[SHEET_BATCH], factory=types.Batch),
            parts=read_parts(sheets[SHEET_PARTS], factory=types.Part),
            measurements=read_measurements(sheets[SHEET_MEASUREMENTS], factory=types.Measurement),
            documents=read_documents(sheets[SHEET_DOCUMENTS], factory=types.Document),
        )


def certificate_link(measurement):
    """Use the captured link or the exact recorded event, never a newer calibration."""
    if measurement.calibration_certificate_path:
        return measurement.calibration_certificate_path
    if not measurement.calibration_event_id:
        return ""
    client = desktop_api.current()
    if client is not None:
        return client._get("/v1/documents/calibration", {
            "event_id": str(measurement.calibration_event_id),
        })["link"]
    return calibration_link(measurement.calibration_event_id)


def calibration_link(event_id):
    with open_connection() as connection:
        columns = table_columns(connection, "calibration_events")
        if "certificate_path" not in columns:
            return ""
        event = connection.execute(
            "SELECT certificate_path FROM calibration_events WHERE id = ?", (event_id,),
        ).fetchone()
    return (event["certificate_path"] or "") if event else ""


def recorded_measurements(inspection):
    return [
        item for item in inspection.measurements
        if item.batch_id == inspection.batch.batch_id and item.result.upper() in {"PASS", "FAIL"}
    ]


def gauged_measurements(inspection):
    """Recorded Pass/Fail results that used equipment; visual checks have no asset or calibration."""
    return [
        item for item in recorded_measurements(inspection)
        if str(item.measurement_type or "").strip().casefold() != VISUAL_MEASUREMENT_TYPE
    ]


def measurement_gauges(measurement):
    """One evidence record per gauge used: the measurement itself, plus its indicator for a two-gauge check.

    The indicator's record is a copy whose gauge/calibration fields hold the indicator's evidence, so
    asset lists and certificate lookups treat both gauges alike.
    """
    gauges = [measurement]
    if str(measurement.measurement_type or "").strip().casefold() == TWO_GAUGE_MEASUREMENT_TYPE:
        indicator = SimpleNamespace(**vars(measurement))
        for field, source in INDICATOR_EVIDENCE_FIELDS.items():
            setattr(indicator, field, getattr(measurement, source, "") or "")
        gauges.append(indicator)
    return gauges


def gauge_uses(inspection):
    """Every gauge behind the batch's recorded results, one entry per gauge per result."""
    return [gauge for item in gauged_measurements(inspection) for gauge in measurement_gauges(item)]


def default_report_path(source_path, inspection):
    po_number = inspection.batch.po_number or inspection.batch.batch_id
    if " INSPECTION PO " in source_path.stem:
        name = source_path.stem.replace(" INSPECTION PO ", " INSPECTION REPORT PO ", 1)
    else:
        name = f"{inspection.batch.part_number} INSPECTION REPORT PO {po_number} - QTY {inspection.batch.expected_quantity}"
    return source_path.with_name(f"{name}.pdf")


def default_summary_report_path(source_path, inspection):
    report = default_report_path(source_path, inspection)
    return report.with_name(report.name.replace(" INSPECTION REPORT PO ", " INSPECTION SUMMARY REPORT PO ", 1))


def default_asset_report_path(source_path, inspection):
    report = default_report_path(source_path, inspection)
    return report.with_name(report.name.replace(" INSPECTION REPORT PO ", " ASSET LIST PO ", 1))


def is_full_report(path):
    import fitz

    try:
        with fitz.open(path) as document:
            return (document.metadata or {}).get("subject") == FULL_REPORT_SUBJECT
    except (OSError, RuntimeError, ValueError):
        return False
