import json
import tkinter as tk
from dataclasses import replace
from types import SimpleNamespace

import pytest

from part_builder import gui
from part_builder.operation_rates import (
    OperationRate, OperationRates, validate_routing_minutes, validate_work_center, work_center_choices,
)
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore, ensure_schema
from qms_common import database


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    path = database.create_database_file(tmp_path / "test.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.mark.parametrize("storage", ["database", "json"])
def test_rate_defaults_and_explicit_blank_round_trip(selected_database, tmp_path, storage):
    rates = OperationRates(tmp_path / "rates.json" if storage == "json" else None)
    shop_rate, operations = rates.load()
    assert {op.name: op.work_center for op in operations}["Turn"] == "Lathe"
    assert rates.get_rate("Finish - Anodize").work_center == "Outsource"
    rates.save(shop_rate, [replace(op, work_center="") if op.name == "Turn" else op for op in operations])
    assert rates.get_rate("Turn").work_center == ""
    rates.save(shop_rate, [OperationRate("Turn", 1, work_center="Mill")])
    assert rates.get_rate("Turn").work_center == "Mill"


def test_legacy_database_migrates_without_changing_costs_or_overrides(selected_database):
    rates = OperationRates()
    rates.save(125, [OperationRate("Turn", 0.75), OperationRate("Custom", 0.5)])
    build = PartBuild(part_number="TEST", operation_lines=[OperationLine("Turn", "Test", 3)])
    PartBuildStore.save(build)
    with database.open_connection() as connection:
        connection.execute("ALTER TABLE operation_rates DROP COLUMN work_center")
        connection.execute("ALTER TABLE part_build_steps DROP COLUMN work_center")
        ensure_schema(connection)
    assert rates.get_rate("Turn").work_center == "Lathe"
    assert rates.get_rate("Custom").work_center == ""
    assert rates.cost_per_hour("Turn") == 93.75
    assert PartBuildStore.load(build.entity_id).operation_lines[0].work_center == ""
    rates.save(125, [OperationRate("Turn", 0.75, work_center="")])
    with database.open_connection() as connection:
        ensure_schema(connection)
    assert rates.get_rate("Turn").work_center == ""


def test_part_override_survives_database_copy_json_and_legacy_defaults(selected_database, tmp_path):
    build = PartBuild(part_number="TEST", operation_lines=[
        OperationLine("Turn", "Mill-turn exception", 3, work_center="Mill"),
        OperationLine("Turn", "Uses type default", 4),
        OperationLine(description="Note"),
    ])
    PartBuildStore.save(build)
    loaded = PartBuildStore.load(build.entity_id)
    assert [op.work_center for op in loaded.operation_lines] == ["Mill", "", ""]
    copied_id = PartBuildStore.save(loaded, as_new=True)
    assert PartBuildStore.load(copied_id).operation_lines[0].work_center == "Mill"
    path = tmp_path / "build.json"
    build.save(path)
    assert PartBuild.load(path).operation_lines[0].work_center == "Mill"
    data = build.to_dict()
    for op in data["operation_lines"]:
        op.pop("work_center")
    assert all(not op.work_center for op in PartBuild.from_dict(data).operation_lines)


@pytest.mark.parametrize("value", [None, 42, "Complete", "SHIPPED", "Not Started", " Lathe", "X" * 41, "Mill\n"])
def test_invalid_work_center_is_rejected(value):
    with pytest.raises(ValueError, match="Work center"):
        validate_work_center(value)


def test_note_override_and_invalid_rate_save_are_rejected(selected_database):
    with pytest.raises(ValueError, match="Only operation"):
        OperationLine(description="Note", work_center="Mill")
    with pytest.raises(ValueError, match="Work center"):
        OperationRates().save(100, [OperationRate("Mill", 1, work_center="Shipped")])


def test_legacy_rate_json_defaults_and_invalid_override(tmp_path):
    path = tmp_path / "rates.json"
    path.write_text(json.dumps({"operations": [{"name": "Turn", "shop_rate_ratio": 1}]}), encoding="utf-8")
    assert OperationRates(path).get_rate("Turn").work_center == "Lathe"
    path.write_text(json.dumps({"operations": [{"name": "Turn", "work_center": None}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Work center"):
        OperationRates(path).load()


def test_gui_default_assignment_and_step_override(selected_database, monkeypatch):
    rates = OperationRates()
    rates.load()
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    try:
        editor = gui._OperationRateEditor(root, rates)
        index = next(i for i, op in enumerate(editor._operations) if op.name == "Turn")
        editor.tree.selection_set(str(index))
        monkeypatch.setattr(gui, "_WorkCenterDialog", lambda *args: SimpleNamespace(result=("Mill", 2.5)))
        editor._set_work_center()
        assert rates.get_rate("Turn").work_center == "Mill"
        assert editor.tree.set(str(index), "work_center") == "Mill"
        assert rates.get_rate("Turn").routing_minutes == 2.5
        assert editor.tree.set(str(index), "routing_minutes") == "2.5"
        line = OperationLine("Turn", "Second visit", 2, work_center="Lathe")
        dialog = gui._OperationLineDialog(root, rates, line)
        assert "type default: Mill" in dialog.work_center_hint.cget("text")
        assert dialog.work_center.get() == "Lathe"
        dialog._save()
        assert dialog.result.work_center == "Lathe" and dialog.result.entity_id == line.entity_id
        dialog = gui._OperationLineDialog(root, rates, line)
        dialog.work_center.set("")
        dialog._save()
        assert dialog.result.work_center == ""
    finally:
        root.destroy()


def test_work_center_choices_include_board_custom_types_not_statuses(selected_database):
    from master_schedule.board_store import BoardStore
    assert "Lathe" in work_center_choices()
    BoardStore.add_station("Deburr")
    assert "Deburr" in work_center_choices()
    assert not {"Not Started", "Complete", "Shipped"}.intersection(work_center_choices())


def test_work_center_dialog_and_failed_save_preserve_default(selected_database, monkeypatch):
    from master_schedule.board_store import BoardStore
    BoardStore.add_station("Deburr")
    root = tk.Tk()
    root.withdraw()
    try:
        def accept():
            dialog = next(child for child in root.winfo_children() if isinstance(child, gui._WorkCenterDialog))
            assert "Deburr" in dialog.choice.cget("values")
            dialog.choice.set("Deburr")
            dialog.minutes.delete(0, tk.END)
            dialog.minutes.insert(0, "0.75")
            dialog.ok()
        root.after(50, accept)
        assert gui._WorkCenterDialog(root, "Lathe").result == ("Deburr", 0.75)
        rates = OperationRates()
        editor = gui._OperationRateEditor(root, rates)
        index = next(i for i, op in enumerate(editor._operations) if op.name == "Turn")
        editor.tree.selection_set(str(index))
        monkeypatch.setattr(gui, "_WorkCenterDialog", lambda *args: SimpleNamespace(result=("Mill", 3)))
        errors = []
        monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
        def fail(*args):
            raise RuntimeError("Synthetic database failure")
        monkeypatch.setattr(rates, "save", fail)
        editor._set_work_center()
        assert errors and "Synthetic database failure" in errors[0][1]
        assert editor._operations[index].work_center == "Lathe"
        assert rates.get_rate("Turn").work_center == "Lathe"
        assert rates.get_rate("Turn").routing_minutes == 0
    finally:
        root.destroy()


@pytest.mark.parametrize("storage", ["database", "json"])
def test_routing_minutes_round_trip_without_changing_costs(selected_database, tmp_path, storage):
    rates = OperationRates(tmp_path / "rates.json" if storage == "json" else None)
    rates.save(120, [OperationRate("Mill", 0.5, standard_minutes=4, work_center="Mill", routing_minutes=2.5)])
    saved = rates.get_rate("Mill")
    assert saved.routing_minutes == 2.5
    assert saved.standard_minutes == 4 and rates.cost_per_hour("Mill") == 60
    rates.save(120, [replace(saved, routing_minutes=0)])
    assert rates.get_rate("Mill").routing_minutes == 0


@pytest.mark.parametrize("value", [-1, float("inf"), float("nan"), None, "", "bad", True])
def test_invalid_routing_minutes_rejected(selected_database, value):
    with pytest.raises(ValueError, match="routing minutes"):
        validate_routing_minutes(value)
    with pytest.raises(ValueError, match="routing minutes"):
        OperationRates().save(100, [OperationRate("Mill", 1, routing_minutes=value)])


def test_legacy_routing_minutes_seed_once_and_preserve_explicit_zero(selected_database, tmp_path):
    rates = OperationRates()
    rates.save(100, [
        OperationRate("INSPECTION - SUMMARY", 1, work_center="Inspection"),
        OperationRate("Material Certs", 1, work_center="Inspection"),
        OperationRate("Mill", 1, work_center="Mill"),
    ])
    with database.open_connection() as connection:
        connection.execute("ALTER TABLE operation_rates DROP COLUMN routing_minutes")
        ensure_schema(connection)
    assert rates.get_rate("INSPECTION - SUMMARY").routing_minutes == 1
    assert rates.get_rate("Material Certs").routing_minutes == 0
    assert rates.get_rate("Mill").routing_minutes == 0
    shop_rate, operations = rates.load()
    rates.save(shop_rate, [replace(op, routing_minutes=0) for op in operations])
    with database.open_connection() as connection:
        ensure_schema(connection)
    assert rates.get_rate("INSPECTION - SUMMARY").routing_minutes == 0
    path = tmp_path / "old-rates.json"
    path.write_text(json.dumps({"operations": [{"name": "INSPECTION - SUMMARY", "work_center": "Inspection"},
                                               {"name": "Material Certs", "work_center": "Inspection"}]}),
                    encoding="utf-8")
    assert [op.routing_minutes for op in OperationRates(path).load()[1]] == [1, 0]


@pytest.mark.parametrize("export_kind", ["current", "legacy", "invalid"])
def test_routing_minutes_recovery(selected_database, tmp_path, monkeypatch, export_kind):
    from master_front_end.recovery import restore_database_from_exports
    rates = OperationRates()
    rates.save(100, [OperationRate("Inspect", 1, work_center="Inspection", routing_minutes=2.5)])
    snapshot = database.create_recovery_snapshot()
    export = snapshot / "part_builder.json"
    data = json.loads(export.read_text(encoding="utf-8"))
    record = data["tables"]["operation_rates"][0]
    if export_kind == "legacy":
        record.pop("routing_minutes")
    elif export_kind == "invalid":
        record["routing_minutes"] = "inf"
    export.write_text(json.dumps(data), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    if export_kind == "invalid":
        with pytest.raises(database.DatabaseError, match="routing minutes"):
            restore_database_from_exports(target, snapshot)
        assert not target.exists()
    else:
        restore_database_from_exports(target, snapshot)
        monkeypatch.setattr(database, "_database_path", target)
        assert rates.get_rate("Inspect").routing_minutes == (1 if export_kind == "legacy" else 2.5)


def test_work_center_dialog_rejects_invalid_time_without_saving(selected_database, monkeypatch):
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self, *args: None)
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    try:
        dialog = gui._WorkCenterDialog(root, "Inspection", 1)
        dialog.minutes.delete(0, tk.END)
        dialog.minutes.insert(0, "nan")
        assert not dialog.validate()
        assert errors and "routing minutes" in errors[0][1]
        assert dialog.result is None
        dialog.cancel()
    finally:
        root.destroy()
