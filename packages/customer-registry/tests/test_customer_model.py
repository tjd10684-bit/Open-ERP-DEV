import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerStore


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def test_save_and_load_round_trips_every_field(selected_database):
    customer = Customer(
        name="Sampleton Advanced Material Technologies LLC",
        customer_code="SMT",
        street_address="100 Example Lane",
        city="Sampleton",
        state="EX",
        zip_code="00000",
        phone="724-555-1212",
        email="ap@sampleton.example",
        default_terms="NET45",
        contacts=[
            Contact(name="Jane Smith", title="Purchasing Manager", role="Purchasing", is_primary=True),
            Contact(name="Al Payne", title="AP Clerk", role="Accounts Payable", phone="x12",
                    email="al@sampleton.example", invoice_attn=True),
            Contact(name="Old Buyer", inactive=True),
        ],
    )

    entity_id = CustomerStore.save(customer, as_new=True)
    loaded = CustomerStore.load(entity_id)

    assert loaded is not None
    assert loaded.name == customer.name
    assert loaded.customer_code == "SMT"
    assert [(c.name, c.title, c.role, c.is_primary, c.invoice_attn, c.inactive) for c in loaded.contacts] == [
        ("Jane Smith", "Purchasing Manager", "Purchasing", True, False, False),
        ("Al Payne", "AP Clerk", "Accounts Payable", False, True, False),
        ("Old Buyer", "", "", False, False, True),
    ]
    assert (loaded.contacts[1].phone, loaded.contacts[1].email) == ("x12", "al@sampleton.example")
    assert loaded.attn_text() == "Al Payne, AP Clerk"
    assert loaded.street_address == "100 Example Lane"
    assert loaded.city == "Sampleton"
    assert loaded.state == "EX"
    assert loaded.zip_code == "00000"
    assert loaded.phone == "724-555-1212"
    assert loaded.email == "ap@sampleton.example"
    assert loaded.default_terms == "NET45"


def test_existing_database_gains_the_new_columns(selected_database):
    import sqlite3

    # A customers table as the first release created it, before contact/terms columns existed.
    with sqlite3.connect(selected_database) as connection:
        connection.execute(
            """
            CREATE TABLE customers (
                id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', customer_code TEXT NOT NULL DEFAULT '',
                street_address TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT '', zip_code TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO customers (id, name, customer_code, created_at, updated_at)"
            " VALUES ('old', 'Old Co', 'OLD', 'x', 'x')"
        )

    loaded = CustomerStore.load("old")
    assert loaded.name == "Old Co"
    assert loaded.is_customer and not loaded.is_supplier
    assert (loaded.contacts, loaded.default_terms) == ([], "")

    loaded.contacts.append(Contact(name="Bob"))
    loaded.default_terms = "NET45"
    CustomerStore.save(loaded)
    reloaded = CustomerStore.load("old")
    assert ([c.name for c in reloaded.contacts], reloaded.default_terms) == (["Bob"], "NET45")


def test_version_2_contact_becomes_primary_contact(selected_database):
    import sqlite3

    CustomerStore.list_summaries()  # create the current schema
    with sqlite3.connect(selected_database) as connection:
        connection.execute(
            "INSERT INTO customers (id, name, contact_name, contact_title, created_at, updated_at)"
            " VALUES ('v2', 'V2 Co', 'Jane', 'Buyer', 'x', 'x')"
        )

    loaded = CustomerStore.load("v2")
    assert [(c.name, c.title, c.is_primary) for c in loaded.contacts] == [("Jane", "Buyer", True)]
    assert loaded.attn_text() == "Jane, Buyer"
    assert len(CustomerStore.load("v2").contacts) == 1  # moved only once


def test_attn_skips_inactive_and_falls_back_to_primary():
    customer = Customer(
        contacts=[
            Contact(name="Gone", invoice_attn=True, inactive=True),
            Contact(name="Main", title="Owner", is_primary=True),
        ]
    )
    assert customer.attn_text() == "Main, Owner"
    assert Customer(contacts=[Contact(name="Nobody")]).attn_text() == ""


def test_delete_removes_contacts(selected_database):
    import sqlite3

    entity_id = CustomerStore.save(Customer(name="Gone Co", contacts=[Contact(name="X")]), as_new=True)
    CustomerStore.delete(entity_id)
    with sqlite3.connect(selected_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM customer_contacts").fetchone()[0] == 0


def test_save_without_as_new_updates_in_place(selected_database):
    customer = Customer(name="Acme Co")
    entity_id = CustomerStore.save(customer, as_new=True)

    customer.city = "Pittsburgh"
    CustomerStore.save(customer)

    assert len(CustomerStore.list_summaries()) == 1
    assert CustomerStore.load(entity_id).city == "Pittsburgh"


def test_find_by_name_is_case_insensitive(selected_database):
    CustomerStore.save(Customer(name="Acme Co", customer_code="ACM"), as_new=True)

    found = CustomerStore.find_by_name("acme co")

    assert found is not None
    assert found.customer_code == "ACM"


def test_find_by_name_returns_none_when_missing(selected_database):
    assert CustomerStore.find_by_name("Nobody Inc") is None


def test_find_by_name_blank_returns_none(selected_database):
    assert CustomerStore.find_by_name("   ") is None


def test_list_summaries_sorts_by_name(selected_database):
    CustomerStore.save(Customer(name="Zeta Corp"), as_new=True)
    CustomerStore.save(Customer(name="Acme Co"), as_new=True)

    names = [row["name"] for row in CustomerStore.list_summaries()]

    assert names == ["Acme Co", "Zeta Corp"]


def test_delete_removes_the_record(selected_database):
    entity_id = CustomerStore.save(Customer(name="Acme Co"), as_new=True)

    CustomerStore.delete(entity_id)

    assert CustomerStore.load(entity_id) is None
    assert CustomerStore.list_summaries() == []


@pytest.mark.parametrize("is_customer,is_supplier", [(True, False), (False, True), (True, True)])
def test_relationships_round_trip_and_update(selected_database, is_customer, is_supplier):
    record = Customer(
        name="Acme", is_customer=is_customer, is_supplier=is_supplier,
        contacts=[Contact(name="Buyer", phone="555-1234")],
    )
    entity_id = CustomerStore.save(record, as_new=True)
    loaded = CustomerStore.load(entity_id)
    assert (loaded.is_customer, loaded.is_supplier) == (is_customer, is_supplier)
    assert loaded.contacts[0].phone == "555-1234"
    loaded.is_customer, loaded.is_supplier = False, True
    CustomerStore.save(loaded)
    reloaded = CustomerStore.load(entity_id)
    assert not reloaded.is_customer and reloaded.is_supplier
    assert reloaded.entity_id == entity_id
    assert reloaded.contacts[0].entity_id == loaded.contacts[0].entity_id
    assert CustomerStore.find_by_name("ACME").entity_id == entity_id


def test_contact_requires_a_relationship(selected_database):
    with pytest.raises(ValueError, match="Select Customer, Supplier"):
        CustomerStore.save(Customer(name="Unclassified", is_customer=False, is_supplier=False))
    assert CustomerStore.list_summaries() == []


def test_stale_copy_cannot_erase_contacts_added_elsewhere(selected_database):
    from customer_registry.persistence import StaleCustomerError

    entity_id = CustomerStore.save(Customer(name="Acme Co"), as_new=True)
    mine = CustomerStore.load(entity_id)
    theirs = CustomerStore.load(entity_id)
    theirs.contacts.append(Contact(name="New Buyer"))
    CustomerStore.save(theirs)

    mine.phone = "555-0000"
    with pytest.raises(StaleCustomerError, match="Acme Co"):
        CustomerStore.save(mine)
    assert [c.name for c in CustomerStore.load(entity_id).contacts] == ["New Buyer"]

    CustomerStore.save(mine, overwrite=True)
    saved = CustomerStore.load(entity_id)
    assert (saved.phone, saved.contacts) == ("555-0000", [])
    mine.email = "a@b.c"
    CustomerStore.save(mine)  # its own save refreshed the stamp
    CustomerStore.save(Customer(name="Acme Co", entity_id=entity_id))  # no stamp: not checked
