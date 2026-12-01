from uuid import uuid4

import fitz
from PIL import Image
import pytest
import zxingcpp

from job_traveler.job_model import JobTraveler, TravelerOperationStep
from job_traveler.report_generator import default_report_filename, generate_report
from job_traveler.scanning import scan_payload, traveler_id_from_scan
from qms_common.company_profile import CompanyProfile


def test_traveler_filename_is_stable_and_identifies_distinct_jobs():
    from dataclasses import replace
    traveler = JobTraveler(
        job_id="12345678-1234-1234-1234-123456789012", part_number="PART", revision="A/A",
        po_number="78051",
    )
    name = default_report_filename(traveler)
    assert name == default_report_filename(traveler)
    assert "PART" in name and "78051" in name and "12345678" in name
    assert "/" not in name and "\\" not in name
    other = replace(traveler, job_id="87654321-1234-1234-1234-123456789012")
    assert default_report_filename(other) != name
    assert default_report_filename(replace(traveler, quantity=30)) == name


@pytest.mark.parametrize("suffix", ["", "\r\n", "\t"])
def test_traveler_payload_roundtrip(suffix):
    identity = str(uuid4())
    assert traveler_id_from_scan(scan_payload(identity) + suffix) == identity


@pytest.mark.parametrize("text", [
    "", "78051", "OPEN-ERP:CERT:" + str(uuid4()), "OPEN-ERP:TRAVELER:no-id",
    "OPEN-ERP:TRAVELER:" + uuid4().hex,
    "OPEN-ERP:TRAVELER:" + str(uuid4()) + ":extra",
])
def test_scan_rejects_non_traveler_or_malformed_payload(text):
    with pytest.raises(ValueError):
        traveler_id_from_scan(text)


def test_generated_pdf_has_readable_qr_and_retains_header_and_operations(tmp_path):
    traveler = JobTraveler(
        part_number="PART-1", revision="A/A", customer="Example", po_number="78051",
        quantity=8, due_date="2026-11-01",
        operation_steps=[TravelerOperationStep(op_type="Mill", description="Mill both sides")],
    )
    path = generate_report(
        traveler, tmp_path / "traveler.pdf", company=CompanyProfile(),
        component_requirements=[
            ("Manufactured", "COMP-100", "B", "16", "Job 12345678"),
            ("Purchased", "Fasteners", "", "8", "Received"),
        ],
    )
    with fitz.open(path) as document:
        assert len(document) == 1
        text = document[0].get_text()
        for expected in (
            "PART-1", "A/A", "78051", "Mill both sides", "Scan in Quality Builder Job Info",
            "COMP-100", "Fasteners", "Received",
        ):
            assert expected in text
        pixmap = document[0].get_pixmap(matrix=fitz.Matrix(3, 3))
        image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        decoded = zxingcpp.read_barcodes(image)
        assert len(decoded) == 1
        assert decoded[0].text == scan_payload(traveler.entity_id)
