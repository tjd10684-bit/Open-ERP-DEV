from datetime import date
from decimal import Decimal
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from master_schedule.persistence import ScheduleStore
from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, CustomerStore, StaleCustomerError

from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError, RemoteCustomerStore
from erp_api.local import LocalApiServer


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


def test_client_schedule_rows_match_the_direct_store(server, sample_invoice):
    expected = ScheduleStore.load_rows(include_closed=True, include_components=True)

    actual = ApiClient(server.base_url, server.token).master_schedule_rows()

    assert actual == expected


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
            "Authorization": f"Bearer {server.token}",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=5)
    assert error.value.code == 404


def test_remote_customer_store_matches_the_local_store(server, sample_invoice):
    store = RemoteCustomerStore(ApiClient(server.base_url, server.token))
    customer = Customer(name=" Sampleton ", customer_code="SMT", contacts=[Contact(name="Jane", invoice_attn=True)])
    draft_contact_id = customer.contacts[0].entity_id

    entity_id = store.save(customer, as_new=True)

    assert customer.entity_id == entity_id and customer.updated_at
    assert customer.contacts[0].entity_id != draft_contact_id
    assert store.load(entity_id) == CustomerStore.load(entity_id)
    assert store.load(entity_id).name == "Sampleton"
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


def test_api_errors_are_reported_like_database_errors(server):
    from qms_common.database import DatabaseError

    with pytest.raises(DatabaseError, match="token"):
        ApiClient(server.base_url, "x" * 43).customer_summaries()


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


def test_wrong_token_is_rejected(server):
    with pytest.raises(ApiError, match="token"):
        ApiClient(server.base_url, "x" * 43).health()


def test_unexpected_host_header_is_rejected(server):
    request = Request(
        server.base_url + "/health",
        headers={"Authorization": f"Bearer {server.token}", "Host": "attacker.example"},
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=5)
    assert error.value.code == 400


def test_short_tokens_are_refused():
    with pytest.raises(ValueError):
        create_app("too-short")
