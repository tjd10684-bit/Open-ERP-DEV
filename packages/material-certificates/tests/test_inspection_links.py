import os
from datetime import datetime, timedelta, timezone

import pytest
from openpyxl import Workbook

from material_certificates.inspection_links import (
    InspectionCertificateLink, InspectionLinkStore, rebuild, workbook_key,
)
from material_certificates.persistence import Certificate, CertificateStore
from qms_common import database, document_store
from qms_common.inspection_documents import SHEET_BATCH, SHEET_DOCUMENTS, SHEET_PLAN

JOBS = "100 CUSTOMERS/ACME - Acme Corp/PARTS/P-1/REV A/JOBS"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return document_store.setup_document_root(tmp_path / "ERP", database_path=path)


def register(root, name, *, pdf=None, **fields):
    source = root / "200 MATERIAL CERTS" / "2026" / f"{pdf or name}.pdf"
    source.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        source.write_bytes(f"%PDF {pdf or name}".encode())
    record, _ = CertificateStore.register(Certificate(cert_number=name, **fields), source,
                                          separate_material=pdf is not None)
    return record


def job_workbook(root, name, *documents, record_id="", batch_id="B-1", customer="Acme Corp"):
    """A job workbook in the shared layout: (document ID, link relative to the workbook's folder) pairs."""
    path = root / JOBS / name
    workbook = Workbook()
    plan = workbook.active
    plan.title = SHEET_PLAN
    for row, (label, value) in enumerate((("Part Number", "P-1"), ("Revision", "A"), ("Customer", customer)), 4):
        plan.cell(row, 1, label)
        plan.cell(row, 2, value)
    batch = workbook.create_sheet(SHEET_BATCH)
    batch.append(["Batch ID", "Part Number", "Revision", "PO Number", "Expected Quantity", "Inspection Date"])
    batch.append([batch_id, "P-1", "A", name.removesuffix(".xlsx"), 5, "2026-12-01"])
    sheet = workbook.create_sheet(SHEET_DOCUMENTS)
    sheet.append(["Document ID", "Batch ID", "Document Type", "File Name", "Relative Path", "Description"])
    for document_id, link in documents:
        sheet.append([document_id, batch_id, "Material Certificate", link.rsplit("/", 1)[-1], link, ""])
    if record_id:
        workbook.create_sheet("ERP Link")["B1"] = record_id
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


CERT_LINK = "../../../../../../200 MATERIAL CERTS/2026/"


def uses(record):
    return {(link.workbook_path.rsplit("/", 1)[-1], link.possible) for link in InspectionLinkStore.for_certificate(
        record.entity_id
    )}


def test_rebuild_matches_by_certificate_id_folder_place_or_contents(root):
    exact = register(root, "C-1", material="304")
    shared = register(root, "C-2", pdf="mill", material="316")
    other = register(root, "C-3", pdf="mill", material="17-4")
    legacy_copy = root / JOBS / "C-1 copy.pdf"
    legacy_copy.parent.mkdir(parents=True)
    legacy_copy.write_bytes(b"%PDF C-1")  # An older job copied the PDF beside its workbook.
    job_workbook(root, "PO-1.xlsx", (exact.entity_id, CERT_LINK + "C-1.pdf"), record_id="line-1")
    job_workbook(root, "PO-2.xlsx", ("D-0001", "C-1 copy.pdf"))
    job_workbook(root, "PO-3.xlsx", ("D-0001", CERT_LINK + "mill.pdf"), customer="")
    job_workbook(root, "PO-4.xlsx", ("D-0001", "missing.pdf"))
    job_workbook(root, "PO-5.xlsx")
    job_workbook(root, "template.xlsx", batch_id=None)  # A blank Batch ID: a template, not a job.
    (root / JOBS / "~$PO-1.xlsx").write_bytes(b"lock")
    (root / JOBS / "broken.xlsx").write_bytes(b"not a workbook")
    recycled = job_workbook(root, "PO-6.xlsx", (exact.entity_id, ""))
    (root / ".open-erp-recycle").mkdir(exist_ok=True)
    recycled.replace(root / ".open-erp-recycle" / "PO-6.xlsx")

    result = rebuild(root)

    assert (result.workbooks, result.linked, result.possible, result.unmatched) == (5, 2, 1, 1)
    assert result.unreadable == [JOBS + "/broken.xlsx"]
    assert uses(exact) == {("PO-1.xlsx", False), ("PO-2.xlsx", False)}
    assert uses(shared) == uses(other) == {("PO-3.xlsx", True)}
    first = next(link for link in InspectionLinkStore.for_certificate(exact.entity_id) if link.record_id)
    assert (first.workbook_path, first.record_id, first.po_number, first.customer) == (
        JOBS + "/PO-1.xlsx", "line-1", "PO-1", "Acme Corp",
    )
    assert (first.part_number, first.revision, first.quantity, first.inspection_date) == ("P-1", "A", 5, "2026-12-01")
    # Without a customer in the plan, the customer folder names it.
    assert InspectionLinkStore.for_certificate(shared.entity_id)[0].customer == "Acme Corp"


def test_save_job_records_replace_the_workbook_and_job_and_outlast_an_older_file(root):
    first, second = register(root, "C-1"), register(root, "C-2")
    path = job_workbook(root, "PO-1.xlsx", (first.entity_id, CERT_LINK + "C-1.pdf"), record_id="line-1")
    rebuild(root)
    assert uses(first) == {("PO-1.xlsx", False)}

    # The job moved and its new workbook names another certificate: one Save Job replaces both rows.
    InspectionLinkStore.record(InspectionCertificateLink(
        workbook_path=JOBS.replace("/", "\\") + "\\moved\\PO-1.xlsx", certificate_id=second.entity_id,
        record_id="line-1",
    ))
    assert uses(first) == set()
    assert [link.workbook_path for link in InspectionLinkStore.for_certificate(second.entity_id)] == [
        JOBS + "/moved/PO-1.xlsx",
    ]

    # Rebuild re-reads the old file, but a Save Job recorded after the file changed knows better.
    InspectionLinkStore.record(InspectionCertificateLink(JOBS + "/PO-1.xlsx", second.entity_id, "line-1"))
    rebuild(root)
    assert uses(first) == set() and uses(second) == {("PO-1.xlsx", False)}
    later = (datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()
    os.utime(path, (later, later))
    rebuild(root)
    assert uses(first) == {("PO-1.xlsx", False)} and uses(second) == set()

    # A Save Job without material clears the workbook; a workbook Rebuild cannot find keeps its rows.
    InspectionLinkStore.record(InspectionCertificateLink(JOBS + "/PO-1.xlsx", "", "line-1"))
    assert uses(first) == set()
    InspectionLinkStore.record(InspectionCertificateLink("100 CUSTOMERS/other PC/PO-9.xlsx", first.entity_id))
    rebuild(root)
    assert ("PO-9.xlsx", False) in uses(first)


@pytest.mark.parametrize("path", ["", "C:/ERP/job.xlsx", "/srv/job.xlsx", "../job.xlsx", "a/../../job.xlsx",
                                  "job.pdf", "C:job.xlsx"])
def test_workbook_paths_stay_inside_the_document_folder(path):
    with pytest.raises(ValueError):
        workbook_key(path)


def test_recording_an_unknown_certificate_is_refused(root):
    with pytest.raises(ValueError, match="not in the Material Library"):
        InspectionLinkStore.record(InspectionCertificateLink(JOBS + "/PO-1.xlsx", "no-such-certificate"))
