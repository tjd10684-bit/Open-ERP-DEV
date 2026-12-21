import pytest
from datetime import date, timedelta

from qms_common import database as suite_database
from qms_common.database import create_database_file, open_connection

from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder

from master_schedule.persistence import AUTO_CLOSED, LINE_REOPENED, ScheduleStore, ensure_schema
from master_schedule.schedule_model import BLANKET, CLOSED, COMPLETE, NEW, PAID


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


@pytest.fixture
def purchase_order(selected_database):
    po = PurchaseOrder(po_number="12357", customer="Sampleton", date_received="2026-09-01")
    po.add_line_item("JOBBED", "A", 10, "2026-10-15")
    po.add_line_item("QUOTED", "B", 15, "2026-10-20")
    po.add_line_item("INVOICED", "A", 8, "2026-09-30")
    PurchaseOrderStore.save(po)
    jobbed, quoted, invoiced = po.line_items
    with open_connection(selected_database) as connection:
        ensure_schema(connection)
        connection.execute(
            "INSERT INTO jobs (id, purchase_order_id, purchase_order_line_item_id, created_at, updated_at)"
            " VALUES ('job1', ?, ?, 'x', 'x')",
            (po.entity_id, jobbed.entity_id),
        )
        connection.execute(
            "INSERT INTO quotes (id, customer, quote_number, created_at, updated_at)"
            " VALUES ('q1', 'sampleton', 'SMT1', 'x', '2026-01-01')"
        )
        connection.execute(
            "INSERT INTO quote_line_items (id, quote_id, position, part_number, revision, quantity, price_each)"
            " VALUES ('ql1', 'q1', 0, 'quoted', 'b', 15, 4.5)"
        )
    invoice = Invoice(invoice_number="SMT260928", date="2026-09-28", purchase_order_id=po.entity_id)
    invoice.add_line_item(invoiced.entity_id, "INVOICED", "A", quantity_invoiced=8, price_each=21.0)
    InvoiceStore.save(invoice, as_new=True)
    return po, invoice


def _by_part(rows):
    return {row.part_number: row for row in rows}


def test_empty_schedule_loads_after_all_schemas_are_prepared(selected_database):
    from master_front_end.__main__ import _prepare_database

    _prepare_database(selected_database)
    with open_connection() as connection:
        assert "customer_id" in {
            row["name"] for row in connection.execute("PRAGMA table_info(purchase_orders)")
        }
    assert ScheduleStore.load_rows() == []


@pytest.mark.parametrize("linked_terms", ["NET60", ""])
def test_linked_customer_terms_take_priority_over_name_match(selected_database, linked_terms):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    linked = Customer(name="Original", default_terms=linked_terms)
    CustomerStore.save(linked)
    po = PurchaseOrder(po_number="TERMS", customer=linked.name)
    po.add_line_item("PART", "", 2, "2026-12-16")
    PurchaseOrderStore.save(po)
    linked.name = "Renamed"
    CustomerStore.save(linked)
    CustomerStore.save(Customer(name="Original", default_terms="NET15"))
    with open_connection() as connection:
        # Model legacy/imported text that differs from the permanent customer link.
        connection.execute(
            "UPDATE purchase_orders SET customer=? WHERE id=?",
            ("Original", po.entity_id),
        )
        connection.execute(
            "UPDATE purchase_orders SET customer_id=? WHERE id=?",
            (linked.entity_id, po.entity_id),
        )
    rows = ScheduleStore.load_rows()
    assert len(rows) == 1
    assert rows[0].terms == linked_terms


def test_unlinked_customer_terms_fall_back_to_name_match(selected_database):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    CustomerStore.save(Customer(name="Example", default_terms="NET45"))
    po = PurchaseOrder(po_number="NAME", customer=" example ")
    po.add_line_item("PART", "", 2, "2026-12-16")
    PurchaseOrderStore.save(po)
    with open_connection() as connection:
        connection.execute("UPDATE purchase_orders SET customer_id=NULL WHERE id=?", (po.entity_id,))
    assert ScheduleStore.load_rows()[0].terms == "NET45"


def test_load_rows_joins_jobs_quotes_and_invoices(purchase_order):
    rows = _by_part(ScheduleStore.load_rows())

    assert [rows[name].line_number for name in ("JOBBED", "QUOTED", "INVOICED")] == [1, 2, 3]
    assert rows["JOBBED"].status == NEW
    assert rows["JOBBED"].unit_price is None
    assert rows["QUOTED"].status == NEW
    assert rows["QUOTED"].unit_price == 4.5
    assert rows["QUOTED"].customer == "Sampleton"
    assert rows["INVOICED"].status == NEW
    assert rows["INVOICED"].billing_status == "INVOICED"
    assert rows["INVOICED"].unit_price == 21.0
    assert rows["INVOICED"].latest_invoice.due_date == "2026-10-28"


def test_po_price_precedes_quote_but_invoice_price_still_wins(purchase_order):
    po, _invoice = purchase_order
    for line in po.line_items:
        line.unit_price = 9.25
    PurchaseOrderStore.save(po)
    rows = _by_part(ScheduleStore.load_rows())
    assert rows["JOBBED"].unit_price == 9.25
    assert rows["QUOTED"].unit_price == 9.25
    assert rows["INVOICED"].unit_price == 21
    po.line_items[1].unit_price = 0
    PurchaseOrderStore.save(po)
    assert _by_part(ScheduleStore.load_rows())["QUOTED"].unit_price == 0


def test_schedule_loads_customer_default_terms_for_projections(purchase_order):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    customer = Customer(name="Sampleton", default_terms="NET45")
    CustomerStore.save(customer)
    assert {row.terms for row in ScheduleStore.load_rows()} == {"NET45"}
    customer.default_terms = ""
    CustomerStore.save(customer)
    assert {row.terms for row in ScheduleStore.load_rows()} == {""}


def test_notes_paid_close_and_reopen(purchase_order):
    po, invoice = purchase_order
    rows = _by_part(ScheduleStore.load_rows())
    quoted, invoiced = rows["QUOTED"], rows["INVOICED"]

    with pytest.raises(ValueError):
        ScheduleStore.set_manual_status(quoted.line_id, COMPLETE)
    ScheduleStore.set_comment(quoted.line_id, "  ship Friday ")
    with pytest.raises(ValueError):
        ScheduleStore.set_manual_status(quoted.line_id, PAID)
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-10-10")
    # An ordinary PO re-save keeps line ids, so notes and closures stay attached.
    PurchaseOrderStore.save(PurchaseOrderStore.load(po.entity_id))

    rows = _by_part(ScheduleStore.load_rows())
    assert rows["QUOTED"].status == NEW
    assert rows["QUOTED"].comment == "ship Friday"
    assert rows["INVOICED"].status == NEW
    assert rows["INVOICED"].billing_status == PAID
    assert InvoiceStore.load(invoice.entity_id).paid_date == "2026-10-10"

    ScheduleStore.set_line_closed(invoiced.line_id, True)
    assert "INVOICED" not in _by_part(ScheduleStore.load_rows())
    assert _by_part(ScheduleStore.load_rows(include_closed=True))["INVOICED"].closed

    ScheduleStore.set_line_closed(invoiced.line_id, False)
    assert _by_part(ScheduleStore.load_rows())["INVOICED"].billing_status == PAID


def test_bulk_close_rechecks_all_lines_before_writing(purchase_order, selected_database):
    po, invoice = purchase_order
    first, other, last = po.line_items
    invoice.add_line_item(first.entity_id, first.part_number, first.revision, first.quantity, 5)
    InvoiceStore.save(invoice)
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-10-10")
    with open_connection(selected_database) as connection:
        connection.executemany("INSERT INTO shop_board_cards VALUES (?, 'Delivered', 1, '', 'x')",
                               [(line.entity_id,) for line in (first, last)])
    confirmed = [first.entity_id, last.entity_id]
    assert {row.line_id for row in ScheduleStore.load_rows() if row.can_close} == set(confirmed)
    InvoiceStore.set_paid_date(invoice.entity_id, "")
    with pytest.raises(ValueError, match="No lines were closed"):
        ScheduleStore.close_confirmed_lines(confirmed)
    assert PurchaseOrderStore.closed_line_ids() == set()
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-10-11")
    with pytest.raises(ValueError, match="No lines were closed"):
        ScheduleStore.close_confirmed_lines([*confirmed, other.entity_id])
    assert PurchaseOrderStore.closed_line_ids() == set()
    ScheduleStore.close_confirmed_lines(confirmed)
    assert PurchaseOrderStore.closed_line_ids() == set(confirmed)
    assert [row.line_id for row in ScheduleStore.load_rows()] == [other.entity_id]


def test_lines_close_after_60_days_in_paid_and_reopening_restarts_the_count(purchase_order, selected_database):
    po, invoice = purchase_order
    line = po.line_items[2]
    with open_connection(selected_database) as connection:
        connection.execute("INSERT INTO shop_board_cards VALUES (?, 'Delivered', 1, '', ?)",
                           (line.entity_id, "2026-07-20T12:00:00+00:00"))
    assert ScheduleStore.auto_close_paid_lines(date(2027, 1, 1)) == []  # delivered but unpaid
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-08-01")
    assert ScheduleStore.auto_close_paid_lines(date(2026, 9, 29)) == []
    assert ScheduleStore.auto_close_paid_lines(date(2026, 9, 30)) == [line.entity_id]
    assert PurchaseOrderStore.closed_line_ids() == {line.entity_id}
    assert _by_part(ScheduleStore.load_rows(include_closed=True))["INVOICED"].status == CLOSED
    assert ScheduleStore.auto_close_paid_lines(date(2027, 1, 1)) == []

    ScheduleStore.reopen_confirmed_line(line.entity_id)
    today = date.today()
    assert ScheduleStore.paid_lines_to_close(today + timedelta(days=59)) == []
    assert ScheduleStore.auto_close_paid_lines(today + timedelta(days=60)) == [line.entity_id]
    ScheduleStore.set_line_closed(line.entity_id, False)
    with open_connection(selected_database) as connection:
        actions = [record["action"] for record in connection.execute(
            "SELECT action FROM shop_board_events WHERE line_id=? ORDER BY id", (line.entity_id,))]
    assert actions == [AUTO_CLOSED, LINE_REOPENED, AUTO_CLOSED, LINE_REOPENED]

def test_schema_v2_marks_imported_blanket_balances_once(selected_database):
    po = PurchaseOrder(po_number="78051", customer="Sampleton", date_received="2026-07-10")
    po.add_line_item("P1", "", 108, "2026-12-31")
    po.add_line_item("P2", "", 5, "2026-12-31")
    PurchaseOrderStore.save(po)
    balance, other = po.line_items
    with open_connection(selected_database) as connection:
        ensure_schema(connection)
        connection.execute("UPDATE schema_migrations SET version = 1 WHERE module = 'master_schedule'")
    ScheduleStore.set_comment(balance.entity_id, "Blanket balance; $20.00 ea per PO")
    ScheduleStore.set_comment(other.entity_id, "PARTS ORDERED")
    with open_connection(selected_database) as connection:
        connection.execute("UPDATE schema_migrations SET version = 1 WHERE module = 'master_schedule'")

    statuses = {row.part_number: row.status for row in ScheduleStore.load_rows()}
    assert statuses == {"P1": BLANKET, "P2": NEW}

    ScheduleStore.set_manual_status(balance.entity_id, "")
    assert {row.part_number: row.status for row in ScheduleStore.load_rows()}["P1"] == NEW
