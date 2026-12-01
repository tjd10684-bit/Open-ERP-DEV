import tkinter as tk

import pytest

from customer_registry import gui
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from qms_common import database
from qms_common.database import create_database_file


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "contacts.sqlite3"))
    root = tk.Tk()
    root.withdraw()
    screen = gui.CustomerRegistryFrame(root)
    yield screen
    root.destroy()


def test_supplier_form_save_load_and_unsaved_role_guard(frame, monkeypatch):
    confirmations = []
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: confirmations.append(a) or None)
    frame.name_var.set("Supply Co")
    frame.phone_var.set("555-1234")
    frame.is_customer_var.set(False)
    frame.is_supplier_var.set(True)
    assert frame._save_customer()
    saved_id = frame.customer.entity_id
    saved = CustomerStore.load(saved_id)
    assert not saved.is_customer and saved.is_supplier
    assert saved.phone == "555-1234"
    assert frame.tree.set(saved_id, "relationship") == "Supplier"
    frame.is_customer_var.set(True)
    frame._new_customer()
    assert len(confirmations) == 1
    assert frame.customer.entity_id == saved_id
    assert frame._save_customer()
    frame._new_customer()
    assert frame.is_customer_var.get() and not frame.is_supplier_var.get()
    frame.tree.selection_set(saved_id)
    frame._on_select()
    assert frame.is_customer_var.get() and frame.is_supplier_var.get()


@pytest.mark.parametrize("answer", [None, False, True])
def test_new_contact_asks_to_save_unsaved_work(frame, monkeypatch, answer):
    frame.name_var.set("Acme Co")
    asked = []
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: asked.append(a) or answer)

    frame._new_customer()

    assert len(asked) == 1 and "this contact" in asked[0][1]
    assert (frame.name_var.get() == "Acme Co") is (answer is None)
    assert bool(CustomerStore.list_summaries()) is bool(answer)


def test_unclassified_form_reports_error_and_does_not_save(frame, monkeypatch):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    frame.name_var.set("Unclassified")
    frame.is_customer_var.set(False)
    frame.is_supplier_var.set(False)
    assert not frame._save_customer()
    assert "Select Customer, Supplier" in errors[0][1]
    assert CustomerStore.list_summaries() == []


def test_registry_list_keeps_both_roles_and_searches_by_name(frame):
    CustomerStore.save(Customer(name="Customer"))
    CustomerStore.save(Customer(name="Supplier", is_customer=False, is_supplier=True))
    frame._refresh_list()
    assert len(frame.tree.get_children("")) == 2
    frame.search_var.set("supplier")
    assert len(frame.tree.get_children("")) == 1
    assert frame.tree.set(frame.tree.get_children("")[0], "relationship") == "Supplier"

def test_saving_a_customer_hidden_by_the_search_filter_updates_it(frame):
    entity_id = CustomerStore.save(Customer(name="Acme Co"), as_new=True)
    frame._refresh_list()
    frame.tree.selection_set(entity_id)
    frame._on_select()
    frame.search_var.set("zzz")
    assert not frame.tree.exists(entity_id)
    frame.phone_var.set("555-0000")
    assert frame._save_customer()
    summaries = CustomerStore.list_summaries()
    assert len(summaries) == 1
    assert frame.customer.entity_id == entity_id
    assert CustomerStore.load(entity_id).phone == "555-0000"


def test_new_customer_then_second_save_does_not_duplicate(frame):
    frame.name_var.set("Fresh Co")
    assert frame._save_customer()
    frame.search_var.set("zzz")
    frame.phone_var.set("555-1111")
    assert frame._save_customer()
    assert len(CustomerStore.list_summaries()) == 1


@pytest.mark.parametrize("answer", [None, False, True])
def test_saving_over_a_change_made_elsewhere_asks_first(frame, monkeypatch, answer):
    entity_id = CustomerStore.save(Customer(name="Acme Co"), as_new=True)
    frame._refresh_list()
    frame.tree.selection_set(entity_id)
    frame._on_select()
    elsewhere = CustomerStore.load(entity_id)
    elsewhere.city = "Theirs"
    CustomerStore.save(elsewhere)
    questions = []
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: questions.append(a) or answer)
    frame.city_var.set("Mine")

    assert frame._save_customer() is bool(answer)
    assert len(questions) == 1 and "changed by someone else" in questions[0][1]
    assert CustomerStore.load(entity_id).city == ("Mine" if answer else "Theirs")
    assert frame.city_var.get() == ("Theirs" if answer is False else "Mine")
    assert frame.has_unsaved_changes() is (answer is None)


def test_typing_in_search_filters_without_reading_the_database(frame, monkeypatch):
    CustomerStore.save(Customer(name="Acme Co"), as_new=True)
    CustomerStore.save(Customer(name="Bolt Works"), as_new=True)
    frame._refresh_list()
    reads = []
    original = CustomerStore.list_summaries
    monkeypatch.setattr(CustomerStore, "list_summaries", lambda *a, **k: reads.append(1) or original(*a, **k))

    for text in ("b", "bo", "bolt"):
        frame.search_var.set(text)

    assert reads == []
    assert [frame.tree.set(item, "name") for item in frame.tree.get_children()] == ["Bolt Works"]


@pytest.mark.parametrize("column", ["name", "customer_code", "relationship", "status", "city", "state", "phone"])
def test_inactive_contacts_stay_last_in_both_sort_directions(frame, column):
    from qms_common.record_picker import sort_value

    for name, inactive, code in [
        ("A inactive", True, "Z"), ("Z active", False, "A"),
        ("B active", False, "Y"), ("Y inactive", True, "B"),
    ]:
        CustomerStore.save(Customer(name=name, inactive=inactive, customer_code=code,
                                    city=name, state=code, phone=code))
    frame._refresh_list()
    for reverse in (False, True):
        frame._sort_column = column
        frame._sort_reverse = reverse
        frame._filter_list()
        ids = frame.tree.get_children()
        assert [frame.tree.set(key, "status") for key in ids] == [
            "Active", "Active", "Inactive", "Inactive",
        ]
        for group in (ids[:2], ids[2:]):
            values = [frame.tree.set(key, column) for key in group]
            assert values == sorted(values, key=sort_value, reverse=reverse)
        assert all(frame.tree.item(key, "tags") == ("inactive",) for key in ids[2:])
        assert all(not frame.tree.item(key, "tags") for key in ids[:2])


def test_inactive_contact_theme_search_edit_and_reactivation(frame):
    from qms_common.theme import DARK, LIGHT, PALETTES, apply_theme

    identity = CustomerStore.save(Customer(name="A dormant", inactive=True))
    active = CustomerStore.save(Customer(name="Z active"))
    frame._refresh_list()
    assert frame.tree.get_children() == (active, identity)
    root = frame.winfo_toplevel()
    try:
        for mode in (LIGHT, DARK):
            apply_theme(root, mode)
            assert str(frame.tree.tag_configure("inactive", "foreground")) == PALETTES[mode]["disabled_fg"]
        frame.tree.selection_set(identity)
        frame._on_select()
        assert frame.inactive_var.get()
        frame.tree.tk.call(frame.tree.heading("name", "command"))
        assert frame.tree.selection() == (identity,)
        frame.search_var.set("dormant")
        assert frame.tree.get_children() == (identity,)
        frame.inactive_var.set(False)
        assert frame._save_customer()
        frame.search_var.set("")
        frame._sort_column = "name"
        frame._sort_reverse = False
        frame._refresh_list()
        assert frame.tree.get_children() == (identity, active)
        assert not frame.tree.item(identity, "tags")
    finally:
        apply_theme(root, LIGHT)
