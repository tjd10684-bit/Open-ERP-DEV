"""Tooling Library tables: catalog items, supplier prices, tool assemblies and their components."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from qms_common.database import (
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    table_columns,
    begin_write,
)
from qms_common.database_adapter import PostgreSQLConnection
from qms_common.machines import (
    MachineStore, ensure_schema as ensure_machine_schema, resolve_machine,
)

from .model import ITEM_TYPES, Component, SupplierPrice, ToolAssembly, ToolItem, is_builtin_type
from .suppliers import match_supplier_name, registry_supplier_names
from .churn_schema import ensure_churn_schema

if TYPE_CHECKING:
    from .churn import ChurnProfile
    from .fusion import FusionTool, ImportResult

_SCHEMA_VERSION = 7
ITEM_FIELDS = (
    "item_type", "series", "description", "manufacturer", "manufacturer_part", "pack_qty", "notes", "product_link",
    "is_active", "diameter_in", "shank_in", "flutes", "flute_length_in", "overall_length_in",
    "corner_radius_in", "grade", "taper", "collet_system", "gauge_length_in", "fusion_type",
)
ASSEMBLY_FIELDS = (
    "name", "machine", "tool_number", "stick_out_in", "stick_out_override_in", "notes", "fusion_guid",
    "fusion_missing", "machine_id",
)


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    is_postgresql = isinstance(connection, PostgreSQLConnection)
    collation = "" if is_postgresql else " COLLATE NOCASE"
    real_type = "DOUBLE PRECISION" if is_postgresql else "REAL"
    run_script(
        connection,
        f"""
        CREATE TABLE IF NOT EXISTS tooling_items (
            id TEXT PRIMARY KEY,
            item_type TEXT NOT NULL DEFAULT '',
            series TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            manufacturer TEXT NOT NULL DEFAULT '',
            manufacturer_part TEXT NOT NULL DEFAULT '',
            pack_qty INTEGER NOT NULL DEFAULT 1 CHECK (pack_qty >= 1),
            notes TEXT NOT NULL DEFAULT '',
            product_link TEXT NOT NULL DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            diameter_in {real_type} CHECK (diameter_in >= 0),
            shank_in {real_type} CHECK (shank_in >= 0),
            flutes INTEGER CHECK (flutes >= 0),
            flute_length_in {real_type} CHECK (flute_length_in >= 0),
            overall_length_in {real_type} CHECK (overall_length_in >= 0),
            corner_radius_in {real_type} CHECK (corner_radius_in >= 0),
            grade TEXT NOT NULL DEFAULT '',
            taper TEXT NOT NULL DEFAULT '',
            collet_system TEXT NOT NULL DEFAULT '',
            gauge_length_in {real_type} CHECK (gauge_length_in >= 0),
            fusion_type TEXT NOT NULL DEFAULT '',
            supplier_data_version INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- Supplier names are Contact Registry names kept as text, like the other builders.
        CREATE TABLE IF NOT EXISTS tooling_item_suppliers (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL REFERENCES tooling_items(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            supplier TEXT NOT NULL DEFAULT '',
            supplier_part TEXT NOT NULL DEFAULT '',
            price {real_type} CHECK (price >= 0),
            price_date TEXT NOT NULL DEFAULT '',
            is_preferred INTEGER NOT NULL DEFAULT 0 CHECK (is_preferred IN (0, 1)),
            pack_qty INTEGER CHECK (pack_qty >= 1),
            UNIQUE (item_id, position)
        );
        CREATE INDEX IF NOT EXISTS tooling_item_suppliers_parent_idx ON tooling_item_suppliers (item_id, position);

        CREATE TABLE IF NOT EXISTS tooling_assemblies (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            machine TEXT NOT NULL DEFAULT '',
            tool_number INTEGER CHECK (tool_number >= 0),
            stick_out_in {real_type} CHECK (stick_out_in >= 0),
            stick_out_override_in {real_type} CHECK (stick_out_override_in >= 0),
            notes TEXT NOT NULL DEFAULT '',
            fusion_guid TEXT NOT NULL DEFAULT '',
            fusion_missing INTEGER NOT NULL DEFAULT 0 CHECK (fusion_missing IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        -- A catalog item used in an assembly can't be deleted; mark it discontinued instead.
        CREATE TABLE IF NOT EXISTS tooling_assembly_components (
            id TEXT PRIMARY KEY,
            assembly_id TEXT NOT NULL REFERENCES tooling_assemblies(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            item_id TEXT NOT NULL REFERENCES tooling_items(id) ON DELETE RESTRICT,
            quantity INTEGER NOT NULL CHECK (quantity >= 1),
            role TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            from_fusion INTEGER NOT NULL DEFAULT 0 CHECK (from_fusion IN (0, 1)),
            UNIQUE (assembly_id, position)
        );
        CREATE INDEX IF NOT EXISTS tooling_assembly_components_parent_idx
            ON tooling_assembly_components (assembly_id, position);
        CREATE INDEX IF NOT EXISTS tooling_assembly_components_item_idx ON tooling_assembly_components (item_id);

        -- User-added item types; the built-in types live in code because Fusion import and assemblies use them.
        CREATE TABLE IF NOT EXISTS tooling_types (
            name TEXT PRIMARY KEY{collation},
            is_component INTEGER NOT NULL DEFAULT 0 CHECK (is_component IN (0, 1))
        );

        -- Series added ahead of any items; series typed on items are also offered.
        CREATE TABLE IF NOT EXISTS tooling_series (
            item_type TEXT NOT NULL{collation},
            name TEXT NOT NULL{collation},
            PRIMARY KEY (item_type, name)
        );
        """
    )
    if is_postgresql:
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS tooling_types_name_ci_idx "
                           "ON tooling_types (LOWER(name))")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS tooling_series_name_ci_idx "
                           "ON tooling_series (LOWER(item_type), LOWER(name))")
    _register_item_types(connection)
    ensure_machine_schema(connection)
    columns = table_columns(connection, "tooling_items")
    if "supplier_data_version" not in columns:
        connection.execute("ALTER TABLE tooling_items ADD COLUMN supplier_data_version INTEGER NOT NULL DEFAULT 0")
    if "series" not in columns:
        connection.execute("ALTER TABLE tooling_items ADD COLUMN series TEXT NOT NULL DEFAULT ''")
    supplier_columns = table_columns(connection, "tooling_item_suppliers")
    if "pack_qty" not in supplier_columns:
        connection.execute("ALTER TABLE tooling_item_suppliers ADD COLUMN pack_qty INTEGER CHECK (pack_qty >= 1)")
    # A per-record marker also migrates old recovery exports without restoring deliberately deleted suppliers.
    legacy_ids = {row["id"] for row in connection.execute(
        "SELECT id FROM tooling_items WHERE supplier_data_version < 2"
    )}
    if legacy_ids:
        legacy_items = [item for item in load_items(connection).values() if item.entity_id in legacy_ids]
        names = registry_supplier_names(connection, active_only=False) if legacy_items else []
        for item in legacy_items:
            if not item.manufacturer and not item.manufacturer_part:
                write_item(connection, item)
                continue
            name = match_supplier_name(item.manufacturer, names)
            existing = next((supplier for supplier in item.suppliers
                             if (item.manufacturer_part and supplier.supplier_part.casefold()
                                 == item.manufacturer_part.casefold())
                             or (name and match_supplier_name(supplier.supplier, names).casefold()
                                 == name.casefold() and not supplier.supplier_part)), None)
            if existing is None:
                item.suppliers.append(SupplierPrice(
                    supplier=name, supplier_part=item.manufacturer_part, is_preferred=not item.suppliers,
                ))
            else:
                existing.supplier = match_supplier_name(existing.supplier or name, names)
                existing.supplier_part = existing.supplier_part or item.manufacturer_part
            write_item(connection, item)
    ensure_churn_schema(connection)
    record_schema_version(connection, "tooling_library", _SCHEMA_VERSION)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _register_item_types(connection: sqlite3.Connection, name: str | None = None) -> None:
    """Record non-built-in item types already on items (or just ``name``) as custom cutter types."""
    placeholders = ", ".join("?" for _ in ITEM_TYPES)
    if name is None:
        connection.execute(
            f"""
            INSERT INTO tooling_types (name)
            SELECT DISTINCT item_type FROM tooling_items
            WHERE item_type <> '' AND LOWER(item_type) NOT IN ({placeholders})
            ON CONFLICT DO NOTHING
            """,
            tuple(item_type.lower() for item_type in ITEM_TYPES),
        )
    elif name.strip() and not is_builtin_type(name):
        connection.execute("INSERT INTO tooling_types (name) VALUES (?) ON CONFLICT DO NOTHING", (name,))


def _clean_name(text: str, label: str) -> str:
    name = " ".join(text.split())
    if not name:
        raise ValueError(f"Enter a {label} name.")
    return name


def _item(row: sqlite3.Row, suppliers: list[sqlite3.Row]) -> ToolItem:
    values = {name: row[name] for name in ITEM_FIELDS}
    values["is_active"] = bool(values["is_active"])
    return ToolItem(entity_id=row["id"], suppliers=[
        SupplierPrice(entity_id=supplier["id"], supplier=supplier["supplier"], supplier_part=supplier["supplier_part"],
                      price=supplier["price"], price_date=supplier["price_date"],
                      is_preferred=bool(supplier["is_preferred"]), pack_qty=supplier["pack_qty"])
        for supplier in suppliers
    ], **values)


def _assembly(row: sqlite3.Row, components: list[sqlite3.Row]) -> ToolAssembly:
    values = {name: row[name] for name in ASSEMBLY_FIELDS}
    values["machine_id"] = values["machine_id"] or ""
    if values["machine_id"] and row["machine_name"] is None:
        raise ValueError("This tooling assembly refers to a missing machine. Check the shared machine registry.")
    values["machine"] = row["machine_name"] or ""
    values["fusion_missing"] = bool(values["fusion_missing"])
    return ToolAssembly(entity_id=row["id"], components=[
        Component(entity_id=component["id"], item_id=component["item_id"], quantity=component["quantity"],
                  role=component["role"], notes=component["notes"], from_fusion=bool(component["from_fusion"]))
        for component in components
    ], **values)


def load_items(connection: sqlite3.Connection) -> dict[str, ToolItem]:
    suppliers: dict[str, list[sqlite3.Row]] = {}
    for row in connection.execute("SELECT * FROM tooling_item_suppliers ORDER BY item_id, position"):
        suppliers.setdefault(row["item_id"], []).append(row)
    rows = connection.execute(
        "SELECT * FROM tooling_items ORDER BY LOWER(item_type), LOWER(description)"
    ).fetchall()
    return {row["id"]: _item(row, suppliers.get(row["id"], [])) for row in rows}


def load_assemblies(connection: sqlite3.Connection) -> list[ToolAssembly]:
    components: dict[str, list[sqlite3.Row]] = {}
    for row in connection.execute("SELECT * FROM tooling_assembly_components ORDER BY assembly_id, position"):
        components.setdefault(row["assembly_id"], []).append(row)
    rows = connection.execute(
        """
        SELECT a.*, m.name AS machine_name FROM tooling_assemblies a
        LEFT JOIN shop_board_machines m ON m.id=a.machine_id
        ORDER BY LOWER(m.name), a.tool_number IS NULL, a.tool_number, LOWER(a.name)
        """
    ).fetchall()
    return [_assembly(row, components.get(row["id"], [])) for row in rows]


def write_item(connection: sqlite3.Connection, item: ToolItem) -> None:
    now = _now()
    values = [getattr(item, name) for name in ITEM_FIELDS]
    values[ITEM_FIELDS.index("is_active")] = int(item.is_active)
    columns = ", ".join(ITEM_FIELDS)
    updates = ", ".join(f"{name}=excluded.{name}" for name in ITEM_FIELDS)
    connection.execute(
        f"""
        INSERT INTO tooling_items (id, {columns}, supplier_data_version, created_at, updated_at)
        VALUES (?, {", ".join("?" for _ in ITEM_FIELDS)}, 2, ?, ?)
        ON CONFLICT(id) DO UPDATE SET {updates}, supplier_data_version=2, updated_at=excluded.updated_at
        """,
        (item.entity_id, *values, now, now),
    )
    _register_item_types(connection, item.item_type)
    connection.execute("DELETE FROM tooling_item_suppliers WHERE item_id=?", (item.entity_id,))
    for position, supplier in enumerate(item.suppliers):
        connection.execute(
            """
            INSERT INTO tooling_item_suppliers
                (id, item_id, position, supplier, supplier_part, price, price_date, is_preferred, pack_qty)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (supplier.entity_id, item.entity_id, position, supplier.supplier, supplier.supplier_part,
             supplier.price, supplier.price_date, int(supplier.is_preferred), supplier.pack_qty),
        )


def write_assembly(connection: sqlite3.Connection, assembly: ToolAssembly) -> None:
    now = _now()
    machine = resolve_machine(connection, assembly.machine, assembly.machine_id, create=True)
    values = [getattr(assembly, name) for name in ASSEMBLY_FIELDS]
    values[ASSEMBLY_FIELDS.index("machine_id")] = machine.entity_id if machine is not None else None
    values[ASSEMBLY_FIELDS.index("machine")] = machine.name if machine is not None else ""
    values[ASSEMBLY_FIELDS.index("fusion_missing")] = int(assembly.fusion_missing)
    columns = ", ".join(ASSEMBLY_FIELDS)
    updates = ", ".join(f"{name}=excluded.{name}" for name in ASSEMBLY_FIELDS)
    connection.execute(
        f"""
        INSERT INTO tooling_assemblies (id, {columns}, created_at, updated_at)
        VALUES (?, {", ".join("?" for _ in ASSEMBLY_FIELDS)}, ?, ?)
        ON CONFLICT(id) DO UPDATE SET {updates}, updated_at=excluded.updated_at
        """,
        (assembly.entity_id, *values, now, now),
    )
    connection.execute("DELETE FROM tooling_assembly_components WHERE assembly_id=?", (assembly.entity_id,))
    for position, component in enumerate(assembly.components):
        connection.execute(
            """
            INSERT INTO tooling_assembly_components
                (id, assembly_id, position, item_id, quantity, role, notes, from_fusion)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (component.entity_id, assembly.entity_id, position, component.item_id, component.quantity,
             component.role, component.notes, int(component.from_fusion)),
        )


class ToolingStore:
    @staticmethod
    def items() -> dict[str, ToolItem]:
        with open_connection() as connection:
            ensure_schema(connection)
            return load_items(connection)

    @staticmethod
    def assemblies() -> list[ToolAssembly]:
        with open_connection() as connection:
            ensure_schema(connection)
            return load_assemblies(connection)

    @staticmethod
    def usage() -> dict[str, int]:
        """Number of assemblies each catalog item is used in."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT item_id, COUNT(DISTINCT assembly_id) AS uses FROM tooling_assembly_components GROUP BY item_id"
            ).fetchall()
        return {row["item_id"]: row["uses"] for row in rows}

    @staticmethod
    def machines() -> list[str]:
        return sorted((machine.name for machine in MachineStore.load()), key=str.casefold)

    @staticmethod
    def machine_records() -> list[Machine]:
        return MachineStore.load()

    @staticmethod
    def find_machine(name: str) -> Machine | None:
        return MachineStore.find(name)

    @staticmethod
    def save_item(item: ToolItem) -> None:
        if not item.description and not any(supplier.supplier_part for supplier in item.suppliers):
            raise ValueError("Enter a description or supplier part # before saving.")
        if sum(supplier.is_preferred for supplier in item.suppliers) > 1:
            raise ValueError("Only one supplier can be preferred.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            write_item(connection, item)

    @staticmethod
    def delete_item(entity_id: str) -> None:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            uses = connection.execute(
                "SELECT COUNT(DISTINCT assembly_id) FROM tooling_assembly_components WHERE item_id=?", (entity_id,)
            ).fetchone()[0]
            if uses:
                raise ValueError(f"This item is used in {uses} tool assembl{'y' if uses == 1 else 'ies'}. "
                                 "Remove it from them, or mark it Discontinued instead.")
            connection.execute("DELETE FROM tooling_items WHERE id=?", (entity_id,))

    @staticmethod
    def save_assembly(assembly: ToolAssembly) -> None:
        if not assembly.name:
            raise ValueError("Enter an assembly name before saving.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            missing = [component.item_id for component in assembly.components if connection.execute(
                "SELECT 1 FROM tooling_items WHERE id=?", (component.item_id,)
            ).fetchone() is None]
            if missing:
                raise ValueError("A component is no longer in the tool catalog. Remove it, then save.")
            machine = resolve_machine(connection, assembly.machine, assembly.machine_id, create=True)
            saved = replace(
                assembly, machine_id=machine.entity_id if machine is not None else "",
                machine=machine.name if machine is not None else "",
            )
            if saved.tool_number and saved.machine_id:
                clash = connection.execute(
                    """
                    SELECT name FROM tooling_assemblies
                    WHERE machine_id = ? AND tool_number = ? AND id <> ?
                    """,
                    (saved.machine_id, saved.tool_number, saved.entity_id),
                ).fetchone()
                if clash is not None:
                    raise ValueError(f"T{saved.tool_number} on {saved.machine} is already "
                                     f"used by {clash['name']}.")
            write_assembly(connection, saved)
        assembly.machine_id, assembly.machine = saved.machine_id, saved.machine

    @staticmethod
    def delete_assembly(entity_id: str) -> None:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute("DELETE FROM tooling_assemblies WHERE id=?", (entity_id,))

    # ----- item types and series -----
    @staticmethod
    def custom_types() -> dict[str, bool]:
        """User-added item type -> is_component."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute("SELECT name, is_component FROM tooling_types ORDER BY LOWER(name)").fetchall()
        return {row["name"]: bool(row["is_component"]) for row in rows}

    @staticmethod
    def component_types() -> set[str]:
        return {name for name, is_component in ToolingStore.custom_types().items() if is_component}

    @staticmethod
    def profiles() -> list[ChurnProfile]:
        from .churn_store import ChurnProfileStore

        return ChurnProfileStore.profiles()

    @staticmethod
    def save_profile(profile: ChurnProfile) -> None:
        from .churn_store import ChurnProfileStore

        ChurnProfileStore.save(profile)

    @staticmethod
    def delete_profile(entity_id: str) -> None:
        from .churn_store import ChurnProfileStore

        ChurnProfileStore.delete(entity_id)

    @staticmethod
    def preview_import(tools: list[FusionTool], machine: str) -> ImportResult:
        from .fusion import preview_import

        return preview_import(tools, machine)

    @staticmethod
    def apply_import(tools: list[FusionTool], machine: str) -> ImportResult:
        from .fusion import apply_import

        return apply_import(tools, machine)

    @staticmethod
    def stored_series() -> dict[str, list[str]]:
        """Series added in Types & Series, by item type (series typed on items aren't listed here)."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT item_type, name FROM tooling_series ORDER BY LOWER(item_type), LOWER(name)"
            ).fetchall()
        series: dict[str, list[str]] = {}
        for row in rows:
            series.setdefault(row["item_type"], []).append(row["name"])
        return series

    @staticmethod
    def add_type(name: str, is_component: bool) -> str:
        name = _clean_name(name, "type")
        if is_builtin_type(name):
            raise ValueError(f"{name} is already a built-in type.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            if connection.execute("SELECT 1 FROM tooling_types WHERE LOWER(name)=LOWER(?)", (name,)).fetchone():
                raise ValueError(f"The type {name} already exists.")
            connection.execute("INSERT INTO tooling_types (name, is_component) VALUES (?, ?)",
                               (name, int(is_component)))
        return name

    @staticmethod
    def update_type(old: str, new: str, is_component: bool) -> int:
        """Rename and/or change a custom type's kind. Renaming onto another type merges into it (that type keeps
        its kind). Returns the number of catalog items changed."""
        new = _clean_name(new, "type")
        if is_builtin_type(old):
            raise ValueError(f"{old} is a built-in type and can't be renamed or changed.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            if connection.execute("SELECT 1 FROM tooling_types WHERE LOWER(name)=LOWER(?)", (old,)).fetchone() is None:
                raise ValueError(f"The type {old} no longer exists.")
            builtin = next((name for name in ITEM_TYPES if name.casefold() == new.casefold()), None)
            new = builtin or new
            count = connection.execute(
                "UPDATE tooling_items SET item_type=?, updated_at=? WHERE LOWER(item_type)=LOWER(?) "
                "AND item_type <> ?",
                (new, _now(), old, new),
            ).rowcount
            if new.casefold() != old.casefold():
                connection.execute(
                    "INSERT INTO tooling_series (item_type, name) "
                    "SELECT ?, name FROM tooling_series WHERE LOWER(item_type)=LOWER(?) ON CONFLICT DO NOTHING",
                    (new, old),
                )
                connection.execute("DELETE FROM tooling_series WHERE LOWER(item_type)=LOWER(?)", (old,))
            else:
                connection.execute("UPDATE tooling_series SET item_type=? WHERE LOWER(item_type)=LOWER(?)", (new, old))
            connection.execute("DELETE FROM tooling_types WHERE LOWER(name)=LOWER(?)", (old,))
            if builtin is None:
                connection.execute("INSERT INTO tooling_types (name, is_component) VALUES (?, ?) ON CONFLICT DO NOTHING",
                                   (new, int(is_component)))
        return count

    @staticmethod
    def remove_type(name: str) -> None:
        if is_builtin_type(name):
            raise ValueError(f"{name} is a built-in type and can't be removed.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            uses = connection.execute("SELECT COUNT(*) FROM tooling_items WHERE LOWER(item_type)=LOWER(?)",
                                      (name,)).fetchone()[0]
            if uses:
                raise ValueError(f"{uses} catalog item{'s use' if uses != 1 else ' uses'} {name}. Change "
                                 f"{'their' if uses != 1 else 'its'} type first, or rename {name} to another "
                                 "type to merge them.")
            connection.execute("DELETE FROM tooling_series WHERE LOWER(item_type)=LOWER(?)", (name,))
            connection.execute("DELETE FROM tooling_types WHERE LOWER(name)=LOWER(?)", (name,))

    @staticmethod
    def add_series(item_type: str, name: str) -> str:
        name = _clean_name(name, "series")
        if not item_type.strip():
            raise ValueError("Choose a type for the series.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            exists = connection.execute(
                "SELECT 1 FROM tooling_series WHERE LOWER(item_type)=LOWER(?) AND LOWER(name)=LOWER(?) UNION ALL "
                "SELECT 1 FROM tooling_items WHERE LOWER(item_type)=LOWER(?) AND LOWER(series)=LOWER(?)",
                (item_type, name, item_type, name),
            ).fetchone()
            if exists:
                raise ValueError(f"{item_type} already has the series {name}.")
            connection.execute("INSERT INTO tooling_series (item_type, name) VALUES (?, ?)", (item_type, name))
        return name

    @staticmethod
    def rename_series(item_type: str, old: str, new: str) -> int:
        """Rename a series on every item of the type; renaming onto another series merges them. Returns the
        number of catalog items changed."""
        new = _clean_name(new, "series")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            count = connection.execute(
                "UPDATE tooling_items SET series=?, updated_at=? "
                "WHERE LOWER(item_type)=LOWER(?) AND LOWER(series)=LOWER(?) AND series <> ?",
                (new, _now(), item_type, old, new),
            ).rowcount
            stored = connection.execute(
                "DELETE FROM tooling_series WHERE LOWER(item_type)=LOWER(?) AND LOWER(name)=LOWER(?)",
                (item_type, old),
            ).rowcount
            if stored:
                connection.execute("INSERT INTO tooling_series (item_type, name) VALUES (?, ?) ON CONFLICT DO NOTHING",
                                   (item_type, new))
        return count

    @staticmethod
    def remove_series(item_type: str, name: str) -> int:
        """Remove a series; its items stay in the type with no series. Returns the number of items changed."""
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            count = connection.execute(
                "UPDATE tooling_items SET series='', updated_at=? WHERE LOWER(item_type)=LOWER(?) "
                "AND LOWER(series)=LOWER(?)",
                (_now(), item_type, name),
            ).rowcount
            connection.execute(
                "DELETE FROM tooling_series WHERE LOWER(item_type)=LOWER(?) AND LOWER(name)=LOWER(?)",
                (item_type, name),
            )
        return count
