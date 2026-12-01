import tkinter as tk
import sqlite3
from uuid import uuid4

import fitz
import pytest
from openpyxl import load_workbook

from inspection_tools import db as metrology_db
from qms_common import database
from qms_common.company_profile import CompanyProfile
from inspection_front_end.gui import inspection
from inspection_front_end.gui.results import ResultsFrame
from inspection_front_end.modules.asset_report import default_asset_report_path, generate_asset_report
from inspection_front_end.modules.asset_traceability import asset_evidence, certificate_link
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, InspectionPlan, InspectionWorkbook, Measurement,
    create_workbook, load_workbook_data, save_workbook_data,
)
from inspection_front_end.modules.report_generator import generate_report


@pytest.fixture
def assets(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    with database.open_connection() as connection:
        metrology_db.initialize_schema(connection)
        metrology_db.has_inventory_schema(connection)
        for tag in ("A", "B"):
            tool_id = str(uuid4())
            event_id = str(uuid4())
            connection.execute(
                "INSERT INTO inspection_tools (id,name,category,asset_tag,status,created_at,updated_at) "
                "VALUES (?,?,?,?,'serviceable',?,?)",
                (tool_id, f"Gauge {tag}", "Caliper", tag, "2026-01-01", "2026-01-01"),
            )
            connection.execute(
                "INSERT INTO calibration_events "
                "(id,tool_id,performed_on,next_due_on,certificate_number,created_at) VALUES (?,?,?,?,?,?)",
                (event_id, tool_id, "2026-01-01", "2027-01-01", f"CERT-{tag}", "2026-01-01"),
            )
    plan = InspectionPlan(part_number="PART", revision="A", customer="Example", characteristics=[
        Characteristic(1, nominal=1, plus_tolerance=.1, minus_tolerance=.1, asset_tag="A", inspection_method="Caliper"),
        Characteristic(2, nominal=2, asset_tag="B", inspection_method="Caliper"),
    ])
    batch = Batch(batch_id="PO-100", po_number="100", part_number="PART", revision="A")
    job = create_workbook(tmp_path / "PART INSPECTION PO 100 - QTY 3.xlsx",
                          InspectionWorkbook(plan=plan, batch=batch))
    return path, job, plan, batch


def test_results_reports_and_asset_list_have_verified_downloads_copies(assets, tmp_path, monkeypatch):
    from qms_common import generated_files

    _database, job, _plan, _batch = assets
    notices = []
    monkeypatch.setattr(generated_files, "current_document_root", lambda: tmp_path)
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append((args, kwargs)))
    root = tk.Tk()
    root.withdraw()
    try:
        screen = ResultsFrame(root)
        screen.set_job(job)
        screen.generate_report()
        folder = tmp_path / "Downloads" / "Open ERP - Inspection Reports"
        copies = list(folder.glob("*.pdf"))
        assert len(copies) == 2
        for copy in copies:
            assert copy.read_bytes() == (job.parent / copy.name).read_bytes()
            with fitz.open(copy) as document:
                assert document.page_count > 0
        workbook = load_workbook_data(job)
        workbook.measurements = [Measurement("M1", workbook.batch.batch_id, "P1", 1, result="PASS")]
        save_workbook_data(job, workbook)
        screen.generate_asset_list()
        asset = default_asset_report_path(job, load_workbook_data(job))
        assert (folder / asset.name).read_bytes() == asset.read_bytes()
        assert len(notices) == 2 and "ERP copy" in notices[-1][1]["erp_message"]
    finally:
        root.destroy()


def test_effective_calibration_never_uses_future_certificate_and_rejects_unusable(assets):
    path, _, _, _ = assets
    before = asset_evidence("A", "2026-10-15")
    assert before.name == "Gauge A"
    assert before.certificate_number == "CERT-A"
    with database.open_connection() as connection:
        tool = connection.execute("SELECT id FROM inspection_tools WHERE asset_tag='A'").fetchone()["id"]
        connection.execute(
            "INSERT INTO calibration_events (id,tool_id,performed_on,certificate_number,created_at) "
            "VALUES (?,?, '2026-12-01','FUTURE','2026-12-01')", (str(uuid4()), tool),
        )
    assert asset_evidence("A", "2026-10-15") == before
    assert asset_evidence("A", "2026-12-02").certificate_number == "FUTURE"
    with pytest.raises(ValueError, match="Select an Asset Tag"):
        asset_evidence("", "2026-10-15")
    with pytest.raises(ValueError, match="missing"):
        asset_evidence("UNKNOWN", "2026-10-15")
    with database.open_connection() as connection:
        connection.execute("UPDATE inspection_tools SET status='retired' WHERE asset_tag='A'")
    with pytest.raises(ValueError, match="serviceable"):
        asset_evidence("A", "2026-10-15")
    with database.open_connection() as connection:
        connection.execute("UPDATE inspection_tools SET status='serviceable',next_calibration_due_on='2026-01-02'")
    with pytest.raises(ValueError, match="overdue"):
        asset_evidence("A", "2026-10-15")


def test_asset_category_validation_blocks_wrong_or_blank_method(assets):
    assert asset_evidence("A", "2026-10-15", " caliper ").name == "Gauge A"
    with pytest.raises(ValueError, match="requires"):
        asset_evidence("A", "2026-10-15", "Height Gauge")
    with pytest.raises(ValueError, match="Inspection Method"):
        asset_evidence("A", "2026-10-15", "")


def test_legacy_tag_and_stable_id_resolve_after_renaming_without_rewriting_history(assets, monkeypatch):
    from inspection_tools import asset_tags
    from inspection_front_end.modules.tool_lookup import load_asset_tag_options

    _path, job, plan, batch = assets
    old = Measurement("M1", batch.batch_id, "P1", 1, result="PASS", gauge_equipment="A")
    workbook = load_workbook_data(job)
    workbook.measurements.append(old)
    save_workbook_data(job, workbook)
    legacy = load_workbook(job)
    for sheet_name in ("Characteristics", "Measurements"):
        sheet = legacy[sheet_name]
        column = next(cell.column for cell in sheet[1] if cell.value == "Asset ID")
        sheet.delete_cols(column)
    legacy.save(job)
    legacy.close()
    assert not load_workbook_data(job).plan.characteristics[0].asset_id
    assert not load_workbook_data(job).measurements[0].asset_id
    with database.open_connection() as connection:
        asset_tags.ensure_schema(connection)
        tool_id = connection.execute("SELECT id FROM inspection_tools WHERE asset_tag='A'").fetchone()[0]
        connection.execute("INSERT INTO metrology_tag_aliases(tag, tool_id) VALUES (?, ?)", ("A", tool_id))
        connection.execute("UPDATE inspection_tools SET asset_tag='TDM-CAL-0001' WHERE id=?", (tool_id,))

    resolved = asset_evidence("A", "2026-10-15", "Caliper")
    assert resolved.asset_id == tool_id and resolved.current_tag == "TDM-CAL-0001"
    assert asset_evidence("outdated tag", "2026-10-15", "Caliper", asset_id=tool_id).asset_id == tool_id
    with database.open_connection() as connection:
        assert str(metrology_db.find_tool_by_asset_tag(connection, "A").id) == tool_id
        with pytest.raises(sqlite3.IntegrityError, match="reserved"):
            connection.execute("UPDATE inspection_tools SET asset_tag='A' WHERE asset_tag='B'")
    assert next(item for item in load_asset_tag_options() if item["id"] == tool_id)["aliases"] == ["A"]

    root = tk.Tk()
    root.withdraw()
    switches = []
    monkeypatch.setattr(inspection.messagebox, "askyesno", lambda *a, **k: switches.append(a) or False)
    try:
        frame = inspection.InspectionFrame(root)
        frame.set_job(plan, batch, job)
        frame.activate_job()
        frame.part_id_var.set("P2")
        characteristic = frame.characteristics[0]
        assert frame._asset_tag_display_for(characteristic.asset_tag, characteristic.asset_id).startswith("TDM-CAL-0001")
        assert frame.record_measurement(characteristic, 1, "PASS")
        saved = load_workbook_data(job)
        assert saved.measurements[0] == old
        assert saved.measurements[1].asset_id == tool_id
        assert saved.measurements[1].gauge_equipment == "TDM-CAL-0001"
        assert not saved.measurements[1].previous_asset_tag and not switches
        assert saved.plan.characteristics[0].asset_id == tool_id
        assert saved.plan.characteristics[0].asset_tag == "TDM-CAL-0001"
    finally:
        root.destroy()


def test_plan_editor_preserves_tool_identity_when_resaving(assets):
    from inspection_front_end.gui.plan_setup import PlanSetupFrame
    from inspection_front_end.modules.excel_storage import create_plan_workbook, load_plan_workbook

    _path, job, plan, _batch = assets
    with database.open_connection() as connection:
        tool_id = connection.execute("SELECT id FROM inspection_tools WHERE asset_tag='A'").fetchone()[0]
    plan.characteristics[0].asset_id = tool_id
    root = tk.Tk()
    root.withdraw()
    try:
        frame = PlanSetupFrame(root)
        frame.display_plan(plan)
        saved = frame.get_current_plan()
        assert saved.characteristics[0].asset_id == tool_id
        path = create_plan_workbook(job.parent / "id-plan.xlsx", saved)
        assert load_plan_workbook(path).characteristics[0].asset_id == tool_id
    finally:
        root.destroy()


def test_final_inspection_filters_each_characteristic_but_in_process_does_not(assets):
    from inspection_front_end.gui.in_process import _InProcessInspectionFrame

    path, job, plan, batch = assets
    with database.open_connection() as c:
        c.execute("UPDATE inspection_tools SET category='Height Gauge' WHERE asset_tag='B'")
    plan.characteristics[1].inspection_method = "Height Gauge"
    root = tk.Tk()
    root.withdraw()
    try:
        frame = inspection.InspectionFrame(root)
        frame.set_job(plan, batch, job)
        frame.activate_job()
        assert [o["tag"] for o in frame.asset_tag_options] == ["A"]
        with database.open_connection() as c:
            c.execute("UPDATE inspection_tools SET category='Height Gauge' WHERE asset_tag='A'")
        frame.tk.call(frame.asset_tag_combo.cget("postcommand"))
        assert frame.asset_tag_options == []
        assert "Saved asset A is not eligible" in frame.asset_category_var.get()
        with database.open_connection() as c:
            c.execute("UPDATE inspection_tools SET category='Caliper' WHERE asset_tag='A'")
        frame.current_index = 1
        frame.show_current_characteristic()
        assert [o["tag"] for o in frame.asset_tag_options] == ["B"]
        assert "Height Gauge" in frame.asset_category_var.get()
        frame.characteristics[1].inspection_method = ""
        frame.show_current_characteristic()
        assert frame.asset_tag_options == []
        assert "missing" in frame.asset_category_var.get()
        temporary = _InProcessInspectionFrame(root, lambda records: None)
        temporary.set_job(plan, batch, job)
        temporary.activate_job()
        assert {o["tag"] for o in temporary.asset_tag_options} == {"A", "B"}
    finally:
        root.destroy()


def test_wrong_category_saved_tag_cannot_record_but_history_is_preserved(assets, monkeypatch):
    path, job, plan, batch = assets
    root = tk.Tk()
    root.withdraw()
    errors = []
    monkeypatch.setattr(inspection.messagebox, "showerror", lambda *a, **k: errors.append(a))
    try:
        frame = inspection.InspectionFrame(root)
        frame.set_job(plan, batch, job)
        frame.activate_job()
        frame.part_id_var.set("P1")
        characteristic = frame.characteristics[0]
        characteristic.inspection_method = "Height Gauge"
        assert not frame.record_measurement(characteristic, 1, "PASS")
        assert "requires" in errors[-1][1]
        assert not load_workbook_data(job).measurements
        assert characteristic.asset_tag == "A"
        characteristic.inspection_method = ""
        assert not frame.record_measurement(characteristic, 1, "FAIL")
        assert "Inspection Method" in errors[-1][1]
    finally:
        root.destroy()


def test_record_requires_tag_warns_on_switch_and_snapshots_without_rewriting_history(assets, monkeypatch):
    path, job, plan, batch = assets
    root = tk.Tk()
    errors, switches = [], []
    monkeypatch.setattr(inspection.messagebox, "showerror", lambda *a, **kw: errors.append(a))
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    accepted = False
    def confirm(*args, **kwargs):
        switches.append(args)
        return accepted
    monkeypatch.setattr(inspection.messagebox, "askyesno", confirm)
    try:
        frame = inspection.InspectionFrame(root)
        frame.set_job(plan, batch, job)
        frame.activate_job()
        frame.part_id_var.set("P1")
        characteristic = frame.characteristics[0]
        characteristic.asset_tag = ""
        assert not frame.record_measurement(characteristic, 1, "PASS")
        assert errors and not load_workbook_data(job).measurements
        characteristic.asset_tag = "A"
        assert frame.record_measurement(characteristic, 1, "PASS")
        first = load_workbook_data(job).measurements[0]
        assert first.gauge_equipment == "A"
        assert first.equipment_name == "Gauge A" and first.calibration_certificate_number == "CERT-A"
        frame.part_id_var.set("P2")
        characteristic.asset_tag = "B"
        characteristic.asset_id = ""
        assert not frame.record_measurement(characteristic, 1, "PASS")
        assert len(load_workbook_data(job).measurements) == 1
        accepted = True
        assert frame.record_measurement(characteristic, 1, "FAIL")
        recorded = load_workbook_data(job).measurements
        assert recorded[0] == first
        assert recorded[1].gauge_equipment == "B"
        assert recorded[1].previous_asset_tag == "A"
        assert recorded[1].calibration_certificate_number == "CERT-B"
        assert len(switches) == 2
        frame.part_id_var.set("P3")
        assert frame.record_measurement(characteristic, 1, "PASS")
        assert not load_workbook_data(job).measurements[-1].previous_asset_tag
        assert len(switches) == 2
        assert frame.record_measurement(frame.characteristics[1], 2, "PASS")
        assert not load_workbook_data(job).measurements[-1].previous_asset_tag
        assert len(switches) == 2
        assert frame.record_measurement(frame.characteristics[1], None, "SKIP")
        assert load_workbook_data(job).measurements[-1].gauge_equipment == ""
        with database.open_connection() as connection:
            connection.execute("UPDATE inspection_tools SET name='Renamed'")
            connection.execute("UPDATE calibration_events SET certificate_number='CHANGED'")
        report = generate_asset_report(job, company=CompanyProfile(report_color="#1234CD"))
        with fitz.open(report) as document:
            text = "".join(page.get_text() for page in document)
            assert "Gauge A" in text and "Gauge B" in text
            assert "CERT-A" in text and "CERT-B" in text
            assert text.count("CERT-B") == 1
            assert "Equipment Changes" in text and "A -> B" in text
            assert "Renamed" not in text and "CHANGED" not in text
        with fitz.open(generate_report(job, company=CompanyProfile())) as document:
            assert "ASSET CHANGE" in "".join(page.get_text() for page in document)
        results = ResultsFrame(root)
        results.set_job(job)
        results.current_part_index = results.part_ids.index("P2")
        results._show_part()
        assert any("CHANGED from A" in child.cget("text") for child in results.detail_content.winfo_children())
    finally:
        root.destroy()


def test_visual_check_needs_no_gauge_or_limits_and_stays_off_the_asset_list(assets, tmp_path, monkeypatch):
    _, _, _, batch = assets
    plan = InspectionPlan(part_number="PART", revision="A", customer="Example", characteristics=[
        Characteristic(1, "Marked GO on one side", "visual", None, None, None),
        Characteristic(2, "Thread", "gonogo", None, None, None, asset_tag="A", inspection_method="Caliper"),
    ])
    job = create_workbook(tmp_path / "VISUAL.xlsx", InspectionWorkbook(plan=plan, batch=batch))
    saved = load_workbook_data(job).plan
    assert [(item.nominal, item.plus_tolerance, item.minus_tolerance)
            for item in saved.characteristics] == [(None, None, None)] * 2
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    root = tk.Tk()
    try:
        frame = inspection.InspectionFrame(root)
        frame.pack()
        frame.set_job(saved, batch, job)
        frame.activate_job()
        root.update()
        assert (frame.go_button.cget("text"), frame.no_go_button.cget("text")) == ("Accept", "Reject")
        frame.evaluate_go()
        frame._cancel_scheduled_advance()
        frame._run_scheduled_characteristic_refresh()
        assert frame.go_button.cget("text") == "GO"
        frame.evaluate_go()
        frame._cancel_scheduled_advance()
        frame._run_scheduled_characteristic_refresh()
        assert frame.state == "Complete"
        frame.start_next_part()
        root.update()
        frame.evaluate_no_go()
        root.update()
        fail = next(button for button in frame._decision_dialog.winfo_children()[1].winfo_children()
                    if button.cget("text") == "Fail")
        fail.invoke()
        root.update()
    finally:
        root.destroy()
    accepted, gauged, rejected, skipped = load_workbook_data(job).measurements
    assert (accepted.result, accepted.gauge_equipment, accepted.equipment_name) == ("PASS", "", "Visual inspection")
    assert (gauged.gauge_equipment, gauged.equipment_name) == ("A", "Gauge A")
    assert (rejected.balloon, rejected.result, rejected.gauge_equipment) == (1, "FAIL", "")
    assert (skipped.balloon, skipped.result) == (2, "SKIP")
    with fitz.open(generate_report(job, company=CompanyProfile())) as document:
        text = "".join(page.get_text() for page in document)
        assert "VISUAL CHECKS" in text and "ACCEPT" in text and "REJECT" in text
    with fitz.open(generate_asset_report(job, company=CompanyProfile())) as document:
        text = "".join(page.get_text() for page in document)
        assert "Gauge A" in text and "Visual inspection" not in text


def test_two_gauge_adds_height_and_indicator_and_keeps_both_gauges_traceable(assets, tmp_path, monkeypatch):
    _, _, _, batch = assets
    plan = InspectionPlan(part_number="PART", revision="A", customer="Example", characteristics=[
        Characteristic(1, "Step", "twogauge", 1.25, .01, .01, asset_tag="A", inspection_method="Caliper",
                       indicator_asset_tag="B", indicator_method="Caliper"),
        Characteristic(2, "Pocket", "twogauge", .75, .01, .01, asset_tag="A", inspection_method="Caliper",
                       indicator_asset_tag="B", indicator_method="Caliper", indicator_reversed=True),
    ])
    job = create_workbook(tmp_path / "TWO GAUGE.xlsx", InspectionWorkbook(plan=plan, batch=batch))
    saved = load_workbook_data(job).plan
    assert [(item.indicator_method, item.indicator_asset_tag, item.indicator_reversed)
            for item in saved.characteristics] == [("Caliper", "B", False), ("Caliper", "B", True)]
    reminders, switches = [], []
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    monkeypatch.setattr(inspection.messagebox, "showinfo", lambda *args, **kwargs: reminders.append(args))
    monkeypatch.setattr(inspection.messagebox, "askyesno", lambda *args, **kwargs: switches.append(args) or True)
    root = tk.Tk()
    try:
        frame = inspection.InspectionFrame(root)
        frame.pack()
        frame.set_job(saved, batch, job)
        frame.activate_job()
        root.update()
        assert len(reminders) == 1 and "1, 2" in reminders[0][1]
        assert frame.input_a_label.cget("text") == "Height gauge (H):"
        for height, indicator in ((1, .25), (1, .25)):
            frame.input_a_var.set(str(height))
            frame.input_b_var.set(str(indicator))
            frame.evaluate_indirect_measurement()
            frame._cancel_scheduled_advance()
            frame._run_scheduled_characteristic_refresh()
        assert frame.state == "Complete"
        frame.part_id_var.set("P2")
        characteristic = frame.characteristics[0]
        characteristic.indicator_asset_tag, characteristic.indicator_asset_id = "A", ""
        assert frame.record_measurement(characteristic, 1.25, "PASS", 1, .25, "H + I")
        results = ResultsFrame(root)
        results.set_job(job)
        results.current_part_index = results.part_ids.index("P2")
        results._show_part()
        assert any("Indicator: A (CHANGED from B)" in child.cget("text")
                   for child in results.detail_content.winfo_children())
    finally:
        root.destroy()
    plus, minus, changed = load_workbook_data(job).measurements
    assert (plus.input_a, plus.input_b, plus.calculation, plus.final_measurement) == (1, .25, "H + I", 1.25)
    assert (minus.calculation, minus.final_measurement, minus.result) == ("H - I", .75, "PASS")
    assert (plus.gauge_equipment, plus.calibration_certificate_number) == ("A", "CERT-A")
    assert (plus.indicator_asset_tag, plus.indicator_equipment_name,
            plus.indicator_calibration_certificate_number) == ("B", "Gauge B", "CERT-B")
    assert (changed.indicator_asset_tag, changed.indicator_previous_asset_tag) == ("A", "B")
    assert not changed.previous_asset_tag and len(switches) == 1
    with fitz.open(generate_report(job, company=CompanyProfile())) as document:
        text = "".join(page.get_text() for page in document)
        assert "TWO-GAUGE MEASUREMENTS" in text and "ASSET CHANGE" in text
    with fitz.open(generate_asset_report(job, company=CompanyProfile())) as document:
        text = "".join(page.get_text() for page in document)
        assert "Gauge B" in text and "CERT-B" in text


def test_workbook_legacy_columns_and_missing_evidence_are_explicit(assets):
    _, job, _, _ = assets
    workbook = load_workbook_data(job)
    workbook.measurements = [Measurement("M1", workbook.batch.batch_id, "P1", 1, result="PASS")]
    save_workbook_data(job, workbook)
    legacy = load_workbook(job)
    try:
        legacy["Measurements"].delete_cols(21, 5)
        legacy.save(job)
    finally:
        legacy.close()
    loaded = load_workbook_data(job)
    assert loaded.measurements[0].equipment_name == ""
    with fitz.open(generate_asset_report(job, company=CompanyProfile())) as document:
        text = "".join(page.get_text() for page in document)
        assert "TRACEABILITY INCOMPLETE" in text and "NOT RECORDED" in text
    assert default_asset_report_path(job, loaded).name == "PART ASSET LIST PO 100 - QTY 3.pdf"


def test_certificate_attached_later_resolves_exact_snapshot_event_not_new_calibration(assets):
    _, _, _, _ = assets
    evidence = asset_evidence("A", "2026-10-15")
    measurement = Measurement("M1", "batch", "part", 1, calibration_event_id=evidence.event_id)
    assert certificate_link(measurement) == ""
    with database.open_connection() as connection:
        connection.execute("UPDATE calibration_events SET certificate_path='400 QUALITY/calibration.pdf' WHERE id=?",
                           (evidence.event_id,))
    assert certificate_link(measurement) == "400 QUALITY/calibration.pdf"
    measurement.calibration_certificate_path = "400 QUALITY/original.pdf"
    assert certificate_link(measurement) == "400 QUALITY/original.pdf"


def test_accessory_capture_persists_existing_asset_and_calibration_snapshot(assets, monkeypatch):
    from concurrent.futures import Future
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from qms_common import measurement_accessory as contract

    _, job, plan, batch = assets
    monkeypatch.setattr(contract, "_registration", None)
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    requests = []

    def capture(request):
        requests.append(request)
        future = Future()
        future.set_result(contract.Reading(
            request.capture_id, request.asset_id, 1.0, request.units, "simulated:gauge",
            datetime.now(timezone.utc), "latest",
        ))
        return future

    provider = SimpleNamespace(
        api_version=1, accessory_id="simulated", name="Simulated gauge",
        acquisition_mode="latest", capture=capture, cancel=lambda capture_id: None,
    )
    contract.register_accessory(provider, lambda parent, equipment: None)
    root = tk.Tk()
    try:
        frame = inspection.InspectionFrame(root)
        frame.pack()
        plan.characteristics[0].units = "mm"
        frame.set_job(plan, batch, job)
        frame.activate_job()
        root.update()
        assert frame.request_capture()
        done = tk.BooleanVar(root, False)
        root.after(100, lambda: done.set(True))
        root.wait_variable(done)
        recorded = load_workbook_data(job).measurements
        assert len(recorded) == 1
        measurement = recorded[0]
        assert measurement.raw_measurement == measurement.final_measurement == 1.0
        assert measurement.asset_id == requests[0].asset_id
        assert measurement.gauge_equipment == "A"
        assert measurement.equipment_name == "Gauge A"
        assert measurement.calibration_certificate_number == "CERT-A"
        assert measurement.result == "PASS"
        assert measurement.comments == ""
    finally:
        root.destroy()
