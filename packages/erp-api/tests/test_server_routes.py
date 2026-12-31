"""Shared business routes on a server (batch A): which routes are served, role checks, the audit of
saved changes, what Shop Floor may see, and the route-list checks made when the server starts.

Later batches of screens get their own test_server_<group>.py files, so the parallel runner can
spread them across processes.
"""

import json
from types import SimpleNamespace

import pytest

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerStore
from erp_api import accounts, server_routes
from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError, RemoteCustomerStore
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common.database import DatabaseError
from tooling_library.churn import ChurnProfile, WearLine

from erp_api_testkit import OWNER_PASSWORD, raw_request, role_client, serving, set_role_permissions, shop_and_office


CONTACTS_SCREEN = frozenset({"customer_registry"})
JOBS_SCREEN = frozenset({"job_traveler"})
# Accounts without a linked employee get no Time Tracker (see test_server_shop_floor.py).
SHOP_MODULES = ["inspection_front_end", "job_traveler", "master_schedule"]
OFFICE_MODULES = sorted(server_routes.SERVER_MODULES - {server_routes.TIME})


@pytest.fixture
def contacts_api_url(auth_database, monkeypatch):
    """A server that serves only Customer Registry reads and edits through the shared server gate."""
    monkeypatch.setattr(server_routes, "SERVER_ROUTES", {
        ("GET", "/v1/customers"): CONTACTS_SCREEN,
        ("GET", "/v1/customers/{entity_id}"): CONTACTS_SCREEN,
        ("PUT", "/v1/customers/{entity_id}"): CONTACTS_SCREEN,
    })
    monkeypatch.setattr(server_routes, "NO_PRICE_VIEWS", {})
    with serving(create_app(None)) as url:
        yield url


def test_server_serves_only_the_shared_routes_on_its_list(auth_api_url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    office, _ = role_client(auth_api_url, owner, "office", "office")

    assert raw_request(auth_api_url, "GET", "/v1/finance/accounts-payable", token=office._token)[0] == 404
    assert office.current_user()["modules"] == OFFICE_MODULES
    assert owner.current_user()["modules"] == []


def test_listed_server_routes_need_the_screen_and_audit_each_saved_change(contacts_api_url, monkeypatch):
    url = contacts_api_url
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(url)
    owner.login("owner", OWNER_PASSWORD)
    shop, _ = role_client(url, owner, "shop", "shop_floor")
    office, office_account = role_client(url, owner, "office", "office")
    customer_id = CustomerStore.save(Customer(name="Sampleton", customer_code="SMP"), as_new=True)

    for client, status in ((owner, 403), (shop, 403)):  # setup administrators need a business role too
        with pytest.raises(ApiError) as error:
            RemoteCustomerStore(client).list_summaries()
        assert error.value.status == status
    assert error.value.detail == "Your business role cannot use this screen on the server."
    assert shop.current_user()["modules"] == SHOP_MODULES
    assert office.current_user()["modules"] == OFFICE_MODULES

    contacts = RemoteCustomerStore(office)
    history = owner.auth_audit_history()
    assert [summary["id"] for summary in contacts.list_summaries()] == [customer_id]
    edited = contacts.load(customer_id)
    assert owner.auth_audit_history() == history

    edited.city = "Toledo"
    contacts.save(edited)
    assert CustomerStore.load(customer_id).city == "Toledo"
    saved = [entry for entry in owner.auth_audit_history() if entry not in history]
    assert [(entry.action, entry.target_id, entry.actor_id) for entry in saved] == [
        ("PUT /v1/customers/{entity_id}", f"/v1/customers/{customer_id}", office_account.account_id),
    ]
    with pytest.raises(ApiError) as error:
        contacts.delete(customer_id)
    assert error.value.status == 405
    assert CustomerStore.load(customer_id) is not None

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    history = owner.auth_audit_history()
    edited = contacts.load(customer_id)
    edited.city = "Lost"
    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError) as error:
            contacts.save(edited)
    assert error.value.status == 503
    assert CustomerStore.load(customer_id).city == "Toledo"
    assert owner.auth_audit_history() == history


def test_a_role_without_prices_is_refused_a_screen_nobody_has_checked_for_prices(contacts_api_url):
    url = contacts_api_url
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(url)
    owner.login("owner", OWNER_PASSWORD)
    customer_id = CustomerStore.save(Customer(name="Sampleton", customer_code="SMP", city="Toledo"), as_new=True)
    # A shop's own role can open Customer Registry without prices; no no-price view says what it may see.
    set_role_permissions("shop_floor", {"customer_registry", "make_changes"})
    shop, _ = role_client(url, owner, "shop", "shop_floor")
    for path in ("/v1/customers", f"/v1/customers/{customer_id}"):
        assert raw_request(url, "GET", path, token=shop._token)[:2] == (403, {"detail": server_routes.NEEDS_PRICES})
    office, _ = role_client(url, owner, "office", "office")
    assert RemoteCustomerStore(office).load(customer_id).city == "Toledo"


@pytest.fixture
def priced_order(auth_database, tmp_path, monkeypatch):
    """A contact with people on file, a costed part build, and a priced PO line for it."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    CustomerStore.save(Customer(
        name="Sampleton", customer_code="SMP", street_address="1 Main St", city="Toledo", phone="555-0100",
        default_terms="Net 30", contacts=[Contact(name="Pat Buyer", email="pat@example.com")],
    ), as_new=True)
    build = PartBuild(
        customer="Sampleton", part_number="P100", revision="A",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=7, line_charge=42.5)],
        expense_lines=[ExpenseLine(name="Bar stock", cost=12.25, cost_per_package=3.5, cost_per_container=1.5)],
        tooling_churn=[ChurnProfile(name="Mill wear", lines=[
            WearLine(description="End mill", unit_cost=30, life_minutes=600, usage_percent=80),
        ])],
    )
    PartBuildStore.save(build)
    order = PurchaseOrder(customer="Sampleton", po_number="PRICED")
    line = order.add_line_item("P100", "A", 8, "2026-10-15", build.entity_id, unit_price=75.25)
    PurchaseOrderStore.save(order)
    return SimpleNamespace(build=build, order=order, line=line)


def test_shop_floor_reads_jobs_and_board_details_without_prices_or_contact_details(
    auth_api_url, priced_order, monkeypatch,
):
    url = auth_api_url
    _owner, shop, office = shop_and_office(url)
    order, line = priced_order.order, priced_order.line
    reads = {
        "order": ("GET", f"/v1/purchase-orders/{order.entity_id}", None),
        "build": ("GET", f"/v1/part-builds/{priced_order.build.entity_id}", None),
        "review": ("GET", f"/v1/job-review/orders/{order.entity_id}", None),
        "batch": ("POST", f"/v1/job-review/orders/{order.entity_id}/batch-preview", None),
        "preview": ("POST", f"/v1/job-review/orders/{order.entity_id}/lines/{line.entity_id}/preview", {}),
        "contact": ("GET", "/v1/customers/lookup?name=Sampleton", None),
    }

    def read(client):
        answers = {}
        for name, (method, path, body) in reads.items():
            status, answers[name], _ = raw_request(url, method, path, token=client._token, body=body)
            assert status == 200, (name, answers[name])
        return answers

    full, shown = read(office), read(shop)
    assert full["order"]["line_items"][0]["unit_price"] == "75.25"
    assert full["build"]["tooling_churn"][0]["lines"][0]["unit_cost"] == 30
    assert full["contact"]["city"] == "Toledo" and full["contact"]["contacts"][0]["name"] == "Pat Buyer"
    expected = json.loads(json.dumps(full))
    for answer in (expected["order"], expected["review"]["order"], expected["preview"]["order"],
                   expected["batch"]["order"]):
        answer["line_items"][0]["unit_price"] = None
    for answer in (expected["build"], expected["preview"]["build"]):
        assert answer["operation_lines"][0]["line_charge"] != "0" and answer["expense_lines"][0]["cost"] != "0"
        answer["operation_lines"][0]["line_charge"] = "0"
        answer["expense_lines"][0].update(cost="0", cost_per_package="0", cost_per_container="0")
        answer["tooling_churn"][0]["lines"][0]["unit_cost"] = None
    expected["contact"].update(
        street_address="", city="", state="", zip_code="", phone="", email="", default_terms="", contacts=[],
    )
    for answer in (shown, expected):  # Each preview proposes the new job and traveler with fresh ids.
        for proposed in ("tree", "job", "traveler"):
            answer["preview"].pop(proposed)
    assert shown == expected  # Everything else, including the review stamp, is unchanged.

    # Shop Floor still cannot open office screens or the Schedule's Office parts.
    for path in ("/v1/customers", "/v1/invoices", "/v1/quotes/follow-ups", "/v1/purchase-orders"):
        assert raw_request(url, "GET", path, token=shop._token)[0] == 403, path

    def unreadable(*_args):
        raise ValueError("The answer has no line_items field.")

    monkeypatch.setattr(server_routes, "blanked", unreadable)
    status, data, _ = raw_request(url, "GET", reads["order"][1], token=shop._token)
    assert (status, data) == (500, {"detail": "The server could not prepare this answer for your role."})
    assert raw_request(url, "GET", reads["order"][1], token=office._token)[1] == full["order"]


_ORDER = "/v1/purchase-orders/{entity_id}"


@pytest.mark.parametrize(("listed", "views", "problem"), [
    ({("GET", "/v1/no-such-route"): CONTACTS_SCREEN}, {}, "do not exist"),
    ({("GET", "/v1/master-schedule/rows"): frozenset({"master_schedule"})}, {}, "already answered"),
    ({("GET", "/v1/settings/company"): CONTACTS_SCREEN}, {}, "already answered"),  # Setup router
    ({("GET", _ORDER): JOBS_SCREEN}, {}, "Say what a role without prices may see"),
    ({("GET", _ORDER): CONTACTS_SCREEN}, {("GET", _ORDER): {}}, "no price-free screen calls"),
    ({("GET", _ORDER): JOBS_SCREEN}, {("GET", _ORDER): {"line_items[].price": None}}, "unknown field"),
    ({("GET", _ORDER): JOBS_SCREEN}, {("GET", _ORDER): {"po_number[].text": None}}, "non-list"),
])
def test_server_route_lists_are_checked_when_the_server_starts(auth_database, monkeypatch, listed, views, problem):
    monkeypatch.setattr(server_routes, "SERVER_ROUTES", listed)
    monkeypatch.setattr(server_routes, "NO_PRICE_VIEWS", views)
    with pytest.raises(ValueError, match=problem):
        create_app(None)
