from dataclasses import asdict, is_dataclass
from types import SimpleNamespace

from openpyxl import load_workbook
import pytest

from inspection_front_end.modules import asset_report, asset_traceability, excel_storage, report_generator, report_paths
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, Document, InspectionPlan, InspectionWorkbook, Measurement, Part, create_workbook,
)
from job_traveler import inspection_documents as packet
from qms_common import inspection_documents as shared


def normalized(value):
    if is_dataclass(value):
        return normalized(asdict(value))
    if isinstance(value, SimpleNamespace):
        return normalized(vars(value))
    if isinstance(value, dict):
        return {key: normalized(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalized(item) for item in value]
    return value


@pytest.fixture
def workbook(tmp_path):
    path = tmp_path / "part INSPECTION PO RELEASE-R01 - QTY 2.xlsx"
    create_workbook(path, InspectionWorkbook(
        plan=InspectionPlan(
            part_number="PART", revision="A", customer="Customer", inspection_pdf="drawing.pdf",
            characteristics=[Characteristic(1, description="Width", nominal=1, asset_tag="GAUGE",
                                            drawing_callout="=1 ± .000 REF", manual_limits=True)],
        ),
        batch=Batch("batch", part_number="PART", revision="A", po_number="RELEASE-R01", expected_quantity=2,
                    parts_cut=40, finished_pieces=0),
        parts=[Part("P1", "batch", part_sequence=1)],
        measurements=[
            Measurement(
                "M1", "batch", "P1", 1, input_a=1, final_measurement=1, result="PASS",
                gauge_equipment="GAUGE", calibration_event_id="event",
                calibration_certificate_path="quality/certificate.pdf",
            ),
            Measurement("M2", "other-batch", "P1", 1, result="FAIL"),
            Measurement("M3", "batch", "P1", 1, result="SKIP"),
        ],
        documents=[Document(
            "D1", "batch", "material_cert", "material.pdf", "../material.pdf",
            supplier="Mill", material_class="STEEL", material_subclass="A36", material="=2 inch plate",
            heat_number="00123", material_tag="A36 PLATE",
        )],
    ))
    return path


@pytest.mark.parametrize("legacy", [False, True])
def test_inspection_and_packet_share_complete_projection_and_model_types(workbook, legacy):
    if legacy:
        saved = load_workbook(workbook)
        measurements = saved["Measurements"]
        measurements.delete_cols(6, 3)
        saved["Documents"].delete_cols(7, 6)
        saved["Batch"].delete_cols(11, 2)
        characteristics = saved["Characteristics"]
        plan = saved["Inspection Plan"]
        for row in range(2, characteristics.max_row + 1):
            for column in range(1, 15):
                plan.cell(row + 12, column).value = characteristics.cell(row, column).value
        characteristics.delete_rows(2, characteristics.max_row)
        saved.save(workbook)
        saved.close()
    inspection = excel_storage.load_batch_if_present(workbook)
    projection = packet.load_batch_if_present(workbook)
    assert isinstance(inspection, InspectionWorkbook)
    assert isinstance(inspection.plan, InspectionPlan)
    assert isinstance(inspection.plan.characteristics[0], Characteristic)
    width = inspection.plan.characteristics[0]
    assert (width.drawing_callout, width.manual_limits) == (("", False) if legacy else ("=1 ± .000 REF", True))
    assert isinstance(inspection.batch, Batch)
    assert (inspection.batch.parts_cut, inspection.batch.finished_pieces) == ((None, None) if legacy else (40, 0))
    assert isinstance(inspection.parts[0], Part)
    assert isinstance(inspection.measurements[0], Measurement)
    assert isinstance(inspection.documents[0], Document)
    doc = inspection.documents[0]
    assert (doc.supplier, doc.material_class, doc.material_subclass, doc.material, doc.heat_number, doc.material_tag) == (
        ("", "", "", "", "", "") if legacy else ("Mill", "STEEL", "A36", "=2 inch plate", "00123", "A36 PLATE")
    )
    if not legacy:
        saved = load_workbook(workbook, data_only=True)
        assert saved["Documents"]["J2"].value == doc.material
        assert saved["Characteristics"]["U2"].value == width.drawing_callout
        saved.close()
    assert normalized(inspection) == normalized(projection)
    assert excel_storage.linked_pdf_paths(workbook) == packet.linked_pdf_paths(workbook) == [
        workbook.parent / "drawing.pdf", (workbook.parent / ".." / "material.pdf").resolve(),
    ]
    assert normalized(asset_report.gauged_measurements(inspection)) == normalized(
        packet.gauged_measurements(projection)
    )
    for source in (workbook, workbook.with_name("legacy batch.xlsx")):
        assert report_paths.default_report_path(source, inspection) == packet.default_report_path(source, projection)
        assert asset_report.default_asset_report_path(source, inspection) == packet.default_asset_report_path(
            source, projection,
        )


@pytest.mark.parametrize("cut,finished,reason", [
    (2.5, 1, "whole number"), (2, -1, "negative"), (2, 3, "cannot exceed"),
])
def test_invalid_production_counts_do_not_replace_the_workbook(workbook, cut, finished, reason):
    original = workbook.read_bytes()
    inspection = excel_storage.load_workbook_data(workbook)
    inspection.batch.parts_cut, inspection.batch.finished_pieces = cut, finished
    with pytest.raises(excel_storage.ExcelStorageError, match=reason):
        excel_storage.save_workbook_data(workbook, inspection)
    assert workbook.read_bytes() == original

    saved = load_workbook(workbook)
    saved["Batch"]["K2"], saved["Batch"]["L2"] = cut, finished
    saved.save(workbook)
    saved.close()
    with pytest.raises(excel_storage.ExcelStorageError, match=reason):
        excel_storage.load_workbook_data(workbook)


@pytest.mark.parametrize("damage,expected", [
    ("sheet", "Workbook is missing required sheet: Parts"),
    ("batch", "Batch sheet must contain a Batch ID in row 2."),
    ("quantity", "Invalid integer in 'Expected Quantity': 'bad'"),
    ("characteristic", "Invalid integer in 'Balloon': 'bad'"),
    ("part", "Invalid integer in 'Part Sequence': 'bad'"),
    ("measurement", "Invalid integer in 'Balloon': 'bad'"),
    ("number", "Invalid number in 'Input A': 'bad'"),
])
def test_inspection_and_packet_share_exact_validation(workbook, damage, expected):
    saved = load_workbook(workbook)
    if damage == "sheet":
        del saved["Parts"]
    else:
        sheet, column = {
            "batch": ("Batch", 1), "quantity": ("Batch", 5),
            "characteristic": ("Characteristics", 1), "part": ("Parts", 4),
            "measurement": ("Measurements", 4), "number": ("Measurements", 6),
        }[damage]
        saved[sheet].cell(2, column).value = None if damage == "batch" else "bad"
    saved.save(workbook)
    saved.close()
    for reader in (excel_storage.load_batch_if_present, packet.load_batch_if_present):
        with pytest.raises(excel_storage.ExcelStorageError) as error:
            reader(workbook)
        assert str(error.value) == expected


def test_contract_exports_are_shared_not_independent_rules():
    assert packet.load_batch_if_present is shared.load_batch_if_present
    assert excel_storage.linked_pdf_paths is packet.linked_pdf_paths is shared.linked_pdf_paths
    assert asset_traceability.certificate_link is packet.certificate_link is shared.certificate_link
    assert report_paths.default_report_path is packet.default_report_path is shared.default_report_path
    assert report_paths.default_summary_report_path is shared.default_summary_report_path
    assert asset_report.default_asset_report_path is packet.default_asset_report_path is shared.default_asset_report_path
    assert asset_report.gauged_measurements is packet.gauged_measurements is shared.gauged_measurements
    assert report_generator.is_full_report is packet.is_full_report is shared.is_full_report
    assert report_generator.FULL_REPORT_SUBJECT == shared.FULL_REPORT_SUBJECT
    assert report_generator.SUMMARY_REPORT_SUBJECT == shared.SUMMARY_REPORT_SUBJECT
