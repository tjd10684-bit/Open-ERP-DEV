import copy
import tkinter as tk

import pytest

from inspection_front_end.gui import inspection
from inspection_front_end.modules import excel_storage
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, ExcelStorageError, InspectionPlan, InspectionWorkbook, create_workbook, file_signature,
    load_workbook_data, save_workbook_data, save_workbook_in_background, wait_for_background_save,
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


def test_background_recovery_write_rejects_changed_workbook(tmp_path):
    job = create_workbook(tmp_path / "job.xlsx", InspectionWorkbook(InspectionPlan("P"), Batch("B")))
    original = load_workbook_data(job)
    signature = file_signature(job)
    newer = copy.deepcopy(original)
    newer.batch.notes = "Changed elsewhere"
    save_workbook_data(job, newer)
    write = save_workbook_in_background(job, original, expected_signature=signature)
    with pytest.raises(ExcelStorageError, match="changed"):
        write.result(timeout=10)
    assert load_workbook_data(job).batch.notes == "Changed elsewhere"


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    root = tk.Tk()
    root.withdraw()
    plan = InspectionPlan("P", characteristics=[
        Characteristic(1, measurement_type="visual"), Characteristic(2, measurement_type="visual"),
    ])
    batch = Batch("B")
    job = create_workbook(tmp_path / "job.xlsx", InspectionWorkbook(plan, batch))
    screen = inspection.InspectionFrame(root)
    screen.set_job(plan, batch, job)
    screen.activate_job()
    yield screen, job
    root.destroy()


def _settle(screen, job):
    wait_for_background_save(job)
    screen.after_cancel(screen._save_poll_id)  # Run the scheduled poll here, not a second time later.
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


@pytest.mark.parametrize("status", ["In Progress", "PASS", "FAIL", "INCOMPLETE"])
def test_reopening_continues_saved_inspection_without_reusing_part_ids(frame, status):
    screen, job = frame
    assert screen.record_measurement(screen.characteristics[0], None, "PASS")
    if status != "In Progress":
        assert screen.record_measurement(screen.characteristics[1], None, "SKIP" if status == "INCOMPLETE" else status)
        assert screen._complete_current_part(status)
    saved = load_workbook_data(job)
    screen.destroy()

    resumed = inspection.InspectionFrame(screen.master)
    resumed.set_job(saved.plan, saved.batch, job)
    resumed.activate_job()

    assert resumed.part_id_var.get() == ("B-001" if status == "In Progress" else "B-002")
    assert resumed.current_index == (1 if status == "In Progress" else 0)
    assert len(load_workbook_data(job).measurements) == len(saved.measurements)
    assert resumed.record_measurement(resumed.characteristics[resumed.current_index], None, "PASS")
    updated = load_workbook_data(job)
    assert updated.measurements[:-1] == saved.measurements
    assert updated.measurements[-1].part_id == resumed.part_id_var.get()
    assert updated.measurements[-1].balloon == (2 if status == "In Progress" else 1)
    resumed.destroy()


def test_resume_finishes_a_part_if_closed_between_its_last_reading_and_completion(frame):
    screen, job = frame
    for characteristic in screen.characteristics:
        assert screen.record_measurement(characteristic, None, "PASS")
    saved = load_workbook_data(job)
    assert saved.parts[0].status == "In Progress"
    screen.destroy()

    resumed = inspection.InspectionFrame(screen.master)
    resumed.set_job(saved.plan, saved.batch, job)
    resumed.activate_job()
    assert resumed.part_id_var.get() == "B-001" and resumed.state == "Complete"
    updated = load_workbook_data(job)
    assert updated.parts[0].status == "PASS" and updated.measurements == saved.measurements
    resumed.start_next_part()
    assert resumed.part_id_var.get() == "B-002"
    resumed.destroy()


def test_resume_after_remeasurement_skips_already_recorded_part_ids(frame):
    screen, job = frame
    for part_id in ("B-001", "B-002"):
        screen.part_id_var.set(part_id)
        for characteristic in screen.characteristics:
            assert screen.record_measurement(characteristic, None, "PASS")
        assert screen._complete_current_part("PASS")
    screen.part_id_var.set("B-001")
    assert screen.record_measurement(screen.characteristics[0], None, "PASS")
    saved = load_workbook_data(job)
    screen.destroy()

    resumed = inspection.InspectionFrame(screen.master)
    resumed.set_job(saved.plan, saved.batch, job)
    resumed.activate_job()
    assert resumed.part_id_var.get() == "B-003" and resumed.current_index == 0
    assert load_workbook_data(job) == saved
    resumed.destroy()


def test_unreadable_workbook_does_not_restart_inspection_at_the_first_part(frame, monkeypatch):
    screen, job = frame
    screen.destroy()
    job.write_bytes(b"unreadable workbook")
    errors = []
    monkeypatch.setattr(inspection.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    resumed = inspection.InspectionFrame(screen.master)
    resumed.set_job(screen.plan, screen.batch, job)
    resumed.activate_job()
    assert errors[0][0] == "Resume Inspection"
    assert not resumed.active and resumed.state == "Ready"
    assert "Could not resume" in resumed.progress_var.get()
    assert job.read_bytes() == b"unreadable workbook"
    resumed.destroy()


def test_in_process_does_not_resume_or_change_saved_final_inspection(frame):
    from inspection_front_end.gui.in_process import _InProcessInspectionFrame

    screen, job = frame
    assert screen.record_measurement(screen.characteristics[0], None, "PASS")
    saved = load_workbook_data(job)
    temporary = _InProcessInspectionFrame(screen.master, lambda records: None)
    temporary.set_job(saved.plan, saved.batch, job)
    temporary.activate_job()
    assert temporary.part_id_var.get() == "B-001" and temporary.current_index == 0
    assert temporary.measurement_records == []
    assert load_workbook_data(job) == saved
    temporary.destroy()
