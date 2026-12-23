"""Server office screens (batch C): Crystal Ball, Material Planner, Expense Tracker, Finance, Tooling
Library and Sales for Office and Admin, with Finance closings recorded under the signed-in person."""

import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts
from erp_api.client import (
    ApiError, RemoteCrystalBallStore, RemoteExpenseStore, RemoteFinanceStore, RemoteMaterialPlannerStore,
    RemoteReconciliationStore, RemoteToolingStore,
)
from finance.period_close import period_lock_token
from finance.reconciliation import BankRow, ImportPreview
from material_planner.model import MaterialPlan, PlanLine
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from qms_common.document_store import resolve_link, setup_document_root
from tooling_library.model import ToolItem

from erp_api_testkit import NEW_PASSWORD, raw_request, role_client, shop_and_office


OFFICE_SCREENS = {"crystal_ball", "material_planner", "expense_tracker", "finance", "tooling_library", "sales"}
UPLOAD_ONLY = "bank file upload"


def _status(call) -> int:
    with pytest.raises(ApiError) as error:
        call()
    return error.value.status


def _new_entries(owner, before):
    return [entry for entry in owner.auth_audit_history() if entry not in before]


def test_office_screens_save_through_the_server_and_stay_closed_to_shop_floor(auth_api_url, tmp_path):
    url = auth_api_url
    owner, shop, office = shop_and_office(url)
    root = setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="Sampleton", customer_code="SMP"), as_new=True)
    build = PartBuild(
        customer="Sampleton", part_number="SRV-1", revision="A",
        operation_lines=[OperationLine(description="Setup fee", line_charge=10)],
    )
    PartBuildStore.save(build)

    assert OFFICE_SCREENS <= set(office.current_user()["modules"])
    assert not OFFICE_SCREENS & set(shop.current_user()["modules"])
    for method, path in (
        ("GET", "/v1/crystal-ball/parts"), ("GET", "/v1/settings/cpi"), ("GET", "/v1/material-plans"),
        ("GET", "/v1/expenses/purchases"), ("GET", "/v1/finance/data"), ("GET", "/v1/tooling/assemblies"),
        ("GET", "/v1/customers"),
    ):
        assert raw_request(url, method, path, token=shop._token)[0] == 403, path

    before = owner.auth_audit_history()
    RemoteToolingStore(office).save_item(ToolItem(description="Server end mill"))
    RemoteMaterialPlannerStore(office).save(MaterialPlan(name="Server plan", lines=[
        PlanLine(part_number="SRV-1", revision="A", customer="Sampleton", material="316L"),
    ]))
    RemoteExpenseStore(office).save_reference("suppliers", "Server Supplier")
    crystal_ball = RemoteCrystalBallStore(office)
    crystal_ball.save_part_info("Sampleton", "SRV-1", "A", "Anodize", "Server notes")
    assert next(part for part in crystal_ball.load_parts() if part.part_number == "SRV-1").notes == "Server notes"
    folder = crystal_ball.prepare_pricing_folder(build.entity_id)
    assert folder.is_dir() and folder.is_relative_to(root)

    finance = RemoteFinanceStore(office)
    account = finance.add_opening_balance_account("Server opening account", "Asset")
    preview = finance.preview_opening_balances({account: 5000})
    finance.confirm_opening_balances(preview.balances, "Typed Name", preview.signature)
    # The typed name is the person who checked the opening figures, not necessarily who entered them.
    assert finance.confirmed_opening_balances()[0]["confirmed_by"] == "Typed Name"

    saved = {(entry.action, entry.actor_name) for entry in _new_entries(owner, before)}
    assert {
        ("PUT /v1/tooling/items/{entity_id}", "office"),
        ("PUT /v1/material-plans/{entity_id}", "office"),
        ("PUT /v1/expenses/references/{kind}", "office"),
        ("PUT /v1/crystal-ball/part-info", "office"),
        ("POST /v1/finance/ledger/opening-accounts", "office"),
        ("POST /v1/finance/ledger/opening-balances", "office"),
    } <= saved

    # Inflation figures are read on a server; updating them stays a desktop job.
    assert raw_request(url, "GET", "/v1/settings/cpi", token=office._token)[0] == 200
    assert raw_request(url, "PUT", "/v1/settings/cpi", token=office._token, body={})[0] == 405
    assert raw_request(url, "POST", "/v1/settings/cpi/check", token=office._token, body={})[0] == 404


@pytest.mark.skipif(date.today() <= date(2026, 1, 31), reason="Requires a completed January 2026")
def test_finance_on_the_server_takes_bank_uploads_and_records_who_closed_and_reopened(auth_api_url, tmp_path):
    url = auth_api_url
    owner, _shop, office = shop_and_office(url)
    boss, _ = role_client(url, owner, "boss", accounts.AccessRole.ADMIN)
    EmployeeStore.save(Employee(name="Olive Office", employee_number="E20"))
    accounts.set_account_employee("office", "E20")
    office.login("office", NEW_PASSWORD)
    root = setup_document_root(tmp_path / "Documents")
    bank, finance = RemoteReconciliationStore(office), RemoteFinanceStore(office)
    account = bank.add_account("Server checking", "Checking")
    period = bank.save_period(account, "2026-01-01", "2026-01-31", "100", "101")
    content = b"Transaction Date,Transaction Description,Amount,Balance\r\n2026-01-20,Verification,1.00,101.00\r\n"
    csv_path = tmp_path / "statement.csv"
    csv_path.write_bytes(content)
    preview = ImportPreview(
        hashlib.sha256(content).hexdigest(),
        (BankRow("2026-01-20", "Verification", Decimal("1"), Decimal("101"), "b" * 64),), (), (),
    )
    before = owner.auth_audit_history()

    # Recording a link to a file the PC copied itself is refused; the server keeps its own copy.
    with pytest.raises(ValueError, match=UPLOAD_ONLY):
        bank.import_csv(account, preview, csv_path.name, period_id=period)
    status, answer, _ = raw_request(url, "POST", "/v1/finance/reconciliation/action", token=office._token, body={
        "action": "attach_import_files", "args": ["unknown"], "kwargs": {},
    })
    assert status == 400 and UPLOAD_ONLY in str(answer)
    assert bank.report(period)["imports"] == []

    assert bank.import_with_files(account, preview, csv_path, period_id=period) == 1
    imports = bank.report(period)["imports"]
    assert Path(resolve_link(imports[0]["csv_link"], root)).read_bytes() == content

    entry = bank.report(period)["entries"][0]
    bank.classify(entry["id"], "Account Verification", "Verified", "", entry["token"])
    posting = finance.preview_cash_postings("2026-01-01", "2026-01-31")
    finance.post_cash_postings("2026-01-01", "2026-01-31", expected_signature=posting.signature())
    bank.review(period, bank.report(period)["hash"])
    ready = finance.period_close_readiness(2026, 1)
    assert ready["ready"], ready["blockers"]
    closed = finance.close_period(2026, 1, "Typed Name", expected_snapshot=ready["snapshot_hash"])

    expected = period_lock_token(closed["closed"])
    assert _status(lambda: finance.reopen_period("2026-01-01", "Typed Name", "Fix records", expected)) == 403
    reopened = RemoteFinanceStore(boss).reopen_period("2026-01-01", "Typed Admin", "Fix records", expected)
    assert [(event["action"], event["actor"]) for event in reopened["events"]] == [
        ("Closed", "Olive Office"), ("Reopened", "boss"),
    ]

    saved = {(entry.action, entry.actor_name) for entry in _new_entries(owner, before)}
    assert {
        ("POST /v1/finance/reconciliation/import", "office"),
        ("POST /v1/finance/ledger/periods/{year}/{month}/close", "office"),
        ("POST /v1/finance/ledger/periods/{starts}/reopen", "boss"),
    } <= saved
