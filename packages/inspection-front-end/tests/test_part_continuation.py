import json
import tkinter as tk
from types import SimpleNamespace

import pytest

from inspection_front_end.gui import inspection
from inspection_front_end.modules.asset_traceability import AssetEvidence
from inspection_front_end.modules.excel_storage import Batch, Characteristic, InspectionPlan


@pytest.fixture
def frame(monkeypatch):
    monkeypatch.setattr(inspection, "asset_evidence",
                        lambda *args, **kwargs: AssetEvidence(name="Test Gauge", asset_id="test-id", current_tag=args[0]))
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    root = tk.Tk()
    screen = inspection.InspectionFrame(root)
    screen.pack()
    plan = InspectionPlan(part_number="TEST", characteristics=[
        Characteristic(
            balloon=1, nominal=1, plus_tolerance=.1, minus_tolerance=.1, measurement_type="direct",
            asset_tag="TEST-1",
        ),
    ])
    screen.set_job(plan, Batch(batch_id="TEST", part_number="TEST"))
    screen.activate_job()
    root.update()
    yield screen
    root.destroy()


def complete(frame):
    frame.input_var.set("1")
    frame.evaluate_measurement()
    frame._cancel_scheduled_advance()
    frame._run_scheduled_characteristic_refresh()
    assert frame.state == "Complete"


def wait(root, milliseconds):
    done = tk.BooleanVar(master=root, value=False)
    root.after(milliseconds, lambda: done.set(True))
    root.wait_variable(done)


@pytest.mark.parametrize("key", ["<Return>", "<space>", "<Control-n>", "<Control-N>"])
@pytest.mark.parametrize("kind", ["direct", "indirect", "gonogo"])
def test_button_mode_accepts_real_keys_from_measurement_controls(frame, key, kind):
    frame.characteristics[0].measurement_type = kind
    frame.show_current_characteristic()
    if kind == "direct":
        complete(frame)
        target = frame.measurement_entry
    elif kind == "indirect":
        frame.input_a_var.set("2")
        frame.input_b_var.set("1")
        frame.evaluate_indirect_measurement()
        frame._cancel_scheduled_advance()
        frame._run_scheduled_characteristic_refresh()
        target = frame.input_b_entry
    else:
        frame.evaluate_go()
        frame._cancel_scheduled_advance()
        frame._run_scheduled_characteristic_refresh()
        target = frame.go_button
    assert frame.state == "Complete"
    assert frame.continue_mode_var.get() == "Button"
    assert frame.next_part_callback_id is None
    target.focus_force()
    frame.update()
    target.event_generate(key)
    frame.update()
    assert frame.part_id_var.get() == "TEST-002"
    assert frame.current_index == 0
    assert len(frame.measurement_records) == 1


@pytest.mark.parametrize("temporary", [False, True])
def test_ctrl_n_advances_once_per_press_and_cancels_the_next_part_timer(frame, temporary):
    root = frame.winfo_toplevel()
    if temporary:
        from inspection_front_end.gui.in_process import _InProcessInspectionFrame

        frame.pack_forget()
        screen = _InProcessInspectionFrame(root, lambda records: None)
        screen.pack()
        screen.set_job(frame.plan, frame.batch)
        screen.activate_job()
    else:
        screen = frame
    screen.continue_mode_var.set("Timer")
    complete(screen)
    screen.measurement_entry.focus_force()
    root.update()
    timer = screen.next_part_callback_id
    screen.measurement_entry.event_generate("<Control-n>")
    screen.measurement_entry.event_generate("<Control-n>")
    assert screen.part_id_var.get() == "TEST-002"
    assert screen.current_index == 0
    assert screen.next_part_callback_id is None
    assert timer not in root.tk.call("after", "info")
    complete(screen)
    screen.measurement_entry.event_generate("<Control-n>")
    assert screen.part_id_var.get() == "TEST-002"
    screen.measurement_entry.event_generate("<KeyRelease-n>")
    screen.measurement_entry.event_generate("<Control-n>")
    assert screen.part_id_var.get() == "TEST-003"
    assert screen.measurement_records == ([] if temporary else [
        {"balloon": 1, "value": 1.0, "result": "PASS"},
        {"balloon": 1, "value": 1.0, "result": "PASS"},
    ])


def test_ctrl_n_does_not_press_go_or_advance_if_held_before_completion(frame):
    frame.characteristics[0].measurement_type = "gonogo"
    frame.show_current_characteristic()
    frame.go_button.focus_force()
    frame.update()
    frame.go_button.event_generate("<Control-n>")
    assert frame.measurement_records == []
    assert frame.part_id_var.get() == "TEST-001"
    frame.pause_inspection()
    frame.go_button.event_generate("<KeyRelease-n>")
    frame.go_button.event_generate("<Control-n>")
    assert frame.state == "Paused"
    assert frame.part_id_var.get() == "TEST-001"
    frame.resume_inspection()
    frame.evaluate_go()
    frame._cancel_scheduled_advance()
    frame._run_scheduled_characteristic_refresh()
    frame.go_button.event_generate("<Control-n>")
    assert frame.state == "Complete"
    assert frame.part_id_var.get() == "TEST-001"
    frame.go_button.event_generate("<KeyRelease-n>")
    frame.go_button.event_generate("<Control-n>")
    assert frame.part_id_var.get() == "TEST-002"
    assert len(frame.measurement_records) == 1


def test_ctrl_n_is_scoped_to_visible_inspection_and_does_not_act_behind_a_dialog(frame):
    root = frame.winfo_toplevel()
    complete(frame)
    outside = tk.Entry(root)
    outside.pack()
    outside.focus_force()
    root.update()
    outside.event_generate("<Control-n>")
    assert frame.part_id_var.get() == "TEST-001"
    frame.measurement_entry.focus_force()
    root.update()
    dialog = tk.Toplevel(frame)
    dialog.grab_set()
    frame.measurement_entry.event_generate("<Control-n>")
    assert frame.part_id_var.get() == "TEST-001"
    dialog.destroy()
    frame.pack_forget()
    root.update()
    frame.event_generate("<Control-n>")
    assert frame.part_id_var.get() == "TEST-001"
    frame.pack()
    frame.measurement_entry.focus_force()
    root.update()
    frame.measurement_entry.event_generate("<KeyRelease-n>")
    frame.measurement_entry.event_generate("<Control-n>")
    assert frame.part_id_var.get() == "TEST-002"


def test_timer_waits_two_seconds_and_advances_once(frame, monkeypatch):
    delays = []
    original_after = frame.after
    def after(delay, *args):
        delays.append(delay)
        return original_after(delay, *args)
    monkeypatch.setattr(frame, "after", after)
    frame.continue_mode_var.set("Timer")
    complete(frame)
    timer = frame.next_part_callback_id
    frame.show_current_characteristic()
    assert frame.next_part_callback_id == timer
    assert delays.count(2000) == 1
    wait(frame.winfo_toplevel(), 1800)
    assert frame.part_id_var.get() == "TEST-001"
    assert frame.state == "Complete"
    wait(frame.winfo_toplevel(), 400)
    assert frame.part_id_var.get() == "TEST-002"
    assert frame.current_index == 0
    assert frame.next_part_callback_id is None
    assert len(frame.measurement_records) == 1


def test_mode_toggle_cancels_and_reschedules_completed_part(frame):
    complete(frame)
    frame.continue_mode_var.set("Timer")
    first = frame.next_part_callback_id
    assert first is not None
    frame.continue_mode_var.set("Button")
    assert frame.next_part_callback_id is None
    assert first not in frame.tk.call("after", "info")
    assert "Space or Enter" in frame.progress_var.get()
    frame.continue_mode_var.set("Timer")
    assert frame.next_part_callback_id is not None
    assert frame.next_part_callback_id != first


@pytest.mark.parametrize("action", ["next", "previous", "clear", "new_job", "hide", "destroy"])
def test_pending_timer_is_cancelled_on_navigation(frame, action):
    frame.continue_mode_var.set("Timer")
    complete(frame)
    timer = frame.next_part_callback_id
    root = frame.winfo_toplevel()
    if action == "next":
        frame.start_next_part()
    elif action == "previous":
        frame.part_id_var.set("TEST-002")
        frame.start_previous_part()
    elif action == "clear":
        frame.clear_job()
    elif action == "new_job":
        frame.set_job(frame.plan, Batch(batch_id="NEW", part_number="TEST"))
    elif action == "hide":
        frame.pack_forget()
        root.update()
    else:
        frame.destroy()
    assert frame.next_part_callback_id is None
    assert timer not in root.tk.call("after", "info")
    if action == "hide":
        frame.pack()
        root.update()
        assert frame.next_part_callback_id is not None
        assert frame.next_part_callback_id != timer


def test_keyboard_can_continue_early_in_timer_mode(frame):
    frame.continue_mode_var.set("Timer")
    complete(frame)
    timer = frame.next_part_callback_id
    assert frame._handle_next_part_key(SimpleNamespace(widget=frame.measurement_entry)) == "break"
    assert frame.part_id_var.get() == "TEST-002"
    assert frame.next_part_callback_id is None
    assert timer not in frame.tk.call("after", "info")


def test_hidden_or_unrelated_controls_do_not_advance_inspection(frame):
    complete(frame)
    root = frame.winfo_toplevel()
    unrelated = tk.Entry(root)
    unrelated.pack()
    assert frame._handle_next_part_key(SimpleNamespace(widget=unrelated)) is None
    assert frame.part_id_var.get() == "TEST-001"
    frame.pack_forget()
    root.update()
    assert frame._handle_next_part_key(SimpleNamespace(widget=frame.measurement_entry)) is None
    assert frame.part_id_var.get() == "TEST-001"


def test_failed_completion_save_does_not_schedule_timer(frame, monkeypatch):
    frame.continue_mode_var.set("Timer")
    monkeypatch.setattr(frame, "_complete_current_part", lambda status: False)
    frame.current_index = len(frame.characteristics)
    frame.show_current_characteristic()
    assert frame.state != "Complete"
    assert frame.next_part_callback_id is None


def test_continue_mode_round_trips_in_draft_and_legacy_defaults_to_button(frame):
    frame.continue_mode_var.set("Timer")
    draft = json.loads(json.dumps(frame.session_draft()))
    frame.continue_mode_var.set("Button")
    frame.session_restore(draft)
    assert frame.continue_mode_var.get() == "Timer"
    assert frame.next_part_callback_id is None
    draft["fields"].pop("continue_mode")
    restored = inspection.InspectionFrame(frame.winfo_toplevel())
    restored.session_restore(draft)
    assert restored.continue_mode_var.get() == "Button"
    restored.destroy()


def test_in_process_timer_uses_shared_controls_and_clears_previous_results(frame):
    from inspection_front_end.gui.in_process import _InProcessInspectionFrame

    root = frame.winfo_toplevel()
    frame.pack_forget()
    results = []
    screen = _InProcessInspectionFrame(root, lambda records: results.append(list(records)))
    screen.pack()
    screen.set_job(frame.plan, frame.batch)
    screen.activate_job()
    root.update()
    screen.continue_mode_var.set("Timer")
    complete(screen)
    assert screen.next_part_callback_id is not None
    assert results[-1][0]["result"] == "PASS"
    screen._cancel_next_part_timer()
    screen._continue_after_timer()
    assert screen.part_id_var.get() == "TEST-002"
    assert screen.measurement_records == []
    assert results[-1] == []
    screen.destroy()


def test_in_process_uses_selected_plan_for_unsaved_stock_check(frame, monkeypatch):
    from inspection_front_end.gui.in_process import InProcessFrame

    root = frame.winfo_toplevel()
    frame.pack_forget()
    plans = [frame.plan]
    screen = InProcessFrame(root, plan_provider=lambda: plans[0])
    screen.pack()
    monkeypatch.setattr(
        inspection, "save_workbook_data",
        lambda *args: pytest.fail("stock checks must not save workbooks"),
    )

    screen.activate_job()
    root.update()
    assert screen.inspection.batch.batch_id == "STOCK"
    assert screen.inspection.part_id_var.get() == "STOCK-001"
    assert screen.inspection.job_path is None
    assert "Stock check" in screen.mode_var.get()
    complete(screen.inspection)
    assert screen.current_part_results[1]["result"] == "PASS"

    screen.activate_job()
    assert screen.current_part_results[1]["result"] == "PASS"
    plans[0] = InspectionPlan(part_number="UPDATED", characteristics=list(frame.plan.characteristics))
    screen.activate_job()
    assert screen.inspection.plan.part_number == "UPDATED"
    assert screen.current_part_results == {}

    job_batch = Batch(batch_id="JOB", part_number="TEST")
    screen.set_job(frame.plan, job_batch)
    plans[0] = InspectionPlan(part_number="OTHER", characteristics=list(frame.plan.characteristics))
    screen.activate_job()
    assert screen.inspection.batch.batch_id == "JOB"
    assert "Job check" in screen.mode_var.get()

    screen.clear_job()
    screen.activate_job()
    assert screen.inspection.batch.batch_id == "STOCK"
    assert screen.inspection.plan.part_number == "OTHER"
    plans[0] = InspectionPlan(part_number="EMPTY")
    screen.activate_job()
    assert screen.inspection.batch is None
    screen.destroy()


def test_in_process_job_check_never_writes_the_job_workbook(frame, tmp_path, monkeypatch):
    from inspection_front_end.gui.in_process import InProcessFrame

    root = frame.winfo_toplevel()
    frame.pack_forget()
    workbook = tmp_path / "job.xlsx"
    workbook.write_bytes(b"job workbook")
    monkeypatch.setattr(
        inspection, "save_workbook_data",
        lambda *args: pytest.fail("job checks must not save workbooks"),
    )
    monkeypatch.setattr(
        inspection, "load_workbook_data",
        lambda *args: pytest.fail("job checks must not rewrite workbook data"),
    )
    screen = InProcessFrame(root)
    screen.pack()
    screen.set_job(frame.plan, Batch(batch_id="JOB", part_number="TEST"), workbook)
    screen.activate_job()
    root.update()
    assert screen.inspection.job_path == workbook

    characteristic = screen.inspection.characteristics[0]
    characteristic.asset_tag = "OTHER-9"
    screen.inspection._persist_asset_tag(characteristic)
    assert frame.plan.characteristics[0].asset_tag == "TEST-1"

    complete(screen.inspection)
    assert screen.current_part_results[1]["result"] == "PASS"
    assert workbook.read_bytes() == b"job workbook"
    screen.destroy()
