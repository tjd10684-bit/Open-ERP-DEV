import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file, open_connection
from qms_common.customer_links import ensure_customer_link

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerInUseError, CustomerStore
from customer_registry.picker import is_registered, registry_names


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    with open_connection() as connection:
        connection.execute("CREATE TABLE purchase_orders (id TEXT PRIMARY KEY, customer TEXT NOT NULL)")
        connection.execute("CREATE TABLE quotes (id TEXT PRIMARY KEY, customer TEXT NOT NULL)")
        connection.execute("INSERT INTO purchase_orders VALUES ('po', 'Acme')")
        connection.execute("INSERT INTO quotes VALUES ('q', 'ACME')")
        ensure_customer_link(connection, "purchase_orders")
        ensure_customer_link(connection, "quotes")
    return path


def _record(table):
    with open_connection() as connection:
        return tuple(connection.execute(f"SELECT customer, customer_id FROM {table}").fetchone())


def test_new_customer_links_existing_records_and_rename_updates_working_ones(selected_database):
    customer = Customer(name="ACME", customer_code="ACM")
    entity_id = CustomerStore.save(customer, as_new=True)
    assert _record("purchase_orders") == ("Acme", entity_id)
    assert _record("quotes") == ("ACME", entity_id)

    customer.name = "ACME INDUSTRIES"
    CustomerStore.save(customer)
    assert _record("purchase_orders") == ("ACME INDUSTRIES", entity_id)
    assert _record("quotes") == ("ACME", entity_id)
    assert CustomerStore.find_by_name("acme").entity_id == entity_id
    assert is_registered("ACME")


def test_supplier_only_contact_is_not_linked(selected_database):
    CustomerStore.save(Customer(name="ACME", is_customer=False, is_supplier=True), as_new=True)
    assert _record("purchase_orders") == ("Acme", None)
    assert not is_registered("ACME")


def test_linked_customer_cannot_be_deleted(selected_database):
    entity_id = CustomerStore.save(Customer(name="ACME"), as_new=True)
    assert CustomerStore.usage(entity_id) == {"purchase_orders": 1, "quotes": 1}
    with pytest.raises(CustomerInUseError, match="1 quote, 1 purchase order. Mark it Inactive"):
        CustomerStore.delete(entity_id)
    assert CustomerStore.load(entity_id) is not None

    unused = CustomerStore.save(Customer(name="UNUSED"), as_new=True)
    CustomerStore.delete(unused)
    assert CustomerStore.load(unused) is None


def test_inactive_customers_leave_the_picker_but_stay_registered(selected_database):
    CustomerStore.save(Customer(name="ACME"), as_new=True)
    old = Customer(name="OLD CO", inactive=True)
    old_id = CustomerStore.save(old, as_new=True)

    assert registry_names() == ["ACME"]
    assert is_registered("OLD CO")
    assert CustomerStore.load(old_id).inactive
    statuses = {row["name"]: row["status"] for row in CustomerStore.list_summaries()}
    assert statuses == {"ACME": "Active", "OLD CO": "Inactive"}


def test_for_record_follows_the_link_when_the_printed_name_is_reused(selected_database):
    customer = Customer(name="ACME", street_address="1 Old Rd")
    entity_id = CustomerStore.save(customer, as_new=True)
    customer.name = "ACME INDUSTRIES"
    CustomerStore.save(customer)
    newcomer = CustomerStore.save(Customer(name="ACME", street_address="9 Other St"), as_new=True)

    assert _record("quotes") == ("ACME", entity_id)
    assert CustomerStore.find_by_name("ACME").entity_id == newcomer
    assert CustomerStore.for_record("quotes", "q", "ACME").entity_id == entity_id
    assert CustomerStore.for_record("quotes", "", "ACME").entity_id == newcomer
    assert CustomerStore.for_record("quotes", "missing", "ACME").entity_id == newcomer
    with pytest.raises(ValueError):
        CustomerStore.for_record("customers", "q")
