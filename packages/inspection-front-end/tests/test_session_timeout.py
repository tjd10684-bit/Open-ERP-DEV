import json
import tkinter as tk

import pytest

from qms_common.session import autosave
from inspection_front_end.modules.asset_traceability import AssetEvidence

from inspection_front_end.gui.inspection import InspectionFrame
from inspection_front_end.gui.job_info import JobInfoFrame
from inspection_front_end.gui.plan_setup import PlanSetupFrame
from inspection_front_end.modules.excel_storage import (
    Batch,
    Characteristic,
    InspectionPlan,
    InspectionWorkbook,
    create_workbook,
    load_workbook_data,
)


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


@pytest.fixture
def direct_job(tmp_path, monkeypatch):
    monkeypatch.setattr("inspection_front_end.gui.inspection.asset_evidence",
                        lambda *args, **kwargs: AssetEvidence(name="Test Gauge", asset_id="test-id", current_tag=args[0]))
    path = tmp_path / "job.xlsx"
    plan = InspectionPlan(
        part_number="1234-A",
        revision="B",
        customer="Acme",
        characteristics=[
            Characteristic(
                balloon=1,
                nominal=1.0,
                plus_tolerance=0.1,
                minus_tolerance=0.1,
                measurement_type="direct",
                asset_tag="TEST-1",
            )
        ],
    )
    batch = Batch(batch_id="PO-100", part_number="1234-A", revision="B", po_number="100", expected_quantity=1)
    create_workbook(path, InspectionWorkbook(plan=plan, batch=batch))
    return path, plan, batch


def test_untouched_plan_and_job_do_not_autosave(root):
    plan = PlanSetupFrame(root)
    inspection = InspectionFrame(root)
    job = JobInfoFrame(root, plan, inspection)

    assert autosave(plan) is None
    assert autosave(job) is None


def test_inspection_opens_on_job_info_with_remaining_tab_order_unchanged(root):
    from inspection_front_end.app import build_content

    notebook = build_content(root)
    root.update_idletasks()
    assert [notebook.tab(tab, "text") for tab in notebook.tabs()] == [
        "Job Info", "Inspection Plan", "In Process", "Inspection", "Results",
    ]
    assert notebook.tab(notebook.select(), "text") == "Job Info"


def test_loaded_inspection_record_does_not_autosave(root, direct_job, monkeypatch):
    from inspection_front_end.gui import inspection as inspection_module

    monkeypatch.setattr(inspection_module, "load_asset_tag_options", lambda: [])
    path, plan, batch = direct_job
    frame = InspectionFrame(root)
    frame.set_job(plan, batch, path)
    frame.activate_job()

    assert autosave(frame) is None


def test_valid_inspection_edit_autosaves_and_persists(root, direct_job, monkeypatch):
    from inspection_front_end.gui import inspection as inspection_module

    monkeypatch.setattr(inspection_module, "load_asset_tag_options", lambda: [])
    path, plan, batch = direct_job
    frame = InspectionFrame(root)
    frame.set_job(plan, batch, path)
    frame.activate_job()
    frame.chime_enabled_var.set(False)
    frame.input_var.set("1.05")

    result = autosave(frame)

    assert result.status == "saved"
    workbook = load_workbook_data(path)
    assert len(workbook.measurements) == 1
    assert workbook.measurements[0].raw_measurement == 1.05
    assert workbook.measurements[0].result == "PASS"


def test_invalid_inspection_edit_drafts_and_restores(root, direct_job, monkeypatch):
    from inspection_front_end.gui import inspection as inspection_module

    monkeypatch.setattr(inspection_module, "load_asset_tag_options", lambda: [])
    path, plan, batch = direct_job
    frame = InspectionFrame(root)
    frame.set_job(plan, batch, path)
    frame.activate_job()
    frame.input_var.set("not a number")

    result = autosave(frame)
    round_trip = json.loads(json.dumps(result.draft))

    assert result.status == "draft"
    assert round_trip["fields"]["input"] == "not a number"

    restored = InspectionFrame(root)
    restored.session_restore(round_trip)

    assert restored.input_var.get() == "not a number"
    assert restored.part_id_var.get() == frame.part_id_var.get()
    assert restored.has_unsaved_changes()
