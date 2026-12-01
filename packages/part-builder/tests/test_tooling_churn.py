import copy
import json
import tkinter as tk

import pytest

from qms_common import database
from qms_common.session import autosave
from part_builder.gui import PartBuilderFrame
from part_builder.operation_rates import OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from part_builder.tooling_churn_gui import ToolingChurnDialog
from quote_builder.quote_model import QuantityTier, Quote
from tooling_library.churn import ChurnProfile, WearLine
from tooling_library.churn_store import ChurnProfileStore


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "test.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def root(monkeypatch):
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr("part_builder.gui.offer_folder_move", lambda *args, **kwargs: None)
    yield root
    root.destroy()


@pytest.fixture
def no_dialogs(monkeypatch):
    from tkinter import messagebox

    errors = []
    monkeypatch.setattr(messagebox, "showerror", lambda title, text, **kwargs: errors.append(text))
    monkeypatch.setattr(messagebox, "showinfo", lambda *args, **kwargs: None)
    monkeypatch.setattr(messagebox, "askyesno", lambda *args, **kwargs: True)
    return errors


def estimate():
    return ChurnProfile(name="Sampleton standard", op_type="Mill", fusion_total_minutes=5, lines=[
        WearLine(description="End mill", usage_percent=80, fusion_minutes=4, unit_cost=30, life_minutes=600),
    ])


def build():
    return PartBuild(part_number="SMT-1", operation_lines=[
        OperationLine(op_type="Mill", total_minutes=7),
        OperationLine(op_type=" mill ", total_minutes=8),
        OperationLine(op_type="Turn", total_minutes=10),
        OperationLine(op_type="Inspect", total_minutes=5),
        OperationLine(description="Note", total_minutes=99),
    ], expense_lines=[ExpenseLine(name="Material", cost=2)], tooling_churn=[estimate()])


def test_combines_operation_type_times_across_setups_only():
    part = build()
    assert part.minutes_for_type("MILL") == 15
    assert part.tooling_churn_cost() == pytest.approx(0.6)
    part.operation_lines[1].total_minutes = 13
    assert part.tooling_churn_cost() == pytest.approx(0.8)
    assert part.tooling_churn[0].lines[0].usage_percent == 80
    part.tooling_churn.append(ChurnProfile(op_type="Turn", lines=[
        WearLine(description="Turning insert", usage_percent=50, unit_cost=8, life_minutes=200, usable_edges=4),
    ]))
    assert part.tooling_churn_cost() == pytest.approx(0.85)


def test_zero_matching_time_does_not_charge_tooling():
    part = build()
    part.operation_lines = []
    assert part.tooling_churn_cost() == 0


def test_duplicate_types_and_negative_source_time_rejected():
    part = build()
    part.tooling_churn.append(ChurnProfile(op_type=" mill "))
    with pytest.raises(ValueError, match="Only one"):
        part.tooling_churn_cost()
    part.tooling_churn.pop()
    part.operation_lines[0].total_minutes = -1
    with pytest.raises(ValueError):
        part.tooling_churn_cost()


def test_json_and_database_round_trip_and_save_as(selected_database, tmp_path):
    part = build()
    assert PartBuild.from_dict(part.to_dict()) == part
    part.save(tmp_path / "part.json")
    assert PartBuild.load(tmp_path / "part.json") == part
    PartBuildStore.save(part)
    assert PartBuildStore.load(part.entity_id) == part
    original_id = part.entity_id
    original = copy.deepcopy(part)
    PartBuildStore.save(part, as_new=True)
    assert part.entity_id != original_id
    assert PartBuildStore.load(original_id) == original
    assert PartBuildStore.load(part.entity_id).tooling_churn == original.tooling_churn
    assert PartBuild.from_dict({"part_number": "Old build"}).tooling_churn == []


def test_older_database_defaults_to_no_churn(selected_database):
    from qms_common.database import open_connection

    part = PartBuild(part_number="Old part")
    PartBuildStore.save(part)
    with open_connection() as connection:
        connection.execute("ALTER TABLE part_builds DROP COLUMN tooling_churn_json")
    assert PartBuildStore.load(part.entity_id) == part


def test_quote_adds_churn_once_without_quantity_markup_and_snapshots_it(selected_database):
    part = PartBuild(part_number="SMT-1", operation_lines=[OperationLine(op_type="Mill", total_minutes=15)],
                     expense_lines=[ExpenseLine(name="Material", cost=2)], tooling_churn=[estimate()])
    rates = OperationRates()
    _shop_rate, operations = rates.load()
    rates.save(120.0, operations)
    quote = Quote()
    quote.stage_part_build(part, rates)
    assert quote.pricing_non_value_add_cost == pytest.approx(2.6)
    assert part.total_expense_cost(rates) == pytest.approx(2.6)
    tier = QuantityTier(quantity=100, markup_percent=50)
    assert tier.price_each(quote.pricing_value_add_cost, quote.pricing_non_value_add_cost,
                           rounding_increment=0.01) == pytest.approx(47.6)
    part.operation_lines[0].total_minutes = 30
    part.tooling_churn[0].lines[0].unit_cost = 100
    assert quote.pricing_non_value_add_cost == pytest.approx(2.6)


def test_dialog_applies_independent_profile_copy_and_separate_types(selected_database, root, no_dialogs):
    template = estimate()
    ChurnProfileStore.save(template)
    part = build()
    part.tooling_churn = []
    dialog = ToolingChurnDialog(root, part)
    editor = dialog.current_editor()
    dialog.profile_combo.current(0)
    dialog.apply_profile()
    assert editor.operation_minutes == 15
    assert editor.profile.lines[0].usage_percent == 80
    assert "$0.6000/part" in editor.summary.get()
    editor.profile.lines[0].usage_percent = 40
    dialog.op_type.set("Turn")
    dialog.add_group()
    assert dialog.current_editor().operation_minutes == 10
    dialog.current_editor().profile.lines.append(WearLine(
        description="Insert", usage_percent=50, unit_cost=8, life_minutes=200, usable_edges=4,
    ))
    dialog.accept()
    part.tooling_churn = dialog.result
    assert part.tooling_churn_cost() == pytest.approx(0.35)
    assert ChurnProfileStore.profiles() == [template]
    template.lines[0].unit_cost = 999
    ChurnProfileStore.save(template)
    ChurnProfileStore.delete(template.entity_id)
    assert part.tooling_churn_cost() == pytest.approx(0.35)
    assert no_dialogs == []


def test_cancel_does_not_change_part(selected_database, root):
    part = build()
    original = copy.deepcopy(part)
    dialog = ToolingChurnDialog(root, part)
    dialog.current_editor().profile.lines[0].usage_percent = 10
    dialog.window.destroy()
    assert dialog.result is None and part == original


def test_dialog_rejects_overallocation_and_removes_group(selected_database, root, no_dialogs):
    dialog = ToolingChurnDialog(root, build())
    dialog.current_editor().profile.lines[0].usage_percent = 110
    dialog.accept()
    assert dialog.result is None and no_dialogs
    dialog.remove_group()
    dialog.accept()
    assert dialog.result == []


def test_part_screen_updates_generated_charge_and_recovers_drafts(selected_database, root, no_dialogs):
    screen = PartBuilderFrame(root)
    screen.part_build = build()
    screen._write_header_from_part_build()
    screen._refresh_operations()
    screen._set_session_saved()
    assert screen.expense_tree.set("churn:0", "cost") == "0.6000"
    assert "Other Charges: $2.60" == screen.other_cost_label.cget("text")
    screen.part_build.operation_lines[0].total_minutes = 12
    screen._refresh_operations()
    assert screen.expense_tree.set("churn:0", "cost") == "0.8000"
    assert screen.has_unsaved_changes()
    draft = json.loads(json.dumps(screen.session_draft()))
    screen.part_build = PartBuild()
    screen.session_restore(draft)
    assert screen.part_build.tooling_churn[0].lines[0].usage_percent == 80
    assert screen.part_build.tooling_churn_cost() == pytest.approx(0.8)
    result = autosave(screen)
    assert result.status == "saved"
    assert PartBuildStore.load(screen.current_build_id).tooling_churn_cost() == pytest.approx(0.8)
    assert no_dialogs == []
