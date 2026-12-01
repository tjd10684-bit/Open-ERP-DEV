import fitz
import pytest

from invoicing.invoice_model import Invoice
from invoicing.report_generator import generate_report as invoice_report
from job_traveler.job_model import JobTraveler, TravelerOperationStep
from job_traveler.report_generator import generate_report as traveler_report
from quote_builder.quote_model import Quote, QuoteLineItem
from quote_builder.report_generator import generate_report as quote_report
from inspection_front_end.modules import report_generator as inspection_reports
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, InspectionPlan, InspectionWorkbook, Measurement, Part, create_workbook,
)
from qms_common import database
from qms_common.company_profile import CompanyProfile, save_company_profile


@pytest.mark.parametrize("color", ["#1234CD", "#FFFF00"])
def test_generated_report_bars_headers_and_header_text_use_saved_company_color(tmp_path, monkeypatch, color):
    database_path = database.create_database_file(tmp_path / "suite.sqlite3")
    monkeypatch.setattr(database, "_database_path", database_path)
    company = CompanyProfile(report_color=color)
    save_company_profile(company, database_path)
    quote = Quote(quote_number="Q1", line_items=[QuoteLineItem(part_number="PART", quantity=1)])
    traveler = JobTraveler(
        part_number="PART", operation_steps=[TravelerOperationStep(op_type="Mill", description="Cut")],
    )
    invoice = Invoice(invoice_number="INV1", customer="Customer")
    invoice.add_line_item("line", "PART", "A", 1, 10)
    statuses = ["PASS", "FAIL", "SKIP", "INCOMPLETE", "PENDING"]
    inspection = InspectionWorkbook(
        plan=InspectionPlan(part_number="PART", characteristics=[Characteristic(balloon=1, nominal=1)]),
        batch=Batch(batch_id="batch", expected_quantity=5),
        parts=[Part(part_id=status, batch_id="batch") for status in statuses],
        measurements=[Measurement(measurement_id=status, batch_id="batch", part_id=status,
                                  balloon=1, final_measurement=1, result=status) for status in statuses],
    )
    workbook = create_workbook(tmp_path / "inspection.xlsx", inspection)
    paths = [
        quote_report(quote, tmp_path / "quote.pdf"),
        traveler_report(traveler, tmp_path / "traveler.pdf"),
        invoice_report(invoice, None, tmp_path / "invoice.pdf"),
        inspection_reports.generate_report(workbook, tmp_path / "inspection.pdf"),
    ]
    expected = tuple(int(color[index:index + 2], 16) / 255 for index in (1, 3, 5))
    for path in paths:
        with fitz.open(path) as document:
            drawings = [drawing for page in document for drawing in page.get_drawings()]
            assert any(d["color"] == pytest.approx(expected, abs=.00001) for d in drawings if d["color"])
            assert any(d["fill"] == pytest.approx(expected, abs=.00001) for d in drawings if d["fill"])
            assert not any(
                d["fill"] == pytest.approx((215 / 255, 25 / 255, 32 / 255), abs=.00001)
                for d in drawings if d["fill"]
            )
            header_color = int(company.header_text_color[1:], 16)
            for page in document:
                headers = [d["rect"] for d in page.get_drawings()
                           if d["fill"] and d["fill"] == pytest.approx(expected, abs=.00001)]
                spans = [span for block in page.get_text("dict")["blocks"] if "lines" in block
                         for line in block["lines"] for span in line["spans"]]
                header_spans = [s for s in spans if any(rect.contains(fitz.Rect(s["bbox"])) for rect in headers)]
                if headers:
                    assert header_spans
                    assert all(s["color"] == header_color for s in header_spans)
    with fitz.open(paths[-1]) as document:
        fills = [d["fill"] for page in document for d in page.get_drawings() if d["fill"]]
        for status, hex_color in [("PASS", "#39B54A"), ("FAIL", "#D93636"),
                                  ("SKIP", "#F6D365"), ("INCOMPLETE", "#F6D365"),
                                  ("PENDING", "#D9D9D9")]:
            assert inspection_reports._result_color(status) == hex_color
            rgb = tuple(int(hex_color[index:index + 2], 16) / 255 for index in (1, 3, 5))
            if status != "PENDING":
                assert any(fill == pytest.approx(rgb, abs=.00001) for fill in fills)
