import pytest

from qms_common import database
from qms_common.database_targets import PostgreSQLTarget
from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
from tooling_library.persistence import ToolingStore, ensure_schema


def test_setup_uses_the_sql_of_the_database_it_is_given(tmp_path, monkeypatch):
    # The server move tool holds a SQLite copy while a PostgreSQL database is this account's default.
    monkeypatch.setattr(database, "_database_path", PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app"))
    path = database.create_database_file(tmp_path / "copy.sqlite3")
    with database.open_connection(path) as connection:
        ensure_schema(connection)
        tables = dict(connection.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall())

    assert "COLLATE NOCASE" in tables["tooling_types"]
    assert "DOUBLE PRECISION" not in tables["tooling_items"] + tables["tooling_churn_lines"]


def _items():
    cutter = ToolItem(description='1/4" 3FL', manufacturer_part="360014X", suppliers=[
        SupplierPrice(supplier="Lakeshore", price=30, is_preferred=True), SupplierPrice(supplier="MSC", price=33)])
    holder = ToolItem(item_type="Holder", description="ER16 X 60mm", collet_system="ER16")
    ToolingStore.save_item(cutter)
    ToolingStore.save_item(holder)
    return cutter, holder


def test_items_and_assemblies_round_trip(selected_database):
    cutter, holder = _items()
    assembly = ToolAssembly(name="1/4", machine="SYIL X7", tool_number=1, stick_out_in=0.8, components=[
        Component(item_id=cutter.entity_id), Component(item_id=holder.entity_id, role="Holder", quantity=1)])
    ToolingStore.save_assembly(assembly)
    assert ToolingStore.items() == {cutter.entity_id: cutter, holder.entity_id: holder}
    assert ToolingStore.assemblies() == [assembly]
    assert ToolingStore.usage() == {cutter.entity_id: 1, holder.entity_id: 1}
    assert ToolingStore.machines() == ["SYIL X7"]

    cutter.suppliers.pop()
    ToolingStore.save_item(cutter)
    assert ToolingStore.items()[cutter.entity_id].suppliers == cutter.suppliers


def test_item_rules(selected_database):
    with pytest.raises(ValueError):
        ToolingStore.save_item(ToolItem())
    with pytest.raises(ValueError):
        ToolingStore.save_item(ToolItem(description="x", suppliers=[
            SupplierPrice(supplier="A", is_preferred=True), SupplierPrice(supplier="B", is_preferred=True)]))


def test_used_items_cannot_be_deleted(selected_database):
    cutter, holder = _items()
    assembly = ToolAssembly(name="1/4", components=[Component(item_id=cutter.entity_id)])
    ToolingStore.save_assembly(assembly)
    with pytest.raises(ValueError, match="Discontinued"):
        ToolingStore.delete_item(cutter.entity_id)
    ToolingStore.delete_item(holder.entity_id)
    ToolingStore.delete_assembly(assembly.entity_id)
    ToolingStore.delete_item(cutter.entity_id)
    assert ToolingStore.items() == {} and ToolingStore.assemblies() == []


def test_assembly_rules(selected_database):
    cutter, _holder = _items()
    with pytest.raises(ValueError):
        ToolingStore.save_assembly(ToolAssembly())
    with pytest.raises(ValueError):
        ToolingStore.save_assembly(ToolAssembly(name="x", components=[Component(item_id="missing")]))
    ToolingStore.save_assembly(ToolAssembly(name="a", machine="SYIL X7", tool_number=5))
    with pytest.raises(ValueError, match="T5"):
        ToolingStore.save_assembly(ToolAssembly(name="b", machine="syil x7", tool_number=5))
    ToolingStore.save_assembly(ToolAssembly(name="c", machine="Haas", tool_number=5,
                                            components=[Component(item_id=cutter.entity_id)]))
    assert len(ToolingStore.assemblies()) == 2


@pytest.mark.parametrize("inactive", [False, True])
def test_legacy_vendor_migrates_once_without_losing_supplier_prices(selected_database, inactive):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from qms_common.database import open_connection
    from tooling_library.persistence import ensure_schema, write_item

    CustomerStore.save(Customer(name="Shars Tool Company", is_supplier=True, is_customer=False, inactive=inactive))
    legacy = ToolItem(description="Legacy cutter", manufacturer="shars", manufacturer_part="SH-1")
    priced = ToolItem(description="Already priced", manufacturer="shars", manufacturer_part="SH-2",
                     suppliers=[SupplierPrice(supplier="Shars Tool Company", supplier_part="SH-2",
                                              price=12.5, is_preferred=True)])
    other = ToolItem(description="Other source", manufacturer="shars", manufacturer_part="SH-3",
                    suppliers=[SupplierPrice(supplier="MSC", supplier_part="MSC-3", price=21, is_preferred=True)])
    with open_connection() as connection:
        ensure_schema(connection)
        for item in (legacy, priced, other):
            write_item(connection, item)
        connection.execute("UPDATE schema_migrations SET version=1 WHERE module='tooling_library'")
        connection.execute("ALTER TABLE tooling_items DROP COLUMN supplier_data_version")
    migrated = ToolingStore.items()
    supplier = migrated[legacy.entity_id].suppliers[0]
    assert (supplier.supplier, supplier.supplier_part, supplier.is_preferred) == (
        "Shars Tool Company", "SH-1", True,
    )
    assert migrated[priced.entity_id].suppliers == priced.suppliers
    assert len(migrated[other.entity_id].suppliers) == 2
    assert migrated[other.entity_id].suppliers[0] == other.suppliers[0]
    assert not migrated[other.entity_id].suppliers[1].is_preferred
    assert ToolingStore.items() == migrated
    migrated[legacy.entity_id].suppliers.clear()
    ToolingStore.save_item(migrated[legacy.entity_id])
    assert ToolingStore.items()[legacy.entity_id].suppliers == []


def test_supplier_part_allows_item_without_description(selected_database):
    item = ToolItem(item_type="Insert", suppliers=[SupplierPrice(supplier="A", supplier_part="ABC")])
    ToolingStore.save_item(item)
    assert ToolingStore.items()[item.entity_id].label() == "Insert ABC"


def test_series_and_supplier_pack_qty_round_trip_and_migrate(selected_database):
    import sqlite3

    item = ToolItem(item_type="Drill", series="Jobber - HSS", description='Jobber Drill - 1/4"', suppliers=[
        SupplierPrice(supplier="McMaster-Carr", supplier_part="8870A27", price=3.29, is_preferred=True),
        SupplierPrice(supplier="McMaster-Carr", supplier_part="8870A127", price=37.20, pack_qty=12)])
    ToolingStore.save_item(item)
    assert ToolingStore.items()[item.entity_id] == item

    with sqlite3.connect(selected_database) as connection:
        connection.execute("ALTER TABLE tooling_items DROP COLUMN series")
        connection.execute("ALTER TABLE tooling_item_suppliers DROP COLUMN pack_qty")
    migrated = ToolingStore.items()[item.entity_id]
    assert migrated.series == "" and [s.pack_qty for s in migrated.suppliers] == [None, None]

def test_custom_types_add_rename_merge_remove(selected_database):
    from qms_common.database import open_connection

    with open_connection() as connection:
        connection.execute("DROP TABLE IF EXISTS tooling_types")
    gun = ToolItem(item_type="Gun Drill", description="6mm gun drill")
    ToolingStore.save_item(gun)
    assert ToolingStore.custom_types() == {"Gun Drill": False}

    assert ToolingStore.add_type("  Shrink   Fit Sleeve ", True) == "Shrink Fit Sleeve"
    assert ToolingStore.component_types() == {"Shrink Fit Sleeve"}
    with pytest.raises(ValueError, match="already exists"):
        ToolingStore.add_type("shrink fit sleeve", False)
    with pytest.raises(ValueError, match="built-in"):
        ToolingStore.add_type("drill", False)
    with pytest.raises(ValueError, match="built-in"):
        ToolingStore.update_type("Drill", "Drills", False)
    with pytest.raises(ValueError, match="built-in"):
        ToolingStore.remove_type("Holder")

    ToolingStore.add_series("Gun Drill", "Carbide")
    assert ToolingStore.update_type("Gun Drill", "Gundrill", False) == 1
    assert ToolingStore.items()[gun.entity_id].item_type == "Gundrill"
    assert ToolingStore.stored_series() == {"Gundrill": ["Carbide"]}
    with pytest.raises(ValueError, match="1 catalog item uses Gundrill"):
        ToolingStore.remove_type("Gundrill")

    # Renaming onto a built-in type merges into it.
    assert ToolingStore.update_type("Gundrill", "drill", False) == 1
    assert ToolingStore.items()[gun.entity_id].item_type == "Drill"
    assert "Gundrill" not in ToolingStore.custom_types()
    assert ToolingStore.stored_series() == {"Drill": ["Carbide"]}

    # Renaming onto another custom type keeps that type's kind.
    ToolingStore.add_type("Sleeve", False)
    ToolingStore.save_item(ToolItem(item_type="Sleeve", description="sleeve"))
    assert ToolingStore.update_type("Sleeve", "Shrink Fit Sleeve", False) == 1
    assert ToolingStore.custom_types() == {"Shrink Fit Sleeve": True}

    ToolingStore.add_type("Spare", False)
    ToolingStore.add_series("Spare", "A")
    ToolingStore.remove_type("Spare")
    assert "Spare" not in ToolingStore.custom_types() and "Spare" not in ToolingStore.stored_series()


def test_series_add_rename_merge_remove(selected_database):
    jobber = ToolItem(item_type="Drill", series="HSS Jobber", description="1/4 jobber")
    stub = ToolItem(item_type="Drill", series="HSS Stub", description="1/4 stub")
    mill = ToolItem(series="HSS Jobber", description="end mill with same series text")
    for item in (jobber, stub, mill):
        ToolingStore.save_item(item)
    with pytest.raises(ValueError, match="already has"):
        ToolingStore.add_series("Drill", "hss jobber")
    with pytest.raises(ValueError, match="Enter a series"):
        ToolingStore.add_series("Drill", "  ")
    ToolingStore.add_series("Drill", "Cobalt Jobber")
    assert ToolingStore.stored_series() == {"Drill": ["Cobalt Jobber"]}

    assert ToolingStore.rename_series("Drill", "HSS Jobber", "HSS Jobber - Uncoated") == 1
    items = ToolingStore.items()
    assert items[jobber.entity_id].series == "HSS Jobber - Uncoated"
    assert items[mill.entity_id].series == "HSS Jobber"
    assert ToolingStore.rename_series("Drill", "HSS Stub", "HSS Jobber - Uncoated") == 1
    assert ToolingStore.items()[stub.entity_id].series == "HSS Jobber - Uncoated"
    assert ToolingStore.rename_series("Drill", "Cobalt Jobber", "Cobalt Jobber 135") == 0
    assert ToolingStore.stored_series() == {"Drill": ["Cobalt Jobber 135"]}

    assert ToolingStore.remove_series("Drill", "HSS Jobber - Uncoated") == 2
    assert ToolingStore.items()[jobber.entity_id].series == ""
    ToolingStore.remove_series("Drill", "Cobalt Jobber 135")
    assert ToolingStore.stored_series() == {}
