import copy
from concurrent.futures import Future
from datetime import date, timedelta
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk
from uuid import uuid4

import pytest

from inspection_tools import asset_tags, db as metrology_db
from qms_common import database, measurement_accessory
from inspection_front_end import app
from inspection_front_end.gui import equipment_setup, inspection
from inspection_front_end.gui.in_process import InProcessFrame
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, InspectionPlan, InspectionWorkbook, Measurement,
    create_workbook, load_workbook_data,
)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    database_path = database.create_database_file(tmp_path / "test.sqlite3")
    monkeypatch.setattr(database, "_database_path", database_path)
    monkeypatch.setattr(measurement_accessory, "_registration", None)
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    ids = {tag: str(uuid4()) for tag in ("CAL-1", "CAL-2", "HEIGHT-1", "RETIRED", "OVERDUE")}
    with database.open_connection() as connection:
        metrology_db.initialize_schema(connection)
        metrology_db.has_inventory_schema(connection)
        asset_tags.ensure_schema(connection)
        for tag, asset_id in ids.items():
            connection.execute(
                "INSERT INTO inspection_tools "
                "(id, name, category, asset_tag, status, next_calibration_due_on, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    asset_id, f"Gauge {tag}", "Height Gauge" if tag == "HEIGHT-1" else "Caliper", tag,
                    "retired" if tag == "RETIRED" else "serviceable",
                    (date.today() + timedelta(days=-1 if tag == "OVERDUE" else 30)).isoformat(),
                    date.today().isoformat(), date.today().isoformat(),
                ),
            )
        connection.execute(
            "INSERT INTO metrology_tag_aliases (tag, tool_id) VALUES (?, ?)",
            ("OLD-CAL", ids["CAL-1"]),
        )
    plan = InspectionPlan(part_number="TEST", characteristics=[
        Characteristic(1, description="Diameter", nominal=1, units="mm",
                       inspection_method="Caliper", asset_tag="OLD-CAL"),
        Characteristic(2, description="Length", nominal=2, units="mm", inspection_method="Caliper"),
        Characteristic(3, description="Height", nominal=3, units="mm",
                       inspection_method="Height Gauge", asset_tag="HEIGHT-1", asset_id=ids["HEIGHT-1"]),
    ])
    batch = Batch("TEST", part_number="TEST")
    history = Measurement(
        "M-1", "TEST", "TEST-000", 1, raw_measurement=1, final_measurement=1, result="PASS",
        gauge_equipment="OLD-CAL", asset_id=ids["CAL-1"], equipment_name="Historical gauge name",
        calibration_certificate_number="HISTORICAL-CERT",
    )
    path = create_workbook(tmp_path / "job.xlsx", InspectionWorkbook(plan, batch, measurements=[history]))
    root = tk.Tk()
    root.geometry("1000x800+0+0")
    errors = []
    root.report_callback_exception = lambda *error: errors.append(error)
    yield SimpleNamespace(root=root, plan=plan, batch=batch, path=path, ids=ids, history=history)
    root.destroy()
    assert not errors


def frame_for(setup):
    frame = inspection.InspectionFrame(setup.root)
    frame.pack(fill="both", expand=True)
    frame.set_job(setup.plan, setup.batch, setup.path)
    setup.root.update()
    return frame


def select_asset(dialog, rows, tag):
    dialog.tree.selection_set(*rows)
    dialog._selection_changed()
    option = next(option for option in dialog.choices if option["tag"] == tag)
    dialog.asset_var.set(option["display"])
    dialog._assign_selected()


def assign_all(dialog):
    select_asset(dialog, ("0", "1"), "CAL-2")


def test_review_lists_all_rows_preserves_uuid_and_alias_and_filters_bulk_choices(setup):
    plan = copy.deepcopy(setup.plan)
    plan.characteristics[2].asset_tag = "RETIRED"
    plan.characteristics[2].asset_id = setup.ids["RETIRED"]
    dialog = equipment_setup.EquipmentSetup(
        setup.root, plan.characteristics, requires_category=True, starting=True,
        save=lambda values: True, configure_devices=lambda parent: None,
    )
    try:
        assert len(dialog.tree.get_children()) == 3
        assert dialog.tree.set("0", "asset") == "CAL-1 - Gauge CAL-1"
        assert dialog.tree.set("0", "status") == "Ready"
        assert dialog.tree.set("1", "status") == "Not assigned"
        assert dialog.tree.set("2", "status") == "Asset not eligible"
        assert {option["tag"] for option in dialog.choices} == {"CAL-1", "CAL-2"}
        select_asset(dialog, ("0", "1"), "CAL-2")
        assert [item.asset_id for item in dialog.characteristics[:2]] == [setup.ids["CAL-2"]] * 2
        assert plan.characteristics[0].asset_tag == "OLD-CAL"
        assert plan.characteristics[1].asset_id == ""
        dialog.tree.selection_set("0", "2")
        dialog._selection_changed()
        assert dialog.choices == []
        assert str(dialog.asset_combo.cget("state")) == "disabled"
    finally:
        dialog.destroy()


def test_visual_checks_need_no_equipment_and_do_not_block_saving(setup, monkeypatch):
    saved, questions = [], []
    monkeypatch.setattr(equipment_setup.messagebox, "askyesno", lambda *a, **k: questions.append(a) or False)
    plan = copy.deepcopy(setup.plan)
    plan.characteristics[1].measurement_type = "visual"
    plan.characteristics[1].inspection_method = ""
    dialog = equipment_setup.EquipmentSetup(
        setup.root, plan.characteristics, requires_category=True, starting=True,
        save=lambda values: saved.append(values) or True, configure_devices=lambda parent: None,
    )
    try:
        assert dialog.tree.set("1", "status") == equipment_setup.VISUAL_STATUS
        dialog.tree.selection_set("1")
        dialog._selection_changed()
        assert dialog.choices == []
        dialog.save()
        assert saved and not questions
    finally:
        if dialog.winfo_exists():
            dialog.destroy()


def test_two_gauge_balloon_gets_its_own_indicator_row_and_saves_both_gauges(setup, monkeypatch):
    saved = []
    monkeypatch.setattr(equipment_setup.messagebox, "askyesno", lambda *a, **k: False)
    plan = copy.deepcopy(setup.plan)
    plan.characteristics[2].measurement_type = "twogauge"
    dialog = equipment_setup.EquipmentSetup(
        setup.root, plan.characteristics, requires_category=True, starting=True,
        save=lambda values: saved.append(copy.deepcopy(values)) or True, configure_devices=lambda parent: None,
    )
    try:
        assert dialog.tree.get_children() == ("0", "1", "2", "2-indicator")
        assert dialog.tree.set("2", "status") == "Ready"
        assert dialog.tree.set("2-indicator", "status") == "Indicator Method missing"
        dialog.characteristics[2].indicator_method = "Caliper"
        dialog._update_rows()
        select_asset(dialog, ("2-indicator",), "CAL-1")
        assert {option["tag"] for option in dialog.choices} == {"CAL-1", "CAL-2"}
        assign_all(dialog)
        assert dialog.tree.set("2-indicator", "status") == "Ready"
        dialog.save()
        assert saved
        height = saved[0][2]
        assert (height.asset_tag, height.asset_id) == ("HEIGHT-1", setup.ids["HEIGHT-1"])
        assert (height.indicator_asset_tag, height.indicator_asset_id) == ("CAL-1", setup.ids["CAL-1"])
        assert plan.characteristics[2].indicator_asset_id == ""
    finally:
        if dialog.winfo_exists():
            dialog.destroy()


def test_save_rechecks_eligibility_and_requires_confirmation_for_incomplete_assignments(setup, monkeypatch):
    saved, questions = [], []
    monkeypatch.setattr(equipment_setup.messagebox, "askyesno", lambda *a, **k: questions.append(a) or False)
    dialog = equipment_setup.EquipmentSetup(
        setup.root, setup.plan.characteristics, requires_category=True, starting=True,
        save=lambda values: saved.append(copy.deepcopy(values)) or True, configure_devices=lambda parent: None,
    )
    try:
        assign_all(dialog)
        with database.open_connection() as connection:
            connection.execute("UPDATE inspection_tools SET status='retired' WHERE id=?", (setup.ids["CAL-2"],))
        dialog.save()
        assert not saved and dialog.winfo_exists()
        assert dialog.tree.set("0", "status") == "Asset not eligible"
        assert "1, 2" in questions[0][1]
        dialog.clear_selected()
        monkeypatch.setattr(equipment_setup.messagebox, "askyesno", lambda *a, **k: True)
        dialog.save()
        assert saved and dialog.saved
        assert saved[0][0].asset_id == saved[0][1].asset_id == ""
    finally:
        if dialog.winfo_exists():
            dialog.destroy()


def test_equipment_review_saves_once_before_start_preserves_history_and_reopens_only_for_new_job(setup, monkeypatch):
    frame = frame_for(setup)
    tree = ttk.Treeview(
        setup.root, columns=("number", "asset_tag", "asset_id", "indicator_asset_tag", "indicator_asset_id"),
    )
    for characteristic in setup.plan.characteristics:
        tree.insert("", "end", iid=str(characteristic.balloon),
                    values=(characteristic.balloon, characteristic.asset_tag, characteristic.asset_id))
    frame.plan_frame = SimpleNamespace(tree=tree)
    saves, reviews = [], []
    original_save = inspection.save_workbook_data

    def save(path, workbook):
        saves.append(path)
        return original_save(path, workbook)

    def review(dialog):
        reviews.append(dialog)
        assert frame.state == "Equipment Setup"
        assert not frame.active
        assign_all(dialog)
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(inspection, "save_workbook_data", save)
    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", review)
    frame.start_inspection()
    assert frame.active and frame._equipment_reviewed
    workbook = load_workbook_data(setup.path)
    assert [item.asset_id for item in workbook.plan.characteristics] == [
        setup.ids["CAL-2"], setup.ids["CAL-2"], setup.ids["HEIGHT-1"],
    ]
    assert workbook.measurements == [setup.history]
    assert len(saves) == 1
    assert tree.set("2", "asset_id") == setup.ids["CAL-2"]
    frame.start_inspection()
    frame.pause_inspection()
    frame.start_next_part()
    frame.start_inspection()
    assert len(reviews) == 1
    frame.set_job(setup.plan, setup.batch, setup.path)
    frame.start_inspection()
    assert len(reviews) == 2


def test_cancel_discards_staged_choices_and_assign_button_retries_before_start(setup, monkeypatch):
    frame = frame_for(setup)
    before = setup.path.read_bytes()
    original = copy.deepcopy(setup.plan)

    def cancel(dialog):
        assign_all(dialog)
        dialog.destroy()
        return False

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", cancel)
    frame.start_inspection()
    assert not frame.active and not frame._equipment_reviewed
    assert setup.plan == original and setup.path.read_bytes() == before
    assert "cancelled" in frame.progress_var.get()
    assert str(frame.equipment_button.cget("state")) == "normal"

    def save(dialog):
        assign_all(dialog)
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", save)
    frame.equipment_button.invoke()
    assert frame.active and frame._equipment_reviewed


def test_save_failure_keeps_review_open_and_does_not_apply_assignments_or_start(setup, monkeypatch):
    frame = frame_for(setup)
    before = setup.path.read_bytes()
    original = copy.deepcopy(setup.plan)
    errors = []
    real_save = inspection.save_workbook_data

    def unavailable(*args):
        raise PermissionError("Workbook is open in Excel")

    monkeypatch.setattr(inspection, "save_workbook_data", unavailable)
    monkeypatch.setattr(inspection.messagebox, "showerror", lambda *a, **k: errors.append(a))

    def review(dialog):
        assign_all(dialog)
        dialog.save()
        assert not dialog.saved and dialog.winfo_exists()
        assert not frame.active and not frame._equipment_reviewed
        assert setup.plan == original and setup.path.read_bytes() == before
        monkeypatch.setattr(inspection, "save_workbook_data", real_save)
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", review)
    frame.start_inspection()
    assert "Excel" in errors[0][1]
    assert frame.active
    assert load_workbook_data(setup.path).plan.characteristics[0].asset_id == setup.ids["CAL-2"]


def test_equipment_batch_save_keeps_measurements_queued_before_review(setup, monkeypatch):
    frame = frame_for(setup)
    workbook = copy.deepcopy(frame._job_workbook())
    pending = copy.deepcopy(setup.history)
    pending.measurement_id, pending.part_id = "M-2", "TEST-001"
    workbook.measurements.append(pending)
    frame._queue_workbook_save(workbook)

    def review(dialog):
        assign_all(dialog)
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", review)
    frame.start_inspection()
    saved = load_workbook_data(setup.path)
    assert saved.measurements == [setup.history, pending]
    assert saved.plan.characteristics[1].asset_id == setup.ids["CAL-2"]
    assert frame._save_future is None


@pytest.mark.parametrize("stock", [False, True])
def test_in_process_review_is_temporary_and_does_not_restart_when_returning_to_tab(setup, monkeypatch, stock):
    screen = InProcessFrame(setup.root, plan_provider=lambda: setup.plan)
    screen.pack()
    if not stock:
        screen.set_job(setup.plan, setup.batch, setup.path)
    before = setup.path.read_bytes()
    original = copy.deepcopy(setup.plan)
    reviews = []

    def review(dialog):
        reviews.append(dialog)
        assert not dialog.requires_category
        select_asset(dialog, ("0", "1", "2"), "CAL-2")
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", review)
    monkeypatch.setattr(inspection, "save_workbook_data", lambda *args: pytest.fail("In Process must not save"))
    screen.start_inspection()
    screen.start_inspection()
    assert len(reviews) == 1
    assert screen.inspection.active
    assert all(item.asset_id == setup.ids["CAL-2"] for item in screen.inspection.plan.characteristics)
    assert setup.plan == original and setup.path.read_bytes() == before


def test_in_process_cancel_then_assign_button_initializes_temporary_results(setup, monkeypatch):
    screen = InProcessFrame(setup.root)
    screen.pack()
    screen.set_job(setup.plan, setup.batch, setup.path)

    def cancel(dialog):
        dialog.destroy()
        return False

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", cancel)
    screen.start_inspection()
    assert not screen.inspection.active

    def review(dialog):
        assign_all(dialog)
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", review)
    screen.inspection.equipment_button.invoke()
    assert screen.inspection.active
    labels = [child.cget("text") for child in screen.results_content.winfo_children()]
    assert "Balloon" in labels and labels.count("PENDING") == 3


def test_module_setup_is_available_during_review_and_cancels_pending_capture_on_reopen(setup, monkeypatch):
    requests, cancelled, configured = [], [], []

    def capture(request):
        requests.append(request)
        future = Future()
        future.set_running_or_notify_cancel()
        return future

    provider = SimpleNamespace(api_version=1, accessory_id="simulator", name="Simulator",
                               acquisition_mode="latest", capture=capture, cancel=cancelled.append)
    measurement_accessory.register_accessory(
        provider, lambda parent, equipment: configured.append((parent, equipment)),
    )
    frame = frame_for(setup)

    def review(dialog):
        assign_all(dialog)
        dialog.setup_devices()
        assert frame.capture_controls.pending is None
        assert frame.state == "Equipment Setup"
        assert not frame.request_capture()
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", review)
    frame.start_inspection()
    setup.root.update()
    assert {item.asset_id for item in configured[0][1]} == {
        setup.ids["CAL-1"], setup.ids["CAL-2"], setup.ids["HEIGHT-1"],
    }
    resumed_position = frame.part_id_var.get(), frame.current_index
    assert frame.request_capture()
    assert requests[0].asset_id == setup.ids["CAL-2"]
    frame.equipment_button.invoke()
    assert cancelled == [requests[0].capture_id]
    assert len(configured) == 2
    assert (frame.part_id_var.get(), frame.current_index) == resumed_position


def test_completed_part_timer_cannot_advance_while_equipment_review_is_open(setup, monkeypatch):
    frame = frame_for(setup)
    frame.activate_job()
    frame.current_index = len(frame.characteristics)
    frame.state = "Complete"
    frame.continue_mode_var.set("Timer")
    setup.root.update()
    before = frame.part_id_var.get()

    def review(dialog):
        assert frame.next_part_callback_id is None
        frame._continue_after_timer()
        frame._handle_next_part_key(None)
        assert frame.part_id_var.get() == before
        dialog.destroy()
        return False

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", review)
    frame.assign_equipment()
    assert frame.part_id_var.get() == before
    assert frame.state == "Complete" and frame.next_part_callback_id is not None


def test_tab_workflow_opens_real_modal_once_and_resumes_after_review(setup, monkeypatch):
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    notebook = app.build_content(setup.root)
    notebook.pack(fill="both", expand=True)
    frame = next(notebook.nametowidget(tab) for tab in notebook.tabs()
                 if isinstance(notebook.nametowidget(tab), inspection.InspectionFrame))
    frame.set_job(setup.plan, setup.batch, setup.path)
    opened = []
    original_run = equipment_setup.EquipmentSetup.run

    def run(dialog):
        opened.append(dialog)
        timeout = dialog.after(1500, dialog.destroy)

        def finish():
            dialog.after_cancel(timeout)
            assign_all(dialog)
            dialog.save()

        dialog.after_idle(finish)
        return original_run(dialog)

    monkeypatch.setattr(equipment_setup.EquipmentSetup, "run", run)
    notebook.select(frame)
    setup.root.update()
    assert frame.active and len(opened) == 1
    notebook.select(0)
    setup.root.update()
    notebook.select(frame)
    setup.root.update()
    assert len(opened) == 1


def test_large_plan_scrolls_and_keeps_actions_visible_at_minimum_size(setup):
    characteristics = [
        Characteristic(index, description=f"Dimension {index}", inspection_method="Caliper")
        for index in range(1, 101)
    ]
    dialog = equipment_setup.EquipmentSetup(
        setup.root, characteristics, requires_category=True, starting=True,
        save=lambda values: True, configure_devices=lambda parent: None,
    )
    try:
        dialog.geometry("650x400")
        dialog.update()
        assert len(dialog.tree.get_children()) == 100
        dialog.tree.see("99")
        assert dialog.tree.yview()[1] == 1.0
        assert dialog.save_button.winfo_rootx() + dialog.save_button.winfo_width() <= (
            dialog.winfo_rootx() + dialog.winfo_width()
        )
        assert dialog.save_button.winfo_rooty() + dialog.save_button.winfo_height() <= (
            dialog.winfo_rooty() + dialog.winfo_height()
        )
    finally:
        dialog.destroy()
