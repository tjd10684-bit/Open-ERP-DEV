import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file, open_connection

from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder

from crystal_ball.persistence import CrystalBallStore, ensure_schema


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


@pytest.fixture
def orders(selected_database):
    first = PurchaseOrder(po_number="100", customer="Sampleton", date_received="2025-04-01")
    first.add_line_item("CB-1", "A", 50, "2025-05-01")
    PurchaseOrderStore.save(first)
    second = PurchaseOrder(po_number="200", customer="SAMPLETON ", date_received="2026-02-01")
    second.add_line_item("cb-1", "a", 30, "2026-03-01")
    second.add_line_item("QUOTED", "", 15, "2026-03-01")
    PurchaseOrderStore.save(second)
    with open_connection(selected_database) as connection:
        ensure_schema(connection)
        connection.execute(
            "INSERT INTO quotes (id, customer, quote_number, created_at, updated_at)"
            " VALUES ('q1', 'sampleton', 'SMT1', 'x', '2026-01-01')"
        )
        connection.execute(
            "INSERT INTO quote_line_items (id, quote_id, position, part_number, revision, quantity, price_each)"
            " VALUES ('ql1', 'q1', 0, 'quoted', '', 15, 4.5), ('ql2', 'q1', 1, 'CB-1', 'A', 30, 9.0)"
        )
    invoice = Invoice(invoice_number="SMT1", date="2026-02-20", purchase_order_id=second.entity_id)
    invoice.add_line_item(second.line_items[0].entity_id, "cb-1", "a", quantity_invoiced=30, price_each=10.0)
    InvoiceStore.save(invoice, as_new=True)
    return first, second


def _by_part(parts):
    return {part.part_number.upper(): part for part in parts}


def test_po_lines_group_by_part_case_insensitively_with_prices(orders):
    parts = _by_part(CrystalBallStore.load_parts())

    part = parts["CB-1"]
    assert part.quantity(2025) == 50
    assert part.quantity(2026) == 30
    assert part.revenue(2026) == 300.0  # invoice price beats the 9.00 quote
    assert part.revenue(2025) == 0.0  # no invoice or same-quantity quote
    assert [order.invoice_numbers for order in part.orders if order.year == 2026] == [["SMT1"]]
    assert parts["QUOTED"].revenue(2026) == 15 * 4.5
    assert len(parts) == 2


def test_closed_lines_still_count(orders):
    _, second = orders
    PurchaseOrderStore.set_line_closed(second.line_items[0].entity_id, True)

    assert _by_part(CrystalBallStore.load_parts())["CB-1"].quantity(2026) == 30


def test_po_price_precedes_quote_but_does_not_change_invoice_history(orders):
    first, second = orders
    for po in (first, second):
        for line in po.line_items:
            line.unit_price = 12.5
        PurchaseOrderStore.save(po)
    parts = _by_part(CrystalBallStore.load_parts())
    assert parts["CB-1"].revenue(2025) == 625
    assert parts["CB-1"].revenue(2026) == 300
    assert parts["QUOTED"].revenue(2026) == 187.5


def test_due_year_not_received_year_or_import_metadata(selected_database):
    po = PurchaseOrder(po_number="CARRY", customer="Sampleton", date_received="2024-12-17")
    po.add_line_item("CARRY", "A", 12, "2025-02-12")
    po.add_line_item("CARRY", "A", 7, "2026-01-05")
    PurchaseOrderStore.save(po)
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    with open_connection() as connection:
        connection.execute(
            "INSERT INTO historical_order_line_prices"
            "(line_id,purchase_order_id,unit_price,batch_id,source_reference,reporting_year)"
            " VALUES (?,?,?,?,?,?)",
            (po.line_items[0].entity_id, po.entity_id, "5", "TEST", "source", 2024),
        )
    part = _by_part(CrystalBallStore.load_parts())["CARRY"]
    assert part.quantity(2024) == 0
    assert part.quantity(2025) == 12
    assert part.quantity(2026) == 7
    assert part.revenue(2025) == 60
    assert part.last_order_date == "2024-12-17"
    assert part.orders[0].due_date == "2025-02-12"
    assert part.data_years() == {2025, 2026}


def test_multiple_invoice_prices_are_quantity_weighted(orders):
    _, second = orders
    line_id = second.line_items[0].entity_id
    second.line_items[0].quantity = 60  # room for 30 more beyond the fixture's fully billed 30
    PurchaseOrderStore.save(second)
    invoice = Invoice(invoice_number="SMT2", date="2026-03-01", purchase_order_id=second.entity_id)
    invoice.add_line_item(line_id, "cb-1", "a", quantity_invoiced=10, price_each=4.0)
    InvoiceStore.save(invoice, as_new=True)
    invoice = Invoice(invoice_number="SMT3", date="2026-03-05", purchase_order_id=second.entity_id)
    invoice.add_line_item(line_id, "cb-1", "a", quantity_invoiced=20, price_each=13.0)
    InvoiceStore.save(invoice, as_new=True)

    part = _by_part(CrystalBallStore.load_parts())["CB-1"]
    order = next(order for order in part.orders if order.year == 2026)

    assert order.unit_price == pytest.approx(10.0)
    assert part.revenue(2026) == pytest.approx(600.0)


def test_info_stock_and_history_round_trip(orders):
    CrystalBallStore.save_part_info("sampleton", "cb-1", "A", " Anodize ", "rush part")
    CrystalBallStore.set_stock("Sampleton", "CB-1", "a", 12)
    CrystalBallStore.set_history("Sampleton", "CB-1", "A", 2024, 400, 3600.0)
    CrystalBallStore.set_history("Sampleton", "CB-1", "A", 2024, 500, None)
    CrystalBallStore.set_history("Riverside Tool", "NEW-PART", "", 2023, 80, None)

    parts = _by_part(CrystalBallStore.load_parts())
    part = parts["CB-1"]
    assert (part.treatment, part.notes, part.stock) == ("Anodize", "rush part", 12)
    assert part.stock_checked
    assert part.quantity(2024) == 500
    assert part.average(2026) == (500 + 50 + 0) / 3
    assert parts["NEW-PART"].customer == "Riverside Tool"
    assert parts["NEW-PART"].orders == []
    counts = CrystalBallStore.stock_counts()
    assert counts[("sampleton", "cb-1", "a")][0] == 12
    assert ("riverside tool", "new-part", "") not in counts  # never counted

    CrystalBallStore.delete_history("sampleton", "cb-1", "a", 2024)
    CrystalBallStore.set_stock("Sampleton", "CB-1", "A", None)
    part = _by_part(CrystalBallStore.load_parts())["CB-1"]
    assert part.quantity(2024) == 0
    assert (part.stock, part.stock_checked) == (None, "")


def test_validation(selected_database):
    with pytest.raises(ValueError):
        CrystalBallStore.set_stock("C", "P", "", -1)
    with pytest.raises(ValueError):
        CrystalBallStore.set_history("C", "P", "", 26, 5, None)
    with pytest.raises(ValueError):
        CrystalBallStore.save_part_info("", "P", "")
