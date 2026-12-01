from datetime import date

import pytest

from qms_common import database as suite_database
from qms_common.database import DatabaseError, create_database_file
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, default_date_received, order_display_number, release_reference


@pytest.mark.parametrize("typed, release, expected", [
    ("78051", 4, "78051-R04"),
    ("78051-R04", 4, "78051-R04"),   # suffix typed into the PO number is not doubled
    ("78051-r4", 4, "78051-R04"),
    ("78051 - R04 ", 4, "78051-R04"),
    ("78051-R03", 4, "78051-R03-R04"),  # a different release's suffix is the customer's text
    ("78051-R11", 1, "78051-R11-R01"),
    ("78051", 12, "78051-R12"),
])
def test_release_reference_never_doubles_its_own_suffix(typed, release, expected):
    assert release_reference(typed, release) == expected
    assert order_display_number(typed, "Release", release) == expected


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def test_default_date_received_returns_todays_iso_date():
    assert default_date_received(date(2026, 3, 4)) == "2026-03-04"


def test_add_line_item_freezes_values_onto_the_purchase_order():
    po = PurchaseOrder(po_number="PO-1001", customer="Acme Co")
    line_item = po.add_line_item("SMT520760", "A", 4, "2026-04-01")

    assert po.line_items == [line_item]
    assert line_item.part_number == "SMT520760"
    assert line_item.quantity == 4
    assert line_item.due_date == "2026-04-01"


def test_purchase_order_store_round_trips_header_and_lines(selected_database):
    part_build = PartBuild(part_number="SMT520760", revision="A")
    PartBuildStore.save(part_build)

    po = PurchaseOrder(po_number="PO-1001", customer="Acme Co", date_received="2026-03-01")
    po.add_line_item("SMT520760", "A", 4, "2026-04-01", part_build_id=part_build.entity_id)
    po.add_line_item("SMT520760", "A", 8, "2026-05-01", part_build_id=part_build.entity_id)

    PurchaseOrderStore.save(po)
    restored = PurchaseOrderStore.load(po.entity_id)

    assert restored is not None
    assert restored.po_number == "PO-1001"
    assert restored.customer == "Acme Co"
    assert restored.date_received == "2026-03-01"
    assert [item.quantity for item in restored.line_items] == [4, 8]
    assert [item.due_date for item in restored.line_items] == ["2026-04-01", "2026-05-01"]
    assert restored.line_items[0].part_build_id == part_build.entity_id


def test_purchase_order_store_list_summaries_reports_saved_purchase_orders(selected_database):
    PurchaseOrderStore.save(PurchaseOrder(po_number="PO-1001", customer="Acme Co"))
    PurchaseOrderStore.save(PurchaseOrder(po_number="PO-1002", customer="Beta Inc"))

    summaries = PurchaseOrderStore.list_summaries()

    assert {summary["po_number"] for summary in summaries} == {"PO-1001", "PO-1002"}


def test_purchase_order_store_rejects_a_missing_part_build_reference(selected_database):
    po = PurchaseOrder(po_number="PO-INVALID", customer="Acme Co")
    po.add_line_item("SMT520760", "A", 1, "2026-04-01", part_build_id="missing-part")

    with pytest.raises(DatabaseError, match="Could not save purchase order"):
        PurchaseOrderStore.save(po)


def test_purchase_order_store_save_as_new_assigns_fresh_entity_ids(selected_database):
    po = PurchaseOrder(po_number="PO-1001", customer="Acme Co")
    po.add_line_item("SMT520760", "A", 4, "2026-04-01")
    PurchaseOrderStore.save(po)

    original_id = po.entity_id
    original_line_id = po.line_items[0].entity_id

    PurchaseOrderStore.save(po, as_new=True)

    assert po.entity_id != original_id
    assert po.line_items[0].entity_id != original_line_id
    assert PurchaseOrderStore.load(original_id) is not None
    assert PurchaseOrderStore.load(po.entity_id) is not None
