import json
import tkinter as tk
from dataclasses import replace
from datetime import date

import pytest

from master_front_end.recovery import restore_database_from_exports
from master_schedule.board_model import STAGES, StationLoad
from master_schedule.board_store import BoardStore
from master_schedule.board_view import ShopBoard
from master_schedule.capacity import CapacityStore, Machine, capacity_indicator, capacity_text, daily_hours
from master_schedule.capacity_view import MachineCapacityDialog
from qms_common import database
from qms_common.database import DatabaseError


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    path = database.create_database_file(tmp_path / "test.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def test_machine_capacity_arithmetic_and_type_rollup():
    first = Machine("Mill 1", "Mill", 8, (0, 1, 2, 3, 4))
    second = Machine("Mill 2", "Mill", 6, (1, 2, 3, 4, 5))
    lathe = Machine("Lathe 1", "Lathe", 24, (0, 1, 2, 3, 4, 5, 6))
    machines = [first, second, lathe]
    assert first.weekly_hours == 40 and second.weekly_hours == 30
    assert lathe.weekly_hours == 168
    assert first.hours_on(date(2026, 10, 26)) == 8  # Monday
    assert second.hours_on(date(2026, 10, 26)) == 0
    assert capacity_text(machines, "Mill", date(2026, 10, 26)) == "Capacity: 8 h today | 70 h/week"
    assert capacity_text(machines, "Mill", date(2026, 10, 27)) == "Capacity: 14 h today | 70 h/week"
    assert capacity_text(machines, "Mill", date(2026, 10, 25)) == "Capacity: 0 h today | 70 h/week"
    assert capacity_text([], "Saw", date.today()) == "Capacity: not configured"
    assert Machine("Disabled", "Mill", 0, ()).weekly_hours == 0
    assert Machine("Fractional", "Mill", 7.5, (0,)).weekly_hours == 7.5


@pytest.mark.parametrize("hours,status,fraction", [
    (0, "available", 0), (63.9, "available", 63.9 / 80),
    (64, "near", 0.8), (80, "near", 1), (100, "over", 1),
])
def test_weekly_indicator_thresholds_and_clamped_bar(hours, status, fraction):
    machines = [Machine("Mill 1", "Mill"), Machine("Mill 2", "Mill"), Machine("Lathe", "Lathe")]
    indicator = capacity_indicator(machines, "Mill", StationLoad(
        here_minutes=hours * 30, upcoming_minutes=hours * 30,
    ))
    assert indicator.status == status
    assert indicator.fraction == pytest.approx(fraction)
    assert f"{hours:g} h / 80 h" in indicator.text
    if hours == 100:
        assert "125%" in indicator.text


def test_weekly_indicator_unknown_estimates_and_unavailable_capacity():
    load = StationLoad(here_minutes=60, upcoming_unknown=2)
    missing = capacity_indicator([], "Mill", load)
    assert missing.status == "unknown" and "not configured" in missing.text
    assert "2 unknown ops" in missing.text
    disabled = [Machine("Mill", "Mill", 0, ())]
    assert capacity_indicator(disabled, "Mill", load).status == "over"
    assert capacity_indicator(disabled, "Mill", StationLoad()).status == "unknown"
    known_capacity = capacity_indicator([Machine("Mill", "Mill")], "Mill", load)
    assert known_capacity.status == "near" and "at least" in known_capacity.text
    assert "2 unknown ops" in known_capacity.text


def test_capacity_bars_render_in_both_views_and_follow_theme(selected_database):
    from qms_common.theme import DARK, LIGHT, apply_theme, palette
    root = tk.Tk()
    root.withdraw()
    try:
        board = ShopBoard(root, lambda: None, lambda row: None)
        board.set_rows([])
        board.machines = [Machine("Mill", "Mill")]
        board.render()
        box = board._column_widgets["Mill"]
        bars = [child for child in box.winfo_children() if isinstance(child, tk.Canvas)]
        assert len(bars) == 1
        assert bars[0].coords("fill") == [0, 0, 0, 12]
        apply_theme(root, DARK)
        board.render()
        box = board._column_widgets["Mill"]
        bar = next(child for child in box.winfo_children() if isinstance(child, tk.Canvas))
        assert bar.itemcget("fill", "fill") == palette()["success"]
        board.open_display()
        board._display_station.set("Mill")
        board._render_display()
        display_box = board._display_body.winfo_children()[0]
        assert any(isinstance(child, tk.Canvas) for child in display_box.winfo_children())
        board.readonly.set(True)
        board.render()
        assert any(isinstance(child, tk.Canvas) for child in board._column_widgets["Mill"].winfo_children())
    finally:
        apply_theme(root, LIGHT)
        root.destroy()


def test_invoice_readiness_text_and_success_cue_survive_selection_and_display(selected_database):
    from master_schedule.board_model import BoardCard, BoardStep
    from master_schedule.schedule_model import InvoiceRef, ScheduleRow
    from qms_common.theme import palette

    root = tk.Tk()
    root.withdraw()
    try:
        board = ShopBoard(root, lambda: None, lambda row: None)
        board.set_rows([])
        row = ScheduleRow("line", "po", "PO-1", "Synthetic", "PART", "A", 10, "2026-12-01",
                          invoices=[InvoiceRef("inv", "INV-1", "2026-10-01", "NET30", "", 10, 1)])
        ready = BoardCard(row, location="Complete", reviewed=True,
                          steps=[BoardStep("Mill", "Mill", "Finish", completed=True)])
        board.cards = [ready]
        board.render()
        label = board._card_labels[row.line_id][0]
        assert "Invoice ready - eligible for delivery" in label.cget("text")
        assert label.cget("foreground") == palette()["success"]
        assert label.master.cget("highlightbackground") == palette()["success"]
        board.selected = ready
        board._selection_changed()
        assert label.cget("foreground") == palette()["select_fg"]
        assert label.master.cget("highlightbackground") == palette()["success"]
        assert "eligible for delivery" in label.cget("text")
        board.open_display()
        board._display_station.set("Complete")
        box = board._display_body.winfo_children()[0]
        display_card = next(child for container in box.winfo_children()
                            for child in container.winfo_children()
                            if child.winfo_class() == "TLabel" and "Invoice ready" in str(child.cget("text")))
        assert str(display_card.cget("foreground")) == palette()["success"]
        board.cards = [replace(ready, warning="Route changed")]
        board.render()
        label = board._card_labels[row.line_id][0]
        assert label.master.cget("highlightbackground") == palette()["warning"]
        assert "finish/review route before delivery" in label.cget("text")
        assert "Route changed" in label.cget("text")
        board.cards = [replace(ready, location="Delivered")]
        board.render()
        assert row.line_id not in board._card_labels
        board.show_delivered.set(True)
        board.render()
        assert row.line_id in board._card_labels
        assert board.show_shipped is board.show_delivered
    finally:
        root.destroy()


@pytest.mark.parametrize("hours", ["", "bad", "-1", "24.1", "NaN", "inf", None])
def test_invalid_daily_capacity(hours):
    with pytest.raises(ValueError, match="between 0 and 24"):
        daily_hours(hours)


@pytest.mark.parametrize("days", [(), (-1,), (7,), (0, 0), (True,), (1.5,), [0]])
def test_invalid_working_days(days):
    with pytest.raises(ValueError, match="weekday"):
        Machine("Test", "Mill", 8, days)


@pytest.mark.parametrize("name", ["", " ", " Test", "Test ", "A" * 81, "Test\nMill"])
def test_invalid_machine_name(name):
    with pytest.raises(ValueError, match="Machine name"):
        Machine(name, "Mill")


def test_machine_crud_custom_centers_and_no_production_writes(selected_database):
    assert CapacityStore.load() == []
    BoardStore.add_station("Deburr")
    machine = Machine("Station 1", "Deburr", 7.5, (0, 2, 4))
    CapacityStore.save(machine)
    assert CapacityStore.load() == [machine]
    updated = replace(machine, name="Station 2", hours_per_day=4, weekdays=(1, 3))
    CapacityStore.save(updated)
    assert CapacityStore.load() == [updated]
    with pytest.raises(ValueError, match="already exists"):
        CapacityStore.save(Machine("station 2", "Mill"))
    for station in ("New", "Complete", "Delivered", "Missing"):
        with pytest.raises(ValueError, match="existing work-center"):
            CapacityStore.save(Machine("Bad", station))
    with database.open_connection() as connection:
        assert not connection.execute("SELECT 1 FROM shop_board_cards").fetchone()
        assert not connection.execute("SELECT 1 FROM invoices").fetchone()
        assert connection.execute(
            "SELECT version FROM schema_migrations WHERE module='master_schedule'"
        ).fetchone()[0] == 6
    CapacityStore.delete(machine.entity_id)
    assert CapacityStore.load() == []
    with pytest.raises(ValueError, match="no longer exists"):
        CapacityStore.delete(machine.entity_id)


@pytest.mark.parametrize("legacy", [False, True])
def test_capacity_recovery_and_old_board_exports(selected_database, tmp_path, monkeypatch, legacy):
    BoardStore.add_station("Deburr")
    machine = Machine("Deburr Bench", "Deburr", 6.5, (0, 1, 3, 5))
    CapacityStore.save(machine)
    snapshot = database.create_recovery_snapshot(selected_database)
    if legacy:
        path = snapshot / "master_schedule.json"
        exported = json.loads(path.read_text(encoding="utf-8"))
        exported["tables"].pop("shop_board_machines")
        exported["tables"].pop("machine_name_aliases", None)
        exported.pop("machine_registry_version", None)
        path.write_text(json.dumps(exported), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assert CapacityStore.load() == ([] if legacy else [machine])
    assert "Deburr" in BoardStore.load([])[0]


@pytest.mark.parametrize("field,value", [
    ("hours_per_day", -1), ("hours_per_day", 25), ("hours_per_day", "NaN"),
    ("weekdays", -1), ("weekdays", 128), ("weekdays", 0), ("weekdays", 1.5),
    ("station", "Complete"), ("station", "Missing"), ("name", " "),
])
def test_invalid_machine_recovery_removes_failed_target(selected_database, tmp_path, field, value):
    CapacityStore.save(Machine("Mill 1", "Mill"))
    snapshot = database.create_recovery_snapshot(selected_database)
    path = snapshot / "master_schedule.json"
    exported = json.loads(path.read_text(encoding="utf-8"))
    exported["tables"]["shop_board_machines"][0][field] = value
    path.write_text(json.dumps(exported), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


def test_machine_capacity_gui_and_readonly_display(selected_database, monkeypatch):
    errors = []
    monkeypatch.setattr("master_schedule.capacity_view.messagebox.showerror",
                        lambda *args, **kwargs: errors.append(args))
    monkeypatch.setattr("master_schedule.capacity_view.messagebox.askyesno", lambda *args, **kwargs: True)
    root = tk.Tk()
    root.withdraw()
    refreshes = []
    try:
        board = ShopBoard(root, lambda: refreshes.append(True), lambda row: None)
        board.set_rows([])
        dialog = MachineCapacityDialog(root, STAGES, lambda: refreshes.append(True))
        dialog.name.set("Mill 1")
        dialog.station.set("Mill")
        dialog.hours.set("7.5")
        dialog.save()
        assert not errors
        assert CapacityStore.load()[0].weekly_hours == 37.5
        identity = dialog.current_id
        dialog.hours.set("9")
        dialog.save()
        assert len(CapacityStore.load()) == 1 and CapacityStore.load()[0].entity_id == identity
        dialog.hours.set("25")
        dialog.save()
        assert errors and CapacityStore.load()[0].hours_per_day == 9
        board.set_rows([])
        assert board.machines[0].hours_per_day == 9
        board.open_display()
        assert board._display.winfo_exists()
        board.readonly.set(True)
        board.render()
        assert str(board.capacity_button.cget("state")) == "disabled"
        monkeypatch.setattr("master_schedule.board_view.MachineCapacityDialog",
                            lambda *args: pytest.fail("Read-only board opened capacity editor"))
        board.machine_capacity()
        dialog.remove()
        assert CapacityStore.load() == []
        assert refreshes
        dialog.destroy()
    finally:
        root.destroy()
