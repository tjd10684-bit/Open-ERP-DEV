import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from qms_common.database import open_connection
from tooling_library.suppliers import match_supplier_name, registry_supplier_names


@pytest.mark.parametrize(("vendor", "names", "expected"), [
    ("shars", ["Shars Tool Company"], "Shars Tool Company"),
    ("SHARS TOOL", ["Shars Tool Company"], "Shars Tool Company"),
    ("McMaster", ["McMaster-Carr"], "McMaster"),
    ("Lakeshor", ["Lakeshore Tool Company"], "Lakeshore Tool Company"),
    ("MSC", ["MSC Industrial Supply", "MS Industrial"], "MSC"),
    ("Unknown", ["Shars Tool Company"], "Unknown"),
    ("shars", ["Shars Tools", "Shars Tool Company"], "shars"),
    ("Shars Tools", ["Shars Tools", "Shars Tool Company"], "Shars Tools"),
    ("tools", ["Shars Tool Company"], "tools"),
    ("", ["Shars Tool Company"], ""),
    ("shars", [], "shars"),
    ("Harvey", ["Harvey Tool Company", "Harvey Tools Ltd"], "Harvey"),
])
def test_supplier_matching_is_conservative(vendor, names, expected):
    assert match_supplier_name(vendor, names) == expected


def test_registry_supplier_names_default_to_active_but_allow_historical_identity_lookup(selected_database):
    CustomerStore.save(Customer(name="Active", is_customer=False, is_supplier=True))
    CustomerStore.save(Customer(name="Both", is_supplier=True))
    CustomerStore.save(Customer(name="Inactive", is_supplier=True, inactive=True))
    CustomerStore.save(Customer(name="Customer only"))
    with open_connection() as connection:
        assert registry_supplier_names(connection) == ["Active", "Both"]
        assert registry_supplier_names(connection, active_only=False) == ["Active", "Both", "Inactive"]
