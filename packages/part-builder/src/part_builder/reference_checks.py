"""Conservative part-use checks shared by deletion and document cleanup."""

import os
import json
import sqlite3
from pathlib import Path

from qms_common.database import table_columns, table_names

from .part_model import PartBuild


def database_references(connection: sqlite3.Connection, build: PartBuild) -> list[str]:
    tables = table_names(connection)
    found: set[str] = set()
    identity = (build.customer.strip().casefold(), build.part_number.strip().casefold(),
                build.revision.strip().casefold())

    def match(table: str, source: str, customer: str, label: str) -> None:
        if table not in tables:
            return
        for row in connection.execute(source):
            if tuple(str(row[key] or "").strip().casefold() for key in
                     (customer, "part_number", "revision")) == identity:
                found.add(f"{label}: {row['label'] or row['id']} [{row['id']}]")

    for table, label, number in (
        ("quotes", "Quote", "quote_number"), ("jobs", "Job", "po_number"),
        ("job_travelers", "Traveler", "po_number"), ("crystal_ball_parts", "Crystal Ball", "part_number"),
        ("material_plan_lines", "Material plan line", "plan_id"),
    ):
        match(table, f'SELECT *, "{number}" AS label FROM "{table}"', "customer", label)
    for table, parent, parent_key, number, label in (
        ("quote_line_items", "quotes", "quote_id", "quote_number", "Quote line"),
        ("purchase_order_line_items", "purchase_orders", "purchase_order_id", "po_number", "PO line"),
        ("invoice_line_items", "invoices", "invoice_id", "invoice_number", "Invoice line"),
    ):
        if parent in tables:
            match(
                table, f'SELECT l.id, l.part_number, l.revision, p.customer, p."{number}" AS label '
                f'FROM "{table}" l JOIN "{parent}" p ON p.id=l."{parent_key}"', "customer", label,
            )
    # Include explicit IDs even after a record's customer/number/revision was edited.
    if "part_build_expenses" in tables and "component_build_id" in table_columns(connection, "part_build_expenses"):
        for row in connection.execute(
            "SELECT p.id, p.part_number, p.revision FROM part_build_expenses e "
            "JOIN part_builds p ON p.id=e.part_build_id WHERE e.component_build_id=?",
            (build.entity_id,),
        ):
            found.add(f"Assembly: {row['part_number']} Rev {row['revision']} [{row['id']}]")
    for table in ("quotes", "quote_line_items"):
        if table in tables and "assembly_pricing_json" in table_columns(connection, table):
            for row in connection.execute(f"SELECT id, assembly_pricing_json FROM {table}"):
                snapshot = json.loads(row["assembly_pricing_json"])
                if any(item["part_build_id"] == build.entity_id for item in snapshot.get("builds", [])):
                    found.add(f"Assembly quote snapshot: {table} [{row['id']}]")
    for table in sorted(tables - {
        "part_builds", "part_build_steps", "part_build_expenses", "deleted_part_folders",
    }):
        quoted = '"' + table.replace('"', '""') + '"'
        columns = table_columns(connection, table)
        if "part_build_id" in columns:
            for row in connection.execute(f"SELECT * FROM {quoted} WHERE part_build_id=?", (build.entity_id,)):
                found.add(f"{table}: {row['id'] if 'id' in columns else build.entity_id}")
    return sorted(found, key=str.casefold)


def inspection_references(folder: Path | None) -> list[str]:
    if folder is None:
        return []
    found = []

    def fail(error: OSError) -> None:
        raise error

    for directory, _subfolders, files in os.walk(folder, onerror=fail):
        for name in files:
            if Path(name).suffix.casefold() in (".xlsx", ".xlsm") and not name.startswith("~$"):
                found.append(f"Inspection/workbook file: {Path(directory) / name}")
    return found
