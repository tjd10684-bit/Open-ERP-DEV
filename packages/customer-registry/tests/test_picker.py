import tkinter as tk

import pytest

from qms_common import database as suite_database
from qms_common.database import DatabaseError, create_database_file

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from customer_registry.picker import customer_combobox, is_registered, registry_names, supplier_combobox


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def test_registry_names_and_is_registered(selected_database):
    CustomerStore.save(Customer(name="SAMPLETON", customer_code="SMT"), as_new=True)
    CustomerStore.save(Customer(name="ACME", customer_code="ACM"), as_new=True)

    assert registry_names() == ["ACME", "SAMPLETON"]
    assert is_registered("sampleton ")
    assert not is_registered("WALK-IN TOOL")
    assert not is_registered("  ")


def test_combobox_lists_registry_and_reports_selection(selected_database):
    CustomerStore.save(Customer(name="SAMPLETON", customer_code="SMT"), as_new=True)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("No display available")
    try:
        root.withdraw()
        variable = tk.StringVar(master=root)
        picked: list[Customer] = []
        combo = customer_combobox(root, variable, on_selected=picked.append)
        assert list(combo.cget("values")) == ["SAMPLETON"]

        variable.set("SAMPLETON")
        combo.event_generate("<<ComboboxSelected>>")
        root.update()
        assert [customer.customer_code for customer in picked] == ["SMT"]
    finally:
        root.destroy()


def test_customer_choices_exclude_supplier_only_contacts(selected_database):
    CustomerStore.save(Customer(name="Customer"))
    CustomerStore.save(Customer(name="Supplier", is_customer=False, is_supplier=True))
    CustomerStore.save(Customer(name="Both", is_supplier=True))
    assert registry_names() == ["Both", "Customer"]
    assert is_registered("Both") and is_registered("Customer")
    assert not is_registered("Supplier")
    assert [row["name"] for row in CustomerStore.list_summaries()] == ["Both", "Customer", "Supplier"]
    assert [row["relationship"] for row in CustomerStore.list_summaries()] == [
        "Customer, Supplier", "Customer", "Supplier",
    ]


def test_supplier_summaries_filter_relationship_and_activity(selected_database):
    CustomerStore.save(Customer(name="Customer"))
    CustomerStore.save(Customer(name="Supplier", is_customer=False, is_supplier=True))
    CustomerStore.save(Customer(name="Both", is_supplier=True))
    CustomerStore.save(Customer(name="Inactive", is_supplier=True, inactive=True))
    assert [row["name"] for row in CustomerStore.list_summaries(suppliers_only=True)] == [
        "Both", "Inactive", "Supplier",
    ]
    assert [row["name"] for row in CustomerStore.list_summaries(suppliers_only=True, active_only=True)] == [
        "Both", "Supplier",
    ]
    assert [row["name"] for row in CustomerStore.list_summaries(customers_only=True, suppliers_only=True)] == [
        "Both", "Inactive",
    ]


def test_customer_dropdown_refreshes_roles_without_clearing_saved_name(selected_database, monkeypatch):
    record = Customer(name="Acme")
    CustomerStore.save(record)
    root = tk.Tk()
    root.withdraw()
    try:
        errors = []
        monkeypatch.setattr("customer_registry.picker.messagebox.showerror", lambda *a, **k: errors.append(a))
        variable = tk.StringVar(master=root, value="Acme")
        picked = []
        combo = customer_combobox(root, variable, on_selected=picked.append)
        assert list(combo.cget("values")) == ["Acme"]
        record.is_customer, record.is_supplier = False, True
        CustomerStore.save(record)
        combo.tk.call(combo.cget("postcommand"))
        assert list(combo.cget("values")) == []
        assert variable.get() == "Acme"
        combo.event_generate("<<ComboboxSelected>>")
        root.update()
        assert picked == []
        assert errors and "active customer" in errors[0][1]
    finally:
        root.destroy()


@pytest.mark.parametrize("supplier", [False, True])
def test_registry_pickers_share_activity_role_refresh_and_stale_pick_rules(selected_database, monkeypatch, supplier):
    both = Customer(name="Both", customer_code="BTH", is_supplier=True)
    inactive = Customer(name="Inactive", customer_code="OLD", is_supplier=True, inactive=True)
    CustomerStore.save(both)
    CustomerStore.save(inactive)
    CustomerStore.save(Customer(name="Customer only"))
    CustomerStore.save(Customer(name="Supplier only", is_customer=False, is_supplier=True))
    errors = []
    monkeypatch.setattr("customer_registry.picker.messagebox.showerror", lambda *a, **k: errors.append(a))
    root = tk.Tk()
    root.withdraw()
    try:
        variable = tk.StringVar(root, value=inactive.name)
        picked = []
        combo = (supplier_combobox(root, variable) if supplier
                 else customer_combobox(root, variable, on_selected=picked.append))
        combo.tk.call(combo.cget("postcommand"))
        assert list(combo.cget("values")) == ["Both", "Supplier only" if supplier else "Customer only"]
        assert variable.get() == inactive.name
        assert combo.suggestions.search("OLD") == []
        result = combo.suggestions.search("BTH")[0]
        both.inactive = True
        CustomerStore.save(both)
        assert combo.suggestions.on_pick(result) is False
        assert variable.get() == inactive.name
        assert errors and f"active {'supplier' if supplier else 'customer'}" in errors[-1][1]
        assert picked == []
        both.inactive = False
        CustomerStore.save(both)
        combo.tk.call(combo.cget("postcommand"))
        assert combo.suggestions.on_pick(combo.suggestions.search("BTH")[0])
        assert variable.get() == both.name
        if not supplier:
            assert [record.entity_id for record in picked] == [both.entity_id]
        if supplier:
            both.is_supplier = False
        else:
            both.is_customer = False
        CustomerStore.save(both)
        combo.tk.call(combo.cget("postcommand"))
        assert both.name not in combo.cget("values")
        assert combo.suggestions.search("BTH") == []
        assert variable.get() == both.name
    finally:
        root.destroy()


@pytest.mark.parametrize("factory", [customer_combobox, supplier_combobox])
def test_registry_picker_reports_errors_without_clearing_saved_text(selected_database, monkeypatch, factory):
    root = tk.Tk()
    root.withdraw()
    try:
        variable = tk.StringVar(root, value="Saved name")
        combo = factory(root, variable)
        errors = []
        monkeypatch.setattr("customer_registry.picker.messagebox.showerror", lambda *a, **k: errors.append(a))

        def fail(**kwargs):
            raise DatabaseError("Registry unavailable")

        monkeypatch.setattr(CustomerStore, "list_summaries", fail)
        combo.tk.call(combo.cget("postcommand"))
        assert combo.cget("values") in ("", ())
        assert variable.get() == "Saved name"
        assert errors and errors[0][1] == "Registry unavailable"
    finally:
        root.destroy()


def test_building_a_customer_screen_is_quiet_when_the_registry_is_unreadable(monkeypatch):
    root = tk.Tk()
    root.withdraw()
    try:
        errors = []
        monkeypatch.setattr("customer_registry.picker.messagebox.showerror", lambda *a, **k: errors.append(a))

        def fail(**kwargs):
            raise DatabaseError("Registry unavailable")

        monkeypatch.setattr(CustomerStore, "list_summaries", fail)
        variable = tk.StringVar(root, value="Saved name")
        combo = customer_combobox(root, variable)
        assert not errors and combo.cget("values") in ("", ())
        assert variable.get() == "Saved name"
        combo.tk.call(combo.cget("postcommand"))
        assert errors and errors[0][1] == "Registry unavailable"
    finally:
        root.destroy()
