import json
import tkinter as tk
from dataclasses import replace

import pytest

from master_front_end.recovery import restore_database_from_exports
from master_schedule.board_model import BoardStep
from master_schedule.board_store import BoardStore
from master_schedule.board_view import ShopBoard
from master_schedule.capacity import (CapacityStore, Machine, MachineLoad, assigned_machine, has_machine_choice,
                                      machine_indicator, machine_loads)
from master_schedule.persistence import ScheduleStore
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.po_model import PurchaseOrder
from po_builder.persistence import PurchaseOrderStore
from qms_common import database
from qms_common.database import DatabaseError

LATHE_1 = Machine("Lathe 1", "Lathe")
LATHE_2 = Machine("Lathe 2", "Lathe", 4)
MILL = Machine("Mill 1", "Mill")


@pytest.fixture
def order(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    build = PartBuild(customer="Synthetic", part_number="TEST", revision="A", operation_lines=[
        OperationLine(op_type="Saw Cut", description="Cut blanks", total_minutes=1),
        OperationLine(op_type="Turn", description="Rough turn", total_minutes=2),
        OperationLine(op_type="Mill", description="Mill flats", total_minutes=3),
        OperationLine(op_type="Turn", description="Finish turn", total_minutes=4),
    ])
    PartBuildStore.save(build)
    po = PurchaseOrder(customer="Synthetic", po_number="MACHINES", date_received="2026-10-01")
    po.add_line_item("TEST", "A", 10, "2026-12-01", build.entity_id, unit_price=25)
    PurchaseOrderStore.save(po)
    for machine in (LATHE_1, LATHE_2, MILL):
        CapacityStore.save(machine)
    return po


def card():
    return BoardStore.load(ScheduleStore.load_rows())[1][0]


def assignments():
    with database.open_connection() as connection:
        return {(row[0], row[1]) for row in connection.execute(
            "SELECT position, machine_id FROM shop_board_assignments")}


def test_effective_machine_rules():
    machines = [LATHE_1, LATHE_2, MILL]
    assert has_machine_choice(machines, "Lathe") and not has_machine_choice(machines, "Mill")
    assert assigned_machine(BoardStep("Mill", "Mill", ""), machines) == MILL
    assert assigned_machine(BoardStep("Lathe", "Turn", ""), machines) is None
    chosen = BoardStep("Lathe", "Turn", "", machine_id=LATHE_2.entity_id)
    assert assigned_machine(chosen, machines) == LATHE_2
    assert assigned_machine(replace(chosen, station="Mill"), machines) == MILL
    assert assigned_machine(chosen, [LATHE_1, MILL]) == LATHE_1  # Removed; the only lathe is implied.
    assert assigned_machine(chosen, [LATHE_1, Machine("Lathe 3", "Lathe"), MILL]) is None


def test_machine_loads_split_assigned_unassigned_and_unknown(order):
    current = card()
    steps = list(current.steps)
    steps[1] = replace(steps[1], machine_id=LATHE_2.entity_id)
    steps[3] = replace(steps[3], minutes_each=None)
    loads = machine_loads([replace(current, steps=steps)], [LATHE_1, LATHE_2, MILL])
    assert loads["Lathe"][LATHE_2.entity_id].minutes == 20
    assert loads["Lathe"][""].unknown == 1 and loads["Lathe"][""].minutes == 0
    assert loads["Mill"][MILL.entity_id].minutes == 30
    indicator = machine_indicator(LATHE_2, MachineLoad(minutes=21 * 60))
    assert indicator.status == "over" and "Lathe 2" in indicator.text and "21 / 20 h" in indicator.text
    assert machine_indicator(LATHE_2, MachineLoad(minutes=20 * 60)).status == "near"
    assert machine_indicator(LATHE_1, MachineLoad(unknown=1)).status == "near"


def test_assign_keeps_progress_and_records_history(order):
    BoardStore.advance(card())  # Freeze the automatic route and start Saw.
    BoardStore.advance(card())  # Finish Saw; now at Lathe.
    before = card()
    assert before.location == "Lathe" and before.current_index == 1
    BoardStore.assign_machines(before, {1: LATHE_2.entity_id, 3: LATHE_1.entity_id})
    after = card()
    assert after.location == "Lathe" and after.current_index == 1
    assert [step.completed for step in after.steps] == [True, False, False, False]
    assert after.steps[1].machine_id == LATHE_2.entity_id and after.steps[3].machine_id == LATHE_1.entity_id
    assert after.version == before.version + 1
    assert "Op 2 -> Lathe 2; Op 4 -> Lathe 1" in BoardStore.history(after)[0]
    with pytest.raises(ValueError, match="changed since"):
        BoardStore.assign_machines(before, {1: ""})
    with pytest.raises(ValueError, match="already finished"):
        BoardStore.assign_machines(after, {0: LATHE_1.entity_id})
    with pytest.raises(ValueError, match="not a Lathe machine"):
        BoardStore.assign_machines(after, {1: MILL.entity_id})
    BoardStore.assign_machines(after, {1: ""})
    assert assignments() == {(3, LATHE_1.entity_id)}
    BoardStore.advance(card())
    assert card().steps[1].completed and card().steps[3].machine_id == LATHE_1.entity_id


def test_unreviewed_route_freezes_and_review_saves_or_clears_machines(order):
    BoardStore.assign_machines(card(), {1: LATHE_1.entity_id})
    current = card()
    assert current.reviewed and current.location == "New" and current.steps[1].machine_id == LATHE_1.entity_id
    source, proposed, _warning = BoardStore.proposal(current)
    assert all(not step.machine_id for step in proposed)
    BoardStore.review(current, source, [replace(proposed[3], machine_id=LATHE_2.entity_id)
                                        if index == 3 else step for index, step in enumerate(proposed)])
    assert assignments() == {(3, LATHE_2.entity_id)}
    with pytest.raises(ValueError, match="not a Mill machine"):
        BoardStore.review(card(), source, [replace(step, machine_id=LATHE_1.entity_id) if index == 2 else step
                                           for index, step in enumerate(proposed)])
    assert assignments() == {(3, LATHE_2.entity_id)}


def test_machine_removal_or_type_change_unassigns_operations(order):
    BoardStore.assign_machines(card(), {1: LATHE_1.entity_id, 3: LATHE_2.entity_id})
    assert CapacityStore.assigned_operations(LATHE_1.entity_id) == 1
    CapacityStore.delete(LATHE_1.entity_id)
    assert assignments() == {(3, LATHE_2.entity_id)}
    CapacityStore.save(replace(LATHE_2, station="Mill"))
    assert assignments() == set()
    assert card().location == "New" and card().reviewed


def test_assignments_survive_recovery_and_are_optional(order, tmp_path, monkeypatch):
    BoardStore.assign_machines(card(), {1: LATHE_2.entity_id})
    snapshot = database.create_recovery_snapshot()
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assert card().steps[1].machine_id == LATHE_2.entity_id
    export = snapshot / "master_schedule.json"
    data = json.loads(export.read_text(encoding="utf-8"))
    data["tables"].pop("shop_board_assignments")
    export.write_text(json.dumps(data), encoding="utf-8")
    legacy = restore_database_from_exports(tmp_path / "legacy.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", legacy)
    assert card().reviewed and not card().steps[1].machine_id


@pytest.mark.parametrize("corruption", ["wrong-type", "missing-machine", "missing-step"])
def test_invalid_assignment_export_is_rejected(order, tmp_path, corruption):
    BoardStore.assign_machines(card(), {1: LATHE_2.entity_id})
    snapshot = database.create_recovery_snapshot()
    export = snapshot / "master_schedule.json"
    data = json.loads(export.read_text(encoding="utf-8"))
    record = data["tables"]["shop_board_assignments"][0]
    if corruption == "wrong-type":
        record["machine_id"] = MILL.entity_id
    elif corruption == "missing-machine":
        record["machine_id"] = "gone"
    else:
        record["position"] = 99
    export.write_text(json.dumps(data), encoding="utf-8")
    target = tmp_path / "bad.sqlite3"
    with pytest.raises(DatabaseError):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def test_board_shows_machine_bars_card_line_and_assign_dialog(order, root, monkeypatch):
    BoardStore.advance(card())
    BoardStore.advance(card())
    board = ShopBoard(root, lambda: board.set_rows(ScheduleStore.load_rows()), lambda row: None)
    board.set_rows(ScheduleStore.load_rows())

    def bars(stage):
        return [child for frame in board._column_widgets[stage].winfo_children()
                for child in (frame, *frame.winfo_children()) if isinstance(child, tk.Canvas)
                and child.find_withtag("machine")]

    assert len(bars("Lathe")) == 2 and bars("Mill") == []
    label = board._card_labels[board.cards[0].row.line_id][0]
    assert "Machine: any (unassigned)" in label.cget("text")
    board.selected = board.cards[0]
    board.assign_machines()
    dialog = board._assign_dialog
    assert sorted(dialog._choices) == [1, 3]
    dialog._choices[1][0].set("Lathe 2")
    dialog._save()
    assert not dialog.winfo_exists()
    label = board._card_labels[board.cards[0].row.line_id][0]
    assert "Machine: Lathe 2" in label.cget("text")
    assert card().location == "Lathe"
    board.open_display()
    board._display_station.set("Lathe")
    board._render_display()
    display_box = board._display_body.winfo_children()[0]
    assert any(isinstance(child, tk.Canvas) and child.find_withtag("machine")
               for frame in display_box.winfo_children() for child in (frame, *frame.winfo_children()))
    board.readonly.set(True)
    before = card().version
    board.assign_machines()
    assert card().version == before
    monkeypatch.setattr(tk.Menu, "tk_popup", lambda *args: None)
    event = type("Event", (), {"x_root": 0, "y_root": 0})()
    board._card_menu(event, board.cards[0])
    assert board._open_menu.entrycget(0, "state") == "disabled"
    board.readonly.set(False)
    board._card_menu(event, board.cards[0])
    menu = board._open_menu
    assert menu.entrycget(0, "label") == "Op 2 Machine"
    machines = root.nametowidget(menu.entrycget(0, "menu"))
    assert [machines.entrycget(i, "label") for i in range(3)] == ["Any machine (unassigned)", "Lathe 1", "Lathe 2"]
    assert machines.choice.get() == LATHE_2.entity_id
    machines.invoke(1)
    assert card().steps[1].machine_id == LATHE_1.entity_id and card().location == "Lathe"


def test_single_machine_shops_see_no_machine_ui(order, root):
    CapacityStore.delete(LATHE_2.entity_id)
    board = ShopBoard(root, lambda: None, lambda row: None)
    board.set_rows(ScheduleStore.load_rows())
    assert not any(isinstance(child, tk.Canvas) and child.find_withtag("machine")
                   for box in board._column_widgets.values()
                   for frame in box.winfo_children() for child in (frame, *frame.winfo_children()))
    assert "Machine:" not in board._card_text(board.cards[0])
    assert board._machine_steps(board.cards[0]) == []
