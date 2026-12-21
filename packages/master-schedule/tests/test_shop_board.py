import json
import tkinter as tk
from dataclasses import replace

import pytest

from job_traveler.persistence import JobStore, save_job_and_traveler, save_job_tree
from job_traveler.traveler_factory import build_job_and_traveler, build_job_tree
from master_front_end.recovery import restore_database_from_exports
from master_schedule.board_model import STAGES, estimated_minutes, station_loads
from master_schedule.board_store import BoardStore
from master_schedule.gui import MasterScheduleFrame
from master_schedule.persistence import ScheduleStore
from master_schedule.schedule_model import ScheduleRow
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.po_model import PurchaseOrder
from po_builder.persistence import PurchaseOrderStore
from qms_common import database


@pytest.fixture
def order(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    build = PartBuild(customer="Synthetic", part_number="TEST", revision="A", operation_lines=[
        OperationLine(op_type="Saw Cut", description="Cut blanks", total_minutes=1),
        OperationLine(description="A note is not another operation"),
        OperationLine(op_type="Turn", description="Rough turn", total_minutes=2),
        OperationLine(op_type="Mill", description="Mill flats", total_minutes=3),
        OperationLine(op_type="Turn", description="Finish turn", total_minutes=4),
        OperationLine(op_type="Inspect", description="Final inspection", total_minutes=1),
    ])
    PartBuildStore.save(build)
    po = PurchaseOrder(customer="Synthetic", po_number="BOARD", date_received="2026-10-01")
    po.add_line_item("TEST", "A", 10, "2026-12-01", build.entity_id, unit_price=25)
    PurchaseOrderStore.save(po)
    return po, build


def card():
    return BoardStore.load(ScheduleStore.load_rows())[1][0]


def review():
    current = card()
    source, steps, warning = BoardStore.proposal(current)
    assert not warning
    BoardStore.review(current, source, steps)
    return card()


def finish_route():
    current = review()
    BoardStore.advance(current)  # Start Saw, not finish it.
    BoardStore.advance(card(), through=4)
    return card()


def test_complete_route_is_ready_without_review_and_repeated_stations_are_distinct(order):
    current = card()
    assert not current.reviewed and current.can_advance and not current.warning
    assert [s.station for s in current.steps] == ["Saw", "Lathe", "Mill", "Lathe", "Inspection"]
    assert len(current.steps) == 5
    assert [step.operation_number for step in current.steps] == [1, 3, 4, 5, 6]
    preview = station_loads([current], STAGES)
    assert preview["Lathe"].upcoming_minutes == 60
    assert preview["Lathe"].upcoming_unknown == 0
    current = review()
    assert current.location == "New"
    BoardStore.advance(current)
    current = card()
    assert current.location == "Saw" and current.current_index == 0
    load = station_loads([current], STAGES)
    assert load["Saw"].here_minutes == 10
    assert load["Lathe"].upcoming_minutes == 60
    BoardStore.advance(current)
    current = card()
    assert current.location == "Lathe" and current.current_index == 1
    load = station_loads([current], STAGES)
    assert (load["Lathe"].here_minutes, load["Lathe"].upcoming_minutes) == (20, 40)
    BoardStore.advance(current)
    assert card().location == "Mill"
    BoardStore.advance(card())
    assert card().location == "Lathe" and card().current_index == 3
    assert station_loads([card()], STAGES)["Lathe"].here_minutes == 40
    BoardStore.advance(card())
    BoardStore.advance(card())
    assert card().location == "Complete" and card().current is None
    assert ScheduleStore.load_rows()[0].status == "COMPLETE"
    with pytest.raises(ValueError, match="saved invoices"):
        BoardStore.relocate(card(), "Delivered")
    assert not any(s.here_minutes or s.upcoming_minutes for s in station_loads([card()], STAGES).values())
    assert ScheduleStore.load_rows()[0].unit_price == 25
    assert ScheduleStore.load_rows()[0].status == "COMPLETE"
    with database.open_connection() as connection:
        assert not connection.execute("SELECT 1 FROM invoices").fetchone()
        assert not connection.execute("SELECT 1 FROM jobs").fetchone()
    assert any("Op 5 through 5" in event for event in BoardStore.history(card()))


def test_type_default_and_part_override_feed_repeated_operation_load(order):
    from part_builder.operation_rates import OperationRate, OperationRates
    _po, build = order
    OperationRates().save(100, [
        OperationRate("Turn", 1, work_center="Mill"),
        OperationRate("Saw Cut", 1, work_center="Saw"),
        OperationRate("Mill", 1, work_center="Mill"),
    ])
    build.operation_lines[4].work_center = "Lathe"
    PartBuildStore.save(build)
    assert [step.station for step in card().steps] == ["Saw", "Mill", "Mill", "Lathe", "Inspection"]
    current = review()
    loads = station_loads([current], STAGES)
    assert loads["Mill"].upcoming_minutes == 50
    assert loads["Lathe"].upcoming_minutes == 40
    BoardStore.advance(current)
    BoardStore.advance(card())
    assert card().location == "Mill"
    assert station_loads([card()], STAGES)["Mill"].here_minutes == 20
    BoardStore.advance(card())
    assert card().location == "Mill" and card().current_index == 2


@pytest.mark.parametrize("move", ["advance", "relocate"])
def test_legacy_defaults_and_automatic_route_freeze(order, move):
    po, build = order
    build.operation_lines.insert(0, OperationLine(op_type="Purchase Stock"))
    build.operation_lines.append(OperationLine(op_type="Material Certs"))
    build.operation_lines[-2].total_minutes = 0
    PartBuildStore.save(build)
    from part_builder.operation_rates import OperationRates, OperationRate
    rates = OperationRates()
    shop_rate, operations = rates.load()
    rates.save(shop_rate, [*operations, OperationRate("Material Certs", 1, work_center="Inspection")])
    job, traveler = build_job_and_traveler(
        build, 10, po.line_items[0].due_date, po.customer, po.po_number, po.entity_id, po.line_items[0].entity_id,
    )
    save_job_and_traveler(job, traveler)
    current = card()
    assert [s.minutes_each for s in current.steps] == [0, 1, 2, 3, 4, 1, 0]
    assert current.can_advance and not current.reviewed
    with database.open_connection() as connection:
        assert not connection.execute("SELECT 1 FROM shop_board_cards").fetchone()
    if move == "advance":
        BoardStore.advance(current)
    else:
        BoardStore.relocate(current, "Material")
    current = card()
    assert current.reviewed and current.location == "Material"
    assert any("Auto route" in event for event in BoardStore.history(current))
    BoardStore.advance(current)
    assert card().current_index == 1
    build.operation_lines[1].total_minutes = 50
    PartBuildStore.save(build)
    assert card().steps[1].minutes_each == 1 and not card().warning
    assert card().current_index == 1
    for _ in range(6):
        BoardStore.advance(card())
    assert card().location == "Complete" and card().current is None
    with pytest.raises(ValueError, match="saved invoices"):
        BoardStore.relocate(card(), "Delivered")

    next_po = PurchaseOrder(customer=po.customer, po_number="NEXT-ORDER", date_received="2026-10-01")
    next_po.add_line_item(build.part_number, build.revision, 5, "2026-12-01", build.entity_id, unit_price=25)
    PurchaseOrderStore.save(next_po)
    new_card = next(c for c in BoardStore.load(ScheduleStore.load_rows())[1]
                    if c.row.line_id == next_po.line_items[0].entity_id)
    assert new_card.can_advance and not new_card.reviewed
    assert [s.minutes_each for s in new_card.steps] == [0, 50, 2, 3, 4, 1, 0]
    with database.open_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM job_travelers").fetchone()[0] == 1
        assert not connection.execute("SELECT 1 FROM invoices").fetchone()


def test_auto_route_blocks_missing_center_and_stale_estimates(order):
    _po, build = order
    stale = card()
    build.operation_lines[0].total_minutes = 9
    PartBuildStore.save(build)
    with pytest.raises(ValueError, match="changed"):
        BoardStore.advance(stale)
    build.operation_lines[0].op_type = "Unmapped custom operation"
    PartBuildStore.save(build)
    current = card()
    assert not current.can_advance and "work center" in current.warning
    with pytest.raises(ValueError, match="work center"):
        BoardStore.advance(current)
    with pytest.raises(ValueError, match="work center"):
        BoardStore.relocate(current, "Saw")


def test_configured_routing_minutes_fill_only_zero_build_times_and_freeze(order):
    from part_builder.operation_rates import OperationRates, OperationRate
    _po, build = order
    build.operation_lines[0].total_minutes = 0
    build.operation_lines[-1].total_minutes = 0
    PartBuildStore.save(build)
    rates = OperationRates()
    rates.save(100, [
        OperationRate("Saw Cut", 1, work_center="Saw", routing_minutes=2.5),
        OperationRate("Turn", 1, work_center="Lathe", routing_minutes=99),
        OperationRate("Inspect", 1, work_center="Inspection", routing_minutes=3),
    ])
    current = card()
    assert [s.minutes_each for s in current.steps] == [2.5, 2, 3, 4, 3]
    BoardStore.advance(current)
    frozen = card()
    shop_rate, operations = rates.load()
    rates.save(shop_rate, [replace(op, routing_minutes=8) for op in operations])
    assert card().steps == frozen.steps and not card().warning
    assert BoardStore.proposal(card())[1][0].minutes_each == 8


def test_failed_first_move_does_not_freeze_route(order):
    current = card()
    with pytest.raises(ValueError, match="current operation"):
        BoardStore.advance(current, through=2)
    with pytest.raises(ValueError, match="column"):
        BoardStore.relocate(current, "Missing")
    with pytest.raises(ValueError, match="Finish the route"):
        BoardStore.relocate(current, "Complete")
    assert not card().reviewed
    with database.open_connection() as connection:
        assert not connection.execute("SELECT 1 FROM shop_board_cards").fetchone()
        assert not connection.execute("SELECT 1 FROM shop_board_steps").fetchone()
        assert not connection.execute("SELECT 1 FROM shop_board_events").fetchone()


def test_type_default_changes_do_not_reset_or_block_reviewed_progress(order):
    from part_builder.operation_rates import OperationRates
    rates = OperationRates()
    shop_rate, operations = rates.load()
    review()
    BoardStore.advance(card())
    rates.save(shop_rate, [replace(op, work_center="Mill") if op.name == "Turn" else op for op in operations])
    current = card()
    assert current.location == "Saw" and not current.warning
    assert current.steps[1].station == "Lathe"
    assert BoardStore.proposal(current)[1][1].station == "Mill"
    BoardStore.advance(current)
    assert card().location == "Lathe"


def test_changed_part_override_requires_review_without_silent_progress_reset(order):
    _po, build = order
    review()
    BoardStore.advance(card())
    build.operation_lines[2].work_center = "Mill"
    PartBuildStore.save(build)
    assert card().location == "Saw"
    assert "changed" in card().warning.lower()
    with pytest.raises(ValueError, match="Review Route"):
        BoardStore.advance(card())


def test_traveler_uses_part_override_only_when_route_matches(order):
    po, build = order
    build.operation_lines[2].work_center = "Mill"
    PartBuildStore.save(build)
    job, traveler = build_job_and_traveler(
        build, 10, po.line_items[0].due_date, po.customer, po.po_number, po.entity_id, po.line_items[0].entity_id,
    )
    save_job_and_traveler(job, traveler)
    assert card().steps[1].station == "Mill"
    traveler.operation_steps[0].description = "Different instruction"
    save_job_and_traveler(job, traveler)
    assert "overrides cannot be matched" in card().warning


def test_relocation_does_not_complete_operations_or_reduce_total_load(order):
    current = review()
    BoardStore.relocate(current, "Mill")
    current = card()
    assert current.location == "Mill" and current.current_index == 0
    loads = station_loads([current], STAGES)
    assert sum(s.here_minutes + s.upcoming_minutes for s in loads.values()) == 110
    assert loads["Mill"].here_minutes == 0
    with pytest.raises(ValueError, match="Finish the route"):
        BoardStore.relocate(current, "Delivered")
    BoardStore.advance(current)
    assert card().location == "Saw" and card().current_index == 0


def test_group_completion_and_reopen_last_operation(order):
    current = finish_route()
    assert current.location == "Complete"
    BoardStore.undo(current)
    assert card().current_index == 4 and card().location == "Inspection"
    assert len([step for step in card().steps if step.completed]) == 4


def test_stale_actions_rejected_and_po_resaves_preserve_progress(order):
    current = review()
    BoardStore.advance(current)
    with pytest.raises(ValueError, match="changed"):
        BoardStore.advance(current)
    po, _build = order
    PurchaseOrderStore.save(po)
    assert card().location == "Saw" and not card().warning
    stale = card()
    po.line_items[0].quantity = 15
    PurchaseOrderStore.save(po)
    assert "changed" in card().warning.lower()
    with pytest.raises(ValueError, match="changed"):
        BoardStore.advance(stale)
    source, steps, warning = BoardStore.proposal(card())
    assert not warning
    BoardStore.review(card(), source, steps)
    assert card().location == "New" and card().row.quantity == 15


def test_review_rejects_changed_source_while_dialog_open(order):
    current = card()
    source, steps, _ = BoardStore.proposal(current)
    po, _build = order
    po.line_items[0].quantity += 1
    PurchaseOrderStore.save(po)
    with pytest.raises(ValueError, match="changed"):
        BoardStore.review(current, source, steps)


def test_unknown_times_and_custom_station_are_explicit(order):
    current = card()
    source, steps, _ = BoardStore.proposal(current)
    with pytest.raises(ValueError, match="automatic Qt board view"):
        BoardStore.add_station("Paid")
    BoardStore.add_station("Deburr")
    stages, _ = BoardStore.load(ScheduleStore.load_rows())
    assert stages[-4:] == ("Deburr", "Complete", "Invoiced", "Delivered")
    steps[1] = replace(steps[1], station="Deburr", minutes_each=None)
    steps[2] = replace(steps[2], minutes_each=0)
    BoardStore.review(current, source, steps)
    loads = station_loads([card()], stages)
    assert loads["Deburr"].upcoming_unknown == 1
    assert loads["Mill"].upcoming_unknown == 1 and loads["Mill"].upcoming_minutes == 0
    assert not card().can_advance
    with pytest.raises(ValueError, match="blank"):
        BoardStore.advance(card())
    with pytest.raises(ValueError, match="already"):
        BoardStore.add_station("deburr")


@pytest.mark.parametrize("value", ["NaN", "-1", "inf", "bad"])
def test_invalid_estimates_rejected(value):
    with pytest.raises(ValueError, match="Minutes"):
        estimated_minutes(value)


def test_traveler_order_is_authoritative_and_mismatched_timings_stay_unknown(order):
    po, build = order
    job, traveler = build_job_and_traveler(
        build, 10, po.line_items[0].due_date, po.customer, po.po_number, po.entity_id, po.line_items[0].entity_id,
    )
    traveler.operation_steps[0].description = "Different saved instruction"
    save_job_and_traveler(job, traveler)
    current = card()
    assert current.steps[0].description == "Different saved instruction"
    assert all(step.minutes_each is None for step in current.steps)
    assert not current.can_advance
    with pytest.raises(ValueError, match="cannot be matched"):
        BoardStore.advance(current)
    current = review()
    job2, traveler2 = build_job_and_traveler(
        build, 10, po.line_items[0].due_date, po.customer, po.po_number, po.entity_id, po.line_items[0].entity_id,
    )
    save_job_and_traveler(job2, traveler2)
    assert "changed" in card().warning.lower()
    with pytest.raises(ValueError, match="Multiple jobs"):
        source, steps, warning = BoardStore.proposal(card())
        BoardStore.review(card(), source, steps)


def test_closed_and_blanket_lines_are_excluded(order):
    po, _build = order
    review()
    stale = card()
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    assert BoardStore.load(ScheduleStore.load_rows(include_closed=True))[1] == []
    with pytest.raises(ValueError, match="closed"):
        BoardStore.advance(stale)


@pytest.mark.parametrize("legacy", [False, True])
def test_board_routes_progress_history_and_columns_recover(order, tmp_path, monkeypatch, legacy):
    review()
    BoardStore.add_station("Deburr")
    BoardStore.advance(card())
    BoardStore.advance(card())
    original = card()
    snapshot = database.create_recovery_snapshot()
    if legacy:
        export = snapshot / "master_schedule.json"
        data = json.loads(export.read_text(encoding="utf-8"))
        for name in list(data["tables"]):
            if name.startswith("shop_board_"):
                data["tables"].pop(name)
        data["tables"].pop("machine_name_aliases", None)
        data.pop("machine_registry_version", None)
        export.write_text(json.dumps(data), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    stages, cards = BoardStore.load(ScheduleStore.load_rows())
    restored = cards[0]
    if legacy:
        assert not restored.reviewed and restored.location == "New"
        assert stages == STAGES
    else:
        assert restored.location == original.location
        assert restored.steps == original.steps and restored.version == original.version
        assert not restored.warning
        assert "Deburr" in stages
        assert len(BoardStore.history(restored)) == 3


@pytest.mark.parametrize("corruption", ["missing-table", "unknown-center", "nonfinite", "out-of-order"])
def test_invalid_board_export_is_rejected_without_partial_database(order, tmp_path, corruption):
    from qms_common.database import DatabaseError
    review()
    snapshot = database.create_recovery_snapshot()
    export = snapshot / "master_schedule.json"
    data = json.loads(export.read_text(encoding="utf-8"))
    if corruption == "missing-table":
        data["tables"].pop("shop_board_steps")
    elif corruption == "unknown-center":
        data["tables"]["shop_board_steps"][0]["station"] = "Missing station"
    elif corruption == "nonfinite":
        data["tables"]["shop_board_steps"][0]["minutes_each"] = "inf"
    else:
        data["tables"]["shop_board_steps"][1]["completed"] = 1
    export.write_text(json.dumps(data), encoding="utf-8")
    target = tmp_path / "bad.sqlite3"
    with pytest.raises(DatabaseError):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


@pytest.fixture
def root():
    window = tk.Tk()
    yield window
    window.destroy()


def test_board_integration_filters_readonly_and_display(order, root, monkeypatch):
    review()
    screen = MasterScheduleFrame(root)
    screen.pack(fill=tk.BOTH, expand=True)
    root.geometry("1100x760")
    root.update()
    board = screen.board_view
    screen.notebook.select(board)
    root.update()
    assert len(board.cards) == 1 and board.stages == STAGES
    board.selected = board.cards[0]
    board._selection_changed()
    board.readonly.set(True)
    board.render()
    before = card().version
    board.advance()
    board.drop(board.cards[0], "Mill")
    assert card().version == before
    assert str(board.buttons["Review Route..."]["state"]) == "disabled"
    assert str(board.buttons["Documents..."]["state"]) == "normal"
    board.open_display()
    root.update()
    assert board._display.winfo_exists()
    text = board._card_text(board.cards[0])
    assert "25.00" not in text and "Unit" not in text
    screen.search_var.set("no matching work")
    root.update()
    assert board.cards == []
    screen.search_var.set("")
    root.update()
    assert len(board.cards) == 1
    board._display.destroy()


def test_master_schedule_uses_injected_api_rows(order, root, monkeypatch):
    expected = ScheduleStore.load_rows(include_closed=True, include_components=True)
    calls = []

    def load_rows():
        calls.append(True)
        return expected

    monkeypatch.setattr(
        ScheduleStore, "load_rows",
        lambda **_kwargs: pytest.fail("API-backed screen must not read schedule rows directly"),
    )
    screen = MasterScheduleFrame(root, limited=True, schedule_rows_loader=load_rows)

    assert calls == [True]
    assert screen._all_rows == expected


def test_api_preview_edit_comment_uses_injected_saver_and_refreshes(root, monkeypatch):
    row = ScheduleRow("line", "po", "104", "Example", "SAMPLE-1", "C", 10, "")
    saved = []

    def save_comment(line_id, comment):
        saved.append((line_id, comment))
        row.comment = comment.strip()

    monkeypatch.setattr(
        ScheduleStore, "load_rows",
        lambda **_kwargs: pytest.fail("The API preview must not load schedule rows directly"),
    )
    monkeypatch.setattr(
        "master_schedule.gui.simpledialog.askstring",
        lambda *_args, **kwargs: "  API comment  " if kwargs["initialvalue"] == "" else None,
    )
    screen = MasterScheduleFrame(
        root, schedule_rows_loader=lambda: [row], schedule_comment_saver=save_comment, api_preview=True,
    )
    screen.pack()
    root.update()
    assert [item.line_id for item in screen._rows] == ["line"]
    assert screen.tree.get_children() == ("line",)
    assert not screen.comment_button.instate(["!disabled"])

    screen.tree.selection_set("line")
    assert screen.tree.selection() == ("line",)
    assert screen._selected_row() is row
    screen._update_buttons()
    assert screen.comment_button.instate(["!disabled"])
    screen.comment_button.invoke()

    assert saved == [("line", "  API comment  ")]
    assert screen._all_rows[0].comment == "API comment"
    assert screen.tree.set("line", "comment") == "API comment"


def test_api_schedule_preview_displays_and_filters_rows_without_local_stores(root, monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("The API preview must not use local schedule stores or load other tabs")

    monkeypatch.setattr(ScheduleStore, "load_rows", unexpected)
    monkeypatch.setattr("master_schedule.gui.database_signature", unexpected)
    monkeypatch.setattr("master_schedule.gui.CrystalBallStore.stock_counts", unexpected)
    monkeypatch.setattr("master_schedule.gui.QuotesView", unexpected)
    monkeypatch.setattr("master_schedule.gui.ShopBoard", unexpected)
    opening = ScheduleRow("open", "po", "104", "Example", "SAMPLE-1", "C", 10, "")
    closed = replace(opening, line_id="closed", line_number=2, closed=True)
    unrelated = replace(opening, line_id="other", purchase_order_id="other-po", part_number="SAMPLE-2")
    screen = MasterScheduleFrame(
        root, schedule_rows_loader=lambda: [opening, closed, unrelated], api_preview=True,
    )
    screen.pack()
    root.update()

    screen.search_var.set("sample-1")
    assert set(screen.tree.get_children()) == {"open", "closed"}
    assert screen.summary_label.cget("text") == "2 matching lines   |   1 open   |   1 closed"
    assert [screen.notebook.tab(tab, "text") for tab in screen.notebook.tabs()] == ["Schedule"]
    assert not screen.tree.bind("<Double-1>") and not screen.tree.bind("<Button-3>")

    screen.schedule_view.set("By PO")
    (group,) = screen.tree.get_children()
    assert set(screen.tree.get_children(group)) == {"open", "closed"}
    screen.show_closed_var.set(False)
    screen.refresh()
    assert screen.tree.get_children(group) == ("open",)


def test_drag_confirmation_distinguishes_finish_from_relocation(order, root, monkeypatch):
    current = review()
    BoardStore.advance(current)
    screen = MasterScheduleFrame(root)
    board = screen.board_view
    board.set_rows(screen._visible_rows())
    monkeypatch.setattr("master_schedule.board_view.messagebox.askyesnocancel", lambda *a, **k: None)
    board.drop(board.cards[0], "Lathe")
    assert card().location == "Saw"
    monkeypatch.setattr("master_schedule.board_view.messagebox.askyesnocancel", lambda *a, **k: False)
    board.drop(board.cards[0], "Lathe")
    assert card().location == "Lathe" and card().current_index == 0
    BoardStore.advance(card())  # Return to Saw.
    board.set_rows(screen._visible_rows())
    monkeypatch.setattr("master_schedule.board_view.messagebox.askyesnocancel", lambda *a, **k: True)
    board.drop(board.cards[0], "Lathe")
    assert card().location == "Lathe" and card().current_index == 1


def test_finish_through_moves_card_to_the_clicked_operation(order, root, monkeypatch):
    BoardStore.advance(review())  # Start at Saw (Op 1).
    screen = MasterScheduleFrame(root)
    board = screen.board_view
    board.set_rows(screen._visible_rows())
    board.selected = board.cards[0]
    asked = []
    monkeypatch.setattr("master_schedule.board_view.messagebox.askyesno",
                        lambda title, message, **k: asked.append(message) or answer)
    dialog = board.finish_through()
    labels = list(dialog.choices)
    assert labels == ["Op 3 | Lathe - Turn", "Op 4 | Mill - Mill", "Op 5 | Lathe - Turn",
                      "Op 6 | Inspection - Inspect", "Complete - all operations finished"]
    assert not any("Step" in label for label in labels)
    answer = False
    dialog.choices["Op 4 | Mill - Mill"].invoke()
    assert not dialog.dialog.winfo_exists()
    assert card().location == "Saw" and card().current_index == 0
    answer = True
    board.finish_through().choices["Op 4 | Mill - Mill"].invoke()
    assert "Op 1 through Op 3" in asked[-1] and "Op 4 | Mill - Mill" in asked[-1]
    assert card().location == "Mill" and card().current_index == 2
    assert [step.completed for step in card().steps] == [True, True, False, False, False]
    board.set_rows(screen._visible_rows())
    board.selected = board.cards[0]
    board.finish_through().choices["Complete - all operations finished"].invoke()
    assert "Op 4 through Op 6" in asked[-1] and "Complete" in asked[-1]
    assert card().location == "Complete"


def test_consecutive_operations_at_same_center_advance_without_moving(order):
    current = card()
    source, steps, _ = BoardStore.proposal(current)
    steps[0] = replace(steps[0], station="Lathe")
    BoardStore.review(current, source, steps)
    BoardStore.advance(card())
    BoardStore.advance(card())
    assert card().location == "Lathe" and card().current_index == 1
    load = station_loads([card()], STAGES)["Lathe"]
    assert (load.here_minutes, load.upcoming_minutes) == (20, 40)


def test_all_operation_centers_must_be_reviewed_and_timing_edits_are_frozen(order):
    current = card()
    source, steps, _ = BoardStore.proposal(current)
    with pytest.raises(ValueError, match="work center"):
        BoardStore.review(current, source, [replace(steps[0], station="New"), *steps[1:]])
    with pytest.raises(ValueError, match="Minutes"):
        BoardStore.review(current, source, [replace(steps[0], minutes_each=float("nan")), *steps[1:]])
    with pytest.raises(ValueError, match="too large"):
        BoardStore.review(current, source, [replace(steps[0], minutes_each=1e308), *steps[1:]])
    review()
    _po, build = order
    build.operation_lines[0].total_minutes = 500
    PartBuildStore.save(build)
    assert card().steps[0].minutes_each == 1 and not card().warning


def test_documents_are_lazy_and_missing_drawings_are_reported(order, root, monkeypatch):
    from pathlib import Path
    from qms_common.document_gathering import GatheredDocuments
    calls = []
    monkeypatch.setattr("master_schedule.board_view.current_document_root", lambda: Path("C:\\Synthetic"))

    def collect(*args, **kwargs):
        calls.append((args, kwargs))
        return GatheredDocuments(warnings=["Missing attachment"])

    monkeypatch.setattr("master_schedule.board_view.collect_documents", collect)
    screen = MasterScheduleFrame(root)
    board = screen.board_view
    board.set_rows(screen._visible_rows())
    assert calls == []
    board.selected = board.cards[0]
    board.readonly.set(True)
    board.documents()
    root.update()
    assert len(calls) == 1
    assert calls[0][0][2][0].revision == "A"
    dialogs = [child for child in board.winfo_children() if isinstance(child, tk.Toplevel)]
    text = "\n".join(str(child.cget("text")) for dialog in dialogs for child in dialog.winfo_children()
                     if child.winfo_class() == "TLabel")
    assert "No drawing" in text and "No saved traveler" in text and "Missing attachment" in text


def test_card_actions_fit_narrow_workspace(order, root):
    screen = MasterScheduleFrame(root)
    screen.pack(fill=tk.BOTH, expand=True)
    root.geometry("950x740")
    root.update()
    board = screen.board_view
    screen.notebook.select(board)
    root.update()
    for button in board.buttons.values():
        assert button.winfo_ismapped()
        assert button.winfo_rootx() + button.winfo_width() <= board.winfo_rootx() + board.winfo_width()
    assert "$" not in screen.summary_label.cget("text")


def test_work_center_and_next_badges_match_across_themes_and_display(order, root):
    from master_schedule.board_view import work_center_color
    from qms_common.theme import DARK, LIGHT, apply_theme

    def labels(widget):
        found = []
        for child in widget.winfo_children():
            if child.winfo_class() in ("Label", "TLabel"):
                found.append(child)
            found.extend(labels(child))
        return found

    screen = MasterScheduleFrame(root)
    board = screen.board_view
    board.set_rows(screen._visible_rows())
    board.open_display()
    for theme in (LIGHT, DARK):
        apply_theme(root, theme)
        root.update()
        header = next(w for w in labels(board._column_widgets["Lathe"])
                      if w.cget("text") == "Lathe (0)")
        body = board._card_labels[board.cards[0].row.line_id][0]
        badge = next(w for w in labels(body.master) if w.cget("text") == "TEST Rev A")
        assert body.master.winfo_children()[0] == badge
        assert "Next:" not in body.cget("text")
        assert "TEST Rev A" not in body.cget("text")
        assert board.cards[0].invoice_text not in body.cget("text")
        assert badge.cget("background") == header.cget("background") == work_center_color("Lathe")
        assert badge.cget("foreground") == "#ffffff"
        assert badge.bind("<ButtonPress-1>") and badge.bind("<ButtonRelease-1>")
        board.selected = board.cards[0]
        board._selection_changed()
        assert badge.cget("background") == work_center_color("Lathe")
        display_badge = next(w for w in labels(board._display_body) if w.cget("text") == "TEST Rev A")
        assert display_badge.cget("background") == header.cget("background")
    assert len({work_center_color(stage) for stage in STAGES}) == len(STAGES)
    custom_color = work_center_color("Deburr")
    BoardStore.add_station("Deburr")
    board.set_rows(screen._visible_rows())
    custom_header = next(w for w in labels(board._column_widgets["Deburr"])
                         if w.cget("text") == "Deburr (0)")
    assert custom_header.cget("background") == custom_color
    board._display.destroy()


def test_card_invoice_text_only_when_finished_in_complete(order, root):
    screen = MasterScheduleFrame(root)
    board = screen.board_view
    current = card()
    assert current.invoice_text not in board._card_text(current)
    finished_steps = [replace(step, completed=True) for step in current.steps]
    finished = replace(current, steps=finished_steps, reviewed=True, location="Complete")
    assert finished.invoice_text in board._card_text(finished)
    assert current.invoice_text not in board._card_text(replace(current, location="Complete"))
    delivered = replace(finished, location="Delivered")
    assert delivered.invoice_text not in board._card_text(delivered)
    header = board._card_header(board, replace(current, steps=[current.steps[0]]))
    from master_schedule.board_view import work_center_color
    assert header.cget("background") == work_center_color("Complete")
    header.destroy()


def invoice_quantity(order, quantity, number="BOARD-INV"):
    from invoicing.invoice_model import Invoice
    from invoicing.persistence import InvoiceStore
    po, _build = order
    invoice = Invoice(invoice_number=number, date="2026-10-01", purchase_order_id=po.entity_id)
    invoice.add_line_item(po.line_items[0].entity_id, "TEST", "A", quantity, 25)
    InvoiceStore.save(invoice, as_new=True)
    return invoice


def test_board_and_schedule_share_production_but_not_payment(order):
    from invoicing.persistence import InvoiceStore
    assert card().row.status == "NEW"
    current = review()
    assert current.row.status == "NEW"
    BoardStore.advance(current)
    assert card().row.status == "IN PROCESS"
    current = card()
    BoardStore.advance(current, through=len(current.steps) - 1)
    assert card().row.status == "COMPLETE"
    invoice = invoice_quantity(order, 10)
    current = card()
    assert current.row.status == "COMPLETE"
    assert current.row.billing_status == "INVOICED"
    assert current.delivery_ready and "eligible for delivery" in current.invoice_text
    BoardStore.relocate(current, "Delivered")
    assert card().row.status == "DELIVERED"
    assert not card().row.can_close
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-10-02")
    assert card().row.status == "DELIVERED"
    assert card().row.billing_status == "PAID" and card().row.can_close
    BoardStore.undo(card())
    assert card().row.status == "IN PROCESS"
    assert not card().row.can_close


def test_partial_invoices_do_not_allow_whole_lot_delivery(order):
    finish_route()
    invoice_quantity(order, 4)
    current = card()
    assert current.row.billing_status == "PARTIAL" and not current.delivery_ready
    assert "4/10" in current.invoice_text
    with pytest.raises(ValueError, match="4/10"):
        BoardStore.relocate(current, "Delivered")
    invoice_quantity(order, 6, "BOARD-INV-2")
    # Invoice saves do not update the card version. Delivery still checks fresh DB coverage.
    BoardStore.relocate(current, "Delivered")
    assert card().row.status == "DELIVERED"


def test_invoice_ready_is_not_route_ready_and_relocation_cannot_reset_progress(order):
    invoice_quantity(order, 10)
    current = review()
    assert current.row.delivery_ready and not current.delivery_ready
    assert "finish/review route" in current.invoice_text
    with pytest.raises(ValueError, match="Finish the route"):
        BoardStore.relocate(current, "Delivered")
    BoardStore.advance(current)
    BoardStore.advance(card())
    with pytest.raises(ValueError, match="New means"):
        BoardStore.relocate(card(), "New")


def test_delivery_rechecks_invoice_coverage_in_the_write_transaction(order):
    finish_route()
    invoice = invoice_quantity(order, 10)
    current = card()
    assert current.delivery_ready
    with database.open_connection() as connection:
        connection.execute("DELETE FROM invoice_line_items WHERE invoice_id=?", (invoice.entity_id,))
    with pytest.raises(ValueError, match="0/10"):
        BoardStore.relocate(current, "Delivered")
    assert card().location == "Complete"


def test_invoiced_column_needs_full_invoice_coverage_and_keeps_production_complete(order):
    finish_route()
    invoice_quantity(order, 4)
    with pytest.raises(ValueError, match=r"Invoiced requires .*\(4/10 invoiced\)"):
        BoardStore.relocate(card(), "Invoiced")
    assert card().location == "Complete"
    invoice_quantity(order, 6, "BOARD-INV-2")
    BoardStore.relocate(card(), "Invoiced")
    current = card()
    assert current.location == "Invoiced" and current.row.board_location == "Invoiced"
    assert current.row.status == "COMPLETE" and current.invoice_text == "Invoiced - full invoice coverage"
    BoardStore.relocate(current, "Delivered")
    assert card().row.status == "DELIVERED"


def test_boards_created_before_invoiced_gain_the_column_before_delivered(order):
    review()
    with database.open_connection() as connection:
        connection.execute("DELETE FROM shop_board_stages WHERE name='Invoiced'")
        connection.execute("UPDATE shop_board_stages SET position=position-1 WHERE name='Delivered'")
    stages = BoardStore.load(ScheduleStore.load_rows())[0]
    assert stages == STAGES and stages.index("Invoiced") == stages.index("Delivered") - 1
    with database.open_connection() as connection:
        from master_schedule.persistence import ensure_schema
        ensure_schema(connection)
        assert connection.execute("SELECT COUNT(*) FROM shop_board_stages WHERE name='Invoiced'").fetchone()[0] == 1


def test_invoiced_migration_refuses_a_work_center_with_that_name(order):
    from master_schedule.board_schema import migrate_board_stages
    from qms_common.database import DatabaseError
    review()
    with database.open_connection() as connection:
        connection.execute("UPDATE shop_board_stages SET name='invoiced' WHERE name='Invoiced'")
        connection.execute("UPDATE shop_board_stages SET position=-1 WHERE name='invoiced'")
    with database.open_connection() as connection:
        with pytest.raises(DatabaseError, match="Invoiced board column"):
            migrate_board_stages(connection)


def test_legacy_board_endpoint_names_migrate_without_resetting_progress(order):
    finish_route()
    invoice_quantity(order, 10)
    BoardStore.relocate(card(), "Delivered")
    original = card()
    events = BoardStore.history(original)
    with database.open_connection() as connection:
        connection.execute("UPDATE shop_board_stages SET name='Not Started' WHERE name='New'")
        connection.execute("UPDATE shop_board_stages SET name='Shipped' WHERE name='Delivered'")
        connection.execute("UPDATE shop_board_cards SET location='Shipped' WHERE line_id=?",
                           (original.row.line_id,))
    migrated = card()
    assert migrated.location == "Delivered" and migrated.row.status == "DELIVERED"
    assert migrated.version == original.version and migrated.steps == original.steps
    assert BoardStore.history(migrated) == events
    assert BoardStore.load(ScheduleStore.load_rows())[0] == STAGES


def test_legacy_board_exports_restore_with_current_endpoint_names(order, tmp_path):
    review()
    snapshot = database.create_recovery_snapshot()
    export = snapshot / "master_schedule.json"
    data = json.loads(export.read_text(encoding="utf-8"))
    for stage in data["tables"]["shop_board_stages"]:
        stage["name"] = {"New": "Not Started", "Delivered": "Shipped"}.get(stage["name"], stage["name"])
    data["tables"]["shop_board_cards"][0]["location"] = "Not Started"
    export.write_text(json.dumps(data), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "legacy.sqlite3", snapshot)
    with database.open_connection(target) as connection:
        assert connection.execute("SELECT location FROM shop_board_cards").fetchone()[0] == "New"
        assert {r[0] for r in connection.execute("SELECT name FROM shop_board_stages")} == set(STAGES)


def test_stage_migration_refuses_conflicting_custom_column(order):
    from master_schedule.board_schema import migrate_board_stages
    from qms_common.database import DatabaseError
    review()
    with database.open_connection() as connection:
        connection.execute("UPDATE shop_board_stages SET name='Not Started' WHERE name='New'")
        connection.execute("INSERT INTO shop_board_stages VALUES ('New',100)")
    with database.open_connection() as connection:
        with pytest.raises(DatabaseError, match="already uses that name"):
            migrate_board_stages(connection)
        assert connection.execute("SELECT 1 FROM shop_board_stages WHERE name='Not Started'").fetchone()


def test_new_endpoints_are_not_operation_work_centers(order):
    from part_builder.operation_rates import validate_work_center, work_center_choices
    for name in ("New", "Invoiced", "Delivered"):
        with pytest.raises(ValueError):
            validate_work_center(name)
    with database.open_connection() as connection:
        from master_schedule.persistence import ensure_schema
        ensure_schema(connection)
    assert not {"New", "Invoiced", "Delivered"} & set(work_center_choices())
    for name in ("Shipped", "Not Started"):
        with pytest.raises(ValueError, match="legacy board status"):
            BoardStore.add_station(name)


@pytest.fixture
def assembly_order(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "assembly.sqlite3"))
    component = PartBuild(
        customer="Synthetic", part_number="COMP-100", revision="A",
        operation_lines=[OperationLine(op_type="Turn", description="Turn component", total_minutes=2)],
    )
    PartBuildStore.save(component)
    sub_component_step = OperationLine(op_type="Sub Component", description="Install component")
    assembly = PartBuild(
        customer="Synthetic", part_number="UNIT-100", revision="A",
        operation_lines=[
            OperationLine(op_type="Assembly", description="Assemble unit", total_minutes=1, work_center="Inspection"),
            sub_component_step,
        ],
        expense_lines=[ExpenseLine(
            name="Component", component_build_id=component.entity_id, component_quantity=2,
            linked_operation_id=sub_component_step.entity_id,
        ), ExpenseLine(name="Fasteners", package_quantity=10, assembly_quantity=2, cost_per_package=1)],
    )
    PartBuildStore.save(assembly)
    po = PurchaseOrder(customer="Synthetic", po_number="ASSEMBLY", date_received="2026-10-01")
    po.add_line_item("UNIT-100", "A", 3, "2026-12-20", assembly.entity_id, unit_price=25)
    PurchaseOrderStore.save(po)
    tree = build_job_tree(
        assembly, 3, "2026-12-20", po.customer, po.po_number,
        po.entity_id, po.line_items[0].entity_id,
    )
    save_job_tree(tree, as_new=True)
    return po, assembly, tree


def test_component_jobs_get_independent_board_cards_and_complete_status(assembly_order):
    po, _, tree = assembly_order

    _stages, cards, _machines = BoardStore.load_state(ScheduleStore.load_rows())
    component_cards = [item for item in cards if item.row.is_component_job]
    assert len(component_cards) == 1
    component_card = component_cards[0]
    assert component_card.row.quantity == 6
    assert component_card.row.root_line_id == po.line_items[0].entity_id
    source, proposed, warning = BoardStore.proposal(component_card)
    assert not warning
    assert [step.op_type for step in proposed] == ["Turn"]
    BoardStore.review(component_card, source, proposed)
    cards = BoardStore.load(ScheduleStore.load_rows())[1]
    component_card = next(item for item in cards if item.row.is_component_job)
    BoardStore.advance(component_card)
    cards = BoardStore.load(ScheduleStore.load_rows())[1]
    BoardStore.advance(next(item for item in cards if item.row.is_component_job))

    assert JobStore.load(tree.children[0].job.entity_id).status == "Complete"
    cards = BoardStore.load(ScheduleStore.load_rows())[1]
    with pytest.raises(ValueError, match="cannot be marked Invoiced"):
        BoardStore.relocate(next(item for item in cards if item.row.is_component_job), "Invoiced")


def test_schedule_internal_rows_progress_readiness_and_closure_keep_po_totals(assembly_order):
    from datetime import date
    from master_schedule.schedule_model import OrderProgress, summarize

    po, _, tree = assembly_order
    rows = ScheduleStore.load_rows(include_components=True)
    assert len(rows) == 2 and len(ScheduleStore.load_rows()) == 1
    parent = next(row for row in rows if not row.is_component_job)
    component = next(row for row in rows if row.is_component_job)
    assert (component.line_number, component.root_line_id, component.parent_job_id) == (
        1, po.line_items[0].entity_id, parent.job_id,
    )
    assert parent.readiness == "0 of 2 ready"
    assert component.billing_status == "INTERNAL" and component.unit_price is None
    assert summarize(rows, date(2026, 12, 22)).line_count == 1
    assert summarize(rows, date(2026, 12, 22)).open_value == 75
    assert OrderProgress.from_lines(rows).total == 1
    # Readiness is information, not a gate on either the assembly or its component.
    cards = BoardStore.load(rows)[1]
    root_card = next(card for card in cards if not card.row.is_component_job)
    assert root_card.can_advance and root_card.steps[0].minutes_each == 1
    BoardStore.advance(root_card)
    component_card = next(card for card in cards if card.row.is_component_job)
    BoardStore.advance(component_card)
    cards = BoardStore.load(rows)[1]
    BoardStore.advance(next(card for card in cards if card.row.is_component_job))
    with database.open_connection() as connection:
        connection.execute(
            "UPDATE job_purchased_component_requirements SET received=1 WHERE id=?",
            (tree.purchased_requirements[0].entity_id,),
        )
    ScheduleStore.set_comment(component.line_id, "Ready for assembly")
    rows = ScheduleStore.load_rows(include_components=True)
    parent = next(row for row in rows if not row.is_component_job)
    component = next(row for row in rows if row.is_component_job)
    assert parent.readiness == "2 of 2 ready"
    assert component.status == "COMPLETE" and component.is_finished
    assert not component.is_late(date(2026, 12, 22)) and not component.can_close
    assert component.comment == "Ready for assembly" and not parent.comment
    PurchaseOrderStore.set_line_closed(parent.line_id, True)
    assert not ScheduleStore.load_rows(include_components=True)
    closed = ScheduleStore.load_rows(include_closed=True, include_components=True)
    assert len(closed) == 2 and all(row.closed for row in closed)
    assert not any(row.can_close for row in closed)


def test_bom_changes_block_board_actions_without_resetting_progress(assembly_order):
    po, assembly, _ = assembly_order
    cards = BoardStore.load(ScheduleStore.load_rows(include_components=True))[1]
    child = next(card for card in cards if card.row.is_component_job)
    BoardStore.advance(child)
    assembly.expense_lines[0].component_quantity = 3
    PartBuildStore.save(assembly)
    rows = ScheduleStore.load_rows(include_components=True)
    assert all(row.traveler_out_of_sync for row in rows)
    stale_cards = BoardStore.load(rows)[1]
    assert len(stale_cards) == len({card.row.line_id for card in stale_cards}) == 2
    assert all(card.warning for card in stale_cards)
    for current in stale_cards:
        with pytest.raises(ValueError):
            BoardStore.advance(current)
    with database.open_connection() as connection:
        assert connection.execute("SELECT location FROM shop_board_cards WHERE line_id=?", (child.row.line_id,)).fetchone()[0] == "Lathe"


def test_board_component_filter_uses_exact_matches_without_duplicate_cards(assembly_order, root, monkeypatch):
    from master_schedule.board_view import ShopBoard

    rows = ScheduleStore.load_rows(include_components=True)
    component = next(row for row in rows if row.is_component_job)
    load = BoardStore.load_state
    calls = []

    def tracked(source):
        calls.append(len(source))
        return load(source)

    monkeypatch.setattr(BoardStore, "load_state", tracked)
    board = ShopBoard(root, lambda: None, lambda row: None)
    board.set_rows([component], reload=False, source_rows=rows)
    assert [card.row.line_id for card in board.cards] == [component.line_id]
    board.set_rows(rows, reload=False, source_rows=rows)
    assert len(board.cards) == len({card.row.line_id for card in board.cards}) == 2
    board.set_rows([row for row in rows if not row.is_component_job], reload=False, source_rows=rows)
    assert len(board.cards) == 1 and not board.cards[0].row.is_component_job
    assert calls == [2]


def test_close_line_confirmation_can_be_skipped_for_this_session(root, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from master_schedule import gui

    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    monkeypatch.setattr(gui.MasterScheduleFrame, "_skip_close_confirmation", False)
    closed = []
    monkeypatch.setattr(gui.ScheduleStore, "set_line_closed", lambda line_id, value: closed.append((line_id, value)))
    rows = iter(SimpleNamespace(can_close=True, line_id=f"line-{n}", part_number="P", display_number=f"{n}")
                for n in range(4))
    screen = MasterScheduleFrame(root)
    monkeypatch.setattr(screen, "_selected_row", lambda: next(rows))
    monkeypatch.setattr(screen, "refresh", lambda: None)

    def answer(choice, skip=False):
        def respond():
            dialog = next(child for child in screen.winfo_children() if isinstance(child, tk.Toplevel))
            widgets = list(dialog.winfo_children()[0].winfo_children())
            check = next(widget for widget in widgets if widget.winfo_class() == "TCheckbutton")
            assert check.cget("text") == "Don't show this again this session"
            if skip:
                check.invoke()
            buttons = widgets[-1].winfo_children()
            next(button for button in buttons if button.cget("text") == choice).invoke()
        root.after(50, respond)

    answer("No", skip=True)
    screen._close_line()
    assert closed == [] and not gui.MasterScheduleFrame._skip_close_confirmation
    answer("Yes")
    screen._close_line()
    assert closed == [("line-1", True)] and not gui.MasterScheduleFrame._skip_close_confirmation
    answer("Yes", skip=True)
    screen._close_line()
    assert gui.MasterScheduleFrame._skip_close_confirmation
    monkeypatch.setattr(gui, "_CloseLineDialog", lambda *a, **k: pytest.fail("Confirmation shown again"))
    MasterScheduleFrame(root)  # Another schedule screen in the same application session.
    screen._close_line()
    assert closed == [("line-1", True), ("line-2", True), ("line-3", True)]
