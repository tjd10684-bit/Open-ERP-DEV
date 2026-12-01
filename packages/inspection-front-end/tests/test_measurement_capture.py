from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime, timezone
import tkinter as tk
from tkinter import ttk

import pytest

from qms_common import measurement_accessory as contract
from qms_common.measurement_modules import manager as modules_manager
from qms_common.measurement_modules.host import stop_measurement_modules
from inspection_front_end import app
from inspection_front_end.gui import inspection, measurement_capture
from inspection_front_end.gui.in_process import _InProcessInspectionFrame
from inspection_front_end.modules.asset_traceability import AssetEvidence
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, InspectionPlan, InspectionWorkbook, create_workbook,
    load_workbook_data, wait_for_background_save,
)


class SimulatedAccessory:
    api_version = contract.API_VERSION
    accessory_id = "simulated"
    name = "Simulated gauges"
    acquisition_mode = "latest"

    def __init__(self):
        self.requests = []
        self.futures = []
        self.cancelled = []
        self.setups = []

    def capture(self, request):
        future = Future()
        future.set_running_or_notify_cancel()
        self.requests.append(request)
        self.futures.append(future)
        return future

    def cancel(self, capture_id):
        self.cancelled.append(capture_id)

    def configure(self, parent, equipment):
        self.setups.append(equipment)

    def respond(self, value=1.0, index=-1, **changes):
        request = self.requests[index]
        reading = contract.Reading(
            request.capture_id, request.asset_id, value, request.units, "simulated:source-1",
            datetime.now(timezone.utc), "latest",
        )
        self.futures[index].set_result(replace(reading, **changes))


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(contract, "_registration", None)
    accessory = SimulatedAccessory()
    contract.register_accessory(accessory, accessory.configure)
    options = [
        {"id": "asset-1", "tag": "A", "name": "Gauge A", "display": "A - Gauge A", "category": "Caliper"},
        {"id": "asset-2", "tag": "B", "name": "Gauge B", "display": "B - Gauge B", "category": "Caliper"},
    ]
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: options)
    monkeypatch.setattr(app, "load_asset_tag_options", lambda: options)
    monkeypatch.setattr(inspection, "asset_evidence", lambda *args, **kwargs: AssetEvidence(
        name="Gauge A", asset_id=kwargs["asset_id"], current_tag="A",
    ))
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    root = tk.Tk()
    root.geometry("1000x800+0+0")
    yield root, accessory
    root.destroy()


def make_frame(root, *, temporary=False):
    if temporary:
        results = []
        frame = _InProcessInspectionFrame(root, results_callback=lambda items: results.append(list(items)))
        frame.test_results = results
    else:
        frame = inspection.InspectionFrame(root)
    frame.pack(fill="both", expand=True)
    frame.set_job(InspectionPlan(part_number="TEST", characteristics=[
        Characteristic(1, nominal=1, plus_tolerance=.1, minus_tolerance=.1, units="mm",
                       asset_id="asset-1", asset_tag="A", inspection_method="Caliper"),
    ]), Batch("TEST", part_number="TEST"))
    frame.activate_job()
    root.update()
    return frame


def poll(frame):
    controls = frame.capture_controls
    if controls._poll_id is not None:
        controls.after_cancel(controls._poll_id)
        controls._poll_id = None
    controls._poll()


@pytest.mark.parametrize("temporary", [False, True])
def test_capture_uses_existing_evaluation_and_does_not_double_record_hid_or_autosave(setup, temporary):
    root, accessory = setup
    frame = make_frame(root, temporary=temporary)
    controls = frame.capture_controls
    assert controls.mode.get() == "Capture"
    assert str(frame.measurement_entry.cget("state")) == "readonly"
    assert frame.request_capture()
    assert not frame.request_capture()
    frame.input_var.set("1")
    frame.evaluate_measurement()
    assert frame.measurement_records == []
    accessory.respond()
    poll(frame)
    assert frame.measurement_records == [{"balloon": 1, "value": 1.0, "result": "PASS", **(
        {"input_a": None, "input_b": None} if temporary else {}
    )}]
    frame.session_save()
    poll(frame)
    assert len(frame.measurement_records) == 1
    assert accessory.requests[0].asset_id == "asset-1"
    if temporary:
        assert frame.test_results[-1][0]["result"] == "PASS"


def test_indirect_uses_two_actions_on_same_asset_and_existing_absolute_difference(setup):
    root, accessory = setup
    frame = make_frame(root, temporary=True)
    frame.characteristics[0].measurement_type = "indirect"
    frame.show_current_characteristic()
    assert frame.request_capture()
    accessory.respond(value=2)
    poll(frame)
    assert frame.measurement_records == []
    assert frame.input_a_var.get() == "2.0"
    assert frame.request_capture()
    accessory.respond(value=3)
    poll(frame)
    assert [(request.asset_id, request.input_name) for request in accessory.requests] == [
        ("asset-1", "a"), ("asset-1", "b"),
    ]
    assert frame.test_results[-1] == [
        {"balloon": 1, "value": 1.0, "result": "PASS", "input_a": 2.0, "input_b": 3.0},
    ]
    assert frame.calculated_var.get() == "1.0"


@pytest.mark.parametrize("reversed_indicator,height", [(False, .75), (True, 1.25)])
def test_two_gauge_one_press_reads_height_then_indicator_and_records_the_sum(setup, reversed_indicator, height):
    root, accessory = setup
    frame = make_frame(root, temporary=True)
    characteristic = frame.characteristics[0]
    characteristic.measurement_type = "twogauge"
    characteristic.indicator_asset_id, characteristic.indicator_asset_tag = "asset-2", "B"
    characteristic.indicator_method, characteristic.indicator_reversed = "Caliper", reversed_indicator
    frame.show_current_characteristic()
    assert frame.request_capture()
    accessory.respond(value=height)
    poll(frame)
    accessory.respond(value=.25)
    poll(frame)
    assert frame.result_label.cget("text") == "CAPTURE ERROR"
    assert frame.measurement_records == []
    assert frame.request_capture()
    accessory.respond(value=height)
    poll(frame)
    assert frame.measurement_records == []
    accessory.respond(value=.25, source_id="simulated:source-2")
    poll(frame)
    assert [(request.asset_id, request.input_name) for request in accessory.requests] == [
        ("asset-1", "a"), ("asset-2", "b"),
    ] * 2
    assert frame.test_results[-1] == [
        {"balloon": 1, "value": 1.0, "result": "PASS", "input_a": height, "input_b": .25},
    ]


@pytest.mark.parametrize("changes", [
    {"source_id": "other-transport:source-1"}, {"asset_id": "asset-2"},
    {"status": "disconnected"}, {"units": "in"}, {"capture_id": "old-capture"},
])
def test_invalid_second_reading_discards_entire_pair(setup, changes):
    root, accessory = setup
    frame = make_frame(root)
    frame.characteristics[0].measurement_type = "indirect"
    frame.show_current_characteristic()
    frame.request_capture()
    accessory.respond(value=2)
    poll(frame)
    frame.request_capture()
    accessory.respond(value=3, **changes)
    poll(frame)
    assert frame.measurement_records == []
    assert frame.capture_controls.first is None
    assert frame.input_a_var.get() == frame.input_b_var.get() == ""
    assert frame.result_label.cget("text") == "CAPTURE ERROR"
    frame.request_capture()
    assert accessory.requests[-1].input_name == "a"


def test_exact_five_second_timeout_and_late_reply_cannot_fill_next_capture(setup, monkeypatch):
    root, accessory = setup
    frame = make_frame(root)
    clock = [0.0]
    monkeypatch.setattr(measurement_capture, "monotonic", lambda: clock[0])
    frame.request_capture()
    clock[0] = 4.999
    poll(frame)
    assert frame.capture_controls.pending is not None
    clock[0] = 5.0
    poll(frame)
    assert frame.capture_controls.pending is None
    assert "5 seconds" in frame.progress_var.get()
    assert accessory.cancelled == [accessory.requests[0].capture_id]
    assert frame.request_capture()
    accessory.respond(index=0, value=1)
    poll(frame)
    assert frame.measurement_records == []
    accessory.respond(index=1, value=1)
    poll(frame)
    assert len(frame.measurement_records) == 1
    assert accessory.requests[0].capture_id != accessory.requests[1].capture_id


@pytest.mark.parametrize("change", ["part", "asset", "characteristic", "job", "hidden", "settings", "mode", "clear"])
def test_navigation_and_setup_cancel_pending_reading_even_if_old_context_is_restored(setup, change):
    root, accessory = setup
    frame = make_frame(root)
    frame.request_capture()
    if change == "part":
        frame.part_id_var.set("TEST-002")
        frame.part_id_var.set("TEST-001")
    elif change == "asset":
        frame.asset_tag_var.set("B - Gauge B")
        frame._on_asset_tag_selected()
        frame.asset_tag_var.set("A - Gauge A")
        frame._on_asset_tag_selected()
    elif change == "characteristic":
        frame.show_current_characteristic()
    elif change == "job":
        frame.set_job(frame.plan, frame.batch)
        frame.activate_job()
    elif change == "hidden":
        frame.pack_forget()
        root.update()
    elif change == "settings":
        app.show_measurement_devices(root)
        assert accessory.setups[0][0].asset_id == "asset-1"
    elif change == "mode":
        frame.capture_controls.mode.set("Gauge button")
        frame.capture_controls._change_mode()
    else:
        frame.clear_job()
    assert frame.capture_controls.pending is None
    assert accessory.cancelled == [accessory.requests[0].capture_id]
    if change in ("part", "asset", "characteristic", "job", "settings"):
        assert str(frame.capture_controls.button.cget("state")) == "normal"
    accessory.respond()
    poll(frame)
    assert frame.measurement_records == []


def test_keyboard_mode_and_absent_accessory_preserve_existing_entry(setup):
    root, accessory = setup
    frame = make_frame(root)
    frame.capture_controls.mode.set("Gauge button")
    frame.capture_controls._change_mode()
    assert str(frame.measurement_entry.cget("state")) == "normal"
    assert not frame.request_capture()
    frame.input_var.set("1")
    frame.evaluate_measurement()
    assert len(frame.measurement_records) == 1
    frame.destroy()
    contract.unregister_accessory(accessory)
    frame = make_frame(root)
    assert not frame.capture_controls.winfo_ismapped()
    assert not frame.request_capture()
    frame.input_var.set("1")
    frame.evaluate_measurement()
    assert len(frame.measurement_records) == 1
    menu = tk.Menu(root)
    app.add_menu(menu, root)
    settings = root.nametowidget(menu.entrycget(menu.index("end"), "menu"))
    assert settings.index("end") == 1
    assert settings.entrycget(1, "label") == "Measurement Devices..."


def test_measurement_devices_lists_modules_and_turns_on_capture_once_one_is_installed(setup, monkeypatch, tmp_path):
    root, accessory = setup
    contract.unregister_accessory(accessory)
    monkeypatch.setenv("OPEN_ERP_MODULES_HOME", str(tmp_path))
    monkeypatch.setattr(modules_manager, "_current", None)
    frame = make_frame(root)
    assert not frame.capture_controls.winfo_ismapped()
    shown = []

    def install_from_window(parent, manager, equipment):
        shown.append([item.asset_id for item in equipment])
        folder = tmp_path / "modules" / "gauge"
        folder.mkdir(parents=True)
        (folder / "module.toml").write_text(
            'id = "gauge"\nname = "Gauge"\nversion = "1.0"\npublisher = "Tests"\nprotocol = 1\n'
            'kind = "measurement"\n\n[run]\nprogram = "gauge.exe"\n', encoding="utf-8",
        )
        manager.discover()

    monkeypatch.setattr(app, "show_modules_window", install_from_window)
    try:
        app.show_measurement_devices(root)
        root.update()
        assert shown == [["asset-1", "asset-2"]]
        assert contract.get_accessory().accessory is modules_manager.current_manager(create=False)
        assert frame.capture_controls.winfo_ismapped()
    finally:
        stop_measurement_modules()
    assert contract.get_accessory() is None


def test_ctrl_m_ignores_held_key_but_accepts_new_press_and_does_not_steal_other_focus(setup):
    root, accessory = setup
    frame = make_frame(root)
    frame.characteristics.append(replace(frame.characteristics[0], balloon=2))
    frame.measurement_entry.focus_force()
    root.update()
    frame.measurement_entry.event_generate("<Control-m>")
    frame.measurement_entry.event_generate("<Control-m>")
    assert len(accessory.requests) == 1
    accessory.respond()
    poll(frame)
    frame._cancel_scheduled_advance()
    frame._run_scheduled_characteristic_refresh()
    root.update()
    frame.measurement_entry.event_generate("<Control-m>")
    assert len(accessory.requests) == 1
    frame.measurement_entry.event_generate("<KeyRelease-m>")
    frame.measurement_entry.event_generate("<Control-m>")
    assert len(accessory.requests) == 2
    frame.capture_controls.invalidate()
    frame.measurement_entry.event_generate("<KeyRelease-m>")
    outside = tk.Entry(root)
    outside.pack()
    outside.focus_force()
    root.update()
    refreshes = []
    frame.capture_controls.refresh = lambda: refreshes.append(True)
    outside.event_generate("<Control-m>")
    assert len(accessory.requests) == 2
    assert refreshes == []  # Keys pressed in another module run no Quality Builder code.


def test_opening_a_drop_down_list_elsewhere_in_the_window_does_not_raise(setup):
    root, accessory = setup
    frame = make_frame(root)
    errors = []
    root.report_callback_exception = lambda _type, error, _traceback: errors.append(error)
    # Like Time Tracker's employee list: a readonly list in another module of the same window.
    names = ttk.Combobox(root, values=("Alex - EMP-1", "Sam - EMP-2"), state="readonly")
    names.pack(before=frame)
    names.focus_force()
    root.update()

    names.tk.call("ttk::combobox::Post", str(names))
    root.update()
    assert str(root.tk.call("focus")).endswith(".popdown.f.l")
    names.tk.call("ttk::combobox::Unpost", str(names))
    root.update()

    assert errors == []
    frame.measurement_entry.focus_force()
    root.update()
    frame.measurement_entry.event_generate("<Control-m>")
    assert len(accessory.requests) == 1


@pytest.mark.parametrize("kind,key", [("direct", "<Control-r>"), ("indirect", "<Control-R>")])
def test_ctrl_r_retries_manual_input_without_an_accessory_and_ignores_held_key(setup, kind, key):
    root, accessory = setup
    contract.unregister_accessory(accessory)
    frame = make_frame(root)
    frame.characteristics[0].measurement_type = kind
    frame.show_current_characteristic()
    target = frame.measurement_entry if kind == "direct" else frame.input_b_entry
    target.focus_force()
    root.update()
    frame.input_var.set("9")
    frame.input_a_var.set("2")
    frame.input_b_var.set("9")
    frame.calculated_var.set("7")

    target.event_generate(key)
    root.update()

    assert frame.input_var.get() == frame.input_a_var.get() == frame.input_b_var.get() == ""
    assert frame.calculated_var.get() == "-"
    assert frame.state == "In Progress"
    assert frame.result_label.cget("text") == "REMEASURE"
    target = frame.measurement_entry if kind == "direct" else frame.input_a_entry
    assert root.focus_get() is target
    variable = frame.input_var if kind == "direct" else frame.input_a_var
    variable.set("2")
    target.event_generate(key)
    assert variable.get() == "2"
    target.event_generate("<KeyRelease-R>")
    target.event_generate(key)
    assert variable.get() == ""
    assert frame.current_index == 0
    assert frame.part_id_var.get() == "TEST-001"
    assert frame.measurement_records == []


@pytest.mark.parametrize("temporary", [False, True])
@pytest.mark.parametrize("kind", ["direct", "indirect", "gonogo", "visual"])
def test_ctrl_r_chooses_remeasure_in_failure_dialog_without_recording(setup, temporary, kind):
    root, accessory = setup
    frame = make_frame(root, temporary=temporary)
    frame.capture_controls.mode.set("Gauge button")
    frame.capture_controls._change_mode()
    frame.characteristics[0].measurement_type = kind
    frame.show_current_characteristic()
    target = {"direct": frame.measurement_entry, "indirect": frame.input_a_entry,
              "gonogo": frame.go_button, "visual": frame.go_button}[kind]
    target.focus_force()
    root.update()
    if kind == "direct":
        frame.input_var.set("9")
        frame.evaluate_measurement()
    elif kind == "indirect":
        frame.input_a_var.set("2")
        frame.input_b_var.set("9")
        frame.evaluate_indirect_measurement()
    else:
        frame.evaluate_no_go()
    root.update()
    dialog = frame.grab_current()
    assert dialog is not None
    assert frame.decision_open

    root.focus_get().event_generate("<Control-r>")
    root.update()

    assert not frame.decision_open
    assert not dialog.winfo_exists()
    assert frame.grab_current() is None
    assert frame.state == "In Progress"
    assert frame.current_index == 0
    assert frame.measurement_records == []
    assert frame.input_var.get() == frame.input_a_var.get() == frame.input_b_var.get() == ""
    assert frame.calculated_var.get() == "-"
    assert frame.result_label.cget("text") == "REMEASURE"
    frame.input_var.set("untouched by held pedal")
    root.focus_get().event_generate("<Control-r>")
    assert frame.input_var.get() == "untouched by held pedal"
    root.focus_get().event_generate("<KeyRelease-r>")
    root.focus_get().event_generate("<Control-r>")
    assert frame.input_var.get() == ""


@pytest.mark.parametrize("temporary", [False, True])
def test_ctrl_r_cancels_pending_b_and_discards_late_reading_before_new_pair(setup, temporary):
    root, accessory = setup
    frame = make_frame(root, temporary=temporary)
    frame.characteristics[0].measurement_type = "indirect"
    frame.show_current_characteristic()
    frame.input_a_entry.focus_force()
    root.update()
    assert frame.request_capture()
    accessory.respond(value=2)
    poll(frame)
    root.update()
    assert frame.request_capture()
    pending_b = accessory.requests[-1].capture_id

    root.focus_get().event_generate("<Control-r>")
    root.update()

    assert accessory.cancelled == [pending_b]
    assert frame.capture_controls.pending is None
    assert frame.capture_controls.first is None
    assert root.focus_get() is frame.input_a_entry
    assert frame.input_a_var.get() == frame.input_b_var.get() == ""
    assert len(accessory.requests) == 2
    assert frame.request_capture()
    assert accessory.requests[-1].input_name == "a"
    root.focus_get().event_generate("<Control-r>")
    assert accessory.cancelled == [pending_b]
    accessory.respond(index=1, value=9)
    poll(frame)
    assert frame.input_a_var.get() == ""
    assert frame.measurement_records == []
    accessory.respond(value=4)
    poll(frame)
    assert frame.request_capture()
    accessory.respond(value=5)
    poll(frame)
    assert frame.input_a_var.get() == "4.0"
    assert frame.input_b_var.get() == "5.0"
    assert [(record["value"], record["result"])
            for record in frame.measurement_records] == [(1.0, "PASS")]


def test_ctrl_r_is_scoped_to_visible_inspection_and_not_unrelated_dialogs(setup):
    root, _accessory = setup
    hidden = make_frame(root)
    hidden.input_var.set("hidden")
    hidden.pack_forget()
    frame = make_frame(root, temporary=True)
    frame.input_var.set("current")
    outside = tk.Entry(root)
    outside.pack()
    outside.focus_force()
    root.update()
    outside.event_generate("<Control-r>")
    assert frame.input_var.get() == "current"
    frame.measurement_entry.focus_force()
    root.update()
    dialog = tk.Toplevel(frame)
    dialog.grab_set()
    frame.measurement_entry.event_generate("<Control-r>")
    assert frame.input_var.get() == "current"
    dialog.destroy()
    frame.pause_inspection()
    frame.measurement_entry.event_generate("<Control-r>")
    assert frame.input_var.get() == ""
    assert frame.state == "In Progress"
    assert str(frame.next_part_button.cget("state")) == "disabled"
    assert hidden.input_var.get() == "hidden"


def test_ctrl_r_never_rewinds_saved_results_or_interrupts_advance(setup, tmp_path):
    root, _accessory = setup
    frame = make_frame(root)
    frame.plan.characteristics.append(replace(frame.characteristics[0], balloon=2))
    job = create_workbook(tmp_path / "job.xlsx", InspectionWorkbook(frame.plan, frame.batch))
    frame.set_job(frame.plan, frame.batch, job)
    frame.activate_job()
    frame.capture_controls.mode.set("Gauge button")
    frame.capture_controls._change_mode()
    frame.measurement_entry.focus_force()
    root.update()
    frame.input_var.set("1")
    frame.evaluate_measurement()
    advance = frame.advance_callback_id
    frame.measurement_entry.event_generate("<Control-r>")
    assert frame.input_var.get() == "1"
    assert frame.advance_callback_id == advance
    frame._cancel_scheduled_advance()
    frame._run_scheduled_characteristic_refresh()
    wait_for_background_save(job)
    before_retry = job.read_bytes()
    frame.input_var.set("unfinished")
    frame.measurement_entry.event_generate("<KeyRelease-r>")
    frame.measurement_entry.event_generate("<Control-r>")
    assert frame.input_var.get() == ""
    assert frame.current_index == 1
    assert frame.part_id_var.get() == "TEST-001"
    assert job.read_bytes() == before_retry
    assert [(item.balloon, item.final_measurement, item.result)
            for item in load_workbook_data(job).measurements] == [(1, 1.0, "PASS")]
    frame.measurement_entry.event_generate("<KeyRelease-r>")
    frame.input_var.set("1")
    frame.evaluate_measurement()
    frame._cancel_scheduled_advance()
    frame._run_scheduled_characteristic_refresh()
    frame.measurement_entry.event_generate("<Control-r>")
    assert frame.state == "Complete"
    assert frame.current_index == 2
    assert frame.part_id_var.get() == "TEST-001"
    assert len(load_workbook_data(job).measurements) == 2
    frame._finish_workbook_saves()


def test_mode_is_not_saved_and_native_partial_values_are_not_recovered(setup):
    root, accessory = setup
    frame = make_frame(root)
    frame.characteristics[0].measurement_type = "indirect"
    frame.show_current_characteristic()
    frame.request_capture()
    accessory.respond(value=2)
    poll(frame)
    draft = frame.session_draft()
    assert draft["fields"]["input_a"] == ""
    frame.capture_controls.mode.set("Gauge button")
    frame.capture_controls._change_mode()
    frame.destroy()
    frame = make_frame(root)
    frame.session_restore(draft)
    assert frame.capture_controls.mode.get() == "Capture"
    assert frame.capture_controls.first is None
    assert frame.input_a_var.get() == ""
    frame.request_capture()
    assert accessory.requests[-1].input_name == "a"


@pytest.mark.parametrize("problem", ["units", "asset", "gonogo", "exception"])
def test_invalid_setup_and_acquisition_errors_never_record(setup, problem):
    root, accessory = setup
    frame = make_frame(root)
    characteristic = frame.characteristics[0]
    if problem == "units":
        characteristic.units = ""
    elif problem == "asset":
        characteristic.asset_id = "missing"
    elif problem == "gonogo":
        characteristic.measurement_type = "gonogo"
    if problem != "exception":
        assert not frame.request_capture()
        assert accessory.requests == []
    else:
        frame.request_capture()
        accessory.futures[-1].set_exception(contract.AccessoryError("Transmitter unavailable"))
        poll(frame)
        assert "Transmitter unavailable" in frame.progress_var.get()
    assert frame.measurement_records == []


def test_registration_rejects_unsupported_or_multiple_active_providers(setup):
    root, accessory = setup
    with pytest.raises(contract.AccessoryError, match="already registered"):
        contract.register_accessory(SimulatedAccessory(), accessory.configure)
    contract.unregister_accessory(accessory)
    accessory.api_version += 1
    with pytest.raises(contract.AccessoryError, match="Unsupported"):
        contract.register_accessory(accessory, accessory.configure)


@pytest.mark.parametrize("temporary", [False, True])
def test_session_save_cancels_native_acquisition_without_saving_unfinished_input(setup, temporary):
    root, accessory = setup
    frame = make_frame(root, temporary=temporary)
    frame.request_capture()
    frame.session_save()
    accessory.respond()
    poll(frame)
    assert frame.capture_controls.pending is None
    assert frame.measurement_records == []
    assert accessory.cancelled == [accessory.requests[0].capture_id]


@pytest.mark.parametrize("temporary", [False, True])
def test_native_out_of_tolerance_reading_keeps_existing_fail_decision(setup, temporary):
    root, accessory = setup
    frame = make_frame(root, temporary=temporary)
    frame.request_capture()
    accessory.respond(value=9)
    poll(frame)
    assert frame.decision_open
    assert frame.measurement_records == []
    dialog = next(child for child in frame.winfo_children() if isinstance(child, tk.Toplevel))
    button = next(
        button for child in dialog.winfo_children() for button in child.winfo_children()
        if isinstance(button, inspection.ttk.Button) and button.cget("text") == "Fail"
    )
    button.invoke()
    assert frame.measurement_records[0]["result"] == "FAIL"
    assert frame.part_id_var.get() == ("TEST-001" if temporary else "TEST-002")


def test_tcl_owned_modal_popup_blocks_capture_without_resolving_a_python_widget(setup):
    root, accessory = setup
    frame = make_frame(root)
    root.tk.call("toplevel", ".capture_popup")
    try:
        root.tk.call("grab", "set", ".capture_popup")
        assert not frame.request_capture()
        assert accessory.requests == []
    finally:
        root.tk.call("grab", "release", ".capture_popup")
        root.tk.call("destroy", ".capture_popup")
    assert frame.request_capture()


@pytest.mark.parametrize("geometry", ["800x650+0+0", "1200x700+0+0"])
def test_capture_controls_fit_below_continuation_controls_without_clipping(setup, geometry):
    root, _accessory = setup
    frame = make_frame(root)
    root.geometry(geometry)
    root.update()
    button = frame.capture_controls.button
    assert button.winfo_rootx() + button.winfo_width() <= root.winfo_rootx() + root.winfo_width()
    assert frame.source_entry.winfo_rooty() + frame.source_entry.winfo_height() <= root.winfo_rooty() + root.winfo_height()
