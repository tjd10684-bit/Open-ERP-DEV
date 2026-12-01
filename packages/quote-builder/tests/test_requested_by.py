import tkinter as tk

import pytest

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerStore
from qms_common import database
from qms_common.database import DatabaseError, create_database_file
from quote_builder import gui
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    root = tk.Tk()
    root.withdraw()
    screen = gui.QuoteBuilderFrame(root)
    yield screen
    root.destroy()


def open_choices(frame):
    frame.requested_by_combo.tk.call(frame.requested_by_combo.cget("postcommand"))
    return tuple(frame.requested_by_combo.cget("values"))


def test_quote_history_button_is_below_part_build_costs(frame, monkeypatch):
    part_frame = frame.part_cost_label.master
    button = next(child for child in part_frame.winfo_children()
                  if child.winfo_class() == "TButton" and child.cget("text") == "Quote History...")
    assert int(button.grid_info()["row"]) > int(frame.part_cost_label.grid_info()["row"])
    opened = []
    monkeypatch.setattr(gui, "QuoteHistoryDialog", lambda *args, **kwargs: opened.append((args, kwargs)))
    frame.part_number_var.set("TEST-PART")
    button.invoke()
    assert len(opened) == 1


def test_requested_by_dropdown_only_lists_active_contacts_of_selected_customer(frame):
    CustomerStore.save(Customer(
        name="Brightwater Tool", customer_code="BT", contacts=[
            Contact(name="Jamie Rivera"),
            Contact(name=" Buyer "),
            Contact(name="Former Buyer", inactive=True),
            Contact(name=" "),
            Contact(name="Jamie Rivera"),
        ],
    ))
    CustomerStore.save(Customer(name="Another Customer", contacts=[Contact(name="Other Buyer")]))
    frame.customer_var.set("brightwater tool")
    assert open_choices(frame) == ("Jamie Rivera", "Buyer")
    assert str(frame.requested_by_combo.cget("state")) == "normal"
    frame.requested_by_combo.current(0)
    frame.quote_number_var.set("Q-123")
    frame._read_header_into_quote()
    entity_id = QuoteStore.save(frame.quote)
    assert QuoteStore.load(entity_id).requested_by == "Jamie Rivera"
    frame.customer_var.set("Another Customer")
    assert tuple(frame.requested_by_combo.cget("values")) == ()
    assert open_choices(frame) == ("Other Buyer",)
    assert frame.requested_by_var.get() == "Jamie Rivera"


def test_dropdown_reloads_registry_changes_and_preserves_one_off_and_historical_names(frame):
    customer = Customer(name="Brightwater Tool", contacts=[Contact(name="Jamie Rivera")])
    CustomerStore.save(customer)
    frame.customer_var.set(customer.name)
    frame.requested_by_var.set("One-off requester")
    assert open_choices(frame) == ("Jamie Rivera",)
    customer.contacts[0].inactive = True
    customer.contacts.append(Contact(name="New Buyer"))
    CustomerStore.save(customer)
    assert open_choices(frame) == ("New Buyer",)
    assert frame.requested_by_var.get() == "One-off requester"
    frame.quote = Quote(customer=customer.name, requested_by="Jamie Rivera")
    frame._write_header_from_quote()
    assert open_choices(frame) == ("New Buyer",)
    assert frame.requested_by_var.get() == "Jamie Rivera"


def test_requested_by_hides_people_of_inactive_company_without_changing_saved_name(frame):
    customer = Customer(name="Inactive Company", contacts=[Contact(name="Buyer")])
    CustomerStore.save(customer)
    frame.customer_var.set(customer.name)
    frame.requested_by_var.set("Historical requester")
    assert open_choices(frame) == ("Buyer",)
    customer.inactive = True
    CustomerStore.save(customer)
    assert open_choices(frame) == ()
    assert frame.requested_by_var.get() == "Historical requester"
    customer.inactive = False
    CustomerStore.save(customer)
    assert open_choices(frame) == ("Buyer",)
    assert frame.requested_by_var.get() == "Historical requester"


@pytest.mark.parametrize("name", ["", "Walk-in", "Supplier Only", "No Contacts"])
def test_unknown_blank_supplier_and_contactless_customers_have_no_choices(frame, name):
    CustomerStore.save(Customer(
        name="Supplier Only", is_customer=False, is_supplier=True,
        contacts=[Contact(name="Supplier Contact")],
    ))
    CustomerStore.save(Customer(name="No Contacts"))
    frame.customer_var.set(name)
    frame.requested_by_var.set("Typed requester")
    assert open_choices(frame) == ()
    assert frame.requested_by_var.get() == "Typed requester"


def test_registry_error_is_reported_and_stale_choices_cleared(frame, monkeypatch):
    CustomerStore.save(Customer(name="Brightwater Tool", contacts=[Contact(name="Jamie Rivera")]))
    frame.customer_var.set("Brightwater Tool")
    assert open_choices(frame) == ("Jamie Rivera",)
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))

    def fail(_name):
        raise DatabaseError("Database unavailable")

    monkeypatch.setattr(CustomerStore, "find_by_name", fail)
    frame.requested_by_var.set("Keep requester")
    assert open_choices(frame) == ()
    assert errors == [("Requested By Contacts", "Database unavailable")]
    assert frame.requested_by_var.get() == "Keep requester"
