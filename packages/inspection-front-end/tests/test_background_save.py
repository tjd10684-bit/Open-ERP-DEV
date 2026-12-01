import copy
import tkinter as tk

import pytest

from inspection_front_end.gui import inspection
from inspection_front_end.modules import excel_storage
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, InspectionPlan, InspectionWorkbook, create_workbook, file_signature,
    load_workbook_data, save_workbook_in_background, wait_for_background_save,
)


def test_background_writes_run_in_order_and_reads_wait_for_them(tmp_path):
    job = create_workbook(tmp_path / "job.xlsx", InspectionWorkbook(InspectionPlan("P"), Batch("B")))
    data = load_workbook_data(job)
    futures = []
    for number in range(3):
        data = copy.deepcopy(data)
        data.batch.notes = f"v{number}"
        futures.append(save_workbook_in_background(job, data))

    assert load_workbook_data(job).batch.notes == "v2"
    assert futures[-1].result() == file_signature(job)


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    root = tk.Tk()
    root.withdraw()
    plan = InspectionPlan("P", characteristics=[Characteristic(1), Characteristic(2)])
    batch = Batch("B")
    job = create_workbook(tmp_path / "job.xlsx", InspectionWorkbook(plan, batch))
    screen = inspection.InspectionFrame(root)
    screen.set_job(plan, batch, job)
    screen.activate_job()
    yield screen, job
    root.destroy()


def _settle(screen, job):
    wait_for_background_save(job)
    screen._check_workbook_save()


def test_measurements_reuse_the_workbook_in_memory(frame, monkeypatch):
    screen, job = frame
    reads = []
    original = inspection.load_workbook_data
    monkeypatch.setattr(inspection, "load_workbook_data", lambda path: reads.append(path) or original(path))

    assert screen.record_measurement(screen.characteristics[0], None, "SKIP")
    assert screen.record_measurement(screen.characteristics[1], None, "SKIP")

    assert len(reads) == 1
    assert [m.balloon for m in load_workbook_data(job).measurements] == [1, 2]
    _settle(screen, job)
    data = load_workbook_data(job)
    data.batch.notes = "edited elsewhere"
    excel_storage.save_workbook_data(job, data)
    assert screen.record_measurement(screen.characteristics[0], None, "SKIP")
    assert len(reads) == 2  # the file changed, so it was read again
    assert load_workbook_data(job).batch.notes == "edited elsewhere"


@pytest.mark.parametrize("retry", [False, True])
def test_failed_background_write_is_reported_and_caught_up(frame, monkeypatch, retry):
    screen, job = frame
    write = excel_storage._save_workbook_now
    failures = [PermissionError("open in Excel")]
    monkeypatch.setattr(
        excel_storage, "_save_workbook_now",
        lambda path, data: (_ for _ in ()).throw(failures.pop()) if failures else write(path, data),
    )
    asked = []
    monkeypatch.setattr(inspection.messagebox, "askretrycancel", lambda *a, **k: asked.append(a[1]) or retry)

    assert screen.record_measurement(screen.characteristics[0], None, "SKIP")
    _settle(screen, job)
    assert len(asked) == 1 and "open in Excel" in asked[0] and "next measurement" in asked[0]
    assert screen.has_unsaved_changes() is not retry
    assert len(load_workbook_data(job).measurements) == (1 if retry else 0)

    assert screen.record_measurement(screen.characteristics[1], None, "SKIP")
    _settle(screen, job)
    assert not screen.has_unsaved_changes()
    assert [m.balloon for m in load_workbook_data(job).measurements] == [1, 2]


def test_leaving_a_job_with_unsaved_results_asks_before_discarding(frame, monkeypatch):
    screen, job = frame
    monkeypatch.setattr(
        excel_storage, "_save_workbook_now", lambda *a: (_ for _ in ()).throw(PermissionError("locked"))
    )
    asked = []
    monkeypatch.setattr(inspection.messagebox, "askretrycancel", lambda *a, **k: asked.append(a[1]) or False)
    assert screen.record_measurement(screen.characteristics[0], None, "SKIP")
    _settle(screen, job)

    screen.clear_job()

    assert len(asked) == 2 and "discards" in asked[1]
    assert not screen.has_unsaved_changes()
