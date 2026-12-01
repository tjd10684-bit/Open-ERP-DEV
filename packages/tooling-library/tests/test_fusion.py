import pytest

from tooling_library.fusion import apply_import, machine_from_filename, match_key, preview_import, read_library
from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
from tooling_library.persistence import ToolingStore


def test_read_library_converts_units_and_skips_duplicates(library_file):
    tools = read_library(library_file)
    assert [tool.guid for tool in tools] == ["g1", "g2", "g3"]
    first = tools[0]
    assert first.tool_number == 1 and first.stick_out_in == 0.85
    assert first.cutter.item_type == "End Mill" and first.cutter.grade == "CARBIDE"
    assert first.holder.collet_system == "ER16"
    assert first.holder.gauge_length_in == pytest.approx(2.4)
    probe = tools[2]
    assert probe.cutter.item_type == "Probe" and probe.holder is None
    assert probe.cutter.diameter_in == pytest.approx(2 / 25.4, abs=1e-5)
    assert machine_from_filename(library_file) == "SYIL X7"


def test_read_library_rejects_other_files(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        read_library(bad)
    with pytest.raises(ValueError):
        read_library(tmp_path / "missing.tools")


def test_match_key_separates_holders_from_cutters():
    assert match_key(ToolItem(manufacturer_part="ABC")) != match_key(ToolItem(item_type="Holder",
                                                                                manufacturer_part="abc"))
    assert match_key(ToolItem(description="Chip  Fan")) == match_key(ToolItem(description="chip fan"))


def test_preview_writes_nothing_and_import_builds_assemblies(selected_database, library_file):
    tools = read_library(library_file)
    preview = preview_import(tools, "SYIL X7")
    assert preview.count("Catalog", "New") == 4 and preview.count("Assembly", "New") == 3
    assert ToolingStore.items() == {}
    with pytest.raises(ValueError):
        apply_import(tools, " ")
    result = apply_import(tools, "SYIL X7")
    assert "4 new" in result.summary()
    items = ToolingStore.items()
    assert len(items) == 4  # Both cutters share one holder.
    assemblies = {assembly.fusion_guid: assembly for assembly in ToolingStore.assemblies()}
    first = assemblies["g1"]
    assert (first.machine, first.tool_number, first.stick_out_in) == ("SYIL X7", 1, 0.85)
    assert [(items[c.item_id].manufacturer_part, c.role) for c in first.components] == [
        ("360014X", "Cutter"), ("202-7496-4", "Holder")]


def test_reimport_keeps_user_data_and_flags_missing_tools(selected_database, library_file, tmp_path, make_tool,
                                                          make_library):
    apply_import(read_library(library_file), "SYIL X7")
    items = ToolingStore.items()
    cutter = next(item for item in items.values() if item.manufacturer_part == "360014X")
    cutter.suppliers = [SupplierPrice(supplier="Lakeshore", price=31.5)]
    cutter.description = "My name"
    cutter.notes = "Keep me"
    ToolingStore.save_item(cutter)
    collet = ToolItem(item_type="Collet", description="ER16 1/4", collet_system="ER16", diameter_in=0.25)
    ToolingStore.save_item(collet)
    assembly = next(a for a in ToolingStore.assemblies() if a.fusion_guid == "g1")
    assembly.name = "Renamed"
    assembly.stick_out_override_in = 1.0
    assembly.components.append(Component(item_id=collet.entity_id, role="Collet"))
    ToolingStore.save_assembly(assembly)
    manual = ToolAssembly(name="Hand built", machine="SYIL X7", tool_number=40)
    ToolingStore.save_assembly(manual)

    changed = make_library(tmp_path / "changed.tools", [
        make_tool("g1", '1/4" 3FL', "360014X", number=1, stick_out=0.9),
        make_tool("g3", "PROBE", "", number=99, stick_out=None, holder="", tool_type="probe",
                    unit="millimeters", diameter=2.0, vendor=""),
    ])
    result = apply_import(read_library(changed), "SYIL X7")
    assert result.count("Assembly", "Missing in Fusion") == 1
    saved = ToolingStore.items()[cutter.entity_id]
    assert (saved.description, saved.notes, saved.suppliers) == ("My name", "Keep me", cutter.suppliers)
    assemblies = {a.entity_id: a for a in ToolingStore.assemblies()}
    first = assemblies[assembly.entity_id]
    assert (first.name, first.stick_out_in, first.stick_out()) == ("Renamed", 0.9, 1.0)
    assert [c.role for c in first.components] == ["Cutter", "Holder", "Collet"]
    second = next(a for a in assemblies.values() if a.fusion_guid == "g2")
    assert second.fusion_missing
    assert not assemblies[manual.entity_id].fusion_missing

    apply_import(read_library(library_file), "SYIL X7")
    second = next(a for a in ToolingStore.assemblies() if a.fusion_guid == "g2")
    assert not second.fusion_missing


def test_import_skips_clashing_tool_numbers(selected_database, library_file):
    ToolingStore.save_assembly(ToolAssembly(name="Manual T1", machine="SYIL X7", tool_number=1))
    apply_import(read_library(library_file), "SYIL X7")
    imported = next(a for a in ToolingStore.assemblies() if a.fusion_guid == "g1")
    assert imported.tool_number is None


def test_import_vendor_becomes_registry_supplier(selected_database, tmp_path, make_tool, make_library):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    CustomerStore.save(Customer(name="Shars Tool Company", is_supplier=True, is_customer=False))
    CustomerStore.save(Customer(name="Customer Only Tools", is_supplier=False))
    path = make_library(tmp_path / "suppliers.tools", [
        make_tool("s1", "Generic mill", "SH-1", vendor="shars", holder=""),
        make_tool("s2", "Another mill", "OTH-1", vendor="Unknown Shop", holder=""),
        make_tool("s3", "Customer mill", "C-1", vendor="Customer Only", holder=""),
    ])
    tools = read_library(path)
    preview = preview_import(tools, "SYIL X7")
    assert "Shars Tool Company / SH-1" in preview.rows[0].detail
    assert tools[0].cutter.suppliers[0].supplier == "shars"
    assert ToolingStore.items() == {}
    apply_import(tools, "SYIL X7")
    items = {item.description: item for item in ToolingStore.items().values()}
    assert items["Generic mill"].suppliers[0].supplier == "Shars Tool Company"
    assert items["Generic mill"].suppliers[0].supplier_part == "SH-1"
    assert items["Another mill"].suppliers[0].supplier == "Unknown Shop"
    assert items["Customer mill"].suppliers[0].supplier == "Customer Only"

    item = items["Generic mill"]
    item.suppliers.append(SupplierPrice(supplier="Second Source", supplier_part="SS-5", price=18))
    item.suppliers[0].supplier = "User Edited Supplier"
    item.suppliers[0].supplier_part = "New Part Number"
    ToolingStore.save_item(item)
    apply_import(tools, "SYIL X7")
    assert ToolingStore.items()[item.entity_id].suppliers == item.suppliers
    assert len(ToolingStore.items()) == 3
    item.suppliers.clear()
    ToolingStore.save_item(item)
    apply_import(tools, "SYIL X7")
    assert ToolingStore.items()[item.entity_id].suppliers == []


def test_inactive_suppliers_keep_import_identity_but_are_not_new_registry_choices(
    selected_database, tmp_path, make_tool, make_library,
):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    CustomerStore.save(Customer(
        name="Lakeshore Tool Company", is_customer=False, is_supplier=True, inactive=True,
    ))
    existing = ToolItem(description="Saved cutter", suppliers=[
        SupplierPrice(supplier="Lakeshore Tool Company", supplier_part="LC-1", price=15),
    ])
    ToolingStore.save_item(existing)
    tools = read_library(make_library(tmp_path / "inactive.tools", [
        make_tool("existing", "Imported cutter", "LC-1", vendor="Lakeshor", holder=""),
        make_tool("new", "New cutter", "LC-2", vendor="Lakeshor", holder=""),
    ]))
    apply_import(tools, "Mill")
    items = ToolingStore.items()
    assert len(items) == 2
    assert items[existing.entity_id].suppliers == existing.suppliers
    incoming = next(item for item in items.values() if item.entity_id != existing.entity_id)
    assert incoming.suppliers[0].supplier == "Lakeshor"
    apply_import(tools, "Mill")
    assert set(ToolingStore.items()) == set(items)


def test_import_matches_secondary_supplier_part(selected_database, tmp_path, make_tool, make_library):
    item = ToolItem(description="Generic mill", suppliers=[
        SupplierPrice(supplier="First source", supplier_part="FIRST-1", price=15, is_preferred=True),
        SupplierPrice(supplier="shars", supplier_part="SH-1", price=20),
    ])
    ToolingStore.save_item(item)
    path = make_library(tmp_path / "secondary.tools", [
        make_tool("s1", "Fusion mill", "SH-1", vendor="shars", holder=""),
    ])
    apply_import(read_library(path), "SYIL X7")
    assert len(ToolingStore.items()) == 1
    saved = ToolingStore.items()[item.entity_id]
    assert saved.description == item.description and saved.suppliers == item.suppliers
    assert ToolingStore.assemblies()[0].components[0].item_id == item.entity_id


def test_same_part_number_from_two_vendors_stays_two_items(selected_database, tmp_path, make_tool, make_library):
    path = make_library(tmp_path / "vendors.tools", [
        make_tool("v1", "Harvey mill", "1234", vendor="Harvey", holder=""),
        make_tool("v2", "Helical mill", "1234", vendor="Helical", holder="", number=2),
    ])
    apply_import(read_library(path), "SYIL X7")
    items = ToolingStore.items().values()
    assert sorted((item.manufacturer, item.description) for item in items) == [
        ("Harvey", "Harvey mill"), ("Helical", "Helical mill")]
    apply_import(read_library(path), "SYIL X7")
    assert len(ToolingStore.items()) == 2


def test_part_number_without_a_recorded_vendor_still_matches(selected_database, tmp_path, make_tool, make_library):
    legacy = ToolItem(description="Old entry", manufacturer_part="1234")
    ToolingStore.save_item(legacy)
    path = make_library(tmp_path / "legacy.tools", [make_tool("v1", "Harvey mill", "1234", vendor="Harvey", holder="")])
    apply_import(read_library(path), "SYIL X7")
    assert list(ToolingStore.items()) == [legacy.entity_id]
    assert ToolingStore.assemblies()[0].components[0].item_id == legacy.entity_id


def test_one_library_imported_for_two_machines_keeps_separate_assemblies(selected_database, library_file):
    apply_import(read_library(library_file), "SYIL X7")
    apply_import(read_library(library_file), "HAAS VF2")
    by_machine = {}
    for assembly in ToolingStore.assemblies():
        by_machine.setdefault(assembly.machine, set()).add(assembly.fusion_guid)
    assert by_machine == {"SYIL X7": {"g1", "g2", "g3"}, "HAAS VF2": {"g1", "g2", "g3"}}

    syil = next(a for a in ToolingStore.assemblies() if a.machine == "SYIL X7" and a.fusion_guid == "g1")
    syil.name = "SYIL only"
    ToolingStore.save_assembly(syil)
    result = apply_import(read_library(library_file), "HAAS VF2")
    assert result.count("Assembly", "New") == 0
    assert next(a for a in ToolingStore.assemblies() if a.entity_id == syil.entity_id).name == "SYIL only"


def test_old_guid_only_fusion_index_is_widened_to_machine(tmp_path, monkeypatch):
    from qms_common import database
    from qms_common.database import open_connection, reset_schema_cache
    from tooling_library.persistence import ensure_schema

    path = database.create_database_file(tmp_path / "old.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    with open_connection() as connection:
        ensure_schema(connection)
        connection.execute("DROP INDEX tooling_assemblies_fusion_idx")
        connection.execute(
            "CREATE UNIQUE INDEX tooling_assemblies_fusion_idx ON tooling_assemblies (fusion_guid) WHERE fusion_guid <> ''"
        )
        connection.execute("DELETE FROM schema_migrations WHERE module = 'tooling_library'")
    reset_schema_cache()
    with open_connection() as connection:
        ensure_schema(connection)
        columns = [row[2] for row in connection.execute("PRAGMA index_info(tooling_assemblies_fusion_idx)")]
        # What a 0.1.14 client runs on every open must stay harmless.
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS tooling_assemblies_fusion_idx"
            " ON tooling_assemblies (fusion_guid) WHERE fusion_guid <> ''"
        )
    assert columns == ["machine_id", "fusion_guid"]
