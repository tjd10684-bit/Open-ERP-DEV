import sqlite3
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from finance.finance_model import FinanceData, OrderRevenue, REVENUE_BASES, Revenue, Scenario, forecast
from finance.persistence import load_data
from finance.reporting import details

D = Decimal
TODAY = date(2026, 10, 2)


def order(**changes):
    values = dict(
        purchase_order_id="po", line_id="line", po_number="PO-1", customer="Synthetic", part="PART A",
        received_date="2026-01-15", due_date="2026-11-20", terms="NET45",
        billed=D("100"), planned=D("150"),
    )
    values.update(changes)
    return OrderRevenue(**values)


def test_order_views_include_full_priced_value_without_counting_billed_work_twice(transactions):
    loaded = load_data()
    expected = {"Invoice Date": (1, D(100)), "PO Received Date": (1, D(250)),
                "PO Line Due Date": (11, D(250)), "Expected Payment Date": (12, D(250)),
                "Invoice Payment Due Date": (2, D(100))}
    for basis, (month, value) in expected.items():
        rows = loaded.overview(2026, basis, as_of=TODAY)
        assert rows[month - 1].revenue == value
        assert sum(row.revenue for row in rows) == value
        assert rows[0].expenses == D(58)
        detail = details(loaded, "Revenue", 2026, [month], TODAY, basis)
        assert sum(row.amount for row in detail) == value
        assert detail[0].source == ("PO" if basis in REVENUE_BASES[1:4] else "Invoice")
    assert forecast(loaded, Scenario(year=2026, start_month=11), TODAY).months[10].scheduled == D(150)


def test_expected_payment_uses_net45_and_crosses_year():
    loaded = FinanceData([], [], [], [], [order()])
    assert loaded.overview(2026, "Expected Payment Date", as_of=TODAY)[11].revenue == 0
    assert loaded.overview(2027, "Expected Payment Date", as_of=TODAY)[0].revenue == D(250)
    rows, warnings = loaded.timed_revenue("Expected Payment Date", TODAY)
    assert rows[0].record_date == "2027-01-04"
    assert "NET45" in rows[0].description
    assert not warnings


def test_unquoted_po_price_updates_planning_not_actuals(selected_database):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    po = PurchaseOrder(po_number="ESTIMATE", customer="Acme", date_received="2026-01-01")
    line = po.add_line_item("NO-QUOTE", "A", 10, "2026-11-01", unit_price=17.25)
    PurchaseOrderStore.save(po)
    loaded = load_data()
    assert loaded.orders[0].planned == D("172.50")
    assert not loaded.revenues
    assert loaded.overview(2026, "PO Received Date", as_of=TODAY)[0].revenue == D("172.50")
    assert forecast(loaded, Scenario(year=2026, start_month=11), TODAY).months[10].scheduled == D("172.50")
    line.unit_price = None
    PurchaseOrderStore.save(po)
    assert load_data().orders[0].planned is None


def test_customer_terms_used_for_uninvoiced_release_but_frozen_invoice_terms_win(transactions, selected_database):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    CustomerStore.save(Customer(name="Synthetic Customer", default_terms="NET45"), as_new=True)
    po = PurchaseOrder(po_number="UNBILLED", customer="Synthetic Customer", date_received="2026-01-01")
    po.add_line_item("NO-QUOTE", "A", 5, "2026-11-10")
    PurchaseOrderStore.save(po)
    loaded = load_data()
    assert next(r for r in loaded.orders if r.po_number == "TEST-PO").terms == "NET30"
    assert next(r for r in loaded.orders if r.po_number == "UNBILLED").terms == "NET45"
    with sqlite3.connect(selected_database) as connection:
        connection.execute("UPDATE customers SET default_terms='NET60'")
    loaded = load_data()
    assert next(r for r in loaded.orders if r.po_number == "TEST-PO").terms == "NET30"
    assert next(r for r in loaded.orders if r.po_number == "UNBILLED").terms == "NET60"


def test_missing_terms_use_explicit_approved_net45_assumption(transactions, selected_database):
    with sqlite3.connect(selected_database) as connection:
        connection.execute("UPDATE invoices SET terms=''")
    loaded = load_data()
    assert loaded.orders[0].terms == "NET45"
    assert loaded.orders[0].assumed_terms
    rows, warnings = loaded.timed_revenue("Expected Payment Date", TODAY)
    assert rows[0].record_date == "2026-12-25"
    assert rows[0].assumed_terms
    assert "(assumed: no saved terms)" in rows[0].description
    assert not warnings
    assert not loaded.timed_revenue("Invoice Payment Due Date", TODAY)[0]


def test_closed_paid_history_stays_in_order_timing_not_schedule_forecast(transactions):
    from po_builder.persistence import PurchaseOrderStore
    _, po, _, _ = transactions
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    loaded = load_data()
    assert len(loaded.orders) == 1
    assert loaded.overview(2026, "PO Received Date", as_of=TODAY)[0].revenue == D(250)
    assert forecast(loaded, Scenario(year=2026, start_month=11), TODAY).months[10].scheduled == 0


def test_exclusions_are_explicit_and_no_silent_dates_or_terms():
    loaded = FinanceData([], [], [], [], [
        order(line_id="blanket", blanket=True), order(line_id="unpriced", billed=D(0), planned=None),
        order(line_id="bad-received", received_date="bad"),
        order(line_id="bad-due", due_date=""), order(line_id="terms", terms=""),
        order(line_id="future", received_date="2026-12-01"),
    ])
    received, warnings = loaded.timed_revenue("PO Received Date", TODAY)
    assert {row.record_id for row in received} == {"bad-due", "terms"}
    assert len(warnings) == 3
    due, warnings = loaded.timed_revenue("PO Line Due Date", TODAY)
    assert {row.record_id for row in due} == {"terms"}
    assert len(warnings) == 4
    payment, warnings = loaded.timed_revenue("Expected Payment Date", TODAY)
    assert not payment
    assert len(warnings) == 5
    assert any("unknown payment terms" in warning for warning in warnings)
    assert any("unpriced" in warning for warning in warnings)


def test_partial_unpriced_value_still_retains_billed_amount():
    loaded = FinanceData([], [], [], [], [order(planned=None)])
    rows, warnings = loaded.timed_revenue("PO Received Date", TODAY)
    assert rows[0].amount == D(100)
    assert "remaining work unpriced" in rows[0].description
    assert len(warnings) == 1


def test_multiple_partial_invoices_use_frozen_extensions_plus_remaining_price(transactions):
    from invoicing.invoice_model import Invoice
    from invoicing.persistence import InvoiceStore
    _, po, _, _ = transactions
    invoice = Invoice(invoice_number="SECOND", date="2026-03-01", customer=po.customer,
                      purchase_order_id=po.entity_id, terms="NET45")
    invoice.add_line_item(po.line_items[0].entity_id, "TEST-PART", "A", 2, 30)
    InvoiceStore.save(invoice)
    loaded = load_data()
    assert loaded.orders[0].billed == D(160)
    assert loaded.orders[0].planned == D(120)
    assert loaded.overview(2026, "PO Received Date", as_of=TODAY)[0].revenue == D(280)
    assert loaded.orders[0].terms == "NET45"


def test_order_value_preserves_frozen_extensions_and_full_unit_price_precision(transactions, selected_database):
    with sqlite3.connect(selected_database) as connection:
        connection.execute("UPDATE invoice_line_items SET price_each=1.2345,extended_price=4.94")
    loaded = load_data()
    assert loaded.orders[0].billed == D("4.94")
    assert loaded.orders[0].planned == D("7.41")
    assert loaded.overview(2026, "PO Received Date", as_of=TODAY)[0].revenue == D("12.35")


def test_each_release_uses_its_own_due_date_and_net_terms():
    loaded = FinanceData([], [], [], [], [
        order(due_date="2026-11-01"),
        order(line_id="second", due_date="2026-12-20", terms="NET30", billed=D(0), planned=D(500)),
    ])
    received = loaded.overview(2026, "PO Received Date", as_of=TODAY)
    assert received[0].revenue == D(750)
    due = loaded.overview(2026, "PO Line Due Date", as_of=TODAY)
    assert due[10].revenue == D(250)
    assert due[11].revenue == D(500)
    assert loaded.overview(2026, "Expected Payment Date", as_of=TODAY)[11].revenue == D(250)
    assert loaded.overview(2027, "Expected Payment Date", as_of=TODAY)[0].revenue == D(500)


def test_blanket_remainder_shrinks_with_releases_and_crosses_year(selected_database):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder

    CustomerStore.save(Customer(name="Acme", default_terms="NET45"))
    blanket = PurchaseOrder(customer="Acme", po_number="BL-TEST", order_type="Blanket",
                            date_received="2026-10-01")
    blanket.add_line_item("PART", "A", 100, "2026-12-16", unit_price=10)
    PurchaseOrderStore.save(blanket)
    initial = load_data()
    assert initial.overview(2027, "Expected Payment Date", as_of=TODAY)[0].revenue == D(1000)
    assert not initial.revenues and not initial.receivables(TODAY)
    # Blanket stock is not scheduled production; scenario behavior remains unchanged.
    assert forecast(initial, Scenario(year=2026, start_month=11), TODAY).months[11].scheduled == 0

    release = PurchaseOrder(customer="Acme", po_number=blanket.po_number, order_type="Release",
                            blanket_order_id=blanket.entity_id, date_received="2026-10-02")
    release.add_line_item("PART", "A", 30, "2026-10-10", unit_price=12)
    PurchaseOrderStore.save(release)
    loaded = load_data()
    balance = next(row for row in loaded.orders if row.blanket)
    assert balance.blanket_remaining == 70
    assert balance.planned == D(700)
    assert loaded.overview(2027, "Expected Payment Date", as_of=TODAY)[0].revenue == D(700)
    assert loaded.overview(2026, "Expected Payment Date", as_of=TODAY)[10].revenue == D(360)
    assert sum(row.revenue for row in loaded.overview(2026, "PO Received Date", as_of=TODAY)) == D(1060)
    rows, warnings = loaded.timed_revenue("Expected Payment Date", TODAY)
    detail = next(row for row in rows if row.record_id == blanket.line_items[0].entity_id)
    assert detail.record_date == "2027-01-30"
    assert "Unreleased blanket remainder: 70 pieces" in detail.description
    assert not warnings

    # Closed releases still consume the commitment; editing the quantity moves value back.
    PurchaseOrderStore.set_line_closed(release.line_items[0].entity_id, True)
    assert next(row for row in load_data().orders if row.blanket).planned == D(700)
    release.line_items[0].quantity = 20
    PurchaseOrderStore.save(release)
    assert next(row for row in load_data().orders if row.blanket).planned == D(800)
    release.line_items[0].quantity = 100
    PurchaseOrderStore.save(release)
    rows, warnings = load_data().timed_revenue("Expected Payment Date", TODAY)
    assert len(rows) == 1 and rows[0].record_id == release.line_items[0].entity_id
    assert not warnings


def test_duplicate_blanket_lines_allocate_releases_once_and_keep_original_quote_quantity(selected_database):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common.database import open_connection
    from quote_builder.persistence import ensure_schema as ensure_quote_schema

    blanket = PurchaseOrder(customer="Acme", po_number="BL-DUP", order_type="Blanket",
                            date_received="2026-10-01")
    blanket.add_line_item("PART", "A", 40, "2026-11-01", unit_price=10)
    blanket.add_line_item("PART", "A", 60, "2026-12-16")
    PurchaseOrderStore.save(blanket)
    # Price was quoted for the original 60 pieces, not the variable 50-piece remainder.
    with open_connection() as connection:
        ensure_quote_schema(connection)
        connection.execute("""INSERT INTO quotes(id,customer,quote_number,created_at,updated_at)
                              VALUES ('qb','Acme','QB','x','2026-10-01')""")
        connection.execute("""INSERT INTO quote_line_items
                              (id,quote_id,position,part_number,revision,quantity,price_each)
                              VALUES ('qbl','qb',0,'PART','A',60,15)""")
    release = PurchaseOrder(customer="Acme", po_number=blanket.po_number, order_type="Release",
                            blanket_order_id=blanket.entity_id, date_received="2026-10-02")
    release.add_line_item("part", "a", 50, "2026-11-01", unit_price=10)
    PurchaseOrderStore.save(release)
    loaded = load_data()
    balances = [row for row in loaded.orders if row.blanket]
    assert [row.blanket_remaining for row in balances] == [0, 50]
    assert [row.planned for row in balances] == [D(0), D(750)]
    rows, warnings = loaded.timed_revenue("Expected Payment Date", TODAY)
    assert sum(row.amount for row in rows) == D(1250)
    assert not warnings


def test_blanket_unknown_price_is_disclosed_until_remainder_is_zero(selected_database):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder

    blanket = PurchaseOrder(customer="Acme", po_number="BL-UNKNOWN", order_type="Blanket",
                            date_received="2026-10-01")
    blanket.add_line_item("PART", "", 10, "2026-12-16")
    PurchaseOrderStore.save(blanket)
    rows, warnings = load_data().timed_revenue("Expected Payment Date", TODAY)
    assert not rows and len(warnings) == 1 and "unpriced" in warnings[0]
    blanket.line_items[0].unit_price = 0
    PurchaseOrderStore.save(blanket)
    rows, warnings = load_data().timed_revenue("Expected Payment Date", TODAY)
    assert len(rows) == 1 and rows[0].amount == 0 and not warnings


def test_invoice_due_timing_does_not_change_aging_or_actuals():
    invoice = Revenue("inv", "INV", "Synthetic", "2026-09-01", "", "NET45", D(100))
    loaded = FinanceData([invoice, replace(invoice, entity_id="future", invoice_date="2026-12-01")],
                         [], [], [])
    assert loaded.actuals(2026, as_of=TODAY)[8].revenue == D(100)
    assert loaded.overview(2026, "Invoice Payment Due Date", as_of=TODAY)[9].revenue == D(100)
    assert loaded.receivables(TODAY) == [invoice]
    assert invoice.due_date == "2026-10-16"
    unknown = FinanceData([replace(invoice, terms="???")], [], [], [])
    rows, warnings = unknown.timed_revenue("Invoice Payment Due Date", TODAY)
    assert not rows and len(warnings) == 1
    with pytest.raises(ValueError, match="valid revenue"):
        loaded.overview(2026, "bad", as_of=TODAY)
