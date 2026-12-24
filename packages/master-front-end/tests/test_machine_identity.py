import json
from dataclasses import replace
from datetime import date

import pytest

from erp_api.recovery import restore_database_from_exports, restore_database_from_sqlite
from master_schedule.capacity import CapacityStore, Machine, capacity_text
from part_builder.operation_rates import work_center_choices
from qms_common import database
from qms_common.database import DatabaseError, open_connection, table_columns, table_exists
from qms_common.machines import ALIAS_TABLE, MachineStore
from tooling_library.fusion import FusionTool, apply_import, preview_import
from tooling_library.model import (
    Component, SupplierPrice, ToolAssembly, ToolItem, assembly_from_dict, assembly_to_dict,
)
from tooling_library.persistence import ToolingStore


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "machines.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def _legacy_assemblies(rows):
    with open_connection() as connection:
        connection.execute("""
            CREATE TABLE tooling_assemblies (
                id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', machine TEXT NOT NULL DEFAULT '',
                tool_number INTEGER, stick_out_in REAL, stick_out_override_in REAL,
                notes TEXT NOT NULL DEFAULT '', fusion_guid TEXT NOT NULL DEFAULT '',
                fusion_missing INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT ''
            )
        """)
        connection.execute("""
            CREATE UNIQUE INDEX tooling_assemblies_fusion_idx
            ON tooling_assemblies(machine COLLATE NOCASE,fusion_guid) WHERE fusion_guid <> ''
        """)
        connection.executemany(
            "INSERT INTO tooling_assemblies(id,name,machine,tool_number,fusion_guid) VALUES (?, ?, ?, ?, ?)",
            [(identity, identity, name, number, guid) for identity, name, number, guid in rows],
        )


def _tool(guid="fusion-tool", number=1):
    return FusionTool(
        guid=guid, description="Imported tool",
        cutter=ToolItem(description="Cutter", manufacturer="Vendor", manufacturer_part=guid, suppliers=[
            SupplierPrice(supplier="Vendor", supplier_part=guid, price=10),
        ]),
        holder=None, tool_number=number, stick_out_in=0.5,
    )


def test_scheduling_and_tooling_share_ids_but_machine_names_are_not_work_center_types(selected_database):
    capacity = Machine("CNC 1", "Mill", 7.5)
    CapacityStore.save(capacity)
    assembly = ToolAssembly(name="Rougher", machine=" cnc 1 ", tool_number=3)
    ToolingStore.save_assembly(assembly)
    assert assembly.machine_id == capacity.entity_id
    assert assembly.machine == capacity.name
    ToolingStore.save_assembly(ToolAssembly(name="Hand tool", machine="Custom CNC"))
    unknown = MachineStore.find("custom cnc")
    assert unknown is not None
    assert (unknown.station, unknown.hours_per_day, unknown.weekdays, unknown.weekly_hours) == ("", 0, (), 0)
    assert "Custom CNC" not in work_center_choices()
    assert ToolingStore.machines() == ["CNC 1", "Custom CNC"]
    assert capacity_text(CapacityStore.load(), "Mill", date(2026, 11, 2)) == (
        "Capacity: 7.5 h today | 37.5 h/week"
    )


def test_exact_name_migration_preserves_capacity_ids_and_groups_only_case_space_matches(selected_database):
    capacity = Machine("CNC 1", "Mill", 6, (0, 2, 4))
    CapacityStore.save(capacity)
    _legacy_assemblies([
        ("one", " cnc 1 ", 1, "same-guid"),
        ("two", "Custom CNC", 2, "same-guid"),
        ("three", "custom cnc", 3, "another-guid"),
        ("four", "CNC1", 1, "same-guid"),
    ])
    loaded = {assembly.entity_id: assembly for assembly in ToolingStore.assemblies()}
    assert loaded["one"].machine_id == capacity.entity_id
    assert loaded["one"].machine == "CNC 1"
    assert loaded["two"].machine_id == loaded["three"].machine_id
    assert loaded["four"].machine_id != capacity.entity_id
    assert MachineStore.find("CNC 1") == capacity
    assert MachineStore.find("Custom CNC").weekly_hours == 0
    assert len(CapacityStore.load()) == 3
    assert set(loaded) == {"one", "two", "three", "four"}
    assert {assembly.entity_id: assembly.machine_id for assembly in ToolingStore.assemblies()} == {
        identity: assembly.machine_id for identity, assembly in loaded.items()
    }


@pytest.mark.parametrize("collision", ["number", "guid"])
def test_ambiguous_migration_rolls_back_without_merging_or_losing_assemblies(selected_database, collision):
    _legacy_assemblies([
        ("one", "CNC", 1, "first"),
        ("two", " cnc ", 1 if collision == "number" else 2, "first" if collision == "guid" else "second"),
    ])
    with open_connection() as connection:
        before = [dict(row) for row in connection.execute("SELECT * FROM tooling_assemblies ORDER BY id")]
    with pytest.raises(DatabaseError, match="Duplicate"):
        ToolingStore.assemblies()
    with open_connection() as connection:
        assert [dict(row) for row in connection.execute("SELECT * FROM tooling_assemblies ORDER BY id")] == before
        assert "machine_id" not in table_columns(connection, "tooling_assemblies")
        assert not table_exists(connection, ALIAS_TABLE)


def test_rename_keeps_ids_aliases_and_tooling_links_without_reassigning_the_machine(selected_database):
    machine = Machine("Original CNC", "Mill")
    CapacityStore.save(machine)
    assembly = ToolAssembly(name="Rougher", machine=machine.name, tool_number=1)
    ToolingStore.save_assembly(assembly)
    renamed = replace(machine, name="Renamed CNC")
    CapacityStore.save(renamed)
    assert MachineStore.find(" original cnc ") == renamed
    assert ToolingStore.machines() == [renamed.name]
    loaded = ToolingStore.assemblies()[0]
    assert (loaded.machine_id, loaded.machine) == (machine.entity_id, renamed.name)
    assembly.notes = "Pending edit from before rename"
    ToolingStore.save_assembly(assembly)
    assert (assembly.machine_id, assembly.machine) == (machine.entity_id, renamed.name)
    assert assembly_from_dict(assembly_to_dict(assembly)) == assembly
    with pytest.raises(ValueError, match="already exists"):
        CapacityStore.save(Machine("Original CNC", "Lathe"))
    with pytest.raises(ValueError, match="tooling assembl"):
        CapacityStore.delete(machine.entity_id)
    assert CapacityStore.load() == [renamed]
    assert ToolingStore.assemblies()[0].notes == assembly.notes
    ToolingStore.delete_assembly(assembly.entity_id)
    CapacityStore.delete(machine.entity_id)
    assert MachineStore.load() == []
    assert MachineStore.find("Original CNC") is None


def test_preview_does_not_register_new_machine_and_import_does_not_infer_type_or_capacity(selected_database):
    tools = [_tool()]
    preview_import(tools, "Mill")
    assert MachineStore.load() == []
    apply_import(tools, "Mill")
    machine = MachineStore.find("Mill")
    assert (machine.station, machine.hours_per_day, machine.weekdays) == ("", 0, ())
    assert ToolingStore.assemblies()[0].machine_id == machine.entity_id
    assert capacity_text(CapacityStore.load(), "Mill", date.today()) == "Capacity: not configured"


def test_fusion_identity_and_tool_numbers_follow_machine_id_across_rename_and_old_import_names(selected_database):
    machine = Machine("Original CNC", "Mill")
    CapacityStore.save(machine)
    tools = [_tool("guid-1", 1), _tool("guid-2", 2)]
    apply_import(tools, machine.name)
    before = {assembly.entity_id for assembly in ToolingStore.assemblies()}
    CapacityStore.save(replace(machine, name="Renamed CNC"))
    apply_import(tools, " ORIGINAL CNC ")
    assert {assembly.entity_id for assembly in ToolingStore.assemblies()} == before
    assert all(assembly.machine_id == machine.entity_id for assembly in ToolingStore.assemblies())
    with pytest.raises(ValueError, match="T1"):
        ToolingStore.save_assembly(ToolAssembly(name="Number conflict", machine="original cnc", tool_number=1))
    apply_import(tools, "Other CNC")
    other = MachineStore.find("Other CNC")
    assert other.entity_id != machine.entity_id
    apply_import(tools[:1], "Original CNC")
    rows = ToolingStore.assemblies()
    assert len(rows) == 4
    assert next(a for a in rows if a.machine_id == machine.entity_id and a.fusion_guid == "guid-2").fusion_missing
    assert not any(a.fusion_missing for a in rows if a.machine_id == other.entity_id)


def test_failed_assembly_save_leaves_no_machine_or_alias_and_missing_ids_are_not_rebound(selected_database):
    item = ToolItem(description="Cutter")
    ToolingStore.save_item(item)
    with open_connection() as connection:
        connection.execute("""
            CREATE TRIGGER reject_machine_component BEFORE INSERT ON tooling_assembly_components
            BEGIN SELECT RAISE(ABORT, 'Synthetic component failure'); END
        """)
    assembly = ToolAssembly(name="Must fail", machine="New CNC", components=[Component(item_id=item.entity_id)])
    with pytest.raises(DatabaseError, match="Synthetic component failure"):
        ToolingStore.save_assembly(assembly)
    assert assembly.machine_id == ""
    assert MachineStore.find("New CNC") is None
    assert ToolingStore.assemblies() == []
    with pytest.raises(ValueError, match="no longer exists"):
        ToolingStore.save_assembly(ToolAssembly(name="Missing", machine="New CNC", machine_id="missing"))
    assert MachineStore.load() == []


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_machine_ids_and_rename_aliases_survive_recovery(selected_database, tmp_path, monkeypatch, use_sqlite):
    machine = Machine("Old CNC", "Mill")
    CapacityStore.save(machine)
    apply_import([_tool()], machine.name)
    CapacityStore.save(replace(machine, name="Current CNC"))
    expected = ToolingStore.assemblies()
    snapshot = database.create_recovery_snapshot(selected_database)
    target = tmp_path / "restored.sqlite3"
    if use_sqlite:
        restore_database_from_sqlite(target, snapshot / selected_database.name)
    else:
        restore_database_from_exports(target, snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assert ToolingStore.assemblies() == expected
    assert MachineStore.find("Old CNC").entity_id == machine.entity_id
    assert ToolingStore.machines() == ["Current CNC"]
    apply_import([_tool()], "Old CNC")
    assert ToolingStore.assemblies() == expected


def test_legacy_recovery_links_names_before_fusion_uniqueness_checks(selected_database, tmp_path, monkeypatch):
    apply_import([_tool()], "CNC 1")
    apply_import([_tool()], "CNC 2")
    snapshot = database.create_recovery_snapshot(selected_database)
    tooling_file = snapshot / "tooling_library.json"
    data = json.loads(tooling_file.read_text(encoding="utf-8"))
    for row in data["tables"]["tooling_assemblies"]:
        row.pop("machine_id")
    tooling_file.write_text(json.dumps(data), encoding="utf-8")
    machine_file = snapshot / "master_schedule.json"
    data = json.loads(machine_file.read_text(encoding="utf-8"))
    data["tables"].pop("shop_board_machines")
    data["tables"].pop(ALIAS_TABLE)
    data.pop("machine_registry_version", None)
    machine_file.write_text(json.dumps(data), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assemblies = ToolingStore.assemblies()
    assert len(assemblies) == 2
    assert len({assembly.machine_id for assembly in assemblies}) == 2
    assert {assembly.machine for assembly in assemblies} == {"CNC 1", "CNC 2"}
    assert all(machine.station == "" and machine.weekly_hours == 0 for machine in MachineStore.load())


@pytest.mark.parametrize("damage", ["missing_aliases", "missing_machines", "empty_registry", "dangling_alias", "bad_version"])
def test_incomplete_or_invalid_machine_exports_fail_without_leaving_a_target(selected_database, tmp_path, damage):
    machine = Machine("Old CNC", "Mill")
    CapacityStore.save(machine)
    ToolingStore.save_assembly(ToolAssembly(name="Assembly", machine=machine.name))
    snapshot = database.create_recovery_snapshot(selected_database)
    path = snapshot / "master_schedule.json"
    exported = json.loads(path.read_text(encoding="utf-8"))
    if damage == "missing_aliases":
        exported["tables"].pop(ALIAS_TABLE)
    elif damage == "missing_machines":
        exported["tables"].pop("shop_board_machines")
    elif damage == "empty_registry":
        exported["tables"].clear()
    elif damage == "bad_version":
        exported["machine_registry_version"] = "bad"
    else:
        exported["tables"][ALIAS_TABLE][0]["machine_id"] = "missing"
    path.write_text(json.dumps(exported), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


def test_tooling_machine_choices_and_filter_follow_registry_ids_without_discarding_editor_work(
    selected_database, monkeypatch,
):
    import tkinter as tk
    from tooling_library import gui

    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    root = tk.Tk()
    root.withdraw()
    root.report_callback_exception = lambda kind, error, tb: errors.append(str(error))
    try:
        screen = gui.ToolingLibraryFrame(root)
        tab = screen.assemblies_tab
        tab.vars["name"].set("Pending name")
        tab.vars["machine"].set("Pending machine")
        machine = Machine("CNC 1", "Mill")
        CapacityStore.save(machine)
        tab.machine_entry.tk.call(tab.machine_entry.cget("postcommand"))
        assert machine.name in tab.machine_entry.cget("values")
        assert tab.vars["name"].get() == "Pending name"
        assert tab.vars["machine"].get() == "Pending machine"
        tab.display(ToolAssembly(), persisted=False)
        assembly = ToolAssembly(name="Assembly", machine=machine.name, tool_number=3)
        ToolingStore.save_assembly(assembly)
        screen.reload()
        assert tab.select(assembly.entity_id)
        tab.vars["notes"].set("Pending notes")
        tab.machine_filter.set(machine.name)
        root.update()
        CapacityStore.save(replace(machine, name="Renamed CNC"))
        tab.machine_entry.tk.call(tab.machine_entry.cget("postcommand"))
        root.update()
        assert tab.machine_filter.get() == "Renamed CNC"
        assert tab._filter_machine_id == machine.entity_id
        assert tab.tree.exists(assembly.entity_id)
        assert tab.vars["notes"].get() == "Pending notes"
        assert tab.vars["machine"].get() == "CNC 1"
        assert tab.collect().machine_id == machine.entity_id
        assert tab.save()
        assert tab.vars["machine"].get() == "Renamed CNC"
        assert ToolingStore.assemblies()[0].notes == "Pending notes"
        assert len(MachineStore.load()) == 1
        assert not errors
    finally:
        root.update_idletasks()
        root.destroy()
