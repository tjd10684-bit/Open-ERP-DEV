"""The example database is populated, portable, and independent of live settings."""

from collections import Counter
from dataclasses import asdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import subprocess
import sys
import json
import tkinter as tk
from tkinter import messagebox

import pytest

from qms_common import database
from qms_common.company_profile import load_company_profile
from customer_registry.persistence import CustomerStore
from part_builder.persistence import PartBuildStore
from quote_builder.persistence import QuoteStore
from po_builder.persistence import PurchaseOrderStore
from job_traveler.persistence import JobStore, JobTravelerStore
from invoicing.persistence import InvoiceStore
from material_certificates.persistence import CertificateStore
from material_planner.persistence import MaterialPlanStore
from master_schedule.persistence import ScheduleStore
from master_schedule.board_model import station_loads
from master_schedule.board_store import BoardStore
from master_schedule.capacity import CapacityStore, capacity_indicator
from part_builder.operation_rates import OperationRates
from crystal_ball.persistence import CrystalBallStore
from tooling_library.persistence import ToolingStore
from tooling_library.churn_store import ChurnProfileStore
from inspection_tools import db as metrology_db
from expense_tracker.persistence import ExpenseStore
from employee_registry.persistence import EmployeeStore
from time_tracker.persistence import SessionStore
from finance.persistence import ScenarioStore, load_data
from master_front_end import example_data
from master_front_end.example_data import build_example_database
from master_front_end.module_registry import MODULES
from master_front_end.shell import MasterShell

TODAY = date(2026, 10, 13)


@pytest.fixture
def example(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    previous = tmp_path / "previous-not-opened.sqlite3"
    monkeypatch.setattr(database, "_database_path", previous)
    monkeypatch.setattr(metrology_db, "_database_path", previous)

    def no_config():
        raise AssertionError("The builder must not access real settings")

    for target in (
        "inspection_tools.reference_data.get_app_root",
        "inspection_tools.database_registry.get_config_dir",
    ):
        monkeypatch.setattr(target, no_config)
    monkeypatch.setattr(database.DatabaseRegistry, "load", lambda _self: no_config())
    target = build_example_database(tmp_path / "nested" / "example.sqlite3", today=TODAY)
    assert database._database_path == previous
    assert metrology_db._database_path == previous
    assert not appdata.exists()
    assert not previous.exists()
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == [
        "nested", "nested/example.sqlite3",
    ]
    monkeypatch.setattr(database, "_database_path", target)
    return target


def test_every_database_module_has_fictional_records(example):
    profile = load_company_profile()
    assert profile.name == "Example Precision Machining"
    assert profile.email.endswith("@example.com") and not profile.logo
    contacts = [CustomerStore.load(row["id"]) for row in CustomerStore.list_summaries()]
    assert len(contacts) == 6
    assert sum(c.is_customer for c in contacts) == sum(c.is_supplier for c in contacts) == 3
    assert all(c.contacts and c.contacts[0].is_primary for c in contacts)
    assert all(c.email.endswith("@example.com") and "555-01" in c.phone for c in contacts)
    builds = [PartBuildStore.load(row["id"]) for row in PartBuildStore.list_summaries()]
    assert len(builds) == 9
    assert all(b.operation_lines and b.expense_lines for b in builds)
    assert {b.revision for b in builds if b.part_number == "EX-100"} == {"A", "B"}
    quotes = [QuoteStore.load(row["id"]) for row in QuoteStore.list_summaries()]
    assert len(quotes) == 9
    assert all(len(q.quantity_tiers) == len(q.line_items) == 3 and q.part_build_id for q in quotes)
    assert all(q.part_cost_snapshot > 0 and not q.part_build_path for q in quotes)
    orders = [PurchaseOrderStore.load(row["id"]) for row in PurchaseOrderStore.list_summaries()]
    assert len(orders) == 8 and sum(len(o.line_items) for o in orders) == 11
    line_ids = {
        line.entity_id for order in orders for line in order.line_items
        if order.order_type != "Blanket" and order.po_number != "EX-PO-004"
    }
    jobs = [JobStore.load(row["id"]) for row in JobStore.list_summaries()]
    travelers = [JobTravelerStore.load(row["id"]) for row in JobTravelerStore.list_summaries()]
    assert len(jobs) == len(travelers) == 18
    assert {job.purchase_order_line_item_id for job in jobs if not job.parent_job_id} == line_ids
    assert {t.job_id for t in travelers} == {j.entity_id for j in jobs}
    assert all(t.operation_steps for t in travelers)
    invoices = [InvoiceStore.load(row["id"]) for row in InvoiceStore.list_summaries()]
    assert len(invoices) == 3
    assert sum(bool(i.paid_date) for i in invoices) == 1
    assert sum(not i.paid_date for i in invoices) == 2
    assert any(not i.paid_date and date.fromisoformat(i.due_date) < TODAY for i in invoices)
    assert all(not i.payment_document and i.total > 0 for i in invoices)
    records = CertificateStore.list_records()
    assert len(records) == 1 and not records[0].file_path and not records[0].sha256
    plans = [MaterialPlanStore.load(row["id"]) for row in MaterialPlanStore.list_summaries()]
    assert len(plans) == 1 and len(plans[0].lines) == 5
    assert all(line.max_cut_in > 0 and line.bar_length_in > 0 for line in plans[0].lines)
    assert any(line.certificate_id == records[0].entity_id for line in plans[0].lines)
    schedule = ScheduleStore.load_rows(include_closed=True)
    assert len(schedule) == 11
    assert any(row.status == "NEW" and row.comment for row in schedule)
    projections = CrystalBallStore.load_parts()
    assert len(projections) == 9
    assert all(part.stock and part.stock_checked and part.quantity(TODAY.year - 1) > 0
               for part in projections)
    items = ToolingStore.items()
    assert len(items) == 1217
    assert {item.item_type for item in items.values()} == {"Holder", "Collet", "Drill", "End Mill", "Reamer"}
    demo_items = [item for item in items.values() if item.manufacturer_part.startswith("EX-T-")]
    assert len(demo_items) == 8
    assert all(item.series and item.suppliers and not item.product_link for item in demo_items)
    assert ToolingStore.stored_series()
    assemblies = ToolingStore.assemblies()
    assert len(assemblies) == 1 and len(assemblies[0].components) == 3
    assert all(c.item_id in items for c in assemblies[0].components)
    profiles = ChurnProfileStore.profiles()
    assert len(profiles) == 1 and all(line.item_id in items for line in profiles[0].lines)
    assert sum(line.usage_percent for line in profiles[0].lines) <= 100
    with database.open_connection() as connection:
        tools = metrology_db.list_tools(connection)
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    assert len(tools) == 4 and all(t.asset_tag and t.last_calibrated_on for t in tools)
    assert sum(t.next_calibration_due_on < TODAY for t in tools) == 1
    from inspection_tools.asset_tags import get_settings, list_type_codes
    from inspection_tools.reference_data import DEFAULT_CATEGORIES
    with database.open_connection() as connection:
        assert get_settings(connection).prefix == "EX"
        assert get_settings(connection).next_sequence == 5
        codes = {entry.category: entry.code for entry in list_type_codes(connection, DEFAULT_CATEGORIES)}
    assert all(tool.category in DEFAULT_CATEGORIES for tool in tools)
    assert {tool.asset_tag for tool in tools} == {
        "EX-CAL-0001", "EX-ODM-0002", "EX-PIN-0003", "EX-THD-0004",
    }
    assert all(tool.asset_tag.split("-")[1] == codes[tool.category] for tool in tools)
    purchases = ExpenseStore.all_purchases()
    assert len(purchases) == 10 and sum(len(p.lines) for p in purchases) == 14
    assert all(p.total > 0 and not p.receipt for p in purchases)
    assert len({line.category_id for p in purchases for line in p.lines}) >= 4
    scenarios = [ScenarioStore.load(row["id"]) for row in ScenarioStore.list_summaries()]
    assert len(scenarios) == 1 and scenarios[0].name == "Base Plan"
    assert len(scenarios[0].budgets) == 6
    assert all(b.monthly_equivalent > Decimal(0) for b in scenarios[0].budgets)
    assert sum(b.monthly_equivalent for b in scenarios[0].budgets) < scenarios[0].monthly_revenue
    assert len(scenarios[0].adjustments) == 1
    employees = EmployeeStore.list_employees()
    assert [e.employee_number for e in employees] == ["EX-E-001", "EX-E-002", "EX-E-003"]
    assert all(e.email.endswith("@example.com") and "555-0" in e.cell_phone for e in employees)
    sessions = SessionStore.list_sessions(employees[0].entity_id, TODAY - timedelta(days=10), TODAY)
    assert sessions and all(s.notes == "Fictional shift" for s in sessions)
    assert any(s.start.startswith(TODAY.isoformat()) for s in sessions)
    overnight = SessionStore.list_sessions(
        employees[1].entity_id, TODAY.replace(day=1) - timedelta(days=1), TODAY,
    )
    assert len(overnight) == 1 and "overnight" in overnight[0].notes
    actuals = load_data()
    assert len(actuals.revenues) == 3 and actuals.expenses
    assert not (example.parent / "documents").exists()


def test_example_quotes_show_follow_up_states(example):
    from quote_builder.followup import FollowUpStore

    rows = {row["quote_number"]: row for row in FollowUpStore.list_sent()}
    assert sorted(rows) == ["EX-Q-001", "EX-Q-002", "EX-Q-003", "EX-Q-005", "EX-Q-006"]
    assert rows["EX-Q-001"]["status"] == "Won" and rows["EX-Q-001"]["follow_up_date"] == ""
    late, soon = rows["EX-Q-002"], rows["EX-Q-003"]
    assert late["status"] == soon["status"] == "Open"
    assert late["follow_up_date"] < TODAY.isoformat() < soon["follow_up_date"]
    assert all(row["salesperson"] and row["parts"] for row in rows.values())
    assert rows["EX-Q-005"]["status"] == "Lost" and not rows["EX-Q-005"]["follow_up_date"]
    assert rows["EX-Q-006"]["status"] == "No response" and not rows["EX-Q-006"]["follow_up_date"]


def test_example_no_quote_line_has_a_reason_and_does_not_change_order_pricing(example, tmp_path):
    import fitz
    from quote_builder.report_generator import generate_report

    quotes = {row["quote_number"]: QuoteStore.load(row["id"]) for row in QuoteStore.list_summaries()}
    quote = quotes["EX-Q-004"]
    line = quote.line_items[0]
    assert line.quantity == 25 and line.is_no_quote
    assert line.no_quote_reason == "Minimum order quantity is 50 pieces."
    assert line.calculated_price_each > 0 and line.extended_price == 0
    assert all(not item.is_no_quote and item.price_each > 0 for item in quote.line_items[1:])
    with fitz.open(generate_report(quote, tmp_path / "quote.pdf", load_company_profile())) as pdf:
        pages = [page.get_text() for page in pdf]
    assert any("No Quote - see reason" in page for page in pages)
    assert any(line.no_quote_reason in page for page in pages)
    orders = [PurchaseOrderStore.load(row["id"]) for row in PurchaseOrderStore.list_summaries()]
    assert next(order for order in orders if order.po_number == "EX-PO-004").line_items[0].unit_price is None


def test_example_bank_account_shows_every_entry_state(example):
    from finance.reconciliation import ReconciliationStore
    from finance.reconciliation_board_model import load_board

    account = next(a for a in ReconciliationStore.accounts() if a["name"] == "Example Checking")
    current, prior = ReconciliationStore.periods(account["id"])
    report = ReconciliationStore.report(current["id"])
    assert report["difference"] == 0 and not report["changed"]
    states = {entry["status"] for entry in report["entries"]}
    assert states >= {"Matched", "Partial match", "Unresolved", "Changed source", "Refund Pending Allocation",
                      "Transfer", "Owner Draw", "Other Income", "Account Verification"}
    assert any(len(entry["allocations"]) == 2 for entry in report["entries"])
    old = ReconciliationStore.report(prior["id"])
    assert old["difference"] == 0 and prior["reviewed_hash"] and not old["changed"]
    assert {entry["status"] for entry in old["entries"]} == {"Owner Contribution", "Loan Principal"}
    assert current["opening"] == prior["closing"]
    board = load_board(current["id"])
    assert {card["state"] for card in board["expenses"] + board["invoices"]} >= {"open", "partial", "matched", "changed"}
    assert {item["source"] for item in board["suggestions"]} == {"Expense", "Invoice"}
    assert any(entry["outside_expense_links"] for entry in board["report"]["entries"])
    assert any("pending activity" in warning for warning in report["warnings"])
    assert [item["description"] for item in ReconciliationStore.open_items()
            if item["status"] == "Outside statement periods"] == ["DEPOSIT"]


def test_example_parts_show_costing_options_and_frozen_quote_links(example):
    rates = OperationRates()
    builds = [PartBuildStore.load(row["id"]) for row in PartBuildStore.list_summaries()]
    by_number = {(b.part_number, b.revision): b for b in builds}
    obsolete = by_number["EX-100", "A"]
    assert obsolete.is_obsolete and obsolete.status_changed_at and obsolete.status_reason
    assert not by_number["EX-100", "B"].is_obsolete
    assert all(b.description and b.customer and b.part_cost(rates) > 0 for b in builds)
    expenses = [line for b in builds for line in b.expense_lines]
    assert {e.stock_kind for e in expenses} >= {"bar", "plate"}
    assert any(e.package_quantity == 100 and e.assembly_quantity == 4 for e in expenses)
    for build in builds:
        linked = {e.linked_operation_id for e in build.expense_lines}
        assert all(op.entity_id in linked for op in build.operation_lines
                   if op.op_type and not op.is_value_add(rates))
    plate = by_number["EX-400", "A"]
    plate_stock = next(e for e in plate.expense_lines if e.stock_kind == "plate")
    assert (plate_stock.part_dimension_x, plate_stock.part_dimension_y) == (4, 6)
    assert (plate_stock.plate_dimension_x, plate_stock.plate_dimension_y) == (24, 36)
    assert plate_stock.raw_cost() == 12
    robot = by_number["EX-200", "A"]
    assert [op.op_type for op in robot.operation_lines].count("Turn") == 2
    assert any(op.work_center == "Lathe" for op in robot.operation_lines)
    assert robot.tooling_churn and robot.tooling_churn_cost() > 0
    wear = ChurnProfileStore.profiles()[0]
    assert robot.tooling_churn[0].to_dict() == wear.to_dict()
    quotes = [QuoteStore.load(row["id"]) for row in QuoteStore.list_summaries()]
    for quote in quotes:
        employee = EmployeeStore.load(quote.salesperson_id)
        assert employee.job_title == "Sales Engineer" and employee.work_email.endswith("@example.com")
        assert employee.work_email != employee.email
        assert employee.work_cell_phone and employee.work_phone and quote.lead_time_weeks > 0
        build = next(b for b in builds if b.entity_id == quote.part_build_id)
        assert quote.part_cost_snapshot == pytest.approx(build.part_cost(rates))
        assert quote.value_add_cost_snapshot == pytest.approx(build.value_add_cost(rates))
    service_quote = next(q for q in quotes if q.part_number == "EX-300")
    assert len(service_quote.service_operations) == 1
    service = service_quote.service_operations[0]
    assert (service.min_charge, service.min_cost) == (150, 1.5)
    overridden = service_quote.line_items[1]
    assert overridden.price_overridden
    assert overridden.price_each == overridden.calculated_price_each + 2
    travelers = [JobTravelerStore.load(r["id"]) for r in JobTravelerStore.list_summaries()]
    assert all(s.step_kind != "charge" for t in travelers for s in t.operation_steps)
    assert any(op.step_kind == "charge" for b in builds for op in b.operation_lines)
    assert any(s.step_kind == "note" for t in travelers for s in t.operation_steps)


def test_example_board_capacity_blankets_and_forecast_are_consistent(example):
    orders = [PurchaseOrderStore.load(row["id"]) for row in PurchaseOrderStore.list_summaries()]
    blanket = next(o for o in orders if o.order_type == "Blanket")
    releases = [o for o in orders if o.order_type == "Release"]
    assert sorted(o.release_number for o in releases) == [1, 2]
    assert all(o.blanket_order_id == blanket.entity_id for o in releases)
    assert sum(line.quantity for o in releases for line in o.line_items) == 100
    rows = ScheduleStore.load_rows(include_closed=True)
    remaining = next(row for row in rows if row.order_type == "Blanket")
    assert remaining.quantity - remaining.released_quantity - remaining.quantity_invoiced == 200
    assert remaining.terms == "NET45"
    assert remaining.due_date == (TODAY + timedelta(days=64)).isoformat()
    unpriced = next(row for row in rows if row.part_number == "EX-400")
    assert unpriced.unit_price is None and not unpriced.closed
    assert sum(row.closed for row in rows) == 1
    assert {row.billing_status for row in rows} >= {"PAID", "PARTIAL", "INVOICED", "NOT INVOICED"}
    stages, cards = BoardStore.load(ScheduleStore.load_rows())
    assert len(cards) == 18
    assert {c.location for c in cards} >= {"New", "Material", "Saw", "Lathe", "Complete", "Delivered"}
    reviewed = [c for c in cards if c.reviewed]
    assert len(reviewed) == 17 and all(not c.warning for c in reviewed)
    delivered = next(c for c in cards if c.location == "Delivered")
    assert all(s.completed for s in delivered.steps)
    assert sum(i.quantity for i in delivered.row.invoices) == delivered.row.quantity
    robot = next(c for c in cards if c.row.part_number == "EX-200")
    assert [s.station for s in robot.steps].count("Lathe") == 2
    assert any(BoardStore.history(c) for c in reviewed)
    machines = CapacityStore.load()
    assert len(machines) == 6
    assert any(m.hours_per_day == 0 for m in machines)
    assert {m.station for m in machines} == {"Saw", "Lathe", "Mill", "Inspection"}
    loads = station_loads(cards, stages)
    assert any(load.here_minutes > 0 for load in loads.values())
    assert any(load.upcoming_minutes > 0 for load in loads.values())
    assert not any(load.upcoming_unknown for load in loads.values())
    provisional = next(c for c in cards if not c.reviewed)
    assert provisional.can_advance and not provisional.warning
    assert capacity_indicator(machines, "Lathe", loads["Lathe"]).fraction > 0
    data = load_data()
    revenue = next(o for o in data.orders if o.purchase_order_id == blanket.entity_id)
    assert revenue.blanket_remaining == 200
    assert revenue.planned == Decimal(str(blanket.line_items[0].unit_price)) * 200
    assert (date.fromisoformat(revenue.due_date) + timedelta(days=45)).year == TODAY.year + 1


def test_example_people_materials_tooling_and_budget_options(example):
    employees = EmployeeStore.list_employees(include_inactive=True)
    assert len(employees) == 4
    assert {e.pay_basis for e in employees} == {"Hourly", "Annual salary"}
    former = next(e for e in employees if not e.active)
    assert former.end_date and former.employee_number == "EX-E-004"
    assert all(e.emergency_contact_phone and e.mailing_address and e.department for e in employees)
    contacts = [CustomerStore.load(row["id"]) for row in CustomerStore.list_summaries(customers_only=True)]
    assert {c.default_terms for c in contacts} == {"NET30", "NET45", "NET60"}
    assert all({p.role for p in c.contacts} >= {"Purchasing", "Engineering"} for c in contacts)
    plan = MaterialPlanStore.load(MaterialPlanStore.list_summaries()[0]["id"])
    assert plan.bar_overrides == {"6061 aluminum round": 144}
    assert all(line.source_order_id and line.source_line_id and line.part_build_id for line in plan.lines)
    assert all(not line.problems() for line in plan.lines)
    items = ToolingStore.items()
    assert any(len(item.suppliers) == 2 and item.suppliers[1].pack_qty == 10
               for item in items.values())
    assert all(item.flute_length_in and item.overall_length_in and item.grade
               for item in items.values() if item.manufacturer_part.startswith("EX-T-")
               and item.item_type in ("Drill", "End Mill"))
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    assert {b.basis for b in scenario.budgets} == {"Monthly", "Annual", "Hourly"}
    assert all(part.quantity(TODAY.year - 3) > 0 for part in CrystalBallStore.load_parts())


def test_reference_tooling_snapshot_is_complete_and_copied_without_live_identifiers(example):
    catalog = json.loads(example_data.TOOLING_CATALOG_PATH.read_text(encoding="utf-8"))
    assert Counter(item["item_type"] for item in catalog["items"]) == {
        "Collet": 159, "Drill": 422, "Reamer": 628,
    }
    assert sum(len(item["suppliers"]) for item in catalog["items"]) == 1241
    assert all("entity_id" not in item and "id" not in item for item in catalog["items"])
    assert all("entity_id" not in s and "id" not in s
               for item in catalog["items"] for s in item["suppliers"])
    items = [asdict(item) for item in ToolingStore.items().values()
             if not item.manufacturer_part.startswith("EX-T-")]
    for item in items:
        item.pop("entity_id")
        for supplier in item["suppliers"]:
            supplier.pop("entity_id")
    normalized = lambda rows: sorted(json.dumps(row, sort_keys=True) for row in rows)
    assert normalized(items) == normalized(catalog["items"])


@pytest.mark.parametrize("today", [date(2026, 12, 31), date(2027, 1, 1)])
def test_example_builds_at_year_boundaries_without_external_files(tmp_path, monkeypatch, today):
    previous = tmp_path / "not-opened.sqlite3"
    monkeypatch.setattr(database, "_database_path", previous)
    target = build_example_database(tmp_path / "boundary.sqlite3", today=today)
    assert database._database_path == previous
    monkeypatch.setattr(database, "_database_path", target)
    employees = EmployeeStore.list_employees()
    inspector = next(e for e in employees if e.employee_number == "EX-E-002")
    last_month_end = today.replace(day=1) - timedelta(days=1)
    session = SessionStore.list_sessions(inspector.entity_id, last_month_end, today)[0]
    assert session.start[:10] == last_month_end.isoformat()
    assert session.end[:10] == (last_month_end + timedelta(days=1)).isoformat()
    rows = ScheduleStore.load_rows(include_components=True)
    assert not any(row.is_late(today) for row in rows)
    assert all(date.fromisoformat(row.due_date) >= today for row in rows if not row.is_finished)
    with database.open_connection() as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert list(tmp_path.iterdir()) == [target]


def test_example_nested_assemblies_show_pricing_readiness_and_internal_jobs(example):
    orders = [PurchaseOrderStore.load(row["id"]) for row in PurchaseOrderStore.list_summaries()]
    order = next(o for o in orders if o.po_number == "EX-PO-005")
    quotes = [QuoteStore.load(row["id"]) for row in QuoteStore.list_summaries()]
    assembly_quotes = [q for q in quotes if q.part_number in {"EX-500", "EX-501", "EX-502"}]
    assert {q.assembly_pricing_policy for q in assembly_quotes} == {
        "component_quantities", "assembly_quantity", "commodity",
    }
    assert all(line.assembly_pricing_snapshot["policy"] == quote.assembly_pricing_policy
               for quote in assembly_quotes for line in quote.line_items)
    assert len({quote.line_items[0].price_each for quote in assembly_quotes}) == 3
    rows = [r for r in ScheduleStore.load_rows(include_components=True) if r.purchase_order_id == order.entity_id]
    assert len(rows) == 12
    roots = [r for r in rows if not r.is_component_job]
    assert len(roots) == 3 and all(r.quantity == 25 and r.component_count == 5 for r in roots)
    assert {r.components_ready for r in roots} == {2, 4, 5}
    components = [r for r in rows if r.is_component_job]
    assert all(r.billing_status == "INTERNAL" and r.unit_price is None for r in components)
    spacers = [r for r in components if r.part_number == "EX-100"]
    assert len(spacers) == 6 and all(r.quantity == 50 for r in spacers)
    assert len({r.parent_job_id for r in spacers}) == 6
    assert not any(r.traveler_out_of_sync or r.is_late(TODAY) for r in rows)
    jobs = [JobStore.load(r.job_id) for r in components]
    assert sum(job.due_date_override for job in jobs) == 1
    for row in rows:
        job = JobStore.load(row.job_id)
        [traveler] = JobTravelerStore.list_for_job(job.entity_id)
        assert traveler.due_date == job.due_date == row.due_date
        assert not any(step.op_type == "Sub Component" for step in traveler.operation_steps)
    assert len([r for r in load_data().orders if r.purchase_order_id == order.entity_id]) == 3


def test_example_finance_includes_interim_activity_owner_funds_and_supplier_credit(example):
    from expense_tracker.expense_model import OWNER_FUNDS
    from finance.reconciliation import ReconciliationStore, is_interim

    account = next(a for a in ReconciliationStore.accounts() if a["name"] == "Example CSV-only Checking")
    [period] = ReconciliationStore.periods(account["id"])
    report = ReconciliationStore.report(period["id"])
    assert is_interim(period) and report["difference"] is None
    assert period["opening"] == period["closing"] == ""
    assert len(report["entries"]) == 1 and report["entries"][0]["balance_kind"] == "unverified"
    purchases = {p.reference: p for p in ExpenseStore.all_purchases()}
    assert purchases["EX-BILL-008"].paid_from == OWNER_FUNDS
    credit = purchases["EX-CREDIT-001"]
    assert credit.kind == "Supplier Credit" and credit.signed_total == -50
    assert credit.credit_allocations[0].purchase_id == purchases["EX-BILL-009"].entity_id
    assert ExpenseStore.credit_status(credit.entity_id)["remaining"] == 20


@pytest.mark.parametrize("when", [TODAY + timedelta(days=1), date(2027, 1, 1), date(2028, 2, 29), TODAY - timedelta(days=5)])
def test_example_timeline_refresh_preserves_progress_matches_and_edits(example, when):
    from finance.reconciliation import ReconciliationStore
    from master_front_end.example_dates import refresh_example_dates

    days = when - TODAY
    before_rows = ScheduleStore.load_rows(include_closed=True, include_components=True)
    chosen = next(r for r in before_rows if not r.closed and not r.is_component_job)
    ScheduleStore.set_comment(chosen.line_id, "My practice note")
    cards = BoardStore.load(before_rows)[1]
    progress = {c.row.line_id: (c.location, c.steps, BoardStore.history(c)) for c in cards}
    periods = [p for a in ReconciliationStore.accounts() for p in ReconciliationStore.periods(a["id"])]
    states = {p["id"]: [(e["id"], e["status"], e["amount"]) for e in ReconciliationStore.report(p["id"])["entries"]]
              for p in periods}
    with database.open_connection() as connection:
        shifts = [tuple(r) for r in connection.execute("SELECT id,start,end FROM work_sessions ORDER BY id")]
        paid = connection.execute("SELECT id,date,paid_date FROM invoices WHERE paid_date!=''").fetchone()
        price = connection.execute(
            "SELECT id,price_date FROM tooling_item_suppliers WHERE item_id IN "
            "(SELECT id FROM tooling_items WHERE manufacturer_part NOT LIKE 'EX-T-%') LIMIT 1"
        ).fetchone()
    assert refresh_example_dates(example, today=when)
    rows = ScheduleStore.load_rows(include_closed=True, include_components=True)
    assert {r.line_id for r in rows} == {r.line_id for r in before_rows}
    assert next(r for r in rows if r.line_id == chosen.line_id).comment == "My practice note"
    original = {r.line_id: r for r in before_rows}
    for row in rows:
        assert date.fromisoformat(row.due_date) == date.fromisoformat(original[row.line_id].due_date) + days
        prior = original[row.line_id]
        assert (row.quantity, row.unit_price, row.billing_status, row.readiness) == (
            prior.quantity, prior.unit_price, prior.billing_status, prior.readiness,
        )
        assert not row.traveler_out_of_sync and not row.is_late(when)
    after_cards = BoardStore.load(rows)[1]
    assert all(not c.warning for c in after_cards)
    assert {c.row.line_id: (c.location, c.steps, BoardStore.history(c)) for c in after_cards} == progress
    for period in periods:
        report = ReconciliationStore.report(period["id"])
        assert [(e["id"], e["status"], e["amount"]) for e in report["entries"]] == states[period["id"]]
        assert not report["changed"]
        assert report["difference"] == (None if period["opening"] == "" else 0)
    with database.open_connection() as connection:
        for identity, start, end in shifts:
            row = connection.execute("SELECT start,end FROM work_sessions WHERE id=?", (identity,)).fetchone()
            assert row["start"] == (date.fromisoformat(start[:10]) + days).isoformat() + start[10:]
            assert row["end"] == (date.fromisoformat(end[:10]) + days).isoformat() + end[10:]
        updated = connection.execute("SELECT date,paid_date FROM invoices WHERE id=?", (paid["id"],)).fetchone()
        assert updated["date"] == (date.fromisoformat(paid["date"]) + days).isoformat()
        assert updated["paid_date"] == (date.fromisoformat(paid["paid_date"]) + days).isoformat()
        assert connection.execute(
            "SELECT price_date FROM tooling_item_suppliers WHERE id=?", (price["id"],),
        ).fetchone()[0] == price["price_date"]
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    assert (scenario.year, scenario.start_month, scenario.adjustments[0].month) == (when.year, when.month, when.month)
    assert all(part.quantity(when.year - 1) > 0 for part in CrystalBallStore.load_parts())
    before = example.read_bytes()
    assert not refresh_example_dates(example, today=when)
    assert example.read_bytes() == before
    assert refresh_example_dates(example, today=when + timedelta(days=1))
    assert not any(row.is_late(when + timedelta(days=1)) for row in ScheduleStore.load_rows(include_components=True))


def test_example_refresh_does_not_hide_preexisting_stale_routes_or_reviews(example):
    from finance.reconciliation import ReconciliationStore
    from master_front_end.example_dates import refresh_example_dates

    card = next(c for c in BoardStore.load(ScheduleStore.load_rows())[1] if c.reviewed)
    account = next(a for a in ReconciliationStore.accounts() if a["name"] == "Example Checking")
    prior = ReconciliationStore.periods(account["id"])[-1]
    with database.open_connection() as connection:
        connection.execute("UPDATE job_travelers SET due_date='2026-10-01' WHERE job_id IN "
                           "(SELECT id FROM jobs WHERE purchase_order_line_item_id=?)", (card.row.line_id,))
        connection.execute("UPDATE finance_bank_periods SET notes='Edited after review' WHERE id=?", (prior["id"],))
    assert ReconciliationStore.report(prior["id"])["changed"]
    assert refresh_example_dates(example, today=TODAY + timedelta(days=10))
    assert ReconciliationStore.report(prior["id"])["changed"]
    refreshed = next(c for c in BoardStore.load(ScheduleStore.load_rows())[1] if c.row.line_id == card.row.line_id)
    assert refreshed.warning and refreshed.source == card.source


def test_example_refresh_rolls_back_all_dates_on_failure(example, monkeypatch):
    from master_front_end import example_dates

    before = example.read_bytes()
    def broken(*args):
        raise ValueError("Invalid example import dates")
    monkeypatch.setattr(example_dates, "_shift_import_dates", broken)
    with pytest.raises(database.DatabaseError, match="no dates were changed"):
        example_dates.refresh_example_dates(example, today=TODAY + timedelta(days=3))
    assert example.read_bytes() == before


def test_startup_refreshes_marked_example_but_never_an_unmarked_database(example, tmp_path, monkeypatch):
    from master_front_end import __main__ as startup, example_dates

    class LaterDate(date):
        @classmethod
        def today(cls):
            return TODAY + timedelta(days=120)
    monkeypatch.setattr(example_dates, "date", LaterDate)
    monkeypatch.setattr("master_front_end.workspace_startup.refresh_cpi", lambda *a, **k: None)
    startup._prepare_database(example)
    assert not any(r.is_late(LaterDate.today()) for r in ScheduleStore.load_rows(include_components=True))
    with database.open_connection(example) as connection:
        assert connection.execute(
            "SELECT value FROM suite_metadata WHERE key=?", (example_dates.EXAMPLE_ANCHOR,),
        ).fetchone()[0] == LaterDate.today().isoformat()

    unmarked = database.create_database_file(tmp_path / "Example.sqlite3")
    before = unmarked.read_bytes()
    assert not example_dates.refresh_example_dates(unmarked, today=LaterDate.today())
    assert unmarked.read_bytes() == before
    with database.open_connection(example) as connection:
        connection.execute("DELETE FROM suite_metadata WHERE key=?", (example_dates.EXAMPLE_MARKER,))
    before = example.read_bytes()
    assert not example_dates.refresh_example_dates(example, today=TODAY + timedelta(days=240))
    assert example.read_bytes() == before


def test_missing_reference_catalog_fails_without_leaving_partial_database(tmp_path, monkeypatch):
    previous = tmp_path / "not-opened.sqlite3"
    monkeypatch.setattr(database, "_database_path", previous)
    monkeypatch.setattr(example_data, "TOOLING_CATALOG_PATH", tmp_path / "missing.json")
    target = tmp_path / "failed.sqlite3"
    with pytest.raises(FileNotFoundError):
        build_example_database(target, today=TODAY)
    assert database._database_path == previous
    assert not target.exists()
    assert not previous.exists()


def test_example_inspection_plan_and_po_inspection(example, tmp_path, monkeypatch):
    from qms_common.document_store import DocumentRootRegistry, current_document_root
    from inspection_front_end.gui import plan_setup
    from inspection_front_end.modules.excel_storage import load_plan_workbook, load_workbook_data

    registry = DocumentRootRegistry(tmp_path / "roots.json")
    job = example_data.build_example_inspection(tmp_path / "documents", TODAY, registry=registry)
    root = current_document_root(registry=registry)
    assert root == (tmp_path / "documents").resolve() and job.is_relative_to(root)
    assert not (tmp_path / "appdata").exists()
    revision = job.parent
    assert (revision / "DRAWINGS" / "EX-200 rev A drawing.pdf").is_file()
    ballooned = revision / "EX-200 REV A BALLOONED.pdf"
    assert ballooned.read_bytes() != (revision / "DRAWINGS" / "EX-200 rev A drawing.pdf").read_bytes()

    plan = load_plan_workbook(revision / "inspection_plan_A.xlsx")
    assert (plan.part_number, plan.revision, plan.customer) == ("EX-200", "A", "Northwind Robotics")
    assert Path(plan.inspection_pdf) == ballooned
    kinds = [c.measurement_type for c in plan.characteristics]
    assert kinds.count("direct") == 4 and "indirect" in kinds and "gonogo" in kinds
    assert {c.units for c in plan.characteristics} == {"in", "mm", ""}
    assert all(c.inspection_method and c.asset_tag and c.pdf_width for c in plan.characteristics)
    from inspection_front_end.modules.asset_traceability import asset_evidence
    for characteristic in plan.characteristics:
        evidence = asset_evidence(characteristic.asset_tag, TODAY.isoformat(), characteristic.inspection_method)
        assert evidence.name

    inspection = load_workbook_data(job)
    assert [c.image for c in inspection.plan.characteristics] == [c.image for c in plan.characteristics]
    for characteristic in plan.characteristics:
        if characteristic.balloon in (1, 3, 6):
            image = Path(characteristic.image)
            assert image.is_file() and image.is_relative_to(root / "800 TEMPLATES" / "INSPECTION IMAGES")
        else:
            assert characteristic.image == ""
    assert inspection.batch.po_number == "EX-PO-002" and inspection.batch.expected_quantity == 50
    assert [p.status for p in inspection.parts] == ["PASS", "PASS", "PASS", "FAIL", "PASS"]
    results = [m.result for m in inspection.measurements]
    assert len(results) == 30 and results.count("FAIL") == 1 and results.count("SKIP") == 4
    measured = [m for m in inspection.measurements if m.result != "SKIP"]
    assert all(m.gauge_equipment and m.equipment_name for m in measured)
    assert all(m.calculation == "ABS(A - B)" and m.input_a is not None
               for m in measured if m.measurement_type == "indirect")

    # The app's own Select Part finds the plan through the default registry (isolated here).
    monkeypatch.setattr("qms_common.document_store.get_config_dir", lambda: tmp_path)
    registry.settings_path.replace(tmp_path / "document_roots.json")
    monkeypatch.setattr(plan_setup.messagebox, "showinfo", lambda *args, **kwargs: None)
    certificate = next(c for c in CertificateStore.list_records() if c.cert_number == "EX-CERT-001")
    assert CertificateStore.pdf(certificate).parent.parent.name == "200 MATERIAL CERTS"
    window = tk.Tk()
    window.withdraw()
    try:
        frame = plan_setup.PlanSetupFrame(window)
        assert frame.select_part_build(PartBuildStore.find_id("Northwind Robotics", "EX-200", "A"))
        rows = [frame.tree.set(item, "units") for item in frame.tree.get_children()]
        assert rows == ["in", "in", "in", "in", "", "mm"]
        assert frame.pdf_var.get()
    finally:
        window.destroy()


def test_existing_database_is_not_overwritten(example):
    before = example.read_bytes()
    previous = database._database_path
    with pytest.raises(FileExistsError):
        build_example_database(example, TODAY)
    assert example.read_bytes() == before
    assert database._database_path == previous


def test_failure_restores_selection_and_removes_partial_database(tmp_path, monkeypatch):
    previous = tmp_path / "untouched.sqlite3"
    monkeypatch.setattr(database, "_database_path", previous)

    def fail():
        raise ValueError("injected failure")

    monkeypatch.setattr(example_data, "_company", fail)
    target = tmp_path / "failed.sqlite3"
    with pytest.raises(ValueError, match="injected failure"):
        build_example_database(target, TODAY)
    assert database._database_path == previous
    assert not target.exists() and not previous.exists()


def test_default_date_and_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    target = tmp_path / "cli.sqlite3"
    result = subprocess.run([sys.executable, "-m", "master_front_end.example_data", str(target)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert str(target.resolve()) in result.stdout
    monkeypatch.setattr(database, "_database_path", target)
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    assert (scenario.year, scenario.start_month) == (date.today().year, date.today().month)
    assert not (tmp_path / "settings").exists()


def test_every_module_opens_against_example_database(example, tmp_path, monkeypatch):
    config = tmp_path / "isolated-gui-settings"
    for target in (
        "inspection_tools.database_registry.get_config_dir",
        "inspection_tools.app.get_config_dir",
    ):
        monkeypatch.setattr(target, lambda: config)
    monkeypatch.setattr("inspection_tools.reference_data.get_app_root", lambda: config.parent)
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    errors = []
    monkeypatch.setattr(messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    monkeypatch.setattr(messagebox, "showwarning", lambda *args, **kwargs: errors.append(args))
    previous = database._database_path
    metrology_previous = metrology_db._database_path
    root = tk.Tk()
    root.withdraw()
    root.report_callback_exception = lambda kind, error, tb: errors.append(error)
    try:
        database.configure_database(example)
        shell = MasterShell(root)
        root.update()
        for module in MODULES:
            shell.open_module(module.module_id)
            root.update()
            assert module.module_id in shell._containers
        assert not errors
    finally:
        root.destroy()
        database.configure_database(previous)
        metrology_db._database_path = metrology_previous
