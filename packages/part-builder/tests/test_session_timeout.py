"""Session timeout: unattended save and draft recovery for Part Builder."""

import json
import tkinter as tk

import pytest

from part_builder.gui import PartBuilderFrame
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from qms_common import database as suite_database
from qms_common.database import create_database_file
from qms_common.session import autosave, find_participants, is_participant
from qms_common.theme import LIGHT, apply_theme


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


@pytest.fixture
def frame(selected_database, monkeypatch):
    monkeypatch.setattr("part_builder.gui.offer_folder_move", lambda *args, **kwargs: None)
    root = tk.Tk()
    root.withdraw()
    apply_theme(root, LIGHT)
    screen = PartBuilderFrame(root)
    screen.pack(fill="both", expand=True)
    root.update()
    yield screen
    root.destroy()


def test_untouched_screen_has_nothing_to_save(frame):
    assert is_participant(frame)
    assert find_participants(frame.master) == [frame]
    assert autosave(frame) is None


@pytest.mark.parametrize("policy,label", [
    ("assembly_quantity", "Assembly quantity"), ("commodity", "Commodity"),
])
def test_sub_component_picker_quantity_preview_and_draft_recovery(frame, monkeypatch, policy, label):
    from part_builder import gui
    from part_builder.part_model import ExpenseLine

    child = PartBuild(part_number="CAP-100", revision="0", description="Example cap",
                      expense_lines=[ExpenseLine(name="Material", cost=3)])
    PartBuildStore.save(child)
    frame.part_number_var.set("UNIT-100")
    frame.description_var.set("Unsaved assembly description")
    step = OperationLine(op_type="Sub Component")
    monkeypatch.setattr(gui, "_OperationLineDialog", lambda *args: type("Result", (), {"result": step})())
    frame._add_operation()
    assert "select a saved component" in frame.part_cost_label.cget("text")
    assert frame.expense_tree.item("0", "values")[2] == "--"
    picks = []
    monkeypatch.setattr(gui, "choose_part_build", lambda parent: picks.append(parent) or child.entity_id)

    def interact(dialog, *args):
        dialog._pick_part()
        dialog.quantity_var.set("2")
        assert "CAP-100 Rev 0" in dialog.part_label.cget("text")
        assert "Contribution per assembly (2): $6.00" in dialog.cost_label.cget("text")
        dialog.ok()

    monkeypatch.setattr(gui._SubComponentDialog, "wait_window", interact)
    frame.expense_tree.selection_set("0")
    frame._edit_expense()
    assert len(picks) == 1
    assert frame.description_var.get() == "Unsaved assembly description"
    assert "2 x CAP-100 Rev 0" in frame.expense_tree.item("0", "values")[1]
    assert frame.expense_tree.item("0", "values")[2] == "6.00"
    frame.assembly_policy_var.set(label)
    if policy == "commodity":
        assert "All outside services use Min Cost/Piece x Service Markup" in frame.expense_hint_label.cget("text")
    draft = frame.session_draft()
    frame.session_restore(draft)
    assert frame.part_build.expense_lines[0].component_build_id == child.entity_id
    assert frame.part_build.expense_lines[0].component_quantity == 2
    assert frame.assembly_policy_var.get() == label
    frame._save_part_build()
    assert PartBuildStore.load(frame.current_build_id).assembly_pricing_policy == policy


@pytest.mark.parametrize("answer", [None, False, True])
def test_open_asks_to_save_unsaved_edits(frame, monkeypatch, answer):
    first = PartBuildStore.save(PartBuild(part_number="PB-1", revision="A", description="First"))
    other = PartBuildStore.save(PartBuild(part_number="PB-2", revision="A", description="Other"))
    assert frame._load_part_build(first)
    frame.description_var.set("Edited but not saved")
    asked = []
    monkeypatch.setattr("part_builder.gui._PartBuildPicker", lambda parent: type("Pick", (), {"result": other})())
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel",
                        lambda *args, **kwargs: asked.append(args) or answer)

    frame._open_part_build()

    assert len(asked) == 1 and "Save the changes to this part build first?" in asked[0][1]
    assert frame.current_build_id == (first if answer is None else other)
    assert frame.description_var.get() == ("Edited but not saved" if answer is None else "Other")
    assert PartBuildStore.load(first).description == ("Edited but not saved" if answer else "First")


def test_yes_keeps_the_screen_when_the_save_is_refused(frame, monkeypatch):
    other = PartBuildStore.save(PartBuild(part_number="PB-2", revision="A", description="Other"))
    frame.description_var.set("Needs a part number")
    errors = []
    monkeypatch.setattr("part_builder.gui._PartBuildPicker", lambda parent: type("Pick", (), {"result": other})())
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel", lambda *args, **kwargs: True)
    monkeypatch.setattr("part_builder.gui.messagebox.showerror", lambda *args, **kwargs: errors.append(args))

    frame._open_part_build()

    assert errors and frame.current_build_id is None
    assert frame.description_var.get() == "Needs a part number"


def test_new_part_build_uses_the_same_question(frame, monkeypatch):
    frame.part_number_var.set("PB-300")
    frame.description_var.set("Typed")
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel", lambda *args, **kwargs: None)
    frame._new_part_build()
    assert frame.description_var.get() == "Typed"
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel", lambda *args, **kwargs: False)
    frame._new_part_build()
    assert frame.description_var.get() == "" and not frame.has_unsaved_changes()
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel",
                        lambda *args, **kwargs: pytest.fail("a clean screen should not ask"))
    frame._new_part_build()


def test_open_without_unsaved_edits_does_not_ask(frame, monkeypatch):
    other = PartBuildStore.save(PartBuild(part_number="PB-2", revision="A", description="Other"))
    monkeypatch.setattr("part_builder.gui._PartBuildPicker", lambda parent: type("Pick", (), {"result": other})())
    monkeypatch.setattr("part_builder.gui.messagebox.askyesno",
                        lambda *args, **kwargs: pytest.fail("should not ask"))
    frame._open_part_build()
    assert frame.current_build_id == other


def test_loaded_part_build_has_nothing_to_save(frame):
    entity_id = PartBuildStore.save(PartBuild(part_number="PB-100", revision="A", description="Loaded"))

    assert frame._load_part_build(entity_id)

    assert autosave(frame) is None


def test_valid_edit_saves_unattended(frame):
    frame.part_number_var.set("PB-200")
    frame.revision_var.set("B")
    frame.description_var.set("Timeout save")

    result = autosave(frame)

    assert result is not None and result.status == "saved"
    saved = PartBuildStore.load(frame.current_build_id)
    assert saved is not None
    assert saved.part_number == "PB-200"
    assert saved.description == "Timeout save"
    assert not frame.has_unsaved_changes()


def test_incomplete_part_build_becomes_draft_that_restores(frame):
    frame.customer_var.set("Recovered Customer")
    frame.description_var.set("Half typed without a part number")

    result = autosave(frame)

    assert result is not None and result.status == "draft"
    assert "Part # is required" in result.reason
    draft = json.loads(json.dumps(result.draft))

    frame.part_number_var.set("Something else")
    frame._set_session_saved()
    frame.session_restore(draft)

    assert frame.customer_var.get() == "Recovered Customer"
    assert frame.description_var.get() == "Half typed without a part number"
    assert frame.part_number_var.get() == ""
    assert frame.has_unsaved_changes()


@pytest.mark.parametrize("record_index", [0, 1])
@pytest.mark.parametrize("unattended", [False, True])
def test_existing_duplicate_routing_can_be_updated_in_place(frame, monkeypatch, record_index, unattended):
    builds = [
        PartBuild(customer="Customer", part_number="PB-OLD", revision="A",
                  operation_lines=[OperationLine(op_type="Mill", description=description)])
        for description in ("First routing", "Second routing")
    ]
    for build in builds:
        PartBuildStore.save(build)
    build = builds[record_index]
    other = builds[1 - record_index]
    other_before = PartBuildStore.load(other.entity_id).to_dict()
    errors = []
    monkeypatch.setattr("part_builder.gui.messagebox.showerror", lambda *a, **k: errors.append(a))
    assert frame._load_part_build(build.entity_id)
    frame.part_build.operation_lines[0].description = "Updated routing"
    frame.customer_var.set(" CUSTOMER ")
    if unattended:
        result = autosave(frame)
        assert result is not None and result.status == "saved"
    else:
        frame._save_part_build()
    assert not errors
    assert frame.current_build_id == build.entity_id
    assert PartBuildStore.load(build.entity_id).operation_lines[0].description == "Updated routing"
    assert PartBuildStore.load(other.entity_id).to_dict() == other_before
    assert len(PartBuildStore.list_summaries()) == 2
    assert not frame.has_unsaved_changes()


@pytest.mark.parametrize("existing", [False, True])
def test_duplicate_identity_is_still_blocked_for_new_or_renamed_build(frame, monkeypatch, existing):
    original = PartBuild(customer="Customer", part_number="PB-OLD", revision="A")
    PartBuildStore.save(original)
    if existing:
        other = PartBuild(customer="Customer", part_number="PB-OTHER", revision="A")
        PartBuildStore.save(other)
        assert frame._load_part_build(other.entity_id)
    errors = []
    monkeypatch.setattr("part_builder.gui.messagebox.showerror", lambda *a, **k: errors.append(a))
    frame.customer_var.set(" CUSTOMER ")
    frame.part_number_var.set(" pb-old ")
    frame.revision_var.set(" a ")
    frame._save_part_build()
    assert len(errors) == 1 and "already exists" in errors[0][1]
    assert len(PartBuildStore.list_summaries()) == (2 if existing else 1)
    if existing:
        assert PartBuildStore.load(other.entity_id).part_number == "PB-OTHER"
    assert frame.has_unsaved_changes()


def test_saving_existing_build_as_new_still_blocks_duplicate(frame, monkeypatch):
    build = PartBuild(customer="Customer", part_number="PB-OLD", revision="A")
    PartBuildStore.save(build)
    assert frame._load_part_build(build.entity_id)
    errors = []
    monkeypatch.setattr("part_builder.gui.messagebox.showerror", lambda *a, **k: errors.append(a))
    frame._write_to(as_new=True)
    assert len(errors) == 1 and "already exists" in errors[0][1]
    assert len(PartBuildStore.list_summaries()) == 1
