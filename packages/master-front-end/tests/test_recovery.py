import json
import sqlite3
from datetime import datetime, timezone

import pytest

from inspection_tools import db as metrology_db
from part_builder.operation_rates import OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from job_traveler import po_review
from job_traveler.persistence import JobStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database as suite_database
from qms_common.database import DatabaseError, create_database_file, create_recovery_snapshot
from qms_common.record_folders import PART_BUILD, set_record_folder
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuantityTier

from erp_api.recovery import (
    missing_known_module_exports, restore_database_from_exports, restore_database_from_sqlite,
)


def test_assembly_links_and_frozen_component_pricing_survive_readable_recovery(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    child = PartBuild(part_number="CAP-100", revision="0",
                      operation_lines=[OperationLine(op_type="Mill", line_charge=20)])
    PartBuildStore.save(child)
    step = OperationLine(op_type="Sub Component")
    assembly = PartBuild(part_number="UNIT-100", revision="0", operation_lines=[step], expense_lines=[
        ExpenseLine(name="Caps", linked_operation_id=step.entity_id,
                    component_build_id=child.entity_id, component_quantity=2),
    ], assembly_pricing_policy="assembly_quantity")
    PartBuildStore.save(assembly)
    quote = Quote()
    quote.stage_part_build(assembly, OperationRates())
    quote.add_line_item(20)
    QuoteStore.save(quote)
    snapshot = create_recovery_snapshot(source)
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert PartBuildStore.load(assembly.entity_id) == assembly
    assert QuoteStore.load(quote.entity_id) == quote
    assert QuoteStore.load(quote.entity_id).price_line_item(20)[1] == 70
    child.operation_lines[0].line_charge = 40
    PartBuildStore.save(child)
    assert PartBuildStore.load(assembly.entity_id).part_cost(OperationRates()) == 80
    assert QuoteStore.load(quote.entity_id).line_items[0].price_each == 70


@pytest.mark.parametrize("legacy_dates", [False, True])
def test_purchased_component_receipt_survives_readable_recovery(tmp_path, monkeypatch, legacy_dates):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    customer = Customer(name="Sampleton Materials", customer_code="SMT")
    CustomerStore.save(customer)
    component = PartBuild(customer=customer.name, part_number="CAP-200", revision="A")
    PartBuildStore.save(component)
    step = OperationLine(op_type="Sub Component", description="Fit cap")
    build = PartBuild(
        customer=customer.name, part_number="UNIT-200", revision="A",
        operation_lines=[step],
        expense_lines=[ExpenseLine(name="Fasteners", assembly_quantity=2, package_quantity=10,
                                   cost_per_package=3),
                       ExpenseLine(name="Cap", linked_operation_id=step.entity_id,
                                   component_build_id=component.entity_id, component_quantity=2)],
    )
    PartBuildStore.save(build)
    order = PurchaseOrder(customer=customer.name, po_number="PO-200")
    order.add_line_item(build.part_number, build.revision, 4, "2026-12-01", build.entity_id)
    PurchaseOrderStore.save(order)
    job, _traveler = po_review.save_reviewed(
        order.entity_id, order.line_items[0].entity_id,
        reviewed_version=po_review.source_version(order.entity_id, order.line_items[0].entity_id),
        due_date_overrides={(component.entity_id,): "2026-11-28"},
        received_overrides={(build.expense_lines[0].entity_id,): True},
    )
    requirement = JobStore.purchased_requirements(job.entity_id)[0]
    snapshot = create_recovery_snapshot(source)
    if legacy_dates:
        export_path = snapshot / "job_traveler.json"
        export = json.loads(export_path.read_text(encoding="utf-8"))
        for record in export["tables"]["jobs"]:
            record.pop("due_date_override")
        export_path.write_text(json.dumps(export), encoding="utf-8")

    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)

    restored = JobStore.purchased_requirements(job.entity_id)
    assert len(restored) == 1
    assert (restored[0].name, restored[0].required_quantity, restored[0].received) == (
        "Fasteners", 8, True,
    )
    child = JobStore.children(job.entity_id)[0]
    assert child.due_date == "2026-11-28" and child.due_date_override


def test_sqlite_recovery_preserves_source_and_refuses_overwrite(tmp_path):
    source = create_database_file(tmp_path / "backup.sqlite3")
    before = source.read_bytes(), source.stat().st_mtime_ns
    target = restore_database_from_sqlite(tmp_path / "recovered.sqlite3", source)
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before
    with pytest.raises(FileExistsError):
        restore_database_from_sqlite(target, source)
    with pytest.raises(FileExistsError):
        restore_database_from_sqlite(source, source)


def test_sqlite_recovery_corrupt_backup_leaves_no_partial_target(tmp_path):
    source = tmp_path / "corrupt.sqlite3"
    source.write_bytes(b"broken database" * 100)
    target = tmp_path / "recovered.sqlite3"
    with pytest.raises(DatabaseError, match="recover SQLite"):
        restore_database_from_sqlite(target, source)
    assert not target.exists()
    assert source.read_bytes() == b"broken database" * 100


def test_recovery_accepts_child_accounts_first_but_not_missing_parents(tmp_path, monkeypatch):
    from finance.persistence import ensure_schema

    source = create_database_file(tmp_path / "accounts.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    with suite_database.open_connection() as connection:
        ensure_schema(connection)
    snapshot = create_recovery_snapshot(source)
    file = snapshot / "finance.json"
    data = json.loads(file.read_text(encoding="utf-8"))
    accounts = data["tables"]["gl_accounts"]
    accounts.sort(key=lambda row: not row["parent_account_id"])
    file.write_text(json.dumps(data), encoding="utf-8")
    restored = restore_database_from_exports(tmp_path / "valid.sqlite3", snapshot)
    with suite_database.open_connection(restored) as connection:
        row = connection.execute(
            "SELECT parent_account_id FROM gl_accounts WHERE id=?", (accounts[0]["id"],)
        ).fetchone()
        assert row[0] == accounts[0]["parent_account_id"]

    accounts[0]["parent_account_id"] = "missing"
    file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(DatabaseError, match="broken record relationship"):
        restore_database_from_exports(tmp_path / "invalid.sqlite3", snapshot)
    assert not (tmp_path / "invalid.sqlite3").exists()


def test_general_ledger_entries_survive_readable_recovery(tmp_path, monkeypatch):
    from finance.persistence import ensure_schema
    from finance.reconciliation import ReconciliationStore
    from finance.opening_balances import (
        confirm_opening_balances,
        opening_balance_accounts,
        preview_opening_balances,
    )
    from ledger.persistence import JournalLine, JournalStore, close_accounting_period
    from qms_common.database import open_connection

    source = create_database_file(tmp_path / "ledger-source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    with open_connection(source) as connection:
        ensure_schema(connection)
        roles = {
            row["system_role"]: row["id"]
            for row in connection.execute("SELECT id,system_role FROM gl_accounts WHERE system_role IS NOT NULL")
        }
    ReconciliationStore.add_account("Synthetic opening bank", "Checking")
    cash_id = next(row["id"] for row in opening_balance_accounts() if row["name"] == "Synthetic opening bank")
    opening = preview_opening_balances({cash_id: 12500})
    confirm_opening_balances({cash_id: 12500}, "Recovery Accountant", opening.signature)
    ReconciliationStore.save_bank_rule(None, "SYNTHETIC", roles["other_expense"], True)
    with open_connection(source) as connection:
        supplier_id = connection.execute("SELECT id FROM expense_suppliers LIMIT 1").fetchone()[0]
    ReconciliationStore.save_payee_rule(None, "SYNTHETIC PAYEE", "Supplier", supplier_id, True)
    JournalStore.post(
        "2026-01-03", "Synthetic opening receipt",
        [JournalLine(roles["unverified_receipts"], debit_cents=5000),
         JournalLine(roles["sales_income"], credit_cents=5000)],
    )
    with open_connection() as connection:
        close_accounting_period(
            connection, "2026-01-01", "2026-01-31", "Recovery Tester", "synthetic-close-hash",
        )
    snapshot = create_recovery_snapshot(source)

    target = restore_database_from_exports(tmp_path / "ledger-restored.sqlite3", snapshot)

    with open_connection(target) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM gl_journal_entries WHERE status='POSTED'"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT balance_cents,confirmed_by FROM gl_opening_balance_records"
        ).fetchone()[:] == (12500, "Recovery Accountant")
        assert connection.execute(
            "SELECT COUNT(*) FROM finance_bank_rules WHERE match_text='SYNTHETIC'"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT party FROM finance_bank_payee_rules WHERE match_text='SYNTHETIC PAYEE'"
        ).fetchone()[0] == supplier_id
        assert connection.execute("SELECT COUNT(*) FROM gl_accounting_periods").fetchone()[0] == 1
        assert connection.execute("SELECT action FROM gl_period_events").fetchone()[0] == "Closed"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    finance_export = snapshot / "finance.json"
    export = json.loads(finance_export.read_text(encoding="utf-8"))
    export["tables"].pop("finance_bank_rules")
    export["tables"].pop("finance_bank_payee_rules")
    export["tables"].pop("gl_accounting_periods")
    export["tables"].pop("gl_period_events")
    export["tables"].pop("gl_opening_balance_records")
    finance_export.write_text(json.dumps(export), encoding="utf-8")
    legacy_target = restore_database_from_exports(tmp_path / "legacy-ledger-restored.sqlite3", snapshot)
    with open_connection(legacy_target) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM gl_journal_entries WHERE status='POSTED'"
        ).fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM gl_opening_balance_records").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM finance_bank_rules").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM finance_bank_payee_rules").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM gl_accounting_periods").fetchone()[0] == 0
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("use_sqlite", [True, False])
def test_startup_recovery_dialog_creates_new_database(tmp_path, monkeypatch, use_sqlite):
    from tkinter import filedialog, messagebox
    from master_front_end.recovery import recover_database_dialog

    source = create_database_file(tmp_path / "backup.sqlite3")
    snapshot = create_recovery_snapshot(source)
    target = tmp_path / "recovered.sqlite3"
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *a, **k: use_sqlite)
    monkeypatch.setattr(filedialog, "askopenfilename", lambda **k: str(source))
    monkeypatch.setattr(filedialog, "askdirectory", lambda **k: str(snapshot))
    monkeypatch.setattr(filedialog, "asksaveasfilename", lambda **k: str(target))
    notices = []
    monkeypatch.setattr(messagebox, "showinfo", lambda *a, **k: notices.append(a))
    assert recover_database_dialog(None) == target
    assert target.is_file() and source.is_file()
    assert notices


@pytest.mark.parametrize("legacy_customer_id", [None, "archived-customer-id"])
def test_legacy_plan_header_customer_column_survives_restore(tmp_path, monkeypatch, legacy_customer_id):
    from material_planner.persistence import ensure_schema

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    with suite_database.open_connection() as connection:
        ensure_schema(connection)
        connection.execute("ALTER TABLE material_plans ADD COLUMN customer_id TEXT")
        connection.execute(
            "INSERT INTO material_plans VALUES ('plan', 'Legacy plan', '', 'created', 'updated', ?)",
            (legacy_customer_id,),
        )
    snapshot = create_recovery_snapshot(source)
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT * FROM material_plans").fetchall() == [
            ("plan", "Legacy plan", "", "created", "updated", legacy_customer_id)
        ]


def test_suite_metadata_and_historical_import_audits_survive_restore(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    with suite_database.open_connection() as connection:
        connection.execute("UPDATE suite_metadata SET value='original creation' WHERE key='created_at'")
        connection.execute("INSERT INTO suite_metadata VALUES ('custom-key', 'custom-value')")
        connection.execute(
            "CREATE TABLE historical_import_batches "
            "(id TEXT PRIMARY KEY, imported_at TEXT NOT NULL, audit_json TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO historical_import_batches VALUES ('batch', 'original date', ?)",
                           ('{"source":"synthetic","rows":[1,2]}',))
        metadata = connection.execute("SELECT * FROM suite_metadata ORDER BY key").fetchall()
    snapshot = create_recovery_snapshot(source)
    exported = json.loads((snapshot / "suite.json").read_text(encoding="utf-8"))
    assert exported["tables"]["historical_import_batches"][0]["id"] == "batch"
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT * FROM suite_metadata ORDER BY key").fetchall() == list(map(tuple, metadata))
        assert connection.execute("SELECT * FROM historical_import_batches").fetchall() == [
            ("batch", "original date", '{"source":"synthetic","rows":[1,2]}')
        ]


def test_old_snapshot_without_suite_export_still_restores(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    PartBuildStore.save(PartBuild(part_number="OLD-SNAPSHOT"))
    snapshot = create_recovery_snapshot(source)
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["modules"].remove("suite")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (snapshot / "suite.json").unlink()
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT part_number FROM part_builds").fetchone()[0] == "OLD-SNAPSHOT"


def test_missing_manifested_suite_export_is_rejected(tmp_path):
    source = create_database_file(tmp_path / "source.sqlite3")
    snapshot = create_recovery_snapshot(source)
    (snapshot / "suite.json").unlink()
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match="suite.json"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


@pytest.mark.parametrize(("module", "tables", "expected"), [
    ("po_builder", {"purchase_orders": [{"id": "order"}]}, "purchase_order_line_items"),
    ("po_builder", {"purchase_orders": [], "purchase_order_line_items": [], "new_lines": []}, "new_lines"),
    ("future_module", {"new_table": []}, "future_module"),
    ("expense_tracker", {"expense_purchases": None}, "expense_purchases"),
    ("tooling_library", {"tooling_assemblies": None}, "tooling_assemblies"),
])
def test_restore_rejects_incomplete_or_unsupported_exports(tmp_path, module, tables, expected):
    (tmp_path / "manifest.json").write_text(json.dumps({
        "format": "open-erp-recovery-manifest-v1", "modules": [module],
    }), encoding="utf-8")
    (tmp_path / f"{module}.json").write_text(json.dumps({
        "format": "open-erp-module-export-v1", "module": module, "tables": tables,
    }), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match=expected):
        restore_database_from_exports(target, tmp_path)
    assert not target.exists()


@pytest.mark.parametrize("damage", ["missing-table", "invalid-identity", "root-mismatch", "invalid-audit"])
def test_invalid_suite_export_removes_failed_restore(tmp_path, damage):
    from qms_common.document_store import DocumentRootSetting, write_root_setting

    source = create_database_file(tmp_path / "source.sqlite3")
    with suite_database.open_connection(source) as connection:
        write_root_setting(connection, DocumentRootSetting(root_id="test-root", name="Test root"))
    snapshot = create_recovery_snapshot(source)
    path = snapshot / "suite.json"
    exported = json.loads(path.read_text(encoding="utf-8"))
    tables = exported["tables"]
    if damage == "missing-table":
        del tables["suite_metadata"]
    elif damage == "invalid-identity":
        tables["suite_metadata"] = [{"key": "database_type", "value": "other"}]
    elif damage == "root-mismatch":
        next(row for row in tables["suite_metadata"] if row["key"] == "document_root_id")["value"] = "wrong-root"
    else:
        tables["historical_import_batches"] = [{"id": "batch", "unexpected": "invalid column"}]
    path.write_text(json.dumps(exported), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


def test_complete_example_round_trip_preserves_every_table_value(tmp_path, monkeypatch):
    from collections import Counter
    from datetime import date
    from erp_api.access import ensure_schema as ensure_access_schema
    from master_front_end.example_data import build_example_database
    from qms_common.document_cleanup import ensure_schema as ensure_cleanup_schema
    from qms_common.inflation import ensure_schema as ensure_cpi_schema
    from qms_common.record_folders import ensure_schema as ensure_folder_schema

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    source = build_example_database(tmp_path / "source.sqlite3", today=date(2026, 10, 26))
    with suite_database.open_connection(source) as connection:
        ensure_folder_schema(connection)
        ensure_cleanup_schema(connection)
        ensure_access_schema(connection)
        ensure_cpi_schema(connection)
    snapshot = create_recovery_snapshot(source)
    damaged = tmp_path / "corrupted.sqlite3"
    damaged.write_bytes(source.read_bytes()[:100])
    with sqlite3.connect(damaged.as_uri() + "?mode=ro", uri=True) as connection, pytest.raises(sqlite3.DatabaseError):
        connection.execute("SELECT name FROM sqlite_master").fetchall()
    # Prove JSON recovery does not fall back to the intact SQLite backup.
    (snapshot / source.name).unlink()
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with sqlite3.connect(source) as original, sqlite3.connect(target) as restored:
        original_tables = {r[0] for r in original.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )}
        restored_tables = {r[0] for r in restored.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )}
        assert original_tables == restored_tables
        for table in sorted(original_tables):
            original_columns = {r[1] for r in original.execute(f'PRAGMA table_info("{table}")')}
            restored_columns = {r[1] for r in restored.execute(f'PRAGMA table_info("{table}")')}
            assert original_columns == restored_columns, table
            # Current schema versions are rebuilt, not copied from the damaged database.
            if table == "schema_migrations":
                original_columns.remove("applied_at")
            columns = ", ".join(f'"{column}"' for column in sorted(original_columns))
            assert Counter(original.execute(f'SELECT {columns} FROM "{table}"')) == Counter(
                restored.execute(f'SELECT {columns} FROM "{table}"')
            ), table
        assert restored.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("legacy", [False, True])
def test_work_center_defaults_and_part_overrides_survive_recovery(tmp_path, monkeypatch, legacy):
    from part_builder.operation_rates import OperationRate
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    OperationRates().save(100, [OperationRate("Turn", 1, work_center="Mill")])
    build = PartBuild(part_number="TEST", operation_lines=[OperationLine("Turn", "Test", work_center="Saw")])
    PartBuildStore.save(build)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        path = snapshot / "part_builder.json"
        exported = json.loads(path.read_text(encoding="utf-8"))
        for table in ("operation_rates", "part_build_steps"):
            for row in exported["tables"][table]:
                row.pop("work_center")
        path.write_text(json.dumps(exported), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert OperationRates().get_rate("Turn").work_center == ("Lathe" if legacy else "Mill")
    assert PartBuildStore.load(build.entity_id).operation_lines[0].work_center == ("" if legacy else "Saw")


@pytest.mark.parametrize("table", ["operation_rates", "part_build_steps"])
def test_recovery_rejects_status_as_work_center(tmp_path, monkeypatch, table):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    OperationRates().load()
    PartBuildStore.save(PartBuild(part_number="TEST", operation_lines=[OperationLine("Turn")]))
    snapshot = create_recovery_snapshot(source)
    path = snapshot / "part_builder.json"
    exported = json.loads(path.read_text(encoding="utf-8"))
    exported["tables"][table][0]["work_center"] = "Complete"
    path.write_text(json.dumps(exported), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match="Work center"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_po_unit_prices_survive_recovery_with_legacy_null_default(tmp_path, monkeypatch, legacy):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    po = PurchaseOrder(po_number="TEST", customer="Acme")
    for price in (None, 0, 12.3456):
        po.add_line_item("PART", "A", 5, "2026-11-01", unit_price=price)
    PurchaseOrderStore.save(po)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        path = snapshot / "po_builder.json"
        exported = json.loads(path.read_text(encoding="utf-8"))
        for line in exported["tables"]["purchase_order_line_items"]:
            line.pop("unit_price")
        path.write_text(json.dumps(exported), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    loaded = PurchaseOrderStore.load(po.entity_id)
    assert [line.unit_price for line in loaded.line_items] == (
        [None, None, None] if legacy else [None, 0, 12.3456]
    )
    assert [line.entity_id for line in loaded.line_items] == [line.entity_id for line in po.line_items]


@pytest.mark.parametrize("price", [-1, "NaN", "inf", "not a price"])
def test_invalid_po_price_recovery_reports_error_and_removes_failed_target(tmp_path, monkeypatch, price):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    po = PurchaseOrder(po_number="TEST", customer="Acme")
    po.add_line_item("PART", "A", 5, "2026-11-01")
    PurchaseOrderStore.save(po)
    snapshot = create_recovery_snapshot(source)
    path = snapshot / "po_builder.json"
    exported = json.loads(path.read_text(encoding="utf-8"))
    exported["tables"]["purchase_order_line_items"][0]["unit_price"] = price
    path.write_text(json.dumps(exported), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match="Unit Price"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_time_sessions_survive_recovery_or_default_empty(tmp_path, monkeypatch, legacy):
    from datetime import date
    from employee_registry.persistence import Employee, EmployeeStore
    from time_tracker.persistence import SessionStore, WorkSession

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    employee = Employee(name="Alex")
    EmployeeStore.save(employee)
    session = WorkSession(employee_id=employee.entity_id, start="2026-10-17T23:00",
                          end="2026-10-18T02:00", notes="Late work\nSynthetic")
    SessionStore.save(session)
    snapshot = create_recovery_snapshot(source)
    export = json.loads((snapshot / "time_tracker.json").read_text(encoding="utf-8"))
    assert export["tables"]["work_sessions"][0]["id"] == session.entity_id
    if legacy:
        manifest_path = snapshot / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["modules"].remove("time_tracker")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (snapshot / "time_tracker.json").unlink()
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert SessionStore.load(session.entity_id) == (None if legacy else session)
    assert SessionStore.list_sessions(employee.entity_id, date(2026, 10, 17), date(2026, 10, 18)) == (
        [] if legacy else [session]
    )


@pytest.mark.parametrize("corruption", ["overlap", "invalid-date", "missing-employee", "missing-file", "missing-table"])
def test_invalid_time_recovery_fails_without_leaving_database(tmp_path, monkeypatch, corruption):
    from employee_registry.persistence import Employee, EmployeeStore
    from time_tracker.persistence import SessionStore, WorkSession

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    employee = Employee(name="Alex")
    EmployeeStore.save(employee)
    SessionStore.save(WorkSession(employee_id=employee.entity_id, start="2026-10-17T09:00",
                                  end="2026-10-17T11:00"))
    snapshot = create_recovery_snapshot(source)
    path = snapshot / "time_tracker.json"
    exported = json.loads(path.read_text(encoding="utf-8"))
    rows = exported["tables"]["work_sessions"]
    if corruption == "overlap":
        rows.append({**rows[0], "id": "another"})
    elif corruption == "invalid-date":
        rows[0]["start"] = "2026-02-30T09:00"
    elif corruption == "missing-employee":
        rows[0]["employee_id"] = "missing"
    elif corruption == "missing-table":
        exported["tables"].pop("work_sessions")
    path.write_text(json.dumps(exported), encoding="utf-8")
    if corruption == "missing-file":
        path.unlink()
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_calibration_certificate_links_survive_recovery_with_legacy_defaults(tmp_path, legacy):
    from uuid import uuid4

    source = create_database_file(tmp_path / "source.sqlite3")
    tool_id, event_id = str(uuid4()), str(uuid4())
    link = f"400 QUALITY/CALIBRATION CERTIFICATES/{tool_id}/{event_id}.pdf"
    with suite_database.open_connection(source) as connection:
        metrology_db.initialize_schema(connection)
        metrology_db.has_inventory_schema(connection)
        connection.execute(
            "INSERT INTO inspection_tools (id,name,category,asset_tag,status,created_at,updated_at) "
            "VALUES (?,'Gauge','Caliper','A','serviceable','2026-01-01','2026-01-01')", (tool_id,),
        )
        connection.execute(
            "INSERT INTO calibration_events (id,tool_id,performed_on,certificate_number,certificate_path,created_at) "
            "VALUES (?,?,'2026-01-01','CERT-A',?,'2026-01-01')", (event_id, tool_id, link),
        )
    snapshot = create_recovery_snapshot(source)
    if legacy:
        export = snapshot / "metrology_library.json"
        content = json.loads(export.read_text(encoding="utf-8"))
        for row in content["tables"]["calibration_events"]:
            row.pop("certificate_path")
        export.write_text(json.dumps(content), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with suite_database.open_connection(target) as connection:
        event = metrology_db.get_calibration_event(connection, event_id)
    assert str(event.id) == event_id
    assert event.certificate_number == "CERT-A"
    assert event.certificate_path == ("" if legacy else link)


@pytest.mark.parametrize("use_sqlite", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_shared_metrology_lists_survive_recovery_without_local_file_overrides(tmp_path, use_sqlite, empty):
    from inspection_tools.reference_data import LOOKUP_TABLE, ReferenceData

    source = create_database_file(tmp_path / "source.sqlite3")
    legacy = tmp_path / "legacy.json"
    expected = dict(categories=[] if empty else ["Custom", "Caliper"], manufacturers=[] if empty else ["Acme"])
    legacy.write_text(json.dumps(expected), encoding="utf-8")
    assert ReferenceData(source, legacy_path=legacy).load() == expected
    before = legacy.read_bytes()
    snapshot = create_recovery_snapshot(source)
    exported = json.loads((snapshot / "metrology_library.json").read_text(encoding="utf-8"))
    assert len(exported["tables"][LOOKUP_TABLE]) == 1
    target = tmp_path / "restored.sqlite3"
    if use_sqlite:
        restore_database_from_sqlite(target, snapshot / source.name)
    else:
        restore_database_from_exports(target, snapshot)
    other_pc = tmp_path / "other.json"
    other_pc.write_bytes(b"malformed local data that must not be used")
    assert ReferenceData(target, legacy_path=other_pc).load() == expected
    assert legacy.read_bytes() == before


def test_old_export_without_shared_lists_uses_one_time_legacy_migration_on_first_open(tmp_path):
    from inspection_tools.reference_data import LOOKUP_TABLE, ReferenceData

    source = create_database_file(tmp_path / "source.sqlite3")
    ReferenceData(source, legacy_path=tmp_path / "missing.json").load()
    snapshot = create_recovery_snapshot(source)
    export = snapshot / "metrology_library.json"
    content = json.loads(export.read_text(encoding="utf-8"))
    content["tables"].pop(LOOKUP_TABLE)
    export.write_text(json.dumps(content), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with suite_database.open_connection(target) as connection:
        assert connection.execute(f"SELECT COUNT(*) FROM {LOOKUP_TABLE}").fetchone()[0] == 0
    legacy = tmp_path / "old-pc.json"
    legacy.write_text('{"categories": ["Preserved old choices"], "manufacturers": []}', encoding="utf-8")
    assert ReferenceData(target, legacy_path=legacy).load() == dict(
        categories=["Preserved old choices"], manufacturers=[],
    )


@pytest.mark.parametrize("invalid", ["json", "items", "missing"])
def test_invalid_shared_lookup_exports_fail_without_leaving_a_partial_database(tmp_path, invalid):
    from inspection_tools.reference_data import LOOKUP_TABLE, ReferenceData

    source = create_database_file(tmp_path / "source.sqlite3")
    ReferenceData(source, legacy_path=tmp_path / "missing.json").load()
    snapshot = create_recovery_snapshot(source)
    export = snapshot / "metrology_library.json"
    content = json.loads(export.read_text(encoding="utf-8"))
    row = content["tables"][LOOKUP_TABLE][0]
    if invalid == "missing":
        row.pop("manufacturers")
    else:
        row["categories"] = "{" if invalid == "json" else '["Caliper", 3]'
    export.write_text(json.dumps(content), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match="lookup"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


def _tool_values(category="Caliper", asset_tag=None):
    return dict(
        name="Gauge", category=category, manufacturer=None, model=None, serial_number=None, asset_tag=asset_tag,
        description=None, calibration_interval_days=None, last_calibrated_on=None,
        next_calibration_due_on=None, status="serviceable", range_min=None, range_max=None, range_unit=None,
    )


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_shared_asset_tag_prefix_codes_and_counter_survive_recovery(tmp_path, use_sqlite):
    from inspection_tools import asset_tags

    source = create_database_file(tmp_path / "source.sqlite3")
    with suite_database.open_connection(source) as connection:
        metrology_db.initialize_schema(connection)
        asset_tags.set_prefix(connection, "qc")
        asset_tags.set_type_code(connection, "Caliper", "cl")
        tool = asset_tags.add_tool_with_new_tag(connection, _tool_values())
        assert tool.asset_tag == "QC-CL-0001"
        connection.execute("INSERT INTO metrology_tag_aliases(tag, tool_id) VALUES (?, ?)", ("OLD-0001", str(tool.id)))
    snapshot = create_recovery_snapshot(source)
    exported = json.loads((snapshot / "metrology_library.json").read_text(encoding="utf-8"))
    assert exported["tables"]["metrology_tag_settings"] == [{"id": 1, "prefix": "QC", "next_sequence": 2}]
    assert exported["tables"]["metrology_type_codes"] == [{"category": "Caliper", "code": "CL"}]
    assert exported["tables"]["metrology_tag_aliases"] == [{"tag": "OLD-0001", "tool_id": str(tool.id)}]
    target = tmp_path / "restored.sqlite3"
    if use_sqlite:
        restore_database_from_sqlite(target, snapshot / source.name)
    else:
        restore_database_from_exports(target, snapshot)
    with suite_database.open_connection(target) as connection:
        assert asset_tags.get_settings(connection) == asset_tags.TagSettings("QC", 2)
        assert str(metrology_db.find_tool_by_asset_tag(connection, "OLD-0001").id) == str(tool.id)
        assert asset_tags.add_tool_with_new_tag(connection, _tool_values("Caliper")).asset_tag == "QC-CL-0002"
        assert asset_tags.add_tool_with_new_tag(connection, _tool_values("Thread Gauge")).asset_tag == "QC-THD-0003"


def test_snapshot_from_before_asset_tag_settings_continues_after_the_existing_tags(tmp_path):
    from inspection_tools import asset_tags

    source = create_database_file(tmp_path / "source.sqlite3")
    with suite_database.open_connection(source) as connection:
        metrology_db.initialize_schema(connection)
        for tag in ("TAG-0007", "EX-GAGE-0012"):
            metrology_db.add_tool(connection, _tool_values(asset_tag=tag))
    snapshot = create_recovery_snapshot(source)
    export = snapshot / "metrology_library.json"
    content = json.loads(export.read_text(encoding="utf-8"))
    for table in asset_tags.TAG_TABLES:
        content["tables"].pop(table, None)
    export.write_text(json.dumps(content), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with suite_database.open_connection(target) as connection:
        assert asset_tags.get_settings(connection) == asset_tags.TagSettings("TAG", 13)
        assert asset_tags.add_tool_with_new_tag(connection, _tool_values()).asset_tag == "TAG-CAL-0013"


@pytest.mark.parametrize("invalid", ["prefix", "sequence", "no-settings", "code"])
def test_invalid_shared_asset_tag_exports_fail_without_leaving_a_partial_database(tmp_path, invalid):
    from inspection_tools import asset_tags

    source = create_database_file(tmp_path / "source.sqlite3")
    with suite_database.open_connection(source) as connection:
        metrology_db.initialize_schema(connection)
        asset_tags.set_type_code(connection, "Caliper", "cl")
    snapshot = create_recovery_snapshot(source)
    export = snapshot / "metrology_library.json"
    content = json.loads(export.read_text(encoding="utf-8"))
    tables = content["tables"]
    if invalid == "prefix":
        tables["metrology_tag_settings"][0]["prefix"] = "bad prefix"
    elif invalid == "sequence":
        tables["metrology_tag_settings"][0]["next_sequence"] = "soon"
    elif invalid == "no-settings":
        tables["metrology_tag_settings"] = []
    else:
        tables["metrology_type_codes"][0]["code"] = "A"
    export.write_text(json.dumps(content), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


def _cpi_rows(path):
    with suite_database.open_connection(path) as connection:
        return {row[0]: tuple(row[1:]) for row in connection.execute(
            "SELECT year, value, source, updated_by FROM cpi_annual")}


def test_startup_preparation_seeds_once_and_loads_the_shared_cpi(tmp_path, monkeypatch):
    from inspection_tools import asset_tags
    from master_front_end.__main__ import _prepare_database
    from qms_common import inflation

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    original = inflation.CPI_ANNUAL.copy()
    try:
        _prepare_database(source)
        with suite_database.open_connection(source) as connection:
            assert asset_tags.get_settings(connection) == asset_tags.TagSettings("TAG", 1)
        assert {year: row[0] for year, row in _cpi_rows(source).items()} == inflation._BUNDLED_CPI
        with suite_database.open_connection(source) as connection:
            connection.execute("UPDATE cpi_annual SET value = 1234, source = 'BLS' WHERE year = 2024")
        _prepare_database(source)
        assert _cpi_rows(source)[2024][0] == 1234
        assert inflation.CPI_ANNUAL[2024] == 1234
    finally:
        inflation.CPI_ANNUAL.clear()
        inflation.CPI_ANNUAL.update(original)
        inflation._refresh_state = None


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_shared_cpi_table_and_check_state_survive_recovery(tmp_path, use_sqlite):
    from qms_common.inflation import claim_cpi_check, ensure_schema

    source = create_database_file(tmp_path / "source.sqlite3")
    with suite_database.open_connection(source) as connection:
        ensure_schema(connection)
        connection.execute(
            "UPDATE cpi_annual SET value = 322.5, source = 'BLS', updated_by = 'Ann Admin' WHERE year = 2025")
    assert claim_cpi_check(datetime(2026, 10, 17, tzinfo=timezone.utc), manual=False, updated_by="Ann Admin",
                           database_path=source)
    snapshot = create_recovery_snapshot(source)
    exported = json.loads((snapshot / "inflation.json").read_text(encoding="utf-8"))
    assert {row["year"] for row in exported["tables"]["cpi_annual"]} == set(_cpi_rows(source))
    target = tmp_path / "restored.sqlite3"
    if use_sqlite:
        restore_database_from_sqlite(target, snapshot / source.name)
    else:
        restore_database_from_exports(target, snapshot)
    assert _cpi_rows(target) == _cpi_rows(source)
    assert _cpi_rows(target)[2025] == (322.5, "BLS", "Ann Admin")
    with suite_database.open_connection(target) as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT last_attempt, last_attempt_by FROM cpi_update_state")] == [
            ("2026-10-17T00:00:00+00:00", "Ann Admin")]


def test_snapshot_from_before_shared_cpi_gets_the_bundled_values_once(tmp_path):
    from qms_common.inflation import _BUNDLED_CPI, BUNDLED_SOURCE, ensure_schema

    source = create_database_file(tmp_path / "source.sqlite3")
    with suite_database.open_connection(source) as connection:
        ensure_schema(connection)
    snapshot = create_recovery_snapshot(source)
    (snapshot / "inflation.json").unlink()
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    manifest["modules"].remove("inflation")
    (snapshot / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    rows = _cpi_rows(target)
    assert {year: row[0] for year, row in rows.items()} == _BUNDLED_CPI
    assert {row[1] for row in rows.values()} == {BUNDLED_SOURCE}


@pytest.mark.parametrize("invalid", ["value", "empty", "attempt"])
def test_invalid_shared_cpi_exports_fail_without_leaving_a_partial_database(tmp_path, invalid):
    from qms_common.inflation import claim_cpi_check, ensure_schema

    source = create_database_file(tmp_path / "source.sqlite3")
    with suite_database.open_connection(source) as connection:
        ensure_schema(connection)
    assert claim_cpi_check(datetime(2026, 10, 17, tzinfo=timezone.utc), manual=False, database_path=source)
    snapshot = create_recovery_snapshot(source)
    export = snapshot / "inflation.json"
    content = json.loads(export.read_text(encoding="utf-8"))
    if invalid == "value":
        content["tables"]["cpi_annual"][0]["value"] = "oops"
    elif invalid == "empty":
        content["tables"]["cpi_annual"] = []
    else:
        content["tables"]["cpi_update_state"][0]["last_attempt"] = "yesterday"
    export.write_text(json.dumps(content), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match="CPI"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_company_print_settings_survive_recovery_with_legacy_defaults(tmp_path, legacy):
    from io import BytesIO
    from PIL import Image
    from qms_common.company_profile import CompanyProfile, load_company_profile, save_company_profile

    source = create_database_file(tmp_path / "source.sqlite3")
    image = BytesIO()
    Image.new("RGBA", (256, 256), (0, 200, 80, 128)).save(image, format="PNG")
    profile = CompanyProfile(name="Shop", report_color="#1234CD", packing_label_mode="Monochrome",
                             application_icon=image.getvalue())
    save_company_profile(profile, source)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        export_path = snapshot / "company_profile.json"
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        for row in exported["tables"]["company_profile"]:
            row.pop("report_color")
            row.pop("packing_label_mode")
            row.pop("application_icon")
        export_path.write_text(json.dumps(exported), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    assert load_company_profile(target) == (CompanyProfile(name="Shop") if legacy else profile)


@pytest.mark.parametrize("legacy", [False, True])
def test_quote_sales_contact_survives_recovery(tmp_path, monkeypatch, legacy):
    from quote_builder.persistence import QuoteSettingsStore

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    QuoteSettingsStore.save_rounding_increment(0.25)
    contact = dict(sales_name="Alex", sales_address="100 Main St\nErie, PA 16501",
                   sales_phone="555-0100", sales_email="alex@example.com")
    QuoteSettingsStore.save_sales_contact(**contact)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        export_path = snapshot / "quote_builder.json"
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        for row in exported["tables"]["quote_builder_settings"]:
            for key in contact:
                row.pop(key)
        export_path.write_text(json.dumps(exported), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert QuoteSettingsStore.get_rounding_increment() == 0.25
    assert QuoteSettingsStore.get_sales_contact() == (dict.fromkeys(contact, "") if legacy else contact)


@pytest.mark.parametrize("legacy", [False, True])
def test_employee_and_quote_salesperson_survive_recovery(tmp_path, monkeypatch, legacy):
    from employee_registry.persistence import Employee, EmployeeStore
    from quote_builder.persistence import QuoteStore, QuoteSettingsStore
    from quote_builder.quote_model import Quote

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    employee = Employee(name="Alex", cell_phone="555-0100", email="alex@example.com")
    EmployeeStore.save(employee)
    quote = Quote(quote_number="Q1", salesperson_id=employee.entity_id)
    QuoteStore.save(quote)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        quote_path = snapshot / "quote_builder.json"
        data = json.loads(quote_path.read_text(encoding="utf-8"))
        for row in data["tables"]["quotes"]:
            row.pop("salesperson_id")
        for row in data["tables"]["quote_builder_settings"]:
            row.pop("default_salesperson_id")
        quote_path.write_text(json.dumps(data), encoding="utf-8")
        manifest_path = snapshot / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["modules"].remove("employee_registry")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (snapshot / "employee_registry.json").unlink()
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert QuoteStore.load(quote.entity_id).salesperson_id == ("" if legacy else employee.entity_id)
    assert QuoteSettingsStore.get_default_salesperson_id() == ("" if legacy else employee.entity_id)
    assert EmployeeStore.load(employee.entity_id) == (None if legacy else employee)


@pytest.mark.parametrize("legacy", [False, True])
def test_employee_details_and_folder_link_survive_recovery(tmp_path, monkeypatch, legacy):
    from employee_registry.persistence import Employee, EmployeeStore, PROFILE_FIELDS
    from qms_common.record_folders import EMPLOYEE, get_record_folder

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    employee = Employee(
        name="Alex", cell_phone="personal", email="personal@example.com",
        employee_number="EMP-1", work_phone="main", work_cell_phone="work",
        work_email="work@example.com", job_title="Machinist", department="Production",
        employment_type="Full-time", hire_date="2020-01-02", end_date="2026-10-17",
        mailing_address="Example street\nExample city", emergency_contact_name="Taylor",
        emergency_contact_relationship="Sibling", emergency_contact_phone="555",
        pay_rate="25.50", pay_basis="Hourly", notes="Private notes\nSecond line",
    )
    EmployeeStore.save(employee)
    link = f"500 EMPLOYEES/Alex - {employee.entity_id}"
    set_record_folder(EMPLOYEE, employee.entity_id, link)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        path = snapshot / "employee_registry.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for row in data["tables"]["employees"]:
            for field in PROFILE_FIELDS:
                row.pop(field)
        path.write_text(json.dumps(data), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    expected = Employee(entity_id=employee.entity_id, name="Alex", cell_phone="personal",
                        email="personal@example.com") if legacy else employee
    assert EmployeeStore.load(employee.entity_id) == expected
    assert get_record_folder(EMPLOYEE, employee.entity_id) == link


@pytest.mark.parametrize("legacy", [False, True])
def test_quote_lead_time_survives_recovery(tmp_path, monkeypatch, legacy):
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    quote = Quote(quote_number="LEAD-1", lead_time_weeks=6)
    QuoteStore.save(quote)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        path = snapshot / "quote_builder.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for row in data["tables"]["quotes"]:
            row.pop("lead_time_weeks")
        path.write_text(json.dumps(data), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert QuoteStore.load(quote.entity_id).lead_time_weeks == (4 if legacy else 6)


@pytest.mark.parametrize("messages", [None, "", "Our closing\nAnother closing"])
def test_quote_closing_messages_survive_recovery(tmp_path, monkeypatch, messages):
    from quote_builder.persistence import DEFAULT_CLOSING_MESSAGES, QuoteSettingsStore

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    QuoteSettingsStore.save_settings(0.25, messages or "")
    snapshot = create_recovery_snapshot(source)
    if messages is None:
        path = snapshot / "quote_builder.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for row in data["tables"]["quote_builder_settings"]:
            row.pop("closing_messages")
        path.write_text(json.dumps(data), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    expected = DEFAULT_CLOSING_MESSAGES if messages is None else tuple(messages.splitlines())
    assert QuoteSettingsStore.get_closing_messages() == expected
    assert QuoteSettingsStore.get_rounding_increment() == 0.25


@pytest.mark.parametrize("legacy", [False, True])
def test_imported_quote_history_survives_recovery(tmp_path, monkeypatch, legacy):
    from quote_builder.history import list_history
    from quote_builder.persistence import ensure_schema

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    line = dict(
        id="history-1", customer="Customer", part_number="P-1", revision="", quoted_on="2020-01-02",
        quote_number="OLD-1", quantity=4, price_each=20, extended_price=80, notes="Historic notes",
        source_file="old.xlsx", source_sha256="hash", source_sheet="History", source_row=11, source_tier=1,
        source_total=80, imported_at="2026-01-01T00:00:00+00:00",
    )
    with suite_database.open_connection(source) as connection:
        ensure_schema(connection)
        connection.execute(
            f"INSERT INTO historical_quote_lines ({', '.join(line)}) VALUES ({', '.join('?' for _ in line)})",
            tuple(line.values()),
        )
    before = list_history("P-1")
    snapshot = create_recovery_snapshot(source)
    if legacy:
        path = snapshot / "quote_builder.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["tables"].pop("historical_quote_lines")
        path.write_text(json.dumps(data), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert list_history("P-1") == ([] if legacy else before)


def test_historical_order_prices_survive_export_recovery(tmp_path, monkeypatch):
    from po_builder.persistence import DueDateChange, PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    order = PurchaseOrder(po_number="HIST-1", customer="Example", date_received="2024-12-01",
                          line_items=[PurchaseOrderLineItem(
                              part_number="PART-1", quantity=12, due_date="2025-01-15",
                          )])
    PurchaseOrderStore.save(order)
    with suite_database.open_connection() as connection:
        line_id = connection.execute(
            "SELECT id FROM purchase_order_line_items WHERE purchase_order_id=?", (order.entity_id,),
        ).fetchone()["id"]
        connection.execute(
            "INSERT INTO historical_order_line_prices "
            "(line_id,purchase_order_id,unit_price,source_total,batch_id,source_reference,reporting_year) "
            "VALUES (?,?,?,?,?,?,?)",
            (line_id, order.entity_id, "12.50", "150.00", "example-batch", "Example sheet row 2", 2025),
        )
        expected = dict(connection.execute("SELECT * FROM historical_order_line_prices").fetchone())
    PurchaseOrderStore.change_due_date(
        order.entity_id, line_id, DueDateChange("2025-01-15", "2025-01-18", "E1", "Employee", ["notice.pdf"]),
    )
    history = PurchaseOrderStore.date_history(order.entity_id, line_id)
    snapshot = create_recovery_snapshot(source)
    exported = json.loads((snapshot / "po_builder.json").read_text(encoding="utf-8"))
    assert exported["tables"]["historical_order_line_prices"] == [expected]
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with suite_database.open_connection(target) as connection:
        assert dict(connection.execute("SELECT * FROM historical_order_line_prices").fetchone()) == expected
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert PurchaseOrderStore.date_history(order.entity_id, line_id) == history


def test_po_action_audit_survives_readable_recovery_even_after_deletion(tmp_path, monkeypatch):
    from po_builder import deletion
    from po_builder.persistence import OrderAction, PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    order = PurchaseOrder(po_number="DUPLICATE", customer="Example")
    PurchaseOrderStore.save(order)
    _, version = deletion.references(order.entity_id)
    deletion.delete_order(order.entity_id, version, OrderAction("E1", "Employee", "Duplicate", "DELETE"))
    expected = PurchaseOrderStore.action_history(order.entity_id)
    assert len(expected) == 1
    snapshot = create_recovery_snapshot(source)
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert PurchaseOrderStore.load(order.entity_id) is None
    assert PurchaseOrderStore.action_history(order.entity_id) == expected


@pytest.mark.parametrize("legacy", [False, True])
def test_customer_payment_records_survive_recovery(tmp_path, monkeypatch, legacy):
    from invoicing.invoice_model import Invoice
    from invoicing.persistence import InvoiceStore

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    invoice = Invoice(invoice_number="ACM-1")
    InvoiceStore.save(invoice)
    document = "300 FINANCE/PAYMENTS/2026/check.jpg"
    InvoiceStore.record_payment([invoice.entity_id], "2026-10-08", "Check", document)
    snapshot = create_recovery_snapshot(source)
    if legacy:
        export_path = snapshot / "invoicing.json"
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        for row in exported["tables"]["invoices"]:
            row.pop("payment_method")
            row.pop("payment_document")
        export_path.write_text(json.dumps(exported), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    restored = InvoiceStore.load(invoice.entity_id)
    assert restored.paid_date == "2026-10-08"
    assert restored.payment_method == ("" if legacy else "Check")
    assert restored.payment_document == ("" if legacy else document)


@pytest.mark.parametrize("legacy", [False, True])
def test_contact_roles_survive_recovery_and_old_exports_default_to_customer(tmp_path, monkeypatch, legacy):
    from customer_registry.customer_model import Contact, Customer
    from customer_registry.persistence import CustomerStore

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    record = Customer(
        name="Supply Co", is_customer=False, is_supplier=True, contacts=[Contact(name="Buyer")],
    )
    CustomerStore.save(record)
    snapshot = create_recovery_snapshot(source)
    export_path = snapshot / "customer_registry.json"
    if legacy:
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        for row in exported["tables"]["customers"]:
            row.pop("is_customer")
            row.pop("is_supplier")
        export_path.write_text(json.dumps(exported), encoding="utf-8")
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    restored = CustomerStore.load(record.entity_id)
    assert (restored.is_customer, restored.is_supplier) == ((True, False) if legacy else (False, True))
    assert restored.contacts[0].name == "Buyer"


@pytest.mark.parametrize("legacy", [False, True])
def test_material_certificate_registry_recovery_preserves_ids_and_pdf_links(tmp_path, monkeypatch, legacy):
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    document_store.setup_document_root(tmp_path / "ERP", database_path=source)
    pdf = tmp_path / "cert.pdf"
    pdf.write_bytes(b"%PDF cert")
    CertificateStore.change_class("remove", "PLASTIC")
    CertificateStore.change_class("add", "304", parent="STAINLESS STEEL")
    record, _ = CertificateStore.register(
        Certificate(cert_number="123", supplier="Supplier", heat_number="H1", is_finished=True,
                    material_class="STAINLESS STEEL", material_subclass="304"), pdf,
    )
    second, _ = CertificateStore.register(
        Certificate(cert_number="123-2", supplier="Supplier", material="316 round", heat_number="H2"),
        pdf, separate_material=True,
    )
    snapshot = create_recovery_snapshot(source)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "material_certificates" in manifest["modules"]
    if legacy:
        export_path = snapshot / "material_certificates.json"
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        exported["tables"].pop("material_classes")
        for row in exported["tables"]["material_certificates"]:
            row.pop("is_finished")
            row.pop("material_class")
            row.pop("material_subclass")
        export_path.write_text(json.dumps(exported), encoding="utf-8")
        record.is_finished = False
        record.material_class = record.material_subclass = ""
    restored = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", restored)
    choices = CertificateStore.class_choices()
    assert ("PLASTIC" in choices) == legacy
    assert ("304" in choices["STAINLESS STEEL"]) != legacy
    assert CertificateStore.load(record.entity_id) == record
    assert CertificateStore.load(second.entity_id) == second
    assert CertificateStore.pdf(second) == CertificateStore.pdf(record)
    assert CertificateStore.pdf(record).is_file()


def test_material_plans_survive_recovery_with_certificate_links(tmp_path, monkeypatch):
    from material_certificates.persistence import Certificate, CertificateStore
    from material_planner.model import MaterialPlan, PlanLine
    from material_planner.persistence import MaterialPlanStore
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    document_store.setup_document_root(tmp_path / "ERP", database_path=source)
    pdf = tmp_path / "cert.pdf"
    pdf.write_bytes(b"%PDF cert")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), pdf)
    plan = MaterialPlan(name="78511", lines=[PlanLine(
        part_number="P", revision="A", quantity=96, max_cut_in=1.4, bar_length_in=72,
        material="1018 CRS", certificate_id=record.entity_id,
    )], bar_overrides={"1018 crs": 144})
    MaterialPlanStore.save(plan)
    snapshot = create_recovery_snapshot(source)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "material_planner" in manifest["modules"]
    restored = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", restored)
    assert MaterialPlanStore.load(plan.entity_id) == plan
    assert MaterialPlanStore.remembered_material("P", "A") == "1018 CRS"


@pytest.mark.parametrize("legacy", [False, True])
def test_tooling_library_survives_recovery(tmp_path, monkeypatch, legacy):
    from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
    from tooling_library.persistence import ToolingStore

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    cutter = ToolItem(description='1/4" 3FL', manufacturer_part="360014X", diameter_in=0.25,
                      suppliers=[SupplierPrice(supplier="Lakeshore", price=12.5, is_preferred=True)])
    holder = ToolItem(item_type="Holder", description="ER16 X 60mm", collet_system="ER16", gauge_length_in=2.4)
    for item in (cutter, holder):
        ToolingStore.save_item(item)
    assembly = ToolAssembly(name="1/4 3FL", machine="SYIL X7", tool_number=3, stick_out_in=0.85,
                            stick_out_override_in=0.9, fusion_guid="guid-1", components=[
                                Component(item_id=cutter.entity_id, from_fusion=True),
                                Component(item_id=holder.entity_id, role="Holder", from_fusion=True)])
    ToolingStore.save_assembly(assembly)
    ToolingStore.add_type("Shrink Fit Sleeve", True)
    ToolingStore.add_series("Drill", "Cobalt Jobber")
    snapshot = create_recovery_snapshot(source)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "tooling_library" in manifest["modules"]
    if legacy:
        export_path = snapshot / "tooling_library.json"
        export = json.loads(export_path.read_text(encoding="utf-8"))
        for record in export["tables"]["tooling_items"]:
            record.pop("supplier_data_version")
        export_path.write_text(json.dumps(export), encoding="utf-8")
    restored = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", restored)
    items = ToolingStore.items()
    if legacy:
        assert items[cutter.entity_id].suppliers[0] == cutter.suppliers[0]
        assert items[cutter.entity_id].suppliers[1].supplier_part == "360014X"
        assert len(items[cutter.entity_id].suppliers) == 2
    else:
        assert items == {cutter.entity_id: cutter, holder.entity_id: holder}
    assert ToolingStore.assemblies() == [assembly]
    assert ToolingStore.custom_types() == {"Shrink Fit Sleeve": True}
    assert ToolingStore.stored_series() == {"Drill": ["Cobalt Jobber"]}


def test_tooling_churn_profiles_and_part_estimates_survive_recovery(tmp_path, monkeypatch):
    import copy
    from tooling_library.churn import ChurnProfile, WearLine
    from tooling_library.churn_store import ChurnProfileStore

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    profile = ChurnProfile(name="Sampleton Milling", op_type="Mill", fusion_total_minutes=5, lines=[
        WearLine(description="End mill", unit_cost=30, life_minutes=600, fusion_minutes=4, usage_percent=80),
    ])
    ChurnProfileStore.save(profile)
    part = PartBuild(part_number="SMT-1", operation_lines=[
        OperationLine(op_type="Mill", total_minutes=7),
        OperationLine(op_type="Mill", total_minutes=8),
    ], tooling_churn=[copy.deepcopy(profile)])
    PartBuildStore.save(part)
    profile.lines[0].unit_cost = 50
    ChurnProfileStore.save(profile)
    snapshot = create_recovery_snapshot(source)
    restored = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(suite_database, "_database_path", restored)
    assert ChurnProfileStore.profiles() == [profile]
    loaded = PartBuildStore.load(part.entity_id)
    assert loaded == part and loaded.tooling_churn_cost() == pytest.approx(0.6)
    ChurnProfileStore.delete(profile.entity_id)
    assert PartBuildStore.load(part.entity_id).tooling_churn_cost() == pytest.approx(0.6)


def test_readable_module_exports_can_rebuild_a_relational_database(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    with suite_database.open_connection() as connection:
        metrology_db.initialize_schema(connection)
        metrology_db.has_inventory_schema(connection)
    OperationRates().load()

    part_build = PartBuild(
        part_number="ABC-123",
        revision="A",
        operation_lines=[
            OperationLine(op_type="Mill", description="Machine"),
            OperationLine(description="Use fixture 12"),
        ],
        expense_lines=[ExpenseLine(name="Material", cost=5.25)],
    )
    PartBuildStore.save(part_build)
    rates = OperationRates()
    _shop_rate, operations = rates.load()
    rates.save(
        120,
        [item for item in operations if item.name in {"Mill", "Purchase Component"}],
    )
    quote = Quote(
        quote_number="Q-42",
        part_number="ABC-123",
        revision="A",
        part_build_id=part_build.entity_id,
        part_cost_snapshot=15.25,
        quantity_tiers=[QuantityTier(quantity=25, markup_percent=15)],
    )
    QuoteStore.save(quote)
    set_record_folder(PART_BUILD, part_build.entity_id, "100 CUSTOMERS/SMT/PARTS/ABC-123/REV A")
    snapshot = create_recovery_snapshot(source)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == "open-erp-recovery-manifest-v1"
    assert "part_builder" in manifest["modules"]
    part_export_path = snapshot / "part_builder.json"
    part_export = json.loads(part_export_path.read_text(encoding="utf-8"))
    for operation in part_export["tables"]["operation_rates"]:
        operation.pop("value_add", None)
    part_export_path.write_text(json.dumps(part_export), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"

    restore_database_from_exports(target, snapshot)

    connection = sqlite3.connect(target)
    connection.row_factory = sqlite3.Row
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM part_builds").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM part_build_steps").fetchone()[0] == 2
        assert connection.execute("SELECT folder_path FROM record_folders").fetchone()[0] == (
            "100 CUSTOMERS/SMT/PARTS/ABC-123/REV A"
        )
        assert connection.execute(
            "SELECT shop_rate_per_hour FROM operation_rate_settings WHERE id = 1"
        ).fetchone()[0] == 120
        restored_operation_rates = {
            row["name"]: row["value_add"]
            for row in connection.execute("SELECT name, value_add FROM operation_rates")
        }
        assert restored_operation_rates["Mill"] == 1
        assert restored_operation_rates["Purchase Component"] == 0
        restored_quote = connection.execute("SELECT * FROM quotes").fetchone()
        assert restored_quote["part_build_id"] == part_build.entity_id
        assert restored_quote["part_cost_snapshot"] == pytest.approx(15.25)
        assert connection.execute("SELECT COUNT(*) FROM quote_quantity_tiers").fetchone()[0] == 1
    finally:
        connection.close()


def test_manifested_restore_refuses_missing_export_file(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    PartBuildStore.save(PartBuild(part_number="ABC-123"))
    snapshot = create_recovery_snapshot(source)
    (snapshot / "part_builder.json").unlink()

    with pytest.raises(DatabaseError, match="part_builder.json"):
        restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)


def test_old_snapshot_without_manifest_reports_missing_known_exports(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    PartBuildStore.save(PartBuild(part_number="ABC-123"))
    snapshot = create_recovery_snapshot(source)
    (snapshot / "manifest.json").unlink()

    missing = missing_known_module_exports(snapshot)

    assert "job_traveler.json" in missing
    restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)


def test_restore_refuses_to_overwrite_existing_database(tmp_path):
    target = tmp_path / "existing.sqlite3"
    target.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError, match="already exists"):
        restore_database_from_exports(target, tmp_path)
    assert target.read_text(encoding="utf-8") == "keep"


def test_expense_recovery_round_trips_references_purchases_and_decimal_lines(tmp_path, monkeypatch):
    from decimal import Decimal
    from expense_tracker.expense_model import DEFAULT_SUPPLIERS, ExpenseLine, Purchase
    from expense_tracker.persistence import ExpenseStore

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    supplier = ExpenseStore.save_reference("suppliers", "Synthetic supplier", "Test supplier")
    category = ExpenseStore.save_reference("categories", "TEST CATEGORY", "Test category")
    purchase = Purchase(
        supplier_id=supplier, expense_date="2026-09-21", reference="0001", notes="Synthetic",
        tax=Decimal("1.05"), shipping=Decimal("0"),
        lines=[ExpenseLine(category_id=category, description="Synthetic item",
                           quantity=Decimal("2.5"), price=Decimal("1.2345"))],
    )
    ExpenseStore.save(purchase)
    ExpenseStore.save_reference("suppliers", "Synthetic supplier", entity_id=supplier, active=False)
    ExpenseStore.save_reference("categories", "TEST CATEGORY", entity_id=category, active=False)
    snapshot = create_recovery_snapshot(source)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "expense_tracker" in manifest["modules"]
    exported = json.loads((snapshot / "expense_tracker.json").read_text(encoding="utf-8"))
    assert exported["tables"]["expense_lines"][0]["price"] == "1.2345"
    target = tmp_path / "restored.sqlite3"
    restore_database_from_exports(target, snapshot)
    monkeypatch.setattr(suite_database, "_database_path", target)
    assert ExpenseStore.load(purchase.entity_id) == purchase
    assert next(row for row in ExpenseStore.references("suppliers") if row["id"] == supplier)["active"] == 0
    assert next(row for row in ExpenseStore.references("categories") if row["id"] == category)["active"] == 0
    assert len(ExpenseStore.references("suppliers")) == len(DEFAULT_SUPPLIERS) + 1
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_expense_restore_refuses_missing_required_table(tmp_path, monkeypatch):
    from expense_tracker.persistence import ExpenseStore

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    ExpenseStore.all_purchases()
    snapshot = create_recovery_snapshot(source)
    export_path = snapshot / "expense_tracker.json"
    exported = json.loads(export_path.read_text(encoding="utf-8"))
    exported["tables"].pop("expense_lines")
    export_path.write_text(json.dumps(exported), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match="missing required tables"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


def test_restore_carries_the_document_folder_setting(tmp_path, monkeypatch):
    from qms_common.document_store import DocumentRootRegistry, load_root_setting, setup_document_root

    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    PartBuildStore.save(PartBuild(part_number="ABC-123"))
    setup_document_root(
        tmp_path / "Documents", database_path=source, registry=DocumentRootRegistry(tmp_path / "roots.json")
    )
    snapshot = create_recovery_snapshot(source)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["document_root"] == {
        "root_id": load_root_setting(source).root_id,
        "name": "Documents",
    }
    target = tmp_path / "restored.sqlite3"

    restore_database_from_exports(target, snapshot)

    assert load_root_setting(target) == load_root_setting(source)


def test_restore_refuses_invalid_document_folder_setting(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    snapshot = create_recovery_snapshot(source)
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "document_root" not in manifest
    manifest["document_root"] = {"root_id": "", "name": "Documents"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"

    with pytest.raises(DatabaseError, match="document folder setting"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()

def test_company_profile_survives_recovery(tmp_path, monkeypatch):
    from qms_common.company_profile import CompanyProfile, load_company_profile, save_company_profile

    source = create_database_file(tmp_path / "source.sqlite3")
    profile = CompanyProfile("Acme Machine", "1 Main St", "555-0100", "shop@example.com", b"\xff\xd8\xffjpeg")
    save_company_profile(profile, source)
    snapshot = create_recovery_snapshot(source)
    assert (snapshot / "company_profile.json").exists()
    target = tmp_path / "restored.sqlite3"
    restore_database_from_exports(target, snapshot)
    assert load_company_profile(target) == profile
