"""Rebuild a suite database from an intact SQLite backup or from human-readable module JSON exports.

No screen code lives here, so the API host can restore without the desktop installed.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from inspection_tools import db as metrology_db
from inspection_tools.asset_tags import (
    TAG_TABLES, align_sequence as align_tag_sequence, ensure_schema as ensure_tag_schema,
    validate_restored_settings as validate_restored_tags,
)
from inspection_tools.reference_data import (
    LOOKUP_TABLE, ensure_schema as ensure_lookup_schema, validate_restored_settings,
)
from part_builder.operation_rates import (
    default_routing_minutes, default_value_add, default_work_center, validate_routing_minutes, validate_work_center,
)
from part_builder.persistence import ensure_schema as ensure_part_schema
from po_builder.persistence import ensure_schema as ensure_po_schema, migrate_release_numbers
from po_builder.po_model import optional_unit_price
from job_traveler.persistence import ensure_schema as ensure_job_schema, infer_component_due_date_overrides
from quote_builder.persistence import ensure_schema as ensure_quote_schema
from customer_registry.persistence import ensure_schema as ensure_customer_schema
from employee_registry.persistence import ensure_schema as ensure_employee_schema
from time_tracker.persistence import WorkSession, ensure_schema as ensure_time_schema, validate_session
from invoicing.persistence import ensure_schema as ensure_invoicing_schema
from master_schedule.persistence import ensure_schema as ensure_schedule_schema
from master_schedule.board_store import ASSIGNMENT_TABLE, TABLES as BOARD_TABLES, validate_restored_board
from master_schedule.board_model import estimated_minutes
from crystal_ball.persistence import ensure_schema as ensure_crystal_ball_schema
from expense_tracker.persistence import ensure_schema as ensure_expense_schema
from finance.persistence import ensure_schema as ensure_finance_schema
from finance.reconciliation import (
    OPTIONAL_TABLES as OPTIONAL_BANK_TABLES, TABLES as BANK_TABLES, ensure_schema as ensure_bank_schema,
)
from ledger.persistence import TABLES as LEDGER_TABLES, ensure_source_mappings
from material_certificates.persistence import ensure_schema as ensure_certificate_schema
from material_planner.persistence import ensure_schema as ensure_material_planner_schema
from tooling_library.persistence import ensure_schema as ensure_tooling_schema
from qms_common.customer_links import backfill_customer_links
from qms_common.machines import ALIAS_TABLE, EXPORT_VERSION_KEY, reconcile_machine_links, resolve_machine
from qms_common.database import (
    DatabaseError,
    create_database_file,
    open_connection,
    require_active_workspace,
)
from qms_common.document_store import DocumentRootSetting, write_root_setting
from qms_common.record_folders import ensure_schema as ensure_record_folder_schema
from qms_common.document_cleanup import ensure_schema as ensure_cleanup_schema
from qms_common.company_profile import ensure_schema as ensure_company_profile_schema
from qms_common.inflation import CPI_TABLES, ensure_schema as ensure_cpi_schema, validate_restored_cpi
from .access import (
    TABLES as ACCESS_TABLES, ensure_schema as ensure_access_schema, upgrade_roles as upgrade_access_roles,
)


FINANCE_EXPORT_TABLES = (
    "finance_scenarios", "finance_budget_items", "finance_adjustments", "finance_tax_mappings",
    *(table for table in BANK_TABLES if table not in OPTIONAL_BANK_TABLES), "finance_bank_payee_rules",
    *LEDGER_TABLES[:1], "finance_bank_rules", *LEDGER_TABLES[1:],
    "gl_accounting_periods", "gl_period_events",
)

# Restore in dependency order. Some older workspaces only initialized part of a module.
_RESTORE_TABLES = {
    "suite": ("suite_metadata", "historical_import_batches"),
    "part_builder": ("part_builds", "part_build_steps", "part_build_expenses",
                     "operation_rate_settings", "operation_rates"),
    "employee_registry": ("employees",),
    "time_tracker": ("work_sessions",),
    "quote_builder": ("quotes", "quote_quantity_tiers", "quote_service_operations", "quote_line_items",
                      "quote_builder_settings", "historical_quote_lines", "quote_follow_ups"),
    "po_builder": ("purchase_orders", "purchase_order_line_items", "purchase_order_line_closures",
                   "historical_order_line_prices", "purchase_order_date_changes",
                   "purchase_order_quantity_changes", "purchase_order_actions"),
    "job_traveler": ("jobs", "job_travelers", "job_traveler_operation_steps", "job_purchased_component_requirements"),
    "customer_registry": ("customers", "customer_contacts"),
    "material_certificates": ("material_classes", "material_certificates", "job_material_certificates",
                              "inspection_certificate_links"),
    "material_planner": ("material_plans", "material_plan_lines", "material_plan_bar_overrides",
                         "material_planner_part_materials"),
    "master_schedule": ("master_schedule_line_notes", *BOARD_TABLES, "shop_board_machines",
                        ALIAS_TABLE, ASSIGNMENT_TABLE),
    "tooling_library": ("tooling_items", "tooling_item_suppliers", "tooling_assemblies",
                        "tooling_assembly_components", "tooling_churn_profiles", "tooling_churn_lines",
                        "tooling_types", "tooling_series"),
    "invoicing": ("invoices", "invoice_line_items", "blanket_closeout_rows"),
    "crystal_ball": ("crystal_ball_parts", "crystal_ball_history"),
    "expense_tracker": ("expense_suppliers", "expense_categories", "expense_purchases", "expense_lines",
                        "expense_credit_allocations"),
    "finance": FINANCE_EXPORT_TABLES,
    "metrology_library": ("inspection_tools", "calibration_events", LOOKUP_TABLE, *TAG_TABLES),
    "documents": ("record_folders", "deleted_part_folders", "document_cleanup_reminders"),
    "company_profile": ("company_profile",),
    "inflation": CPI_TABLES,
    "access": ACCESS_TABLES,
}
_MODULE_FILES = {module: f"{module}.json" for module in _RESTORE_TABLES}
_REQUIRED_TABLES = {
    "employee_registry": ("employees",),
    "quote_builder": ("quotes", "quote_quantity_tiers", "quote_service_operations", "quote_line_items"),
    "po_builder": ("purchase_orders", "purchase_order_line_items"),
    "job_traveler": ("jobs", "job_travelers", "job_traveler_operation_steps"),
    "customer_registry": ("customers", "customer_contacts"),
    "material_certificates": ("material_certificates",),
    "material_planner": ("material_plans", "material_plan_lines"),
    "invoicing": ("invoices", "invoice_line_items"),
    "crystal_ball": ("crystal_ball_parts",),
    "company_profile": ("company_profile",),
    "inflation": CPI_TABLES,
    "access": ACCESS_TABLES,
}
_INDEPENDENT_GROUPS = (
    ("part_builds", "part_build_steps", "part_build_expenses"),
    ("operation_rate_settings", "operation_rates"),
    ("tooling_items", "tooling_assemblies", "tooling_assembly_components"),
    ("tooling_churn_profiles", "tooling_churn_lines"),
    ("inspection_tools", "calibration_events"),
    ("deleted_part_folders", "document_cleanup_reminders"),
)

_MANIFEST_FILE = "manifest.json"


def _validate_tables(module: str, tables: dict[str, object]) -> None:
    unsupported = tables.keys() - set(_RESTORE_TABLES[module])
    if unsupported:
        raise DatabaseError(f"{module} export contains unsupported tables: {', '.join(sorted(unsupported))}.")
    for name, records in tables.items():
        if not isinstance(records, list) or not all(isinstance(row, dict) and row for row in records):
            raise DatabaseError(f"Export table {name} must be a list of nonempty records.")
    required = set(_REQUIRED_TABLES.get(module, ()))
    for group in _INDEPENDENT_GROUPS:
        if not tables.keys().isdisjoint(group):
            required.update(group)
    missing = required - tables.keys()
    if missing:
        raise DatabaseError(f"{module} export is missing required tables: {', '.join(sorted(missing))}.")
    # Legacy Metrology can predate the lookup lists and tools. Schedule depends on Tooling below.
    if not tables and module not in ("metrology_library", "master_schedule"):
        raise DatabaseError(f"{module} export is missing required tables.")


def restore_database_from_sqlite(target: Path, source: Path) -> Path:
    """Recover an intact SQLite backup into a new file without changing the source."""
    from qms_common.database import connect_existing

    target, source = Path(target).expanduser().resolve(), Path(source).expanduser().resolve()
    require_active_workspace(target)
    if target.exists():
        raise FileExistsError(f"Restore destination already exists: {target}")
    created = False
    try:
        with source.open("rb"):
            pass
        with target.open("xb"):
            created = True
        original = connect_existing(source, mode="ro", timeout=5)
        try:
            original.execute("PRAGMA query_only=ON")
            restored = sqlite3.connect(target)
            try:
                original.backup(restored)
                if restored.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise DatabaseError("The SQLite backup is corrupt. Try its JSON exports instead.")
                if not restored.execute(
                    "SELECT 1 FROM suite_metadata WHERE key='database_type' AND value='open_erp'"
                ).fetchone():
                    raise DatabaseError("The backup is not an Open ERP database.")
                if restored.execute("PRAGMA foreign_key_check").fetchall():
                    raise DatabaseError("The backup contains broken record relationships.")
            finally:
                restored.close()
        finally:
            original.close()
    except (OSError, sqlite3.Error, DatabaseError) as error:
        if created:
            target.unlink(missing_ok=True)
        raise DatabaseError(f"Could not recover SQLite backup: {error}") from error
    return target


def missing_known_module_exports(export_folder: Path) -> list[str]:
    """Return known module export files absent from an old snapshot with no manifest."""
    export_folder = Path(export_folder).expanduser().resolve()
    if (export_folder / _MANIFEST_FILE).exists():
        return []
    return [
        filename
        for filename in _MODULE_FILES.values()
        if not (export_folder / filename).exists()
    ]


def restore_database_from_exports(target: Path, export_folder: Path) -> Path:
    """Build a new SQLite database from one recovery snapshot's module exports.

    The destination must not already exist. The original backup database file remains the
    preferred recovery source; this function rebuilds from its readable per-module JSON files.
    """
    target = Path(target).expanduser().resolve()
    export_folder = Path(export_folder).expanduser().resolve()
    if target.exists():
        raise FileExistsError(f"Restore destination already exists: {target}")
    if not export_folder.is_dir():
        raise FileNotFoundError(f"Recovery export folder does not exist: {export_folder}")

    manifest_path = export_folder / _MANIFEST_FILE
    document_root: dict[str, object] | None = None
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise DatabaseError(f"Could not read {_MANIFEST_FILE}: {error}") from error
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != "open-erp-recovery-manifest-v1"
            or not isinstance(manifest.get("modules"), list)
            or not all(isinstance(module, str) for module in manifest["modules"])
        ):
            raise DatabaseError(f"{_MANIFEST_FILE} is not a supported Open ERP recovery manifest.")
        raw_root = manifest.get("document_root")
        if raw_root is not None:
            if (
                not isinstance(raw_root, dict)
                or not isinstance(raw_root.get("root_id"), str)
                or not raw_root["root_id"]
                or not isinstance(raw_root.get("name", ""), str)
            ):
                raise DatabaseError(f"{_MANIFEST_FILE} contains an invalid document folder setting.")
            document_root = raw_root
        unsupported = set(manifest["modules"]) - _MODULE_FILES.keys()
        if unsupported:
            raise DatabaseError(f"Unsupported recovery modules: {', '.join(sorted(unsupported))}.")
        expected_files = [_MODULE_FILES[module] for module in manifest["modules"]]
        missing_files = [
            filename for filename in expected_files if not (export_folder / filename).exists()
        ]
        if missing_files:
            raise DatabaseError(
                "Recovery snapshot is incomplete; missing module export file(s): "
                + ", ".join(sorted(missing_files))
            )

    exports: dict[str, dict[str, object]] = {}
    shared_machine_export = False
    for module, filename in _MODULE_FILES.items():
        export_path = export_folder / filename
        if not export_path.exists():
            continue
        try:
            content = json.loads(export_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise DatabaseError(f"Could not read {filename}: {error}") from error
        if (
            not isinstance(content, dict)
            or content.get("format") != "open-erp-module-export-v1"
            or content.get("module") != module
            or not isinstance(content.get("tables"), dict)
        ):
            raise DatabaseError(f"{filename} is not a supported Open ERP module export.")
        _validate_tables(module, content["tables"])
        exports[module] = content["tables"]
        if module == "master_schedule":
            version = content.get(EXPORT_VERSION_KEY)
            if version is not None and (type(version) is not int or version != 1):
                raise DatabaseError("Unsupported shared machine registry export version.")
            shared_machine_export = version == 1

    if not exports:
        raise DatabaseError("No supported Open ERP module export files were found.")

    board_export = exports.get("master_schedule", {})
    assemblies = exports.get("tooling_library", {}).get("tooling_assemblies", [])
    shared_machines = shared_machine_export or any("machine_id" in row for row in assemblies)
    if shared_machines and not {"shop_board_machines", ALIAS_TABLE}.issubset(board_export):
        raise DatabaseError("Shared machine registry export is missing required machine or alias tables.")
    # Before the registry, machine names could live only in tooling assemblies.
    if "master_schedule" in exports and not board_export and not any(row.get("machine") for row in assemblies):
        raise DatabaseError("master_schedule export is missing required tables.")

    created = complete = False
    recovered_gl_entry_ids: list[str] = []
    recovered_period_records: dict[str, list[dict]] = {}
    try:
        create_database_file(target)
        created = True
        with open_connection(target) as connection:
            ensure_part_schema(connection)
            ensure_employee_schema(connection)
            ensure_time_schema(connection)
            ensure_quote_schema(connection)
            ensure_po_schema(connection)
            ensure_job_schema(connection)
            ensure_customer_schema(connection)
            ensure_certificate_schema(connection)
            ensure_material_planner_schema(connection)
            ensure_tooling_schema(connection)
            ensure_invoicing_schema(connection)
            ensure_schedule_schema(connection)
            ensure_crystal_ball_schema(connection)
            ensure_expense_schema(connection)
            ensure_finance_schema(connection, seed=False)
            ensure_bank_schema(connection)
            metrology_db.initialize_schema(connection)
            metrology_db.has_inventory_schema(connection)
            ensure_lookup_schema(connection)
            ensure_tag_schema(connection)
            ensure_record_folder_schema(connection)
            ensure_cleanup_schema(connection)
            ensure_company_profile_schema(connection)
            ensure_access_schema(connection)
            ensure_cpi_schema(connection)
            if "access" in exports:
                # Replace the freshly seeded default roles with the snapshot's own.
                for table in ACCESS_TABLES:
                    connection.execute(f'DELETE FROM "{table}"')
            if "inflation" in exports:
                # Replace the freshly seeded bundled values with the snapshot's own.
                for table in CPI_TABLES:
                    connection.execute(f'DELETE FROM "{table}"')
            metrology_export = exports.get("metrology_library", {})
            if isinstance(metrology_export, dict):
                # The freshly seeded prefix/counter yield to the snapshot's own.
                for table in TAG_TABLES:
                    if table in metrology_export:
                        connection.execute(f'DELETE FROM "{table}"')

            suite_tables = exports.get("suite", {})
            if "suite" in exports and "suite_metadata" not in suite_tables:
                raise DatabaseError("Suite export is missing the suite_metadata table.")
            if "historical_import_batches" in suite_tables:
                connection.execute(
                    "CREATE TABLE historical_import_batches "
                    "(id TEXT PRIMARY KEY, imported_at TEXT NOT NULL, audit_json TEXT NOT NULL)"
                )
            if "suite_metadata" in suite_tables:
                metadata = suite_tables["suite_metadata"]
                if not isinstance(metadata, list) or not any(
                    isinstance(row, dict) and row.get("key") == "database_type"
                    and row.get("value") == "open_erp" for row in metadata
                ):
                    raise DatabaseError("Suite export is missing the Open ERP database identity.")
                connection.execute("DELETE FROM suite_metadata")

            # A pre-release customer-link migration added this unused column to plan
            # headers. Preserve it when present rather than discard archived values.
            plans = exports.get("material_planner", {}).get("material_plans", [])
            if isinstance(plans, list) and any(
                isinstance(row, dict) and "customer_id" in row for row in plans
            ):
                connection.execute("ALTER TABLE material_plans ADD COLUMN customer_id TEXT")

            if document_root is not None and "suite_metadata" not in suite_tables:
                write_root_setting(
                    connection,
                    DocumentRootSetting(
                        root_id=str(document_root["root_id"]),
                        name=str(document_root.get("name", "")),
                    ),
                )

            if "time_tracker" in exports and "work_sessions" not in exports["time_tracker"]:
                raise DatabaseError("Time Tracker export is missing the work_sessions table.")
            if "expense_tracker" in exports:
                required = {"expense_suppliers", "expense_categories", "expense_purchases", "expense_lines"}
                if not required.issubset(exports["expense_tracker"]):
                    raise DatabaseError("Expense Tracker export is missing required tables.")
                expense_export = exports["expense_tracker"]
                if "expense_credit_allocations" not in expense_export and any(
                    isinstance(row, dict) and row.get("kind") == "Supplier Credit"
                    for row in expense_export["expense_purchases"]
                ):
                    raise DatabaseError("Expense Tracker export is missing supplier credit allocations.")
                # Restore reference UUIDs instead of the new database's seeded reference UUIDs.
                connection.execute("DELETE FROM expense_categories")
                connection.execute("DELETE FROM expense_suppliers")
            if "finance" in exports:
                required = {"finance_scenarios", "finance_budget_items", "finance_adjustments"}
                if not required.issubset(exports["finance"]):
                    raise DatabaseError("Finance export is missing required tables.")
                bank_export = exports["finance"]
                required_bank_tables = tuple(table for table in BANK_TABLES if table not in OPTIONAL_BANK_TABLES)
                if any(table in bank_export for table in required_bank_tables) and not all(
                    table in bank_export for table in required_bank_tables
                ):
                    raise DatabaseError("Finance export is missing reconciliation tables.")
                core_ledger_tables = LEDGER_TABLES[:-1]
                if any(table in bank_export for table in core_ledger_tables) and not all(
                    table in bank_export for table in core_ledger_tables
                ):
                    raise DatabaseError("Finance export is missing general-ledger tables.")
                if all(table in bank_export for table in core_ledger_tables):
                    for table in (
                        "gl_period_events", "gl_accounting_periods", "gl_opening_balance_records",
                        "gl_journal_lines",
                        "gl_journal_entries", "gl_account_mappings", "gl_accounts",
                    ):
                        connection.execute(f'DELETE FROM "{table}"')
                else:
                    connection.execute("DELETE FROM gl_account_mappings")
                    connection.execute(
                        "DELETE FROM gl_accounts WHERE system_role IS NULL AND is_group=0"
                    )
                if exports["finance"]["finance_scenarios"]:
                    connection.execute(
                        "INSERT INTO schema_migrations(module,version,applied_at) VALUES ('finance',1,CURRENT_TIMESTAMP)"
                    )

            if any(table in board_export for table in BOARD_TABLES):
                if not all(table in board_export for table in BOARD_TABLES):
                    raise DatabaseError("Master Schedule export is missing shop board tables.")
                if not board_export["shop_board_stages"]:
                    raise DatabaseError("Shop board export is missing its columns.")
                connection.execute("DELETE FROM shop_board_stages")

            # PostgreSQL can return a child before its parent in the same table (e.g. gl_accounts).
            # Keep all constraints, but check the completed graph below and at commit.
            connection.execute("PRAGMA defer_foreign_keys=ON")
            for module, table_names in _RESTORE_TABLES.items():
                module_tables = exports.get(module, {})
                for table in table_names:
                    if table not in module_tables:
                        continue
                    if table == "material_classes":
                        connection.execute("DELETE FROM material_classes")
                    records = module_tables[table]
                    if table in ("gl_accounting_periods", "gl_period_events"):
                        columns = {
                            row["name"]
                            for row in connection.execute(f'PRAGMA table_info("{table}")').fetchall()
                        }
                        if any(
                            not isinstance(record, dict) or not record
                            or not all(isinstance(key, str) and key in columns for key in record)
                            for record in records
                        ):
                            raise DatabaseError(f"Export table {table} contains an invalid record.")
                        recovered_period_records[table] = records
                        continue
                    columns = {
                        row["name"]
                        for row in connection.execute(f'PRAGMA table_info("{table}")').fetchall()
                    }
                    for record in records:
                        if not isinstance(record, dict) or not all(
                            isinstance(key, str) and key in columns for key in record
                        ):
                            raise DatabaseError(f"Export table {table} contains an invalid record.")
                        if not record:
                            raise DatabaseError(f"Export table {table} contains an empty record.")
                        if table == "shop_board_steps":
                            try:
                                record = {**record, "minutes_each": estimated_minutes(record.get("minutes_each"))}
                            except ValueError as error:
                                raise DatabaseError(f"Export table {table}: {error}") from error
                        if table in ("operation_rates", "part_build_steps"):
                            try:
                                center = record.get("work_center", default_work_center(
                                    str(record.get("name", ""))
                                ) if table == "operation_rates" else "")
                                record = {**record, "work_center": validate_work_center(center)}
                                if table == "operation_rates":
                                    record = {**record, "routing_minutes": validate_routing_minutes(record.get(
                                        "routing_minutes", default_routing_minutes(str(record.get("name", "")), center),
                                    ))}
                                if table == "part_build_steps" and center and not str(record.get("op_type", "")).strip():
                                    raise ValueError("Only operation steps can have a work-center override.")
                            except ValueError as error:
                                raise DatabaseError(f"Export table {table}: {error}") from error
                        if table == "purchase_order_line_items" and "unit_price" in record:
                            try:
                                record = {**record, "unit_price": optional_unit_price(record["unit_price"])}
                            except ValueError as error:
                                raise DatabaseError(f"Export table {table}: {error}") from error
                        if table == "work_sessions":
                            required = ("id", "employee_id", "start", "end")
                            if not all(isinstance(record.get(key), str) and record[key] for key in required):
                                raise DatabaseError("Export table work_sessions contains an invalid session.")
                            try:
                                validate_session(WorkSession(
                                    employee_id=record["employee_id"], start=record["start"], end=record["end"],
                                ))
                            except ValueError as error:
                                raise DatabaseError(f"Export table work_sessions: {error}") from error
                        if table == "tooling_assemblies":
                            name, identity = record.get("machine", ""), record.get("machine_id") or ""
                            if not isinstance(name, str) or not isinstance(identity, str):
                                raise DatabaseError("Tooling assembly export has an invalid machine reference.")
                            try:
                                machine = resolve_machine(connection, name, identity, create=True)
                            except ValueError as error:
                                raise DatabaseError(f"Tooling assembly export: {error}") from error
                            record = {
                                **record, "machine_id": machine.entity_id if machine is not None else None,
                                "machine": machine.name if machine is not None else "",
                            }
                        if table == "operation_rates" and "value_add" not in record:
                            record = {
                                **record,
                                "value_add": int(default_value_add(str(record.get("name", "")))),
                            }
                        if table == "gl_journal_entries" and record.get("status") == "POSTED":
                            recovered_gl_entry_ids.append(record["id"])
                            record = {**record, "status": "DRAFT"}
                        keys = list(record)
                        placeholders = ", ".join("?" for _ in keys)
                        column_sql = ", ".join(f'"{key}"' for key in keys)
                        connection.execute(
                            f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders})',
                            tuple(record[key] for key in keys),
                        )
                    if table == "jobs":
                        infer_component_due_date_overrides(
                            connection, [record["id"] for record in records if "due_date_override" not in record],
                        )

            for entry_id in recovered_gl_entry_ids:
                connection.execute(
                    "UPDATE gl_journal_entries SET status='POSTED' WHERE id=?", (entry_id,)
                )
            for table in ("gl_accounting_periods", "gl_period_events"):
                for record in recovered_period_records.get(table, []):
                    keys = list(record)
                    placeholders = ", ".join("?" for _ in keys)
                    column_sql = ", ".join(f'"{key}"' for key in keys)
                    connection.execute(
                        f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders})',
                        tuple(record[key] for key in keys),
                    )
            if document_root is not None and "suite_metadata" in suite_tables:
                restored_root = dict(connection.execute(
                    "SELECT key, value FROM suite_metadata WHERE key IN "
                    "('document_root_id', 'document_root_name')"
                ).fetchall())
                if (restored_root.get("document_root_id") != document_root["root_id"]
                        or restored_root.get("document_root_name", "") != document_root.get("name", "")):
                    raise DatabaseError("Suite export and manifest document folder identities do not match.")
            from expense_tracker.persistence import _load as load_expense, validate_credit_allocations
            try:
                for row in connection.execute(
                    "SELECT * FROM expense_purchases WHERE kind='Supplier Credit' OR id IN "
                    "(SELECT purchase_id FROM expense_credit_allocations)"
                ).fetchall():
                    purchase = load_expense(connection, row)
                    purchase.validate()
                    validate_credit_allocations(connection, purchase, row)
            except (ValueError, ArithmeticError) as error:
                raise DatabaseError(f"Restored supplier credits are invalid: {error}") from error
            try:
                validate_restored_settings(connection)
            except RuntimeError as error:
                raise DatabaseError(f"Restored Metrology lookup lists are invalid: {error}") from error
            try:
                validate_restored_tags(connection)
                align_tag_sequence(connection)
            except RuntimeError as error:
                raise DatabaseError(f"Restored Metrology asset tag settings are invalid: {error}") from error
            try:
                validate_restored_cpi(connection)
            except ValueError as error:
                raise DatabaseError(f"Restored CPI data is invalid: {error}") from error
            reconcile_machine_links(connection)
            validate_restored_board(connection)
            migrate_release_numbers(connection)
            ensure_source_mappings(connection)
            # Older snapshots predate customer links; derive them from the restored names.
            backfill_customer_links(connection)
            if "access" in exports:
                # Snapshots taken before roles had the version 2 permissions get them now.
                upgrade_access_roles(connection)
            foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_key_errors:
                raise DatabaseError(
                    f"Restored exports contain {len(foreign_key_errors)} broken record relationship(s)."
                )
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise DatabaseError(
                    f"Restored database integrity check failed: {integrity[0] if integrity else 'no result'}"
                )
        complete = True
        return target
    except (OSError, sqlite3.Error) as error:
        raise DatabaseError(f"Could not restore database from exports: {error}") from error
    finally:
        if created and not complete:
            target.unlink(missing_ok=True)
