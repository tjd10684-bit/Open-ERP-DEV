import sqlite3
from datetime import date
from decimal import Decimal
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from uuid import uuid4

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file
from po_builder.persistence import DueDateChange, OrderAction, PurchaseOrderStore, QuantityChange
from po_builder.po_model import PurchaseOrder
from invoicing.invoice_model import Invoice
from invoicing.persistence import (
    InvoiceStore, MissingInvoiceError, PaidInvoiceError, PaymentConflictError, StalePaymentError,
)
from master_schedule.persistence import ScheduleStore
from master_schedule.board_store import BoardStore
from master_schedule.capacity import Machine
from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, CustomerStore, StaleCustomerError
from crystal_ball.persistence import CrystalBallStore
from crystal_ball.pricing import load_analysis as load_crystal_ball_analysis
from expense_tracker.expense_model import CreditAllocation, ExpenseLine as PurchaseLine, Purchase
from expense_tracker.persistence import ExpenseStore
from finance.finance_model import Scenario
from finance.persistence import ScenarioStore, load_data as load_finance_data
from finance.period_close import period_lock_token
from finance.reconciliation import BankRow, ImportPreview
from finance.tax import TAX_CATEGORIES
from invoicing.pricing import find_pricing_basis
from ledger.persistence import JournalLine
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore, StaleRecordError
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem, QuantityTier

from erp_api.app import create_app
from erp_api.compatibility import CONTRACT, CONTRACT_HEADER
from erp_api.client import (
    ApiClient, ApiError, RemoteBoardStore, RemoteCertificateStore, RemoteCrystalBallStore, RemoteCustomerStore,
    RemoteFinanceStore, RemoteReconciliationStore,
    RemoteEmployeeRegistryStore,
    RemoteEmployeeStore, RemoteExpenseStore, RemoteMetrologyStore,
    RemoteInvoiceStore, RemoteJobCertificates, RemoteJobReviewStore, RemotePurchaseOrderDeletion, RemoteOperationRates,
    RemotePartBuildDeletion,
    RemotePartBuildStore, RemotePurchaseOrderStore, RemoteQuoteFollowUpStore, RemoteQuoteSettingsStore,
    RemoteQuoteStore, RemoteScheduleStore, RemoteSessionStore, RemoteMachineCapacityStore,
)
from erp_api.local import LocalApiServer
from employee_registry.persistence import Employee, EmployeeStore
from material_certificates.persistence import Certificate, CertificateStore, StaleCertificateError
from time_tracker.persistence import SessionStore, WorkSession


@pytest.fixture(scope="module")
def server():
    with LocalApiServer() as running:
        yield running


@pytest.fixture
def sample_invoice(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "open_erp.sqlite3"))
    po = PurchaseOrder(po_number="12357", customer="Sampleton")
    line = po.add_line_item("SMT520760", "A", 8, "2026-10-15")
    PurchaseOrderStore.save(po)
    invoice = Invoice(invoice_number="SMT260901", date="2026-09-01", purchase_order_id=po.entity_id, customer="Sampleton")
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=8, price_each=21.0)
    return InvoiceStore.save(invoice, as_new=True)


def test_client_reads_invoice_status_through_the_local_api(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)

    assert client.health()["status"] == "ok"
    (status,) = client.invoice_statuses(date(2026, 10, 15), number="smt260901", open_only=True)

    assert status.id == sample_invoice
    assert status.total == Decimal("168.00")
    assert (status.due_date, status.aging, status.days_overdue) == ("2026-10-01", "1-30 Days", 14)


def test_invoice_quantities_include_unbilled_lines_and_exclude_edited_invoice(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    line = client.invoice(sample_invoice).line_items[0].purchase_order_line_item_id
    keys = [f"unbilled-{i}" for i in range(900)] + [line, line]
    assert client.invoiced_quantities(keys) == {**dict.fromkeys(keys, 0), line: 8}
    assert client.invoiced_quantities(keys, sample_invoice) == dict.fromkeys(keys, 0)


def test_older_server_keeps_invoice_checks_and_explains_unavailable_batch(monkeypatch):
    client = ApiClient("http://localhost")
    calls = []
    amounts = iter([2, 5])

    def request(method, path, **kwargs):
        calls.append(path)
        if path == "/health":
            return {"status": "ok", "api_version": "1"}
        if path == "/v1/invoices/invoiced-quantities":
            raise ApiError("Method not allowed", status=405)
        assert path == "/v1/invoices/invoiced-quantity"
        assert kwargs["params"] == {"line_id": "line", "exclude_invoice_id": "editing"}
        return {"quantity": next(amounts)}

    monkeypatch.setattr(client, "_request", request)
    assert client.invoiced_quantities(["line", "line"], "editing") == {"line": 2}
    assert client.invoiced_quantities(["line"], "editing") == {"line": 5}
    assert calls.count("/v1/invoices/invoiced-quantities") == 1
    with pytest.raises(ApiError, match="Update the Open ERP server"):
        RemoteJobReviewStore(client).review_batch("po")
    with pytest.raises(ApiError, match="Update the Open ERP server"):
        RemoteFinanceStore(client).save_scenario(Scenario())


def test_quantity_lookup_does_not_fall_back_on_server_error(monkeypatch):
    client = ApiClient("http://localhost")
    request = Mock(side_effect=ApiError("Unavailable", status=503))
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(ApiError, match="Unavailable"):
        client.invoiced_quantities(["line"])
    assert request.call_count == 1


@pytest.mark.parametrize(("route", "field", "value"), [
    ("invoices", "price_each", "eleven"),
    ("invoices", "extended_price", "NaN"),
    ("purchase-orders", "unit_price", "1e999"),
])
def test_invalid_money_is_rejected_in_new_and_checked_saves(server, route, field, value, monkeypatch):
    client = ApiClient(server.base_url, server.token)
    store = InvoiceStore if route == "invoices" else PurchaseOrderStore
    save = Mock()
    monkeypatch.setattr(store, "save", save)
    invalid = {"entity_id": "id", "line_items": [{"entity_id": "line", field: value}]}
    valid = {"entity_id": "id", "line_items": [{"entity_id": "line"}]}
    key = "invoice" if route == "invoices" else "order"
    for suffix, body in [("", invalid), ("/id/checked", {key: valid, "baseline": invalid})]:
        with pytest.raises(ApiError) as raised:
            client._request("POST", f"/v1/{route}{suffix}", payload=body)
        assert raised.value.status == 422
        assert raised.value.detail[0]["loc"][-1] == field
    save.assert_not_called()


@pytest.mark.parametrize(("action", "traveler", "stamp"), [
    ("Create traveler", "existing", "a" * 64), ("Update traveler", None, "a" * 64),
    ("PDF only", None, "a" * 64), ("Create traveler", None, ""), ("Unknown", None, "a" * 64),
])
def test_batch_rejects_contradictory_decisions(monkeypatch, action, traveler, stamp):
    client = ApiClient("http://localhost")
    answer = {
        "order": {"entity_id": "po", "line_items": [{"entity_id": "line", "unit_price": None}]},
        "lines": [{"line_id": "line", "label": "P", "reason": "", "action": action,
                   "version": stamp, "traveler_id": traveler}],
    }
    monkeypatch.setattr(client, "_request", Mock(return_value=answer))
    with pytest.raises(ApiError, match="invalid Job Builder batch preview"):
        RemoteJobReviewStore(client).review_batch("po")


def test_bad_or_interrupted_response_is_an_api_error_without_retry(monkeypatch):
    client = ApiClient("http://localhost")
    for data in (b"not json", b"\xff", IncompleteRead(b"{", 1)):
        response = BytesIO(data if isinstance(data, bytes) else b"")
        response.status = 200
        if isinstance(data, IncompleteRead):
            response.read = Mock(side_effect=data)
        send = Mock(return_value=response)
        monkeypatch.setattr("erp_api.client.urlopen", send)
        with pytest.raises(ApiError) as raised:
            client._request("POST", "/save")
        assert raised.value.status == 200 and send.call_count == 1
    error = HTTPError(client.base_url, 409, "Conflict", {}, BytesIO())
    error.read = Mock(side_effect=IncompleteRead(b"{", 1))
    monkeypatch.setattr("erp_api.client.urlopen", Mock(side_effect=error))
    with pytest.raises(ApiError) as raised:
        client._request("POST", "/save")
    assert raised.value.status == 409


def test_calibration_and_bank_uploads_limit_before_sending(tmp_path, monkeypatch):
    monkeypatch.setattr("erp_api.client.MAX_UPLOAD_BYTES", 6)
    client = ApiClient("http://localhost")
    send = Mock(return_value={})
    monkeypatch.setattr(client, "_request", send)
    store = RemoteMetrologyStore(client)
    monkeypatch.setattr(store, "_event", lambda data: data)
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"123456")
    store.record_calibration_event(uuid4(), {}, path)
    store.attach_calibration_certificate(uuid4(), path)
    assert send.call_count == 2
    assert RemoteReconciliationStore._upload_data(path) == (path.name, "MTIzNDU2")
    with pytest.raises(ValueError, match="SHA256"):
        RemoteReconciliationStore._upload_data(path, "wrong")
    send.reset_mock()
    path.write_bytes(b"1234567")
    with pytest.raises(ValueError, match="50 MB"):
        store.record_calibration_event(uuid4(), {}, path)
    with pytest.raises(ValueError, match="50 MB"):
        store.attach_calibration_certificate(uuid4(), path)
    with pytest.raises(ValueError, match="50 MB"):
        RemoteReconciliationStore._upload_data(path)
    send.assert_not_called()


def test_client_schedule_rows_match_the_direct_store(server, sample_invoice):
    expected = ScheduleStore.load_rows(include_closed=True, include_components=True)

    actual = ApiClient(server.base_url, server.token).master_schedule_rows()

    assert actual == expected


def test_local_api_prepares_workspace_on_host_and_keeps_stable_identity(tmp_path, monkeypatch):
    import threading

    from erp_api.local import LocalApiServer
    from qms_common import database

    _prepare_database = pytest.importorskip(
        "master_front_end.__main__", reason="desktop workspace start-up is desktop-only",
    )._prepare_database
    path = create_database_file(tmp_path / "workspace.sqlite3")
    with database.open_connection(path) as connection:
        connection.execute("DELETE FROM suite_metadata WHERE key='workspace_id'")
    monkeypatch.setattr(database, "_database_path", path)
    desktop_thread = threading.get_ident()
    preparation_threads = []

    def prepare():
        preparation_threads.append(threading.get_ident())
        _prepare_database(path)

    with LocalApiServer(workspace_preparer=prepare) as running:
        client = ApiClient(running.base_url, running.token)
        client.prepare_workspace()
        identity = client.workspace()
        assert identity["backend"] == "sqlite"
        assert identity["workspace_id"] == client.workspace()["workspace_id"]
        assert preparation_threads and preparation_threads[0] != desktop_thread

    with database.open_connection(path) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='access_settings'"
        ).fetchone()
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='erp_user_accounts'"
        ).fetchone()
        assert connection.execute(
            "SELECT value FROM suite_metadata WHERE key='workspace_id'"
        ).fetchone()[0] == identity["workspace_id"]


def test_workspace_preparation_requires_host_setup(server):
    with pytest.raises(ApiError) as error:
        ApiClient(server.base_url, server.token).prepare_workspace()
    assert error.value.status == 503


def test_shared_settings_and_document_identity_use_host_database(server, sample_invoice, tmp_path, monkeypatch):
    from threading import get_ident

    from PIL import Image
    from qms_common import desktop_api, document_store, inflation, session
    from qms_common.company_profile import CompanyProfile, load_company_profile, save_company_profile
    from qms_common.todo_settings import TodoSettings, load_settings
    from quote_builder.margin import MarginLimits, load_margin_limits, save_margin_limits

    client = ApiClient(server.base_url, server.token)
    desktop = get_ident()
    original = suite_database.connect_existing

    def host_only(*args, **kwargs):
        assert get_ident() != desktop, "The desktop attempted to open the database"
        return original(*args, **kwargs)

    monkeypatch.setattr(suite_database, "connect_existing", host_only)
    monkeypatch.setenv("APPDATA", str(tmp_path / "preferences"))
    monkeypatch.setattr(inflation, "CPI_ANNUAL", inflation.CPI_ANNUAL.copy())
    monkeypatch.setattr(inflation, "_refresh_state", None)
    icon = BytesIO()
    Image.new("RGB", (256, 256), "blue").save(icon, format="PNG")
    profile = CompanyProfile(
        name="Example", logo=icon.getvalue(), application_icon=icon.getvalue(), packing_label_mode="Monochrome",
    )
    todo = TodoSettings(1, 2, 3, ())
    limits = MarginLimits(Decimal("0.18"), Decimal("0.42"))
    desktop_api.configure(client)
    try:
        save_company_profile(profile)
        assert load_company_profile() == profile
        client.save_todo_settings(todo)
        assert client.todo_settings() == todo
        session.set_timeout_minutes(27)
        with pytest.raises(ValueError, match="timeout"):
            client.save_timeout_minutes(session.MAX_TIMEOUT_MINUTES + 1)
        assert session.get_timeout_minutes() == 27
        save_margin_limits(limits)
        assert load_margin_limits() == limits
        assert client.claim_cpi_check(False, "Example")
        assert not client.claim_cpi_check(False, "Example")
        inflation.save_cpi_update({2020: 250.125})
        with pytest.raises(ValueError, match="positive"):
            client.save_cpi({2020: -1}, "Example")
        assert inflation.refresh_cpi(force=True) and inflation.CPI_ANNUAL[2020] == 250.125
        root = document_store.setup_document_root(tmp_path / "Docs")
        before = document_store.load_root_setting()
        assert document_store.current_document_root() == root
        renamed = root.rename(tmp_path / "Renamed")
        document_store.locate_root_manually(renamed)
        assert document_store.current_document_root() == renamed
        with pytest.raises(document_store.DocumentStoreError, match="changed"):
            client.change_document_root(before, before)
    finally:
        desktop_api.configure(None)
    monkeypatch.setattr(suite_database, "connect_existing", original)
    assert load_settings() == todo
    assert load_company_profile() == profile
    assert document_store.load_root_setting().name == "Renamed"


def test_users_and_permissions_round_trip_through_the_local_api(server, tmp_path, monkeypatch):
    from erp_api.access_client import RemoteAccessStore
    from erp_api.access import ADMIN_ROLE, ROLE_TEMPLATES, AccessStore, Role

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "access.sqlite3"))
    admin = EmployeeStore.save(Employee(name="Avery Admin", employee_number="100"))
    store = RemoteAccessStore(ApiClient(server.base_url, server.token))
    config = store.load()
    assert {role.role_id for role in config.roles} == {template.role_id for template in ROLE_TEMPLATES}

    # Turning sign-in on without an administrator would lock everyone out, so the host refuses it.
    config.enabled = True
    with pytest.raises(ValueError, match="Users & Permissions access"):
        store.save(config)
    assert not AccessStore.load().enabled

    config.employee_roles[admin] = {ADMIN_ROLE}
    config.overrides[admin] = {"finance": False}
    config.roles.append(Role("Inspectors", {"inspection_front_end"}))
    store.save(config)
    saved = AccessStore.load()
    assert saved.enabled and saved.employee_roles == {admin: {ADMIN_ROLE}}
    assert "finance" not in saved.permissions_for(admin)
    assert store.load() == saved
    config.roles.append(Role("inspectors"))
    with pytest.raises(ValueError, match="Role names must be different"):
        store.save(config)


def test_remote_expenses_roundtrip_bills_and_supplier_credit(server, tmp_path, monkeypatch):
    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "expenses.sqlite3"))
    client = ApiClient(server.base_url, server.token)
    remote = RemoteExpenseStore(client)
    supplier = remote.save_reference("suppliers", "Calibration Shop")
    category = remote.save_reference("categories", "Calibration")
    bill = Purchase(
        supplier_id=supplier, expense_date="2026-01-05", reference="CS-1", is_bill=True, due_date="2026-02-05",
        receipt="300 FINANCE/RECEIPTS/2026/bill.pdf", tax=Decimal("3.01"), shipping=Decimal("2.09"),
        lines=[PurchaseLine(category_id=category, description="Service", quantity=Decimal("2.125"),
                            price=Decimal("12.3456"))],
    )
    assert remote.save(bill) == bill.entity_id
    assert remote.load(bill.entity_id) == ExpenseStore.load(bill.entity_id) == bill
    wire = client._get(f"/v1/expenses/purchases/{bill.entity_id}")
    assert wire["tax"] == "3.01"
    assert wire["lines"][0]["price"] == "12.3456"
    duplicate = bill.duplicate()
    duplicate.reference = " cs-1 "
    assert remote.duplicate_references(duplicate) == [bill]
    assert remote.duplicate_references(bill) == []

    credit = Purchase(
        supplier_id=supplier, expense_date="2026-01-06", kind="Supplier Credit",
        lines=[PurchaseLine(category_id=category, description="Adjustment", pricing_mode="Flat Amount",
                            quantity=None, price=Decimal("20.50"))],
        credit_allocations=[CreditAllocation(bill.entity_id, Decimal("10.13"), "Applied to Purchase", "2026-01-07")],
    )
    remote.save(credit)
    assert remote.all_purchases() == [credit, bill]
    assert remote.credit_status(credit.entity_id) == {
        "total": Decimal("20.50"), "applied": Decimal("10.13"),
        "bank_matched": Decimal("0.00"), "remaining": Decimal("10.37"),
    }

    credit.credit_allocations[0].amount = Decimal("25.00")
    with pytest.raises(ValueError, match="exceed the credit total"):
        remote.save(credit)
    assert remote.load(credit.entity_id).credit_allocations[0].amount == Decimal("10.13")
    assert remote.load("missing") is None


def test_remote_expense_reference_choices_and_validation(server, tmp_path, monkeypatch):
    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "expense-references.sqlite3"))
    remote = RemoteExpenseStore(ApiClient(server.base_url, server.token))
    contact = Customer(name="API Supplier", customer_code="APS", is_supplier=True, is_customer=False)
    CustomerStore.save(contact)

    choice = next(row for row in remote.supplier_choices() if row["name"] == contact.name)
    assert choice["id"] == contact.entity_id and "APS" in choice["description"]
    assert all(row["name"] != contact.name for row in remote.references("suppliers"))

    identity = remote.resolve_supplier("api supplier")
    assert identity != contact.entity_id
    assert remote.resolve_supplier(contact.name) == identity
    remote.save_reference("suppliers", contact.name, "Old supplier", entity_id=identity, active=False)
    assert all(row["id"] != identity for row in remote.references("suppliers", active_only=True))
    assert all(row["name"] != contact.name for row in remote.supplier_choices())
    with pytest.raises(ValueError, match="active supplier"):
        remote.resolve_supplier(contact.name)

    tax = next(row for row in remote.references("categories") if row["name"] == "TAX")
    with pytest.raises(ValueError, match="cannot be renamed"):
        remote.save_reference("categories", "Sales tax", entity_id=tax["id"])
    with pytest.raises(ApiError) as error:
        RemoteExpenseStore(ApiClient(server.base_url, "x" * 32)).all_purchases()
    assert error.value.status == 401


def test_finance_scenario_version_guards_children_and_refreshes_after_save(server, sample_invoice):
    a, b = (RemoteFinanceStore(ApiClient(server.base_url, server.token)) for _ in range(2))
    identity = a.list_scenarios()[0]["id"]
    first, second = a.load_scenario(identity), b.load_scenario(identity)
    first.budgets[0].amount = Decimal("125")
    a.save_scenario(first)
    second.monthly_purchases = Decimal("23")
    with pytest.raises(StaleRecordError, match="changed on another computer"):
        b.save_scenario(second)
    assert b.load_scenario(identity) == first
    first.monthly_revenue = Decimal("900")
    a.save_scenario(first)
    assert b.load_scenario(identity) == first


def test_remote_finance_report_scenarios_tax_and_payables_match_local(server, sample_invoice):
    remote = RemoteFinanceStore(ApiClient(server.base_url, server.token))

    assert remote.load_data() == load_finance_data()
    summaries = remote.list_scenarios()
    assert summaries
    identity = summaries[0]["id"]
    scenario = remote.load_scenario(identity)
    assert scenario == ScenarioStore.load(identity)
    scenario.monthly_revenue = Decimal("125.50")
    assert remote.save_scenario(scenario) == identity
    assert remote.load_scenario(identity) == scenario

    supplier = ExpenseStore.resolve_supplier("McMaster-Carr")
    categories = {row["name"]: row["id"] for row in ExpenseStore.references("categories")}
    bill = Purchase(
        supplier_id=supplier, expense_date="2026-01-05", reference="FIN-1", is_bill=True, due_date="2026-01-10",
        tax=Decimal("3.25"), lines=[PurchaseLine(category_id=categories["TOOLING"], description="Fixture",
                                                quantity=Decimal("2"), price=Decimal("10.125"))],
    )
    ExpenseStore.save(bill)
    payables = remote.accounts_payable("2026-01-31")
    assert len(payables) == 1
    assert (payables[0]["supplier"], payables[0]["total"], payables[0]["balance"], payables[0]["aging"]) == (
        "McMaster-Carr", Decimal("23.50"), Decimal("23.50"), "1-30 days",
    )

    remote.save_tax_mapping(categories["TOOLING"], TAX_CATEGORIES[1])
    report = remote.tax_report(2026, date(2026, 12, 31))
    expected = next(row for row in report.rows if row.expense.purchase_id == bill.entity_id)
    assert expected.tax_category == TAX_CATEGORIES[1]
    assert expected.expense.amount == Decimal("20.250")

    with pytest.raises(ValueError, match="as-of date"):
        remote.accounts_payable("2026-2-1")
    with pytest.raises(ValueError, match="supported tax preparation"):
        remote.save_tax_mapping(categories["TOOLING"], "Unsupported")


def test_remote_reconciliation_import_match_review_and_conflict(server, sample_invoice):
    remote = RemoteReconciliationStore(ApiClient(server.base_url, server.token))
    account_id = remote.add_account("API Test Checking", "Checking")
    period_id = remote.save_period(
        account_id, "2026-01-01", "2026-01-31", "100.00", "80.00",
    )
    row_key = "a" * 64
    preview = ImportPreview(
        sha256="b" * 64,
        rows=(
            BankRow("2026-01-05", "Shop purchase", Decimal("-20.00"), Decimal("80.00"), row_key),
        ),
        pending=(),
        warnings=(),
    )
    assert remote.import_csv(account_id, preview, "bank.csv", period_id=period_id) == 1
    report = remote.report(period_id)
    assert report["difference"] == "0.00"
    entry = report["entries"][0]

    supplier = ExpenseStore.resolve_supplier("McMaster-Carr")
    category = next(row["id"] for row in ExpenseStore.references("categories") if row["name"] == "TOOLING")
    expense = Purchase(
        supplier_id=supplier,
        expense_date="2026-01-04",
        lines=[PurchaseLine(category_id=category, description="Fixture", pricing_mode="Flat Amount",
                            quantity=None, price=Decimal("20.00"))],
    )
    ExpenseStore.save(expense)
    candidates = remote.candidates(entry["id"])
    candidate = next(row for row in candidates if row["id"] == expense.entity_id)
    assert candidate["remaining"] == Decimal("20.00")
    remote.match(
        entry["id"], [("Expense", expense.entity_id, "20.00", candidate["hash"])], entry["token"],
    )
    matched = remote.report(period_id)["entries"][0]
    assert matched["status"] == "Matched"
    with pytest.raises(ValueError, match="changed since preview"):
        remote.annotate(entry["id"], "stale", "", entry["token"])

    reviewed = remote.report(period_id)
    remote.review(period_id, reviewed["hash"])
    assert remote.report(period_id)["period"]["reviewed_hash"] == reviewed["hash"]
    board = remote.load_board(period_id)
    assert board["report"]["period"]["id"] == period_id
    assert next(card["total"] for card in board["expenses"] if card["id"] == expense.entity_id) == Decimal("20")
    assert remote.allocated_amount(entry["id"], matched["token"]) == Decimal("20")
    assert remote.reconciliation_snapshot(period_id)["entries"][0]["sources"][0]["id"] == expense.entity_id


def test_remote_ledger_opening_journals_reports_and_reversal(server, sample_invoice):
    finance = RemoteFinanceStore(ApiClient(server.base_url, server.token))
    account = finance.add_opening_balance_account("API opening account", "Asset")
    with pytest.raises(ValueError, match="already uses that name"):
        finance.add_opening_balance_account("api OPENING account", "Asset")
    equity = next(row["id"] for row in finance.accounts() if row["system_role"] == "owner_contributions")
    preview = finance.preview_opening_balances({account: 12500})
    assert preview.lines[0] == JournalLine(
        account, debit_cents=12500, description="Verified opening balance at 2026-01-01",
    )
    with pytest.raises(ValueError, match="changed since preview"):
        finance.confirm_opening_balances({account: 100}, "Finance Tester", preview.signature)
    opening_id = finance.confirm_opening_balances(preview.balances, "Finance Tester", preview.signature)
    assert finance.confirmed_opening_balances()[0]["entry_id"] == opening_id
    assert "API opening account" not in finance.report_accounts()["unknown_openings"]

    lines = [JournalLine(account, debit_cents=777), JournalLine(equity, credit_cents=777)]
    entry_id = finance.post("2026-02-01", "Manual posting", lines)
    with suite_database.open_connection() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("UPDATE gl_journal_entries SET memo=? WHERE id=?", ("changed", entry_id))
        connection.rollback()
    reversal_id = finance.reverse(entry_id, "2026-02-02", "Reverse manual posting")
    rows = finance.report("General Ledger", "2026-02-01", "2026-02-28", account)
    assert [(row["entry_id"], row["running_balance_cents"]) for row in rows] == [
        (entry_id, 13277), (reversal_id, 12500),
    ]
    for report in ("Trial Balance", "Profit & Loss", "Balance Sheet"):
        rows = finance.report(report, "2026-01-01", "2026-02-28")
        assert rows and all(type(row["balance_cents"]) is int for row in rows)
    assert isinstance(finance.report("Cash Flow", "2026-01-01", "2026-02-28"), list)


@pytest.mark.skipif(date.today() <= date(2026, 1, 31), reason="Requires a completed January 2026")
def test_remote_ledger_cash_posting_and_period_close_are_reviewed(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    finance = RemoteFinanceStore(client)
    bank = RemoteReconciliationStore(client)
    account = bank.add_account("API close checking", "Checking")
    period = bank.save_period(account, "2026-01-01", "2026-01-31", "100", "101")
    assert not finance.period_close_readiness(2026, 1)["ready"]
    preview = ImportPreview(
        "a" * 64, (BankRow("2026-01-20", "Verification", Decimal("1"), Decimal("101"), "b" * 64),), (), (),
    )
    bank.import_csv(account, preview, "bank.csv", period_id=period)
    entry = bank.report(period)["entries"][0]
    bank.classify(entry["id"], "Account Verification", "Verified", "", entry["token"])
    posting = finance.preview_cash_postings("2026-01-01", "2026-01-31")
    assert len(posting.candidates) == 1
    with pytest.raises(ValueError, match="preview changed"):
        finance.post_cash_postings("2026-01-01", "2026-01-31", expected_signature="stale")
    result = finance.post_cash_postings("2026-01-01", "2026-01-31", expected_signature=posting.signature())
    assert result.posted_count == 1
    cash_rows = finance.report("Cash Flow", "2026-01-01", "2026-01-31")
    assert sum(row["amount_cents"] for row in cash_rows) == 100
    bank.review(period, bank.report(period)["hash"])
    ready = finance.period_close_readiness(2026, 1)
    assert ready["ready"], ready["blockers"]
    with pytest.raises(ValueError, match="changed since review"):
        finance.close_period(2026, 1, "Finance Tester", expected_snapshot="stale")
    closed = finance.close_period(2026, 1, "Finance Tester", expected_snapshot=ready["snapshot_hash"])
    with pytest.raises(ValueError, match="period 2026-01 is closed"):
        finance.post("2026-01-20", "Closed period", list(posting.candidates[0].lines))
    with suite_database.open_connection() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="period is closed"):
            connection.execute("UPDATE finance_bank_transactions SET notes=? WHERE id=?", ("changed", entry["id"]))
        connection.rollback()
    reopened = finance.reopen_period(
        "2026-01-01", "Finance Admin", "Correct accounting records", period_lock_token(closed["closed"]),
    )
    assert [(event["action"], event["actor"]) for event in reopened["events"]] == [
        ("Closed", "Finance Tester"), ("Reopened", "Finance Admin"),
    ]


def test_remote_reconciliation_import_copies_originals_on_api_host(server, sample_invoice, tmp_path):
    from qms_common.document_store import resolve_link, setup_document_root

    root = setup_document_root(tmp_path / "Documents")
    remote = RemoteReconciliationStore(ApiClient(server.base_url, server.token))
    account_id = remote.add_account("API Files Checking", "Checking")
    content = b"Transaction Date,Transaction Description,Amount,Balance\r\n"
    content += b"2026-02-05,Shop purchase,-20.00,80.00\r\n"
    import hashlib

    file_hash = hashlib.sha256(content).hexdigest()
    csv_path = tmp_path / "statement.csv"
    csv_path.write_bytes(content)
    preview = ImportPreview(
        sha256=file_hash,
        rows=(BankRow("2026-02-05", "Shop purchase", Decimal("-20.00"), Decimal("80.00"), "c" * 64),),
        pending=(),
        warnings=(),
    )
    count = remote.import_with_files(
        account_id, preview, csv_path, create_period=("2026-02-01", "2026-02-28", "100.00", "80.00"),
    )
    assert count == 1
    period = remote.periods(account_id)[0]
    imports = remote.report(period["id"])["imports"]
    imported = next(row for row in imports if row["sha256"] == file_hash)
    assert Path(resolve_link(imported["csv_link"], root)).read_bytes() == content
    assert remote.verify_import_files(imports, require_pdf=False) == []

    unlinked_account = remote.add_account("API Pending Originals", "Checking")
    unlinked_period = remote.save_period(unlinked_account, "2026-02-01", "2026-02-28", "100", "80")
    remote.import_csv(unlinked_account, preview, csv_path.name, period_id=unlinked_period)
    unlinked = remote.report(unlinked_period)["imports"][0]
    wrong = tmp_path / "not-the-original.csv"
    wrong.write_bytes(b"wrong file")
    with pytest.raises(ValueError, match="SHA256"):
        remote.attach_import_files(unlinked["id"], csv_path=wrong)
    remote.attach_import_files(unlinked["id"], csv_path=csv_path)
    attached = remote.report(unlinked_period)["imports"]
    assert Path(resolve_link(attached[0]["csv_link"], root)).read_bytes() == content
    assert remote.verify_import_files(attached, require_pdf=False) == []


def test_finance_desktop_reads_all_tabs_over_http(server, sample_invoice, monkeypatch):
    import tkinter as tk
    from threading import get_ident

    from erp_api.client import RemoteExpenseStore
    from finance.app import build_content

    desktop = get_ident()
    target = suite_database.get_database_target()

    def api_host_database():
        if get_ident() == desktop:
            raise AssertionError("Finance desktop must not open the database in API mode")
        return target

    monkeypatch.setattr(suite_database, "get_database_target", api_host_database)
    client = ApiClient(server.base_url, server.token)
    finance = RemoteFinanceStore(client)
    reconciliation = RemoteReconciliationStore(client)
    account = reconciliation.add_account("API UI Checking", "Checking")
    reconciliation.save_period(account, "2026-01-01", "2026-01-31", "100", "100")
    root = tk.Tk()
    root.withdraw()
    try:
        frame = build_content(
            root, store=finance, reconciliation_store=reconciliation, expense_store=RemoteExpenseStore(client),
        )
        assert frame.refresh()
        assert frame.data is not None
        assert frame.scenario.entity_id == finance.list_scenarios()[0]["id"]
        assert frame.tax_page.report is not None
        assert frame.reconciliation_page.report["period"]["account_id"] == account
        assert frame.ledger_page.refresh()
        assert frame.ledger_page.database_var.get() == "Database: ERP API"
    finally:
        root.destroy()


def test_remote_crystal_ball_reads_edits_history_and_pricing(server, sample_invoice, tmp_path):
    from qms_common.company_profile import load_company_profile
    from qms_common.document_store import setup_document_root

    client = ApiClient(server.base_url, server.token)
    remote = RemoteCrystalBallStore(client)

    assert remote.load_parts() == CrystalBallStore.load_parts()
    remote.save_part_info("API Crystal", "CR-1", "A", "Anodize", "Shared notes")
    remote.set_stock("API Crystal", "CR-1", "A", 7)
    assert remote.stock_counts()[("api crystal", "cr-1", "a")] == (7, date.today().isoformat())
    remote.set_history("API Crystal", "CR-1", "A", 2025, 20, 100.0)
    part = next(part for part in remote.load_parts() if part.part_number == "CR-1")
    assert (part.treatment, part.notes, part.stock) == ("Anodize", "Shared notes", 7)
    assert part.history[2025].quantity == 20
    assert remote.load_stock_label_settings().report_color == load_company_profile().report_color

    setup_document_root(tmp_path / "Documents")
    if CustomerStore.find_by_name("Sampleton") is None:
        CustomerStore.save(Customer(name="Sampleton", customer_code="SMP"), as_new=True)
    build = PartBuild(
        customer="Sampleton", part_number="SMT520760", revision="A",
        operation_lines=[OperationLine(description="Setup fee", line_charge=10)],
    )
    PartBuildStore.save(build)
    direct = load_crystal_ball_analysis("Sampleton", "SMT520760", "A", 2026)
    actual = remote.load_analysis("Sampleton", "SMT520760", "A", 2026)
    expected_payload = direct.to_dict()
    actual_payload = actual.to_dict()
    expected_payload.pop("captured_at")
    actual_payload.pop("captured_at")
    assert actual_payload == expected_payload
    assert actual.margin_limits == direct.margin_limits
    part_folder = remote.prepare_pricing_folder(build.entity_id)
    assert part_folder.is_dir()
    assert remote.load_margin_limits() == CrystalBallStore.load_margin_limits()


def test_remote_crystal_ball_revision_combine_snapshots_on_api_host(server, sample_invoice):
    from qms_common import database

    remote = RemoteCrystalBallStore(ApiClient(server.base_url, server.token))
    remote.save_part_info("API Crystal", "CR-REV", "", "Paint", "")
    remote.save_part_info("API Crystal", "CR-REV", "B", "Anodize", "")

    usages = remote.revision_usage("API Crystal", "CR-REV")
    assert {usage.revision for usage in usages} == {"", "B"}
    remote.combine_revisions("API Crystal", "CR-REV", [""], "B")

    parts = [part for part in remote.load_parts() if part.part_number == "CR-REV"]
    assert len(parts) == 1
    assert parts[0].revision == "B"
    backup_root = database.get_database_path().parent / "open_erp_backups"
    assert any(path.is_dir() for path in backup_root.iterdir())


def test_remote_crystal_ball_revision_combine_stops_if_snapshot_fails(server, sample_invoice, monkeypatch):
    import erp_api.app as api_app

    remote = RemoteCrystalBallStore(ApiClient(server.base_url, server.token))
    remote.save_part_info("API Crystal", "CR-FAIL", "", "Paint", "")
    remote.save_part_info("API Crystal", "CR-FAIL", "B", "Anodize", "")

    def fail_snapshot(*_args):
        raise OSError("backup destination unavailable")

    monkeypatch.setattr(api_app, "create_recovery_snapshot", fail_snapshot)
    with pytest.raises(ApiError) as error:
        remote.combine_revisions("API Crystal", "CR-FAIL", [""], "B")

    assert error.value.status == 503
    assert {part.revision for part in remote.load_parts() if part.part_number == "CR-FAIL"} == {"", "B"}


def test_remote_shop_board_routes_progress_and_machine_capacity(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    build = PartBuild(customer="Remote Board", part_number="BOARD", revision="A", operation_lines=[
        OperationLine(op_type="Saw Cut", description="Cut stock", total_minutes=2),
    ])
    PartBuildStore.save(build)
    order = PurchaseOrder(customer="Remote Board", po_number="REMOTE-BOARD")
    line = order.add_line_item("BOARD", "A", 3, "2027-01-15", build.entity_id)
    PurchaseOrderStore.save(order)
    remote = RemoteBoardStore(client)

    stages, cards, machines = remote.load_state(client.master_schedule_rows())
    local_stages, local_cards, local_machines = BoardStore.load_state(client.master_schedule_rows())
    assert (stages, cards, machines) == (local_stages, local_cards, local_machines)
    card = next(card for card in cards if card.row.line_id == line.entity_id)
    source, steps, warning = remote.proposal(card)
    assert not warning
    remote.review(card, source, steps)

    reviewed = next(card for card in remote.load_state([])[1] if card.row.line_id == line.entity_id)
    remote.advance(reviewed)
    with pytest.raises(ValueError, match="Refresh"):
        remote.relocate(reviewed, "New")
    current = next(card for card in remote.load_state([])[1] if card.row.line_id == line.entity_id)
    assert current.location == "Saw"

    capacity = RemoteMachineCapacityStore(client)
    machine = Machine("Remote Saw", "Saw", 8, (0, 1, 2, 3, 4))
    capacity.save(machine)
    assert machine in capacity.load()
    remote.assign_machines(current, {0: machine.entity_id})
    assigned = next(card for card in remote.load_state([])[1] if card.row.line_id == line.entity_id)
    assert assigned.steps[0].machine_id == machine.entity_id
    assert capacity.assigned_operations(machine.entity_id) == 1
    capacity.delete(machine.entity_id)
    assert machine not in capacity.load()


def test_client_saves_schedule_comment_through_api_and_reads_it_back(server, sample_invoice):
    (row,) = ScheduleStore.load_rows(include_closed=True)
    client = ApiClient(server.base_url, server.token)

    client.set_master_schedule_comment(row.line_id, "  API comment  ")

    (saved,) = [item for item in client.master_schedule_rows() if item.line_id == row.line_id]
    assert saved.comment == "API comment"


def test_schedule_comment_api_rejects_missing_line(server, sample_invoice):
    request = Request(
        server.base_url + "/v1/master-schedule/rows/missing-line/comment",
        data=b'{"comment":"test"}',
        headers={
            CONTRACT_HEADER: str(CONTRACT),
            "Authorization": f"Bearer {server.token}",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=5)
    assert error.value.code == 404


def test_remote_schedule_status_checks_current_line_and_preserves_comments(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    schedule = RemoteScheduleStore(client)
    (invoiced,) = client.master_schedule_rows()
    order = PurchaseOrder(po_number="LEGACY", customer="Sampleton")
    line = order.add_line_item("PART", "A", 20, "2027-01-01")
    PurchaseOrderStore.save(order)
    client.set_master_schedule_comment(line.entity_id, "Keep this note")

    schedule.set_manual_status(line.entity_id, "BLANKET", expected="")
    with pytest.raises(StaleRecordError, match="Refresh"):
        schedule.set_manual_status(line.entity_id, "", expected="")
    saved = next(row for row in client.master_schedule_rows() if row.line_id == line.entity_id)
    assert (saved.status, saved.comment) == ("BLANKET", "Keep this note")
    schedule.set_manual_status(line.entity_id, "", expected=saved.manual_status)
    with pytest.raises(ValueError, match="can't be set by hand"):
        schedule.set_manual_status(line.entity_id, "DELIVERED", expected="")
    with pytest.raises(ValueError, match="uninvoiced"):
        schedule.set_manual_status(invoiced.line_id, "BLANKET", expected="")
    with pytest.raises(StaleRecordError):
        schedule.set_manual_status("missing", "BLANKET", expected="")
    assert all(not row.manual_status for row in client.master_schedule_rows())


def test_remote_schedule_rechecks_single_and_bulk_closures_before_writing(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    schedule = RemoteScheduleStore(client)
    (row,) = client.master_schedule_rows()
    order = PurchaseOrderStore.load(row.purchase_order_id)
    extra = order.add_line_item("EXTRA", "", 1, "2027-01-01")
    PurchaseOrderStore.save(order)
    invoice = InvoiceStore.load(sample_invoice)
    invoice.add_line_item(extra.entity_id, "EXTRA", "", 1, 5)
    InvoiceStore.save(invoice)
    InvoiceStore.set_paid_date(sample_invoice, "2026-10-10")
    ids = [row.line_id, extra.entity_id]
    with suite_database.open_connection() as connection:
        connection.execute("INSERT INTO shop_board_cards VALUES (?, 'Delivered', 1, '', 'x')", (row.line_id,))
    with pytest.raises(StaleRecordError, match="No lines were closed"):
        schedule.close_confirmed_lines(ids)
    assert not PurchaseOrderStore.closed_line_ids()
    with suite_database.open_connection() as connection:
        connection.execute("INSERT INTO shop_board_cards VALUES (?, 'Delivered', 1, '', 'x')", (extra.entity_id,))
    assert {item.line_id: item.can_close for item in client.master_schedule_rows()} == dict.fromkeys(ids, True)
    InvoiceStore.set_paid_date(sample_invoice, "")
    with pytest.raises(StaleRecordError, match="No lines were closed"):
        schedule.set_line_closed(row.line_id, True)
    assert not PurchaseOrderStore.closed_line_ids()

    InvoiceStore.set_paid_date(sample_invoice, "2026-10-11")
    schedule.close_confirmed_lines(ids)
    assert PurchaseOrderStore.closed_line_ids() == set(ids)
    schedule.set_line_closed(row.line_id, False)
    assert PurchaseOrderStore.closed_line_ids() == {extra.entity_id}
    with pytest.raises(StaleRecordError, match="no longer closed"):
        schedule.set_line_closed(row.line_id, False)
    with pytest.raises(ValueError, match="at least one"):
        schedule.close_confirmed_lines([])
    schedule.set_line_closed(row.line_id, True)
    assert {item.line_id: item.closed for item in client.master_schedule_rows()} == dict.fromkeys(ids, True)
    rows, (_, cards, _) = RemoteBoardStore(client).load_snapshot()
    assert {item.line_id: item.closed for item in rows} == dict.fromkeys(ids, True)
    assert not cards


def test_schedule_screen_records_payment_through_api_without_changing_production(server, sample_invoice, monkeypatch):
    import tkinter as tk
    from master_schedule import gui

    client = ApiClient(server.base_url, server.token)
    invoices = RemoteInvoiceStore(client)
    (row,) = client.master_schedule_rows()

    def record_payment(parent, records, *, choose_invoices, store):
        assert choose_invoices and store is invoices
        (record,) = records
        assert record.entity_id == sample_invoice and not record.paid_date
        store.record_payment([record.entity_id], "2026-10-11", "Cash", expected_payments={
            record.entity_id: (record.paid_date, record.payment_method, record.payment_document),
        })

    monkeypatch.setattr(gui, "PaymentDialog", record_payment)
    monkeypatch.setattr(gui, "InvoiceStore", None)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, message, **kw: pytest.fail(message))
    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.MasterScheduleFrame(
            root, schedule_rows_loader=client.master_schedule_rows, invoice_store=invoices,
        )
        screen.tree.selection_set(row.line_id)
        screen._mark_paid()
        assert screen._selected_row().billing_status == "PAID"
        assert screen._selected_row().status == row.status == "NEW"
        assert InvoiceStore.load(sample_invoice).payment_method == "Cash"
    finally:
        root.destroy()


def test_remote_customer_store_matches_the_local_store(server, sample_invoice):
    store = RemoteCustomerStore(ApiClient(server.base_url, server.token))
    customer = Customer(name=" Sampleton ", customer_code="SMT", contacts=[Contact(name="Jane", invoice_attn=True)])
    draft_contact_id = customer.contacts[0].entity_id

    entity_id = store.save(customer, as_new=True)

    assert customer.entity_id == entity_id and customer.updated_at
    assert customer.contacts[0].entity_id != draft_contact_id
    assert store.load(entity_id) == CustomerStore.load(entity_id)
    assert store.load(entity_id).name == "Sampleton"
    assert store.find_by_name(" sampleton ") == CustomerStore.load(entity_id)
    assert store.list_summaries(active_only=True) == CustomerStore.list_summaries(active_only=True)
    assert store.list_summaries(suppliers_only=True) == []
    assert store.load("missing") is None

    elsewhere = CustomerStore.load(entity_id)
    elsewhere.city = "Theirs"
    CustomerStore.save(elsewhere)
    customer.city = "Mine"
    with pytest.raises(StaleCustomerError, match="changed by someone else"):
        store.save(customer)
    assert CustomerStore.load(entity_id).city == "Theirs"
    store.save(customer, overwrite=True)
    assert CustomerStore.load(entity_id).city == "Mine"

    with pytest.raises(ValueError, match="Select Customer, Supplier"):
        store.save(Customer(name="Nobody", is_customer=False), as_new=True)
    with pytest.raises(CustomerInUseError, match="purchase order") as in_use:
        store.delete(entity_id)
    assert in_use.value.usage == CustomerStore.usage(entity_id)

    unused = store.save(Customer(name="Unused"), as_new=True)
    store.delete(unused)
    assert CustomerStore.load(unused) is None


def test_remote_date_change_preserves_history_and_rejects_stale_writes(server, sample_invoice):
    store = RemotePurchaseOrderStore(ApiClient(server.base_url, server.token))
    order = store.load(InvoiceStore.load(sample_invoice).purchase_order_id)
    line = order.line_items[0]
    keys = order.entity_id, line.entity_id
    change = DueDateChange(line.due_date, "2026-11-01", "E1", "Employee One", ["notice.pdf"])
    store.change_due_date(*keys, change)
    with pytest.raises(ValueError, match="Reopen"):
        store.change_due_date(*keys, change)
    with pytest.raises(ValueError, match="rescheduled"):
        store.save(order)
    latest = store.load(order.entity_id)
    assert latest.line_items[0].due_date == change.new_date
    store.save(latest)
    store.change_due_date(*keys, DueDateChange(change.new_date, "2026-11-03", "E2", "Employee Two", []))
    history = store.date_history(*keys)
    assert history == PurchaseOrderStore.date_history(*keys)
    assert [(item.old_date, item.new_date, item.employee_id, item.documents) for item in history] == [
        ("2026-11-01", "2026-11-03", "E2", []),
        ("2026-10-15", "2026-11-01", "E1", ["notice.pdf"]),
    ]


def test_remote_multi_line_date_change_is_all_or_nothing_and_skips_cancelled(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    store = RemotePurchaseOrderStore(client)
    order = PurchaseOrder(po_number="API-DATES", customer="Sampleton")
    for part in ("P1", "P2", "P3"):
        order.add_line_item(part, "A", 4, "2026-12-31")
    store.save(order, as_new=True)
    first, second, third = order.line_items
    _, version = RemotePurchaseOrderDeletion(client).references(order.entity_id)
    store.cancel_line(order.entity_id, third.entity_id, version, OrderAction("E1", "", "Withdrawn", "CANCEL"))

    def changes(*lines, old="2026-12-31"):
        return [(line.entity_id, DueDateChange(old, "2027-03-01", "E1", "Employee One", ["ext.pdf"]))
                for line in lines]

    with pytest.raises(ValueError, match="Reopen"):
        store.change_due_dates(order.entity_id, changes(first) + changes(second, old="2026-12-30"))
    with pytest.raises(ValueError, match="has been cancelled"):
        store.change_due_dates(order.entity_id, changes(third))
    assert [line.due_date for line in store.load(order.entity_id).line_items] == ["2026-12-31"] * 3
    assert store.change_due_dates(order.entity_id, changes(first, second, third)) == [third.entity_id]
    assert [line.due_date for line in store.load(order.entity_id).line_items] == [
        "2027-03-01", "2027-03-01", "2026-12-31"]
    assert [[(item.new_date, item.documents) for item in store.date_history(order.entity_id, line.entity_id)]
            for line in order.line_items] == [[("2027-03-01", ["ext.pdf"])]] * 2 + [[]]


def test_remote_quantity_change_keeps_history_and_refuses_going_below_invoiced(server, sample_invoice):
    store = RemotePurchaseOrderStore(ApiClient(server.base_url, server.token))
    order = store.load(InvoiceStore.load(sample_invoice).purchase_order_id)
    line = order.line_items[0]
    keys = order.entity_id, line.entity_id

    def change(old, new):
        return [(line.entity_id, QuantityChange(old, new, "E1", "Employee One", ["revised.pdf"]))]

    with pytest.raises(ValueError, match="has 8 already shipped or invoiced"):
        store.change_quantities(order.entity_id, change(8, 7))
    store.change_quantities(order.entity_id, change(8, 12))
    with pytest.raises(ValueError, match="Reopen"):
        store.change_quantities(order.entity_id, change(8, 12))
    with pytest.raises(ValueError, match="recorded quantity change"):
        store.save(order)
    assert store.load(order.entity_id).line_items[0].quantity == 12
    history = store.quantity_history(*keys)
    assert history == PurchaseOrderStore.quantity_history(*keys)
    assert [(item.old_quantity, item.new_quantity, item.documents) for item in history] == [(8, 12, ["revised.pdf"])]


def test_job_builder_screen_reviews_rescheduled_traveler_and_saves_through_api(server, sample_invoice, monkeypatch):
    import tkinter as tk
    from erp_api.client import RemoteProductionLookups
    from job_traveler import review_screen
    from job_traveler.persistence import JobStore, JobTravelerStore
    from job_traveler.report_generator import report_component_context
    client = ApiClient(server.base_url, server.token)
    store = RemoteJobReviewStore(client)
    parts = RemotePartBuildStore(client)
    orders = RemotePurchaseOrderStore(client)
    stock = RemoteCrystalBallStore(client)
    build = PartBuild(
        customer="Sampleton", part_number="JOB-API", revision="A",
        operation_lines=[OperationLine(op_type="Mill", description="Original steps", total_minutes=5)],
    )
    parts.save(build, as_new=True)
    po = PurchaseOrder(po_number="JOB-API", customer=build.customer)
    line = po.add_line_item(build.part_number, build.revision, 2, "2026-10-20", build.entity_id)
    orders.save(po, as_new=True)
    keys = po.entity_id, line.entity_id
    assert po.entity_id in {row["id"] for row in store.production_order_summaries()}
    assert store.newest_order_id() == po.entity_id
    stock.set_stock(po.customer, line.part_number, line.revision, 9)
    stock.set_stock(po.customer.lower(), line.part_number.lower(), line.revision.lower(), 11)
    assert stock.stock_counts()[("sampleton", "job-api", "a")] == (11, date.today().isoformat())
    with suite_database.open_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM crystal_ball_parts").fetchone()[0] == 1

    monkeypatch.setattr(review_screen, "JobTravelerStore", None)
    monkeypatch.setattr(review_screen, "offer_folder_move", lambda *_args: None)
    monkeypatch.setattr(review_screen.messagebox, "askyesno", lambda *_args, **_kwargs: True)
    class StockDialog:
        accepted = True
        count = 15

        def __init__(self, *_args, **_kwargs):
            pass

        def wait(self):
            return self

    monkeypatch.setattr(review_screen, "StockDialog", StockDialog)
    root = tk.Tk()
    root.withdraw()
    try:
        screen = review_screen.POReviewFrame(
            root, review_store=store, part_store=parts, stock_store=stock, production=RemoteProductionLookups(client),
        )
        assert screen.open_po_line(*keys)
        assert "11 on the shelf" in screen.stock_label.cget("text")
        screen._update_stock()
        assert stock.stock_counts()[("sampleton", "job-api", "a")] == (15, date.today().isoformat())
        assert screen.traveler.operation_steps[0].description == "Original steps"
        assert JobStore.list_for_purchase_order(po.entity_id) == []
        screen._save_selected()
        original_job, original_traveler = screen.job, screen.traveler
        assert screen.current_traveler_id == original_traveler.entity_id
        assert screen._print_ready()
        assert report_component_context(screen.job, screen._production) == ("", [])
        screen._validate_packet()
        stale = store.review_line(*keys, original_traveler.entity_id)

        new_date = "2026-11-02"
        orders.change_due_date(*keys, DueDateChange(line.due_date, new_date, "E1", "Employee One", ["notice.pdf"]))
        assert store.review_order(po.entity_id).out_of_sync == {line.entity_id}
        assert JobTravelerStore.load(original_traveler.entity_id) == original_traveler
        with pytest.raises(ValueError, match="changed since review"):
            store.save_reviewed(*keys, original_traveler.entity_id, reviewed_version=stale.version)
        assert screen.open_po_line(*keys)
        assert "OUT OF SYNC" in screen.review_status.cget("text")
        assert screen.traveler.due_date == line.due_date
        screen._save_selected()
        assert (screen.job.entity_id, screen.traveler.entity_id) == (original_job.entity_id, original_traveler.entity_id)
        assert screen.job.due_date == screen.traveler.due_date == new_date
        assert screen.traveler.operation_steps == original_traveler.operation_steps
        assert JobTravelerStore.load(original_traveler.entity_id) == screen.traveler
        assert store.review_order(po.entity_id).out_of_sync == set()
    finally:
        root.destroy()


def test_job_review_relinks_and_persists_component_edits_through_api(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    store = RemoteJobReviewStore(client)
    child = PartBuild(customer="Sampleton", part_number="JOB-CHILD", revision="A")
    PartBuildStore.save(child)
    operation = OperationLine(op_type="Sub Component")
    purchased = ExpenseLine(name="Fasteners", package_quantity=20, assembly_quantity=3, cost_per_package=5)
    assembly = PartBuild(
        customer=child.customer, part_number="JOB-ASSEMBLY", revision="A", operation_lines=[operation],
        expense_lines=[
            ExpenseLine(
                name="Sub Component", linked_operation_id=operation.entity_id, component_build_id=child.entity_id,
                component_quantity=2,
            ),
            purchased,
        ],
    )
    PartBuildStore.save(assembly)
    po = PurchaseOrder(po_number="JOB-ASSEMBLY", customer=assembly.customer)
    line = po.add_line_item(assembly.part_number, assembly.revision, 5, "2026-11-20")
    PurchaseOrderStore.save(po)
    keys = po.entity_id, line.entity_id
    unlinked = store.review_line(*keys)
    assert unlinked.tree is None
    assert [build["id"] for build in unlinked.relink_candidates] == [assembly.entity_id]
    store.relink_build(*keys, assembly.entity_id, reviewed_version=unlinked.version)
    review = store.review_line(*keys)
    edits = {
        "due_date_overrides": {(child.entity_id,): "2026-11-12"},
        "received_overrides": {(purchased.entity_id,): True},
    }
    preview = store.review_line(*keys, reviewed_version=review.version, **edits)
    assert preview.tree.children[0].job.due_date == "2026-11-12"
    assert preview.tree.purchased_requirements[0].received
    _, traveler = store.save_reviewed(*keys, reviewed_version=review.version, **edits)
    saved = store.review_line(*keys, traveler.entity_id)
    component = saved.tree.children[0].job
    assert (component.due_date, component.quantity) == ("2026-11-12", 10)
    assert saved.tree.purchased_requirements[0].received
    selection = store.review_order(po.entity_id, target_id=component.entity_id)
    assert (selection.selected_line_id, selection.component_job_id) == (line.entity_id, component.entity_id)


@pytest.mark.parametrize("kind", ["po", "invoice"])
def test_checked_saves_accept_only_one_concurrent_editor(server, sample_invoice, kind):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Barrier

    client = ApiClient(server.base_url, server.token)
    invoice = client.invoice(sample_invoice)
    baseline = client.purchase_order(invoice.purchase_order_id) if kind == "po" else invoice
    start = Barrier(2, timeout=10)

    def save(value):
        editor = ApiClient(server.base_url, server.token)
        start.wait()
        try:
            if kind == "po":
                return editor.save_purchase_order(replace(baseline, po_number=value), baseline=baseline)
            return editor.save_invoice(replace(baseline, attn=value), baseline=baseline)
        except StaleRecordError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(save, ("First", "Second")))
    assert results.count(None) == 1
    stored = client.purchase_order(baseline.entity_id) if kind == "po" else client.invoice(baseline.entity_id)
    assert stored is not None and stored in results


def test_checked_invoice_correction_cannot_bypass_payment_conflict(server, sample_invoice):
    from dataclasses import replace

    client = ApiClient(server.base_url, server.token)
    original = client.invoice(sample_invoice)
    client.record_invoice_payment([sample_invoice], "2026-10-01", "Check")
    with pytest.raises(StaleRecordError):
        client.save_invoice(replace(original, attn="Correction"), baseline=original, allow_paid=True)
    paid = client.invoice(sample_invoice)
    assert paid.attn == original.attn and paid.payment_method == "Check"
    correction = replace(paid, attn="Correction")
    with pytest.raises(PaidInvoiceError):
        client.save_invoice(correction, baseline=paid)
    client.save_invoice(correction, baseline=paid, allow_paid=True)
    assert client.invoice(sample_invoice) == correction


def test_remote_purchase_order_store_matches_the_local_store(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    store = RemotePurchaseOrderStore(client)
    deletion = RemotePurchaseOrderDeletion(client)

    blanket = PurchaseOrder(po_number="API-PO-1", customer="Sampleton", order_type="Blanket")
    blanket_line = blanket.add_line_item("PART-A", "B", 12, "2027-01-15", unit_price=18.25)
    draft_line_id = blanket_line.entity_id
    blanket_id = store.save(blanket, as_new=True)

    assert blanket.entity_id == blanket_id
    assert blanket.line_items[0].entity_id != draft_line_id
    assert store.load(blanket_id) == PurchaseOrderStore.load(blanket_id)
    assert store.list_summaries() == PurchaseOrderStore.list_summaries()

    release = PurchaseOrder(
        po_number="API-PO-1", customer="Sampleton", order_type="Release", blanket_order_id=blanket_id,
    )
    release.add_line_item("PART-A", "B", 4, "2027-02-01", unit_price=18.25)
    release_id = store.save(release, as_new=True)
    assert release.release_number == 1
    assert store.load(release_id) == PurchaseOrderStore.load(release_id)
    assert store.newest_id(exclude_prefix="missing") == release_id

    release.date_received = "2026-12-14"
    store.save(release)
    assert store.load(release_id) == PurchaseOrderStore.load(release_id)
    assert store.list_summaries(exclude_blankets=True) == PurchaseOrderStore.list_summaries(
        exclude_blankets=True,
    )

    _, release_version = deletion.references(release_id)
    cancelled = store.cancel_line(
        release_id, release.line_items[0].entity_id, release_version,
        OrderAction("E1", "Employee One", "Customer withdrew release", "CANCEL"),
    )
    assert (cancelled.po_number, cancelled.cancelled_quantity) == (release.display_number, 4)
    assert store.load(release_id) == release

    invoice = InvoiceStore.load(sample_invoice)
    invoiced_line_id = invoice.line_items[0].purchase_order_line_item_id
    assert store.line_usage([invoiced_line_id]) == {invoiced_line_id: "an Invoice"}

    unused = PurchaseOrder(po_number="API-DELETE", customer="Sampleton")
    unused_id = store.save(unused, as_new=True)
    blockers, version = deletion.references(unused_id)
    assert blockers == []
    with pytest.raises(ApiError) as missing:
        client._request("DELETE", f"/v1/purchase-orders/{unused_id}", params={"expected_updated_at": version})
    assert missing.value.status == 422
    with pytest.raises(ValueError, match="Type DELETE"):
        deletion.delete_order(unused_id, version, OrderAction("E1", "Employee One", "Duplicate", "delete"))
    assert store.load(unused_id) is not None
    snapshot, folder = deletion.delete_order(
        unused_id, version, OrderAction("E1", "Employee One", "Duplicate", "DELETE"),
    )
    assert snapshot and folder is None
    assert store.load(unused_id) is None
    with pytest.raises(StaleRecordError, match="deleted"):
        client.save_purchase_order(unused, baseline=unused)
    assert store.load(unused_id) is None
    (event,) = store.action_history(unused_id)
    assert (event.action, event.po_number, event.employee_id, event.reason) == (
        "deleted", "API-DELETE", "E1", "Duplicate",
    )


def test_po_deletion_surfaces_backup_failure_without_deleting(server, sample_invoice, monkeypatch):
    from po_builder import deletion as po_deletion
    from qms_common.postgresql_backup import PostgreSQLBackupError

    order = PurchaseOrder(po_number="API-PG-DELETE", customer="Sampleton")
    order.add_line_item("PART-A", "B", 2, "2027-01-15")
    PurchaseOrderStore.save(order, as_new=True)
    deletion = RemotePurchaseOrderDeletion(ApiClient(server.base_url, server.token))
    blockers, version = deletion.references(order.entity_id)
    assert blockers == []

    def fail_snapshot(_target):
        raise PostgreSQLBackupError("Private server diagnostic")

    monkeypatch.setattr(po_deletion, "create_recovery_snapshot", fail_snapshot)
    monkeypatch.setattr(po_deletion, "create_postgresql_snapshot", fail_snapshot)
    with pytest.raises(ApiError, match="PO was not deleted") as exc:
        deletion.delete_order(order.entity_id, version, OrderAction("E1", "Employee One", "Duplicate", "DELETE"))

    assert exc.value.status == 503
    assert "Private server diagnostic" not in str(exc.value.detail)
    assert PurchaseOrderStore.load(order.entity_id) == order
    assert PurchaseOrderStore.action_history(order.entity_id) == []


def test_remote_cancellation_holds_billed_line_and_preserves_original_records(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    store = RemotePurchaseOrderStore(client)
    deletion = RemotePurchaseOrderDeletion(client)
    old_invoice = InvoiceStore.load(sample_invoice)
    order = store.load(old_invoice.purchase_order_id)
    line = order.line_items[0]
    line.quantity = 12
    store.save(order)
    _, version = deletion.references(order.entity_id)
    request = OrderAction("E1", "Employee One", "Customer email", "CANCEL")
    pending = store.cancel_line(order.entity_id, line.entity_id, version, request, documents=["email.pdf"])
    assert pending.action == "cancellation_pending"
    assert pending.review_reasons == ["Existing billing or shipments"]
    assert client.master_schedule_rows()[0].status == "CANCELLATION HOLD"
    with pytest.raises(StaleRecordError, match="cancellation hold"):
        RemoteScheduleStore(client).set_manual_status(line.entity_id, "", expected="")
    new_invoice = Invoice(invoice_number="EXTRA", purchase_order_id=order.entity_id, customer=order.customer)
    new_invoice.add_line_item(line.entity_id, line.part_number, line.revision, quantity_invoiced=1, price_each=1)
    with pytest.raises(ValueError, match="cancellation hold"):
        InvoiceStore.save(new_invoice, as_new=True)
    review = OrderAction("E2", "Employee Two", "Confirmed remaining balance", "CANCEL")
    with pytest.raises(ValueError, match="PO changed"):
        store.cancel_line(order.entity_id, line.entity_id, version, review, finalize=True)
    blockers, version = deletion.references(order.entity_id)
    assert "Recorded customer cancellation" in blockers
    final = store.cancel_line(order.entity_id, line.entity_id, version, review, finalize=True)
    assert (final.action, final.cancelled_quantity, final.employee_id) == ("cancelled", 4, "E2")
    assert store.action_history(order.entity_id) == [final, pending]
    assert client.master_schedule_rows()[0].status == "CANCELLED"
    assert store.load(order.entity_id) == order
    assert InvoiceStore.load(sample_invoice) == old_invoice


def test_remote_cancellation_of_unused_line_does_not_hold_other_lines(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    store = RemotePurchaseOrderStore(client)
    deletion = RemotePurchaseOrderDeletion(client)
    order = PurchaseOrder(po_number="API-CANCEL-UNUSED", customer="Sampleton")
    part = PartBuild(customer=order.customer, part_number="PART-A", revision="B")
    PartBuildStore.save(part)
    order.add_line_item("PART-A", "B", 3, "2027-01-15", part.entity_id)
    order.add_line_item("PART-B", "A", 4, "2027-01-18")
    store.save(order, as_new=True)
    first, second = order.line_items
    job_review = RemoteJobReviewStore(client)
    keys = order.entity_id, first.entity_id
    review = job_review.review_line(*keys)
    _, version = deletion.references(order.entity_id)
    with pytest.raises(ValueError, match="Enter a reason"):
        store.cancel_line(order.entity_id, first.entity_id, version, OrderAction("E1", "", " ", "CANCEL"))
    assert store.action_history(order.entity_id) == []
    entry = store.cancel_line(order.entity_id, first.entity_id, version, OrderAction("E1", "", "Withdrawn", "CANCEL"))
    assert (entry.action, entry.cancelled_quantity) == ("cancelled", 3)
    rows = {row.line_id: row for row in client.master_schedule_rows()}
    assert rows[first.entity_id].status == "CANCELLED" and not rows[first.entity_id].closed
    assert not rows[second.entity_id].cancellation_state
    with pytest.raises(StaleRecordError, match="has been cancelled"):
        RemoteScheduleStore(client).set_manual_status(first.entity_id, "BLANKET", expected="")
    with pytest.raises(ValueError, match="has been cancelled"):
        job_review.review_line(*keys)
    with pytest.raises(ValueError, match="changed since review"):
        job_review.save_reviewed(*keys, reviewed_version=review.version)
    assert job_review.review_order(order.entity_id).covered_lines == set()
    first.quantity = 1
    with pytest.raises(ValueError, match="cannot be edited"):
        store.save(order)


def test_po_builder_screen_saves_through_the_api(server, sample_invoice, monkeypatch):
    import tkinter as tk

    from po_builder import gui

    client = ApiClient(server.base_url, server.token)
    store = RemotePurchaseOrderStore(client)
    calls = []
    original_save = store.save
    monkeypatch.setattr(store, "save", lambda *args, **kwargs: calls.append(kwargs) or original_save(*args, **kwargs))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)

    def fail_dialog(title, message, **_kwargs):
        raise AssertionError(f"{title}: {message}")

    monkeypatch.setattr(gui.messagebox, "showerror", fail_dialog)
    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.POBuilderFrame(
            root,
            store=store,
            deletion=RemotePurchaseOrderDeletion(client),
            customer_store=RemoteCustomerStore(client),
        )
        screen.po_number_var.set("API-SCREEN-1")
        screen.customer_var.set("Sampleton")
        screen._save_po()
        assert screen.current_po_id
        assert calls == [{"as_new": True}]

        screen.date_received_var.set("2026-12-14")
        screen._save_po()
        assert calls == [{"as_new": True}, {"as_new": False}]
        assert store.load(screen.current_po_id).date_received == "2026-12-14"
    finally:
        root.destroy()


def test_remote_invoice_store_matches_the_local_store(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    store = RemoteInvoiceStore(client)

    assert store.list_summaries() == InvoiceStore.list_summaries()
    assert store.load(sample_invoice) == InvoiceStore.load(sample_invoice)
    assert store.load("missing") is None
    assert store.next_invoice_number("SMT", date(2026, 9, 2)) == InvoiceStore.next_invoice_number(
        "SMT", date(2026, 9, 2),
    )

    order = PurchaseOrder(po_number="API-INV-1", customer="Sampleton")
    line = order.add_line_item("PART-I", "A", 10, "2027-01-15", unit_price=262144.37)
    PurchaseOrderStore.save(order, as_new=True)
    invoice = Invoice(invoice_number="API-INV-1", date="2026-09-03", purchase_order_id=order.entity_id,
                      customer="Sampleton")
    invoice.add_line_item(line.entity_id, "PART-I", "A", quantity_invoiced=4, price_each=262144.37)
    draft_line_id = invoice.line_items[0].entity_id
    invoice_id = store.save(invoice, as_new=True)

    assert invoice.entity_id == invoice_id
    assert invoice.line_items[0].entity_id != draft_line_id
    assert store.load(invoice_id) == InvoiceStore.load(invoice_id) == invoice
    assert store.quantity_invoiced_for_line(line.entity_id) == 4
    assert store.quantity_invoiced_for_line(line.entity_id, exclude_invoice_id=invoice_id) == 0
    assert store.closeout_rows(invoice_id) == InvoiceStore.closeout_rows(invoice_id)

    duplicate = Invoice(invoice_number="API-INV-1", date="2026-09-03", purchase_order_id=order.entity_id,
                        customer="Sampleton")
    duplicate.add_line_item(line.entity_id, "PART-I", "A", quantity_invoiced=1, price_each=1.0)
    with pytest.raises(ValueError, match="already in use"):
        store.save(duplicate, as_new=True)
    duplicate.invoice_number = "API-INV-2"
    duplicate.line_items[0].quantity_invoiced = 7
    with pytest.raises(ValueError):
        store.save(duplicate, as_new=True)

    with pytest.raises(MissingInvoiceError):
        store.set_paid_date("missing", "2026-10-01")
    store.set_paid_date(invoice_id, "2026-10-01", expected=("", "", ""))
    with pytest.raises(StalePaymentError, match="changed on another PC"):
        store.set_paid_date(invoice_id, "", expected=("", "", ""))
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        store.set_paid_date(invoice_id, "10/01/2026")

    invoice.terms = "Net 45"
    with pytest.raises(PaidInvoiceError) as paid:
        store.save(invoice)
    assert paid.value.invoice_number == "API-INV-1"
    store.save(invoice, allow_paid=True)
    assert InvoiceStore.load(invoice_id).terms == "Net 45"
    assert InvoiceStore.load(invoice_id).paid_date == "2026-10-01"

    store.record_payment([invoice_id], "2026-10-02", "Check", "", expected_payments={
        invoice_id: ("2026-10-01", "", ""),
    })
    assert InvoiceStore.load(invoice_id).payment_method == "Check"
    with pytest.raises(PaymentConflictError, match="No payments were updated"):
        store.record_payment([invoice_id], "2026-10-03", "Check", "", expected_payments={
            invoice_id: ("2026-10-01", "", ""),
        })
    with pytest.raises(ValueError, match="payment method"):
        store.record_payment([invoice_id], "2026-10-03", "Barter")

    assert RemotePurchaseOrderStore(client).closed_line_ids() == PurchaseOrderStore.closed_line_ids()
    customers = RemoteCustomerStore(client)
    assert customers.for_record("invoices", invoice_id, "Sampleton") == CustomerStore.for_record(
        "invoices", invoice_id, "Sampleton",
    )
    with pytest.raises(ValueError, match="customer-linked"):
        customers.for_record("not_a_table", invoice_id)


def test_remote_invoice_deletion_matches_local_safeguards(server, sample_invoice, monkeypatch):
    from invoicing import deletion

    client = ApiClient(server.base_url, server.token)
    store = RemoteInvoiceStore(client)
    original = client.invoice(sample_invoice)

    blockers, version, closeout = store.deletion_references(sample_invoice)
    assert blockers == []
    assert not closeout

    def fail_snapshot(_target):
        raise OSError("Private server diagnostic")

    with monkeypatch.context() as patch:
        patch.setattr(deletion, "create_recovery_snapshot", fail_snapshot)
        patch.setattr(deletion, "create_postgresql_snapshot", fail_snapshot)
        with pytest.raises(ApiError, match="invoice was not deleted") as exc:
            store.delete_invoice(sample_invoice, version, confirmed_unissued_and_unshipped=True)
        assert exc.value.status == 503
        assert "Private server diagnostic" not in str(exc.value.detail)
        assert InvoiceStore.load(sample_invoice) is not None

    snapshot = store.delete_invoice(
        sample_invoice,
        version,
        confirmed_unissued_and_unshipped=True,
    )

    assert snapshot
    with pytest.raises(StaleRecordError, match="deleted"):
        client.save_invoice(original, baseline=original)
    assert InvoiceStore.load(sample_invoice) is None


def test_invoicing_screen_saves_and_marks_paid_through_the_api(server, sample_invoice, monkeypatch):
    import tkinter as tk

    from invoicing import gui

    client = ApiClient(server.base_url, server.token)
    store = RemoteInvoiceStore(client)
    calls = []
    original_save = store.save
    monkeypatch.setattr(store, "save", lambda *args, **kwargs: calls.append(kwargs) or original_save(*args, **kwargs))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)

    def fail_dialog(title, message, **_kwargs):
        raise AssertionError(f"{title}: {message}")

    monkeypatch.setattr(gui.messagebox, "showerror", fail_dialog)
    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.InvoicingFrame(
            root,
            store=store,
            purchase_order_store=RemotePurchaseOrderStore(client),
            customer_store=RemoteCustomerStore(client),
        )
        assert screen.open_invoice_id(sample_invoice)
        screen._set_paid_date("2026-10-01")
        assert InvoiceStore.load(sample_invoice).paid_date == "2026-10-01"

        screen.terms_var.set("Net 45")
        screen._save_invoice()
        assert calls == [{"as_new": False, "allow_paid": False}, {"as_new": False, "allow_paid": True}]
        saved = InvoiceStore.load(sample_invoice)
        assert (saved.terms, saved.paid_date) == ("Net 45", "2026-10-01")

        screen._clear_paid()
        assert InvoiceStore.load(sample_invoice).paid_date == ""
    finally:
        root.destroy()


def test_api_errors_are_reported_like_database_errors(server):
    from qms_common.database import DatabaseError

    with pytest.raises(DatabaseError, match="token"):
        ApiClient(server.base_url, "x" * 43).customer_summaries()


def test_sales_screen_lists_and_opens_customers_through_the_api(server, sample_invoice, monkeypatch):
    sales = pytest.importorskip("master_front_end.sales", reason="the Tk Sales screen is desktop-only")
    import tkinter as tk

    CustomerStore.save(Customer(name="Example", customer_code="EX"), as_new=True)
    CustomerStore.save(Customer(name="Former", inactive=True), as_new=True)
    CustomerStore.save(Customer(name="Supplier", is_customer=False, is_supplier=True), as_new=True)
    opened = []
    monkeypatch.setattr(sales, "CustomerStore", None)
    monkeypatch.setattr(sales, "open_file", opened.append)
    monkeypatch.setattr(sales.messagebox, "showerror", lambda title, message, **kw: pytest.fail(message))
    root = tk.Tk()
    root.withdraw()
    try:
        screen = sales.SalesFrame(root, store=RemoteCustomerStore(ApiClient(server.base_url, server.token)))
        assert [row["name"] for row in screen.customers.records] == ["Example"]
        screen.inactive_var.set(True)
        screen.refresh()
        assert [row["name"] for row in screen.customers.records] == ["Example", "Former"]
        example = next(row for row in screen.customers.records if row["name"] == "Example")
        screen.customers.tree.selection_set(example["id"])
        screen.open_folder()
        assert opened == [suite_database.get_database_path().parent / "Sales" / "Example"]
    finally:
        root.destroy()


def test_contact_registry_screen_saves_resolves_conflicts_and_deletes_through_the_api(
    server, sample_invoice, monkeypatch,
):
    import tkinter as tk

    from customer_registry import gui

    store = RemoteCustomerStore(ApiClient(server.base_url, server.token))
    remote_saves = []
    original_save = store.save
    monkeypatch.setattr(store, "save", lambda *a, **k: remote_saves.append(k) or original_save(*a, **k))
    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.CustomerRegistryFrame(root, store)
        screen.name_var.set("Sampleton")
        assert screen._save_customer()
        entity_id = screen.customer.entity_id
        assert screen.tree.exists(entity_id)
        assert remote_saves == [{"as_new": True}]

        elsewhere = CustomerStore.load(entity_id)
        elsewhere.city = "Theirs"
        CustomerStore.save(elsewhere)
        questions = []
        monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: questions.append(a) or True)
        screen.city_var.set("Mine")
        assert screen._save_customer()
        assert "changed by someone else" in questions[0][1]
        assert remote_saves[1:] == [{"as_new": False}, {"as_new": False, "overwrite": True}]
        assert CustomerStore.load(entity_id).city == "Mine"
        assert screen.tree.set(entity_id, "city") == "Mine"

        notices = []
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
        monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: notices.append(a))
        screen.tree.selection_set(entity_id)
        screen._delete_customer()
        assert "Mark it Inactive" in notices[0][1]
        assert CustomerStore.load(entity_id) is not None
    finally:
        root.destroy()


def test_postgresql_schedule_api_skips_sqlite_schema_setup(server, monkeypatch):
    calls = []

    monkeypatch.setattr("erp_api.app.database_backend", lambda: "postgresql")
    monkeypatch.setattr(
        ScheduleStore,
        "load_rows",
        lambda **kwargs: calls.append(kwargs) or [],
    )

    assert ApiClient(server.base_url, server.token).master_schedule_rows() == []
    assert calls == [{
        "include_closed": True,
        "include_components": True,
        "prepare": False,
    }]


def test_remote_part_build_store_round_trips_and_rejects_stale_saves(server, sample_invoice):
    remote = RemotePartBuildStore(ApiClient(server.base_url, server.token))
    build = PartBuild(
        customer="Sampleton",
        part_number="API-PART-1",
        revision="A",
        description="Part from the API",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=2.5, line_charge=1.25)],
        expense_lines=[ExpenseLine(name="Material", cost=3.75)],
    )

    entity_id = remote.save(build, as_new=True)

    assert build.entity_id == entity_id and build.loaded_version
    assert remote.load(entity_id) == PartBuildStore.load(entity_id)
    assert remote.list_summaries(include_obsolete=False) == [
        row for row in PartBuildStore.list_summaries(include_obsolete=False)
        if row["id"] == entity_id
    ]

    stale_copy = remote.load(entity_id)
    current_copy = PartBuildStore.load(entity_id)
    current_copy.description = "Updated elsewhere"
    PartBuildStore.save(current_copy)
    stale_copy.description = "Stale edit"
    with pytest.raises(StaleRecordError, match="changed after you opened it"):
        remote.save(stale_copy)
    assert PartBuildStore.load(entity_id).description == "Updated elsewhere"

    latest = remote.load(entity_id)
    with suite_database.open_connection() as connection:
        connection.execute("DELETE FROM part_builds WHERE id=?", (entity_id,))
    latest.description = "Edited after another computer deleted it"
    with pytest.raises(StaleRecordError, match="was deleted after you opened it"):
        remote.save(latest)
    assert PartBuildStore.load(entity_id) is None


def test_remote_part_build_rejects_duplicate_identity_and_resolves_assembly_components(server, sample_invoice):
    remote = RemotePartBuildStore(ApiClient(server.base_url, server.token))
    child = PartBuild(
        customer="Sampleton",
        part_number="API-COMPONENT",
        revision="A",
        expense_lines=[ExpenseLine(name="Material", cost=4.25)],
    )
    remote.save(child, as_new=True)

    assembly = PartBuild(
        customer="Sampleton",
        part_number="API-ASSEMBLY",
        revision="A",
        operation_lines=[OperationLine(op_type="Sub Component")],
        expense_lines=[
            ExpenseLine(
                name="Sub Component",
                linked_operation_id="",
                component_build_id=child.entity_id,
                component_quantity=3,
            ),
        ],
    )
    assembly.expense_lines[0].linked_operation_id = assembly.operation_lines[0].entity_id
    remote.save(assembly, as_new=True)
    loaded = remote.load(assembly.entity_id)
    assert loaded.part_cost(OperationRates(), load=remote.load) == 12.75

    duplicate = PartBuild(customer="Sampleton", part_number="API-COMPONENT", revision="A")
    with pytest.raises(ValueError, match="already exists"):
        remote.save(duplicate, as_new=True)


def test_remote_quote_store_round_trips_and_rejects_stale_or_duplicate_saves(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    remote = RemoteQuoteStore(client)
    quote = Quote(
        customer="Sampleton",
        quote_number="API-Q-1",
        part_number="API-PART",
        revision="A",
        part_cost_snapshot=12.5,
        value_add_cost_snapshot=10.0,
        non_value_add_cost_snapshot=2.5,
        quantity_tiers=[QuantityTier(quantity=10, markup_percent=40)],
        line_items=[
            QuoteLineItem(
                part_number="API-PART",
                revision="A",
                quantity=10,
                markup_percent_applied=40,
                price_each=16.5,
                extended_price=165,
                calculated_price_each=16.5,
            ),
        ],
    )

    entity_id = remote.save(quote, as_new=True)

    assert quote.updated_at
    assert remote.load(entity_id) == QuoteStore.load(entity_id)
    from quote_builder.history import list_history
    assert client.quote_history("api-part") == list_history("api-part")
    assert remote.find_line_item("Sampleton", "API-PART", "A", 10) == {
        "quote_number": "API-Q-1",
        "price_each": 16.5,
        "extended_price": 165.0,
    }
    assert client.quote_line_price("Sampleton", "API-PART", "A", 10) == {
        "quote_number": "API-Q-1",
        "price_each": "16.5",
        "extended_price": "165.0",
    }
    assert remote.find_latest_for_part("Sampleton", "API-PART", "A") == QuoteStore.load(entity_id)

    stale_copy = remote.load(entity_id)
    changed_copy = QuoteStore.load(entity_id)
    changed_copy.requested_by = "Updated elsewhere"
    QuoteStore.save(changed_copy)
    stale_copy.requested_by = "Stale edit"
    with pytest.raises(StaleRecordError, match="changed after you opened it"):
        remote.save(stale_copy)
    assert QuoteStore.load(entity_id).requested_by == "Updated elsewhere"

    duplicate = Quote(customer="Sampleton", quote_number="API-Q-1")
    with pytest.raises(ValueError, match="already has a quote"):
        remote.save(duplicate, as_new=True)
    with pytest.raises(ApiError) as missing:
        remote.save(Quote(entity_id="missing-quote"), as_new=False)
    assert missing.value.status == 404


def test_remote_quote_settings_and_follow_up_round_trip(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    settings = RemoteQuoteSettingsStore(client)
    settings.save_settings(0.25, "First\nSecond")
    assert settings.get_rounding_increment() == 0.25
    assert settings.get_closing_messages() == ("First", "Second")

    quote_store = RemoteQuoteStore(client)
    quote_id = quote_store.save(Quote(customer="Sampleton", quote_number="API-Q-FOLLOW"), as_new=True)
    follow_up = RemoteQuoteFollowUpStore(client)
    sent = follow_up.mark_sent(quote_id, date(2026, 11, 1))
    assert sent.sent_date == "2026-11-01"
    assert follow_up.get(quote_id) == sent
    follow_up.clear(quote_id)
    assert follow_up.get(quote_id).sent_date == ""


def test_schedule_quotes_and_calendar_refresh_after_api_follow_up_edit(server, sample_invoice, monkeypatch):
    import tkinter as tk

    from master_schedule.calendar_view import QUOTES
    from master_schedule.gui import MasterScheduleFrame

    client = ApiClient(server.base_url, server.token)
    quotes = RemoteQuoteStore(client)
    follow_ups = RemoteQuoteFollowUpStore(client)
    salesperson = Employee(name="Dana")
    EmployeeStore.save(salesperson)
    due = Quote(
        customer="Sampleton",
        quote_number="API-DUE",
        salesperson_id=salesperson.entity_id,
        line_items=[QuoteLineItem(part_number=part, quantity=quantity) for part, quantity in (
            ("Z", 1), ("A", 1), ("Z", 5),
        )],
    )
    due_id = quotes.save(due, as_new=True)
    closed_id = quotes.save(Quote(customer="Sampleton", quote_number="API-WON"), as_new=True)
    quotes.save(Quote(customer="Sampleton", quote_number="API-UNSENT"), as_new=True)
    sent = follow_ups.mark_sent(due_id, date(2000, 1, 1))
    follow_ups.save(closed_id, sent_date=sent.sent_date, follow_up_date="", status="Won")
    first, second = follow_ups.list_sent()
    assert first == {
        "quote_id": due_id, "quote_number": "API-DUE", "customer": "Sampleton",
        "salesperson_id": salesperson.entity_id, "salesperson": "Dana",
        "sent_date": sent.sent_date, "follow_up_date": sent.follow_up_date, "status": "Open",
        "parts": "Z, A",
    }
    assert (second["quote_id"], second["parts"], second["salesperson_id"]) == (closed_id, "", "")

    loaded = []
    load_quote = client.quote

    def tracked_quote(entity_id):
        loaded.append(entity_id)
        return load_quote(entity_id)

    monkeypatch.setattr(client, "quote", tracked_quote)
    root = tk.Tk()
    root.withdraw()
    try:
        screen = MasterScheduleFrame(
            root, schedule_rows_loader=client.master_schedule_rows,
            quote_store=quotes, quote_follow_up_store=follow_ups,
        )
        screen.calendar_view.mode_var.set(QUOTES)
        assert screen.notebook.tab(screen.quotes_view, "text") == "Quotes (1 due)"
        assert [reminder.record["quote_id"] for reminder in screen.calendar_view.groups] == [due_id]
        assert screen.quotes_view.tree.set(due_id, "parts") == "Z, A"

        dialog = screen.quotes_view.open_follow_up(due_id)
        assert dialog is not None and loaded == [due_id]
        dialog.status_var.set("Lost")
        assert dialog.save()
        dialog.close()

        assert follow_ups.get(due_id).status == "Lost"
        assert screen.notebook.tab(screen.quotes_view, "text") == "Quotes"
        assert not screen.quotes_view.tree.get_children()
        assert not screen.calendar_view.groups
    finally:
        root.destroy()


def test_invoicing_pricing_basis_uses_remote_quote_part_and_rate_stores(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    parts = RemotePartBuildStore(client)
    quotes = RemoteQuoteStore(client)
    rates = RemoteOperationRates(client)
    part = PartBuild(
        customer="Sampleton",
        part_number="API-INVOICE-PRICE",
        revision="A",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=6)],
    )
    parts.save(part, as_new=True)

    basis = find_pricing_basis(
        "Sampleton", part.part_number, part.revision,
        quote_store=quotes, part_store=parts, rates=rates,
    )

    assert basis.source == f"Part Build {part.part_number} Rev A (current costs)"
    assert basis.quote.part_build_id == part.entity_id
    assert basis.quote.pricing_value_add_cost > 0

    quotes.save(
        Quote(
            customer="Sampleton",
            quote_number="API-INVOICE-Q-1",
            part_number=part.part_number,
            revision=part.revision,
            part_build_id=part.entity_id,
            part_cost_snapshot=basis.quote.part_cost_snapshot,
            value_add_cost_snapshot=basis.quote.value_add_cost_snapshot,
            non_value_add_cost_snapshot=basis.quote.non_value_add_cost_snapshot,
        ),
        as_new=True,
    )
    quoted_basis = find_pricing_basis(
        "Sampleton", part.part_number, part.revision,
        quote_store=quotes, part_store=parts, rates=rates,
    )

    assert quoted_basis.source == "Quote API-INVOICE-Q-1 cost snapshot"


def test_remote_part_build_status_requires_current_version(server, sample_invoice):
    remote = RemotePartBuildStore(ApiClient(server.base_url, server.token))
    build = PartBuild(customer="Sampleton", part_number="API-PART-2", revision="B")
    remote.save(build, as_new=True)
    stale_version = build.loaded_version

    changed = PartBuildStore.load(build.entity_id)
    changed.description = "Changed elsewhere"
    PartBuildStore.save(changed)

    with pytest.raises(StaleRecordError, match="changed after you opened it"):
        remote.set_status(build.entity_id, "Obsolete", "Outdated", stale_version)
    assert PartBuildStore.load(build.entity_id).status == "Active"

    legacy = PartBuild(customer="Sampleton", part_number="API-LEGACY-STATUS", revision="A")
    PartBuildStore.save(legacy, as_new=True)
    with suite_database.open_connection() as connection:
        connection.execute("UPDATE part_builds SET edit_version='' WHERE id=?", (legacy.entity_id,))
    loaded = remote.load(legacy.entity_id)
    assert loaded.loaded_version == ""
    remote.set_status(legacy.entity_id, "Obsolete", "Legacy record", loaded.loaded_version)
    assert PartBuildStore.load(legacy.entity_id).status == "Obsolete"


def test_remote_part_build_deletion_checks_and_deletes_with_recovery_snapshot(server, sample_invoice):
    build = PartBuild(customer="Sampleton", part_number="API-DELETE-PART", revision="A")
    PartBuildStore.save(build, as_new=True)
    deletion = RemotePartBuildDeletion(ApiClient(server.base_url, server.token))

    blockers, expected_version = deletion.references(build.entity_id)
    assert blockers == []
    assert expected_version == build.loaded_version

    snapshot, folder = deletion.delete_unused(build.entity_id, expected_version)

    assert snapshot
    assert folder is None
    assert PartBuildStore.load(build.entity_id) is None


def test_remote_part_build_deletion_scans_registered_inspection_folder(server, sample_invoice, tmp_path):
    from part_builder.folders import ensure_part_build_folder
    from qms_common import document_store

    root = document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="Sampleton", customer_code="SMT"), as_new=True)
    build = PartBuild(customer="Sampleton", part_number="API-DELETE-WORKBOOK", revision="A")
    PartBuildStore.save(build, as_new=True)
    folder = ensure_part_build_folder(root, build)
    (folder / "inspection_plan.xlsx").write_bytes(b"saved inspection history")
    deletion = RemotePartBuildDeletion(ApiClient(server.base_url, server.token))

    blockers, expected_version = deletion.references(build.entity_id)
    assert any("Inspection/workbook file" in blocker for blocker in blockers)
    with pytest.raises(ValueError, match="cannot be deleted"):
        deletion.delete_unused(build.entity_id, expected_version)
    assert PartBuildStore.load(build.entity_id)


def test_remote_part_build_deletion_refuses_references_and_backup_failure(
    server, sample_invoice, monkeypatch,
):
    from part_builder import deletion as part_deletion
    from quote_builder.quote_model import Quote
    from qms_common.postgresql_backup import PostgreSQLBackupError

    build = PartBuild(customer="Sampleton", part_number="API-DELETE-BLOCKED", revision="B")
    PartBuildStore.save(build, as_new=True)
    quotes = RemoteQuoteStore(ApiClient(server.base_url, server.token))
    quotes.save(Quote(quote_number="API-DELETE-QUOTE", part_build_id=build.entity_id), as_new=True)
    deletion = RemotePartBuildDeletion(ApiClient(server.base_url, server.token))
    blockers, expected_version = deletion.references(build.entity_id)
    assert any(blocker.startswith("quotes: ") for blocker in blockers)
    with pytest.raises(ValueError, match="cannot be deleted"):
        deletion.delete_unused(build.entity_id, expected_version)
    assert PartBuildStore.load(build.entity_id)

    unused = PartBuild(customer="Sampleton", part_number="API-DELETE-BACKUP", revision="C")
    PartBuildStore.save(unused, as_new=True)
    unused_version = deletion.references(unused.entity_id)[1]

    def fail_snapshot(_target):
        raise PostgreSQLBackupError("Private server diagnostic")

    monkeypatch.setattr(part_deletion, "create_recovery_snapshot", fail_snapshot)
    monkeypatch.setattr(part_deletion, "create_postgresql_snapshot", fail_snapshot)
    with pytest.raises(ApiError, match="recovery snapshot") as error:
        deletion.delete_unused(unused.entity_id, unused_version)
    assert error.value.status == 503
    assert "Private server diagnostic" not in str(error.value.detail)
    assert PartBuildStore.load(unused.entity_id)


def test_remote_part_build_deletion_rejects_stale_confirmation_and_accepts_legacy_version(
    server, sample_invoice,
):
    deletion = RemotePartBuildDeletion(ApiClient(server.base_url, server.token))
    changed = PartBuild(customer="Sampleton", part_number="API-DELETE-STALE", revision="A")
    PartBuildStore.save(changed, as_new=True)
    old_version = deletion.references(changed.entity_id)[1]
    changed.description = "Changed after the confirmation screen opened"
    PartBuildStore.save(changed)

    with pytest.raises(ValueError, match="changed on another computer"):
        deletion.delete_unused(changed.entity_id, old_version)
    assert PartBuildStore.load(changed.entity_id)

    legacy = PartBuild(customer="Sampleton", part_number="API-DELETE-LEGACY", revision="A")
    PartBuildStore.save(legacy, as_new=True)
    with suite_database.open_connection() as connection:
        connection.execute("UPDATE part_builds SET edit_version='' WHERE id=?", (legacy.entity_id,))
    legacy_version = deletion.references(legacy.entity_id)[1]
    assert legacy_version == ""

    deletion.delete_unused(legacy.entity_id, legacy_version)
    assert PartBuildStore.load(legacy.entity_id) is None


def test_remote_part_build_deletion_reports_server_reasons(server, sample_invoice, monkeypatch):
    from part_builder import deletion as part_deletion
    from qms_common.database import DatabaseError
    from qms_common.document_store import DocumentStoreError

    deletion = RemotePartBuildDeletion(ApiClient(server.base_url, server.token))
    with pytest.raises(ValueError, match="no longer exists"):
        deletion.references("missing-part")
    with pytest.raises(ValueError, match="no longer exists"):
        deletion.delete_unused("missing-part", "")

    build = PartBuild(customer="Sampleton", part_number="API-DELETE-REASONS", revision="A")
    PartBuildStore.save(build, as_new=True)

    def attempts():
        return (lambda: deletion.references(build.entity_id),
                lambda: deletion.delete_unused(build.entity_id, build.loaded_version))

    def unavailable(_build):
        raise DocumentStoreError("The linked part folder is unavailable. Restore the folder/link.")

    def unreadable(_folder):
        raise PermissionError("Access is denied")

    def failed_snapshot(_target):
        raise DatabaseError("Could not create recovery snapshot: disk full")

    for name, failure, message in (
        ("document_folder", unavailable, "linked part folder is unavailable"),
        ("inspection_references", unreadable, "document folder for inspection history: Access is denied"),
    ):
        original = getattr(part_deletion, name)
        monkeypatch.setattr(part_deletion, name, failure)
        for attempt in attempts():
            with pytest.raises(ValueError, match=message):
                attempt()
        monkeypatch.setattr(part_deletion, name, original)

    monkeypatch.setattr(part_deletion, "create_recovery_snapshot", failed_snapshot)
    monkeypatch.setattr(part_deletion, "create_postgresql_snapshot", failed_snapshot)
    with pytest.raises(ApiError, match="not deleted. Could not create recovery snapshot: disk full") as error:
        deletion.delete_unused(build.entity_id, build.loaded_version)
    assert error.value.status == 503
    assert PartBuildStore.load(build.entity_id) is not None


def test_part_builder_screen_deletes_through_the_injected_api(server, sample_invoice, monkeypatch):
    import tkinter as tk

    from part_builder.gui import PartBuilderFrame

    client = ApiClient(server.base_url, server.token)
    store = RemotePartBuildStore(client)
    build = PartBuild(customer="Sampleton", part_number="API-SCREEN-DELETE", revision="A")
    store.save(build, as_new=True)
    root = tk.Tk()
    root.withdraw()
    messages = []
    monkeypatch.setattr("part_builder.gui.simpledialog.askstring", lambda *args, **kwargs: "DELETE")
    monkeypatch.setattr(
        "part_builder.gui.messagebox.showinfo",
        lambda title, message, **_kwargs: messages.append((title, message)),
    )
    try:
        screen = PartBuilderFrame(
            root,
            store=store,
            deletion=RemotePartBuildDeletion(client),
            rates=RemoteOperationRates(client),
        )
        root.update()
        assert screen._load_part_build(build.entity_id)
        screen._delete_part_build()

        assert store.load(build.entity_id) is None
        assert messages and messages[0][0] == "Part Deleted"
    finally:
        root.destroy()


def test_remote_employee_registry_round_trips_and_rejects_stale_saves(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    registry = RemoteEmployeeRegistryStore(client)
    employee = Employee(name="Alex", employee_number="EMP-API", pay_rate="25.50", notes="Line one\nLine two")

    assert registry.save(employee) == employee.entity_id and employee.updated_at
    assert registry.load(employee.entity_id) == EmployeeStore.load(employee.entity_id) == employee
    assert registry.load("missing") is None
    assert registry.list_employees() == EmployeeStore.list_employees()
    (choice,) = RemoteEmployeeStore(client).list_employees()
    assert (choice.name, choice.employee_number, choice.pay_rate) == ("Alex", "EMP-API", "")

    stale = registry.load(employee.entity_id)
    employee.job_title = "Machinist"
    registry.save(employee)
    stale.job_title = "Inspector"
    with pytest.raises(StaleRecordError, match="changed by someone else"):
        registry.save(stale)
    assert EmployeeStore.load(employee.entity_id).job_title == "Machinist"
    registry.save(stale, overwrite=True)
    assert EmployeeStore.load(employee.entity_id).job_title == "Inspector"
    with pytest.raises(ValueError, match="name is required"):
        registry.save(Employee())


def _certificate_pdf(path, contents=b"%PDF certificate"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def test_remote_certificate_classes_validate_links_protect_edits_and_handle_older_clients(server, sample_invoice, tmp_path):
    from dataclasses import asdict
    from qms_common import document_store

    document_store.setup_document_root(tmp_path / "Documents")
    client = ApiClient(server.base_url, server.token)
    store = RemoteCertificateStore(client)
    source = _certificate_pdf(tmp_path / "mill.pdf")
    store.change_class("add", "TITANIUM")
    store.change_class("add", "Grade 2", parent="TITANIUM")
    with pytest.raises(ValueError, match="already exists"):
        store.change_class("add", "grade 2", parent="TITANIUM")
    original = Certificate(cert_number="M-1", material_class="STEEL", material_subclass="Grade 2")
    with pytest.raises(ValueError, match="combination"):
        store.register(original, source)
    original.material_class = "TITANIUM"
    saved, _ = store.register(original, source)
    with pytest.raises(ValueError, match="in use"):
        store.change_class("remove", "Grade 2", parent="TITANIUM")
    with pytest.raises(ValueError, match="subclasses"):
        store.change_class("remove", "TITANIUM")
    store.change_class("rename", "TITANIUM", new_name="Ti")
    store.change_class("rename", "Grade 2", parent="Ti", new_name="GR2")
    assert store.class_choices()["Ti"] == ["GR2"]
    with pytest.raises(StaleCertificateError):
        store.save_metadata(saved)
    current = store.load(saved.entity_id)
    assert (current.material_class, current.material_subclass) == ("Ti", "GR2")
    legacy = asdict(current)
    del legacy["material_class"], legacy["material_subclass"]
    client._request("PUT", f"/v1/material-certificates/{saved.entity_id}", payload={**legacy, "notes": "Kept"})
    updated = store.load(saved.entity_id)
    assert (updated.material_class, updated.material_subclass, updated.notes) == ("Ti", "GR2", "Kept")
    updated.material_class = ""
    with pytest.raises(ValueError, match="combination"):
        store.save_metadata(updated)
    updated.material_subclass = ""
    store.save_metadata(updated)
    store.change_class("remove", "GR2", parent="Ti")
    store.change_class("remove", "Ti")
    assert "Ti" not in store.class_choices()


def test_remote_certificate_store_uploads_deduplicates_and_rejects_stale_saves(server, sample_invoice, tmp_path):
    from qms_common import document_store

    root = document_store.setup_document_root(tmp_path / "Documents")
    store = RemoteCertificateStore(ApiClient(server.base_url, server.token))
    source = _certificate_pdf(tmp_path / "incoming" / "mill cert.pdf")

    record, reused = store.register(
        Certificate(cert_number="C-1", supplier="Mill", material="304", heat_number="H1"), source,
    )
    assert not reused and record.file_path.startswith("200 MATERIAL CERTS/") and record.updated_at
    assert record == CertificateStore.load(record.entity_id)
    assert store.pdf(record).read_bytes() == source.read_bytes() and store.pdf(record).parent.is_relative_to(root)
    again, reused = store.register(Certificate(cert_number="Other"), _certificate_pdf(tmp_path / "renamed.pdf"))
    assert reused and again == record
    line, reused = store.register(
        Certificate(cert_number="C-1", supplier="Mill", material="316", heat_number="H2"), source,
        separate_material=True,
    )
    assert not reused and line.file_path == record.file_path and line.entity_id != record.entity_id
    with pytest.raises(ValueError, match="Material / Spec"):
        store.register(Certificate(cert_number="C-1"), source, separate_material=True)
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 1
    assert store.list_records() == CertificateStore.list_records()

    first, second = store.load(record.entity_id), store.load(record.entity_id)
    first.notes, first.is_finished = "Cut for job 100", True
    store.save_metadata(first)
    assert first.updated_at != second.updated_at
    second.notes = "Older screen"
    with pytest.raises(StaleCertificateError, match="changed by someone else"):
        store.save_metadata(second)
    assert CertificateStore.load(record.entity_id).notes == "Cut for job 100"
    assert [item.entity_id for item in store.list_records(available_only=True)] == [line.entity_id]
    with pytest.raises(ValueError, match="no longer in the registry"):
        store.load("missing")


def test_remote_certificate_registers_shared_folder_pdf_in_place(server, sample_invoice, tmp_path):
    from qms_common import document_store

    root = document_store.setup_document_root(tmp_path / "Documents")
    client = ApiClient(server.base_url, server.token)
    existing = _certificate_pdf(root / "200 MATERIAL CERTS" / "2024" / "old.pdf")

    record, reused = RemoteCertificateStore(client).register(Certificate(cert_number="OLD"), existing)
    assert not reused and record.file_path == "200 MATERIAL CERTS/2024/old.pdf"
    assert list((root / "200 MATERIAL CERTS").rglob("*.pdf")) == [existing]

    body = {"certificate": {"entity_id": "x", "cert_number": "X"}, "filename": "old.pdf",
            "sha256": "0" * 64, "existing_path": "200 MATERIAL CERTS/2024/old.pdf"}
    with pytest.raises(ApiError) as mismatch:
        client._request("POST", "/v1/material-certificates/register", payload=body)
    assert mismatch.value.status == 409 and "same document folder" in mismatch.value.detail["message"]
    for path in ("../outside.pdf", "Inspection/old.pdf"):
        with pytest.raises(ApiError) as refused:
            client._request("POST", "/v1/material-certificates/register", payload={**body, "existing_path": path})
        assert refused.value.status in (400, 409)
    assert [item.entity_id for item in CertificateStore.list_records()] == [record.entity_id]


def test_local_api_only_reads_the_saw_certificate_link_for_quality_builder(server, sample_invoice, tmp_path):
    from material_certificates.job_links import JobCertificateStore
    from material_certificates.persistence import CertificateStore
    from qms_common import document_store

    document_store.setup_document_root(tmp_path / "Documents")
    client = ApiClient(server.base_url, server.token)
    jobs = RemoteJobCertificates(client)
    record, _ = CertificateStore.register(Certificate(cert_number="SAW-1", heat_number="H9"), _certificate_pdf(tmp_path / "saw.pdf"))
    assert jobs.for_inspection_record("line-1") is None
    link, created = JobCertificateStore.attach(
        job_id="job-1", record_id="line-1", traveler_id="traveler-1", certificate_id=record.entity_id,
        expected_version=record.updated_at, actor_id="a-1", actor_name="Pat", actor_role="shop_floor",
        checks_passed=("traveler_current",),
    )
    assert created and jobs.for_inspection_record("line-1") == link
    assert (link.heat_number, link.attached_by_name) == ("H9", "Pat")
    # Phone attach needs signed-in accounts, so the single-user local API never offers it.
    for path in ("lookup-traveler", "lookup-certificate", ""):
        with pytest.raises(ApiError) as error:
            client._request("POST", f"/v1/job-certificates/{path}".rstrip("/"), payload={"scan": "x"})
        assert error.value.status in (404, 405)


def test_certificate_screen_registers_and_saves_through_the_api(server, sample_invoice, tmp_path, monkeypatch):
    import tkinter as tk
    from material_certificates import gui
    from qms_common import document_store

    document_store.setup_document_root(tmp_path / "Documents")
    client = ApiClient(server.base_url, server.token)
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, message, **_kwargs: errors.append(message))
    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.CertificateRegistryFrame(
            root, store=RemoteCertificateStore(client), supplier_store=RemoteCustomerStore(client),
        )
        screen.variables["cert_number"].set("SCREEN-1")
        screen.variables["material"].set("4140")
        screen.path.set(str(_certificate_pdf(tmp_path / "screen.pdf")))
        screen.save()
        assert errors == [] and screen.current is not None
        saved = CertificateStore.load(screen.current.entity_id)
        assert (saved.cert_number, saved.material) == ("SCREEN-1", "4140")

        elsewhere = CertificateStore.load(saved.entity_id)
        elsewhere.notes = "Saved on another PC"
        CertificateStore.save_metadata(elsewhere)
        screen.variables["notes"].set("This screen's edit")
        screen.save()
        assert errors and "changed by someone else" in errors[-1]
        assert CertificateStore.load(saved.entity_id).notes == "Saved on another PC"
    finally:
        root.destroy()


def test_remote_time_sessions_round_trip_and_report_overlaps(server, sample_invoice):
    sessions = RemoteSessionStore(ApiClient(server.base_url, server.token))
    employee = Employee(name="Sam")
    EmployeeStore.save(employee)
    day = date(2026, 10, 17)
    first = WorkSession(employee_id=employee.entity_id, start="2026-10-17T09:00", end="2026-10-17T11:30",
                        notes="Setup")

    assert sessions.save(first) == first.entity_id
    assert sessions.load(first.entity_id) == SessionStore.load(first.entity_id) == first
    assert sessions.load("missing") is None
    assert sessions.list_sessions(employee.entity_id, day, day) == [first]
    assert sessions.list_sessions("", day, day) == []
    with pytest.raises(ValueError, match="Overlaps an existing session"):
        sessions.save(WorkSession(employee_id=employee.entity_id, start="2026-10-17T11:00", end="2026-10-17T12:00"))
    with pytest.raises(ValueError, match="End must be after start"):
        sessions.save(WorkSession(employee_id=employee.entity_id, start="2026-10-17T12:00", end="2026-10-17T11:00"))

    sessions.delete(first.entity_id)
    assert SessionStore.load(first.entity_id) is None
    with pytest.raises(ValueError, match="no longer exists"):
        sessions.delete(first.entity_id)


def test_remote_checked_time_save_refuses_stale_and_missing_baselines(server, sample_invoice):
    from dataclasses import replace

    sessions = RemoteSessionStore(ApiClient(server.base_url, server.token))
    employee = Employee(name="Time Draft")
    EmployeeStore.save(employee)
    original = WorkSession(employee_id=employee.entity_id, start="2026-10-17T09:00", end="2026-10-17T10:00")
    sessions.save_checked(original, None)
    changed = replace(original, notes="Changed elsewhere")
    sessions.save(changed)
    with pytest.raises(ValueError, match="changed or was deleted"):
        sessions.save_checked(replace(original, notes="Old draft"), original)
    assert sessions.load(original.entity_id) == changed
    with pytest.raises(ValueError, match="changed or was deleted"):
        sessions.save_checked(original, None)
    sessions.delete(original.entity_id)
    with pytest.raises(ValueError, match="changed or was deleted"):
        sessions.save_checked(original, changed)
    assert sessions.load(original.entity_id) is None


def test_remote_operation_rates_preserve_values_and_use_server_work_centers(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)
    local = OperationRates()
    expected = local.load()
    remote = RemoteOperationRates(client)

    assert remote.load() == expected
    assert remote.work_center_choices() == client.part_builder_work_centers()

    shop_rate, operations = expected
    first = operations[0]
    operations[0] = OperationRate(
        **{
            **first.__dict__,
            "min_charge": 12.34,
            "standard_line_charge": 5.67,
        }
    )
    remote.save(shop_rate, operations)

    assert OperationRates().load() == (shop_rate, operations)


def test_wrong_token_is_rejected(server):
    with pytest.raises(ApiError, match="token"):
        ApiClient(server.base_url, "x" * 43).health()


def test_unexpected_host_header_is_rejected(server):
    request = Request(
        server.base_url + "/health",
        headers={CONTRACT_HEADER: str(CONTRACT), "Authorization": f"Bearer {server.token}", "Host": "attacker.example"},
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=5)
    assert error.value.code == 400


def test_short_tokens_are_refused():
    with pytest.raises(ValueError):
        create_app("too-short")


def test_quality_builder_production_lookups_match_the_local_database(server, sample_invoice):
    from inspection_front_end.stores import LocalProductionLookups
    from erp_api.client import RemoteProductionLookups

    client = ApiClient(server.base_url, server.token)
    review = RemoteJobReviewStore(client)
    build = PartBuild(customer="Sampleton", part_number="QB-API", revision="A",
                      operation_lines=[OperationLine(op_type="Mill", description="Mill", total_minutes=5)])
    PartBuildStore.save(build)
    po = PurchaseOrder(po_number="QB-API", customer=build.customer)
    line = po.add_line_item(build.part_number, build.revision, 4, "2026-12-01", build.entity_id)
    PurchaseOrderStore.save(po)
    keys = po.entity_id, line.entity_id
    job, traveler = review.save_reviewed(*keys, reviewed_version=review.review_line(*keys).version)
    remote, local = RemoteProductionLookups(client), LocalProductionLookups()

    assert remote.line_summaries() == local.line_summaries()
    assert remote.production_order_summaries() == local.production_order_summaries()
    assert remote.load_production_order(po.entity_id) == local.load_production_order(po.entity_id)
    assert remote.load_line(*keys) == local.load_line(*keys)
    assert remote.source_version(*keys) == local.source_version(*keys)
    assert remote.require_current(traveler.entity_id) == (job, traveler)
    assert remote.job(job.entity_id) == job
    assert remote.top_level_job(job.entity_id) == job
    assert remote.child_jobs(job.entity_id) == local.child_jobs(job.entity_id) == []
    assert remote.travelers_for_job(job.entity_id) == [traveler]
    assert remote.job("missing") is None and remote.top_level_job("missing") is None
    with pytest.raises(ValueError):
        remote.load_line(po.entity_id, "missing")
    with pytest.raises(ValueError):
        remote.require_current("missing")


def test_quality_builder_metrology_lookups_through_api(server, sample_invoice):
    from inspection_front_end.modules.asset_traceability import AssetEvidence
    from inspection_front_end.stores import LocalMetrologyLookups
    from erp_api.client import RemoteMetrologyLookups

    remote = RemoteMetrologyLookups(ApiClient(server.base_url, server.token))
    assert remote.inspection_methods() == LocalMetrologyLookups().inspection_methods()
    if suite_database.database_backend() != "sqlite":
        # The Metrology schema is not PostgreSQL-ready yet, so no assets can be listed.
        assert remote.asset_options() == []
        assert remote.same_asset("A", "tool") is False
        with pytest.raises(ValueError, match="No Metrology asset inventory"):
            remote.asset_evidence("A", "2026-06-01", "Caliper")
        return
    from inspection_tools import db as metrology_db

    with suite_database.open_connection() as connection:
        metrology_db.initialize_schema(connection)
        metrology_db.has_inventory_schema(connection)
        connection.execute(
            "INSERT INTO inspection_tools (id,name,category,asset_tag,status,created_at,updated_at) "
            "VALUES ('tool-a','Gauge A','Caliper','A','serviceable','2026-01-01','2026-01-01')"
        )
        connection.execute(
            "INSERT INTO calibration_events (id,tool_id,performed_on,next_due_on,certificate_number,created_at) "
            "VALUES ('event-a','tool-a','2026-01-01','2099-01-01','CERT-A','2026-01-01')"
        )

    assert [option["tag"] for option in remote.asset_options()] == ["A"]
    assert remote.asset_evidence("a", "2026-06-01", "Caliper") == AssetEvidence(
        name="Gauge A", event_id="event-a", certificate_number="CERT-A", asset_id="tool-a", current_tag="A",
    )
    assert remote.same_asset("A", "tool-a") and not remote.same_asset("A", "other")
    with pytest.raises(ValueError, match="requires 'Micrometer'"):
        remote.asset_evidence("A", "2026-06-01", "Micrometer")


def test_metrology_inventory_and_calibration_records_round_trip_through_api(server, sample_invoice, tmp_path):
    import fitz
    from inspection_tools import db as metrology_db
    from qms_common.document_store import setup_document_root

    setup_document_root(tmp_path / "ERP Documents")
    client = ApiClient(server.base_url, server.token)
    store = RemoteMetrologyStore(client)
    values = {
        "name": "API Caliper", "category": "Caliper", "manufacturer": "Acme", "model": "C-1",
        "serial_number": "API-001", "asset_tag": None, "description": None,
        "calibration_interval_days": 365, "last_calibrated_on": None, "next_calibration_due_on": None,
        "status": "serviceable", "range_min": 0.0, "range_max": 150.0, "range_unit": "mm",
    }

    tool = store.add_tool(values)
    assert tool.asset_tag == "TAG-CAL-0001"
    assert store.list_tools() == [tool]
    assert store.find_tool_by_asset_tag("tag-cal-0001") == tool
    assert store.get_tool(tool.id) == tool
    assert store.preview_asset_tag("Caliper") == "TAG-CAL-0002"

    updated_values = {**tool.to_dict(), "description": "Updated over API"}
    updated = store.update_tool(tool.id, updated_values, expected_updated_at=tool.updated_at)
    assert updated.description == "Updated over API"
    with pytest.raises(RuntimeError, match="changed on another computer"):
        store.update_tool(tool.id, updated_values, expected_updated_at=tool.updated_at)

    pdf = tmp_path / "calibration.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), "Calibration certificate")
        document.save(pdf)
    event = store.record_calibration_event(
        tool.id,
        {"performed_on": date(2026, 12, 1), "next_due_on": date(2027, 12, 1),
         "performed_by": "Vendor", "certificate_number": "CERT-API", "offset_notes": None, "notes": "Verified"},
        pdf,
    )
    assert event in store.list_calibration_events(tool.id)
    assert store.get_calibration_event(event.id) == event
    assert event.certificate_path
    assert (tmp_path / "ERP Documents" / event.certificate_path).is_file()
    assert store.get_tool(tool.id).next_calibration_due_on == date(2027, 12, 1)

    settings = store.get_tag_settings()
    assert store.set_prefix("QC", expected=settings.prefix) == "QC"
    with pytest.raises(RuntimeError, match="changed to"):
        store.set_prefix("OLD", expected=settings.prefix)
    assert store.set_type_code("Caliper", "QCL", expected="CAL") == "QCL"
    assert next(row for row in store.list_type_codes() if row.category == "Caliper").code == "QCL"

    lists = store.load_lookup_lists()
    categories = [*lists["categories"], "Optical Comparator"]
    store.set_lookup_list("categories", categories, expected=lists["categories"])
    with pytest.raises(RuntimeError, match="changed on another computer"):
        store.set_lookup_list("categories", lists["categories"], expected=lists["categories"])
    assert "Optical Comparator" in store.load_lookup_lists()["categories"]

    # The API setup initializes the same backend-neutral schema used by the desktop store.
    with metrology_db.open_connection() as connection:
        assert metrology_db.find_tool_by_asset_tag(connection, "tag-cal-0001").id == tool.id
        legacy_tool = metrology_db.add_tool(
            connection, {
                **values, "name": "Legacy Gauge", "serial_number": "LEG-003", "asset_tag": "LEG-0003",
            },
        )
    store.retag_legacy_tools({str(legacy_tool.id): "LEG-0003"})
    alias_match = store.find_tool_by_asset_tag("leg-0003")
    assert alias_match is not None and alias_match.id == legacy_tool.id
    with metrology_db.open_connection() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="reserved"):
            metrology_db.add_tool(connection, {**values, "asset_tag": "leg-0003"})
        with pytest.raises(sqlite3.IntegrityError, match="already assigned"):
            metrology_db.add_tool(connection, {**values, "asset_tag": "tag-cal-0001"})


def test_material_plans_and_purchase_order_import_round_trip_through_api(server, sample_invoice):
    from erp_api.client import RemoteMaterialPlannerStore
    from material_planner.model import MaterialPlan, PlanLine

    order = PurchaseOrder(po_number="MP-API-1", customer="Sampleton")
    order.add_line_item("MP-100", "A", 3, "2026-12-30")
    PurchaseOrderStore.save(order)
    store = RemoteMaterialPlannerStore(ApiClient(server.base_url, server.token))
    plan = MaterialPlan(name="Weekly Material Plan", lines=[
        PlanLine(part_number="MP-100", revision="A", customer="Sampleton", material="316L", max_cut_in=1.5),
    ])

    store.save(plan)
    assert store.load(plan.entity_id) == plan
    assert any(row["id"] == plan.entity_id for row in store.list_summaries())
    assert store.remembered_material("mp-100", "a") == "316L"
    assert "316L" in store.material_suggestions()
    (imported,) = store.lines_from_purchase_order(order.entity_id)
    assert imported.source_line_id == order.line_items[0].entity_id
    assert imported.material == "316L"

    result = store.add_order_lines_to_plan(
        "weekly material plan", [(order.entity_id, order.line_items[0].entity_id)], material="4140",
    )
    assert result["saved"] and not result["created"] and result["plan_id"] == plan.entity_id
    assert result["added"][0].material == "4140"
    assert len(store.load(plan.entity_id).lines) == 2
    assert store.remembered_material("MP-100", "A") == "4140"

    store.delete(plan.entity_id)
    assert not any(row["id"] == plan.entity_id for row in store.list_summaries())


def test_tooling_library_crud_and_fusion_import_round_trip_through_api(server, sample_invoice):
    from erp_api.client import RemoteToolingStore
    from tooling_library.churn import ChurnProfile, WearLine
    from tooling_library.fusion import FusionTool
    from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
    from tooling_library.persistence import ToolingStore

    store = RemoteToolingStore(ApiClient(server.base_url, server.token))
    item = ToolItem(description="Remote end mill", suppliers=[
        SupplierPrice(supplier="Sampleton", supplier_part="EM-100", price=24, is_preferred=True),
    ])
    store.save_item(item)
    assert store.items()[item.entity_id] == item

    assembly = ToolAssembly(name="Remote tool", machine="Remote Mill", tool_number=3, components=[
        Component(item_id=item.entity_id, role="Cutter"),
    ])
    store.save_assembly(assembly)
    assert store.assemblies() == ToolingStore.assemblies()
    assert store.usage()[item.entity_id] == 1
    assert "Remote Mill" in store.machines()
    machine = store.find_machine("Remote Mill")
    assert machine is not None and machine.entity_id == store.assemblies()[0].machine_id
    with pytest.raises(ValueError, match="used in 1 tool assembly"):
        store.delete_item(item.entity_id)

    store.add_type("Remote Cutter", False)
    store.add_series("Remote Cutter", "Series A")
    store.update_type("Remote Cutter", "Remote End Mill", False)
    assert store.stored_series()["Remote End Mill"] == ["Series A"]
    store.rename_series("Remote End Mill", "Series A", "Series B")
    assert store.stored_series()["Remote End Mill"] == ["Series B"]
    store.remove_series("Remote End Mill", "Series B")
    store.remove_type("Remote End Mill")

    profile = ChurnProfile(name="Remote Profile", lines=[
        WearLine(description="Remote insert", unit_cost=2, life_minutes=60, usage_percent=20),
    ])
    store.save_profile(profile)
    assert store.profiles() == [profile]
    store.delete_profile(profile.entity_id)

    fusion_item = ToolItem(item_type="End Mill", description="Fusion end mill", fusion_type="flat end mill")
    fusion = FusionTool("fusion-guid-1", "Fusion tool", fusion_item, None, 7, 0.75)
    preview = store.preview_import([fusion], "Remote Fusion Mill")
    assert preview.count("Assembly", "New") == 1
    applied = store.apply_import([fusion], "Remote Fusion Mill")
    assert applied.count("Assembly", "New") == 1
    imported_assembly = next(row for row in store.assemblies() if row.fusion_guid == fusion.guid)
    store.delete_assembly(imported_assembly.entity_id)
    store.delete_assembly(assembly.entity_id)
    store.delete_item(item.entity_id)


def test_tooling_type_and_series_names_with_slashes_can_be_renamed_and_removed(server, sample_invoice):
    from erp_api.client import RemoteToolingStore

    store = RemoteToolingStore(ApiClient(server.base_url, server.token))
    store.add_type("1/4 Shank", False)
    store.add_series("1/4 Shank", "Drill/Mill")
    store.update_type("1/4 Shank", "3/8 Shank", False)
    store.rename_series("3/8 Shank", "Drill/Mill", "Mill/Drill")
    assert store.stored_series()["3/8 Shank"] == ["Mill/Drill"]
    store.remove_series("3/8 Shank", "Mill/Drill")
    store.remove_type("3/8 Shank")
    assert "3/8 Shank" not in store.custom_types()


def test_bank_upload_filenames_stay_inside_the_temporary_folder(server, sample_invoice):
    from fastapi import HTTPException

    from erp_api.app import _finance_filename

    assert _finance_filename(r"C:\Users\me\statement.csv") == "statement.csv"
    assert _finance_filename("D:statement.csv") == "statement.csv"
    for name in ("..", "a\\..", "C:", "statement.csv:hidden"):
        with pytest.raises(HTTPException) as caught:
            _finance_filename(name)
        assert caught.value.status_code == 400
    with pytest.raises(ApiError) as rejected:
        ApiClient(server.base_url, server.token)._request("POST", "/v1/finance/reconciliation/import", payload={
            "account_id": "checking", "preview": {}, "csv_filename": "..", "csv_base64": "eA==",
        })
    assert rejected.value.status == 400
