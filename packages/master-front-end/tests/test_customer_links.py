"""Customer links across the real module stores, including database recovery."""

import json
import sqlite3

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database as suite_database
from qms_common.database import create_database_file, create_recovery_snapshot
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote

from master_front_end.recovery import restore_database_from_exports


def _links(path):
    with sqlite3.connect(path) as connection:
        return {
            table: connection.execute(f"SELECT customer, customer_id FROM {table}").fetchall()
            for table in ("purchase_orders", "quotes")
        }


def test_records_link_and_follow_a_rename_but_paperwork_keeps_its_name(tmp_path, monkeypatch):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    PurchaseOrderStore.save(PurchaseOrder(po_number="WALK", customer="Walk-in"))
    customer = Customer(name="ACME", customer_code="ACM")
    acme = CustomerStore.save(customer, as_new=True)
    PurchaseOrderStore.save(PurchaseOrder(po_number="PO-1", customer="acme"))
    quote = Quote(quote_number="Q-1", customer="ACME", part_number="P-1", revision="A")
    QuoteStore.save(quote)

    customer.name = "ACME INDUSTRIES"
    CustomerStore.save(customer)

    links = _links(source)
    assert sorted(links["purchase_orders"], key=str) == sorted(
        [("Walk-in", None), ("ACME INDUSTRIES", acme)], key=str
    )
    assert links["quotes"] == [("ACME", acme)]
    assert QuoteStore.find_latest_for_part("ACME INDUSTRIES", "P-1", "A").entity_id == quote.entity_id
    assert [row["customer"] for row in QuoteStore.list_summaries()] == ["ACME INDUSTRIES"]
    assert CustomerStore.find_by_name("ACME").entity_id == acme


@pytest.mark.parametrize("legacy", [False, True])
def test_customer_links_survive_recovery(tmp_path, monkeypatch, legacy):
    source = create_database_file(tmp_path / "source.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", source)
    acme = CustomerStore.save(Customer(name="ACME"), as_new=True)
    PurchaseOrderStore.save(PurchaseOrder(po_number="PO-1", customer="ACME"))
    QuoteStore.save(Quote(quote_number="Q-1", customer="ACME"))
    snapshot = create_recovery_snapshot(source)
    if legacy:
        for module, table in (("po_builder", "purchase_orders"), ("quote_builder", "quotes")):
            path = snapshot / f"{module}.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            for row in data["tables"][table]:
                row.pop("customer_id")
            path.write_text(json.dumps(data), encoding="utf-8")

    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    assert _links(target) == {"purchase_orders": [("ACME", acme)], "quotes": [("ACME", acme)]}
