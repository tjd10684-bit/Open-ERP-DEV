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
from invoicing.persistence import (
    InvoiceStore, MissingInvoiceError, PaidInvoiceError, PaymentConflictError, StalePaymentError,
)
from master_schedule.persistence import ScheduleStore
from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, CustomerStore, StaleCustomerError

from erp_api.app import create_app
from erp_api.client import (
    ApiClient, ApiError, RemoteCustomerStore, RemoteInvoiceStore, RemotePurchaseOrderDeletion,
    RemotePurchaseOrderStore,
)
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

    invoice = InvoiceStore.load(sample_invoice)
    invoiced_line_id = invoice.line_items[0].purchase_order_line_item_id
    assert store.line_usage([invoiced_line_id]) == {invoiced_line_id: "an Invoice"}

    unused = PurchaseOrder(po_number="API-DELETE", customer="Sampleton")
    unused_id = store.save(unused, as_new=True)
    blockers, version = deletion.references(unused_id)
    assert blockers == []
    snapshot, folder = deletion.delete_order(unused_id, version)
    assert snapshot and folder is None
    assert store.load(unused_id) is None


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
    with pytest.raises(ApiError, match="PO was not deleted") as exc:
        deletion.delete_order(order.entity_id, version)

    assert exc.value.status == 503
    assert "Private server diagnostic" not in str(exc.value.detail)
    assert PurchaseOrderStore.load(order.entity_id) == order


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
