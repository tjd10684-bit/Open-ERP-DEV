from datetime import date

import pytest

from qms_common import database as suite_database
from qms_common.database import DatabaseError, create_database_file
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder

from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


@pytest.fixture
def po_line(selected_database):
    po = PurchaseOrder(po_number="12357", customer="Sampleton")
    line = po.add_line_item("SMT520760", "A", 8, "2026-10-15")
    PurchaseOrderStore.save(po)
    return po, line


def test_invoice_store_round_trips_header_and_lines(selected_database, po_line):
    po, line = po_line
    invoice = Invoice(
        invoice_number="SMT260928",
        date="2026-09-28",
        purchase_order_id=po.entity_id,
        customer="Sampleton",
        customer_po_number="12357",
    )
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=8, price_each=21.0)

    entity_id = InvoiceStore.save(invoice, as_new=True)
    loaded = InvoiceStore.load(entity_id)

    assert loaded is not None
    assert loaded.invoice_number == "SMT260928"
    assert loaded.purchase_order_id == po.entity_id
    assert loaded.terms == "NET30"
    assert len(loaded.line_items) == 1
    assert loaded.line_items[0].purchase_order_line_item_id == line.entity_id
    assert loaded.line_items[0].extended_price == 168.0


def test_invoice_store_rejects_unknown_entity(selected_database):
    assert InvoiceStore.load("missing") is None


def test_quantity_invoiced_for_line_sums_across_invoices(selected_database, po_line):
    po, line = po_line
    first = Invoice(invoice_number="SMT260928-A", purchase_order_id=po.entity_id)
    first.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=3, price_each=21.0)
    InvoiceStore.save(first, as_new=True)

    second = Invoice(invoice_number="SMT260928-B", purchase_order_id=po.entity_id)
    second.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=2, price_each=21.0)
    InvoiceStore.save(second, as_new=True)

    assert InvoiceStore.quantity_invoiced_for_line(line.entity_id) == 5


def test_quantity_invoiced_for_line_excludes_the_given_invoice(selected_database, po_line):
    po, line = po_line
    invoice = Invoice(invoice_number="SMT260928", purchase_order_id=po.entity_id)
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=3, price_each=21.0)
    entity_id = InvoiceStore.save(invoice, as_new=True)

    assert InvoiceStore.quantity_invoiced_for_line(line.entity_id) == 3
    assert InvoiceStore.quantity_invoiced_for_line(line.entity_id, exclude_invoice_id=entity_id) == 0


def test_next_invoice_number_has_no_suffix_for_the_first_invoice_of_the_day(selected_database):
    assert InvoiceStore.next_invoice_number("SMT", date(2026, 9, 28)) == "SMT260928"


def test_next_invoice_number_adds_suffix_for_duplicate_customer_and_day(selected_database, po_line):
    po, _line = po_line
    InvoiceStore.save(Invoice(invoice_number="SMT260928"), as_new=True)

    assert InvoiceStore.next_invoice_number("SMT", date(2026, 9, 28)) == "SMT260928-2"

    InvoiceStore.save(Invoice(invoice_number="SMT260928-2"), as_new=True)

    assert InvoiceStore.next_invoice_number("SMT", date(2026, 9, 28)) == "SMT260928-3"


def test_next_invoice_number_falls_back_when_customer_code_is_blank(selected_database):
    assert InvoiceStore.next_invoice_number("", date(2026, 9, 28)) == "INV260928"


def test_invoice_store_rejects_duplicate_invoice_numbers_case_insensitively(selected_database):
    InvoiceStore.save(Invoice(invoice_number="SMT260928"), as_new=True)

    with pytest.raises(ValueError, match="already in use"):
        InvoiceStore.save(Invoice(invoice_number="smt260928"), as_new=True)


def test_invoice_store_rejects_non_positive_quantity_shipped(selected_database, po_line):
    po, line = po_line
    invoice = Invoice(invoice_number="SMT260929", purchase_order_id=po.entity_id)
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=3, price_each=21.0)
    invoice.line_items[0].quantity_shipped = 0

    with pytest.raises(ValueError, match="Quantity shipped"):
        InvoiceStore.save(invoice, as_new=True)


def test_unique_invoice_number_migration_skips_existing_duplicates(tmp_path, monkeypatch):
    from invoicing.persistence import ensure_schema
    from qms_common.database import open_connection

    path = create_database_file(tmp_path / "duplicates.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    with open_connection(path) as connection:
        ensure_schema(connection)
        connection.execute("DROP INDEX invoices_invoice_number_unique_idx")
        connection.executemany(
            """
            INSERT INTO invoices (id, invoice_number, date, customer, customer_po_number, terms, created_at, updated_at)
            VALUES (?, 'DUP260928', '2026-09-28', '', '', 'NET30', 'x', 'x')
            """,
            [("dup-1",), ("dup-2",)],
        )

    with open_connection(path) as connection:
        ensure_schema(connection)
        index = connection.execute(
            "SELECT 1 FROM pragma_index_list('invoices') WHERE name = 'invoices_invoice_number_unique_idx'"
        ).fetchone()

    assert index is None


def test_paid_invoice_changes_only_with_explicit_permission(selected_database, po_line):
    po, line = po_line
    invoice = Invoice(invoice_number="SMT260928", date="2026-09-28", purchase_order_id=po.entity_id)
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=8, price_each=21.0)
    entity_id = InvoiceStore.save(invoice, as_new=True)

    stale_copy = InvoiceStore.load(entity_id)
    InvoiceStore.set_paid_date(entity_id, "2026-10-20")
    stale_copy.terms = "NET45"
    stale_copy.line_items[0].price_each = 99.0
    with pytest.raises(ValueError, match="marked paid"):
        InvoiceStore.save(stale_copy)

    reloaded = InvoiceStore.load(entity_id)
    assert reloaded.paid_date == "2026-10-20"
    assert reloaded.terms != "NET45"
    assert reloaded.line_items[0].price_each == 21.0

    InvoiceStore.save(stale_copy, allow_paid=True)
    corrected = InvoiceStore.load(entity_id)
    assert (corrected.terms, corrected.line_items[0].price_each) == ("NET45", 99.0)
    assert corrected.paid_date == "2026-10-20"

    InvoiceStore.set_paid_date(entity_id, "")
    assert InvoiceStore.load(entity_id).paid_date == ""
    stale_copy.terms = "NET30"
    InvoiceStore.save(stale_copy)
    assert InvoiceStore.load(entity_id).terms == "NET30"


def test_set_paid_date_validates_date_and_invoice(selected_database, po_line):
    po, line = po_line
    invoice = Invoice(invoice_number="SMT260928", purchase_order_id=po.entity_id)
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=1, price_each=1.0)
    entity_id = InvoiceStore.save(invoice, as_new=True)

    with pytest.raises(ValueError):
        InvoiceStore.set_paid_date(entity_id, "10/20/2026")
    with pytest.raises(DatabaseError):
        InvoiceStore.set_paid_date("missing", "2026-10-20")


def test_save_as_new_copy_starts_unpaid(selected_database, po_line):
    po, line = po_line
    invoice = Invoice(invoice_number="SMT260928", purchase_order_id=po.entity_id)
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=1, price_each=1.0)
    entity_id = InvoiceStore.save(invoice, as_new=True)
    InvoiceStore.set_paid_date(entity_id, "2026-10-20")

    paid = InvoiceStore.load(entity_id)
    paid.invoice_number = "SMT260928-2"
    copy_id = InvoiceStore.save(paid, as_new=True)

    assert paid.paid_date == ""
    assert InvoiceStore.load(copy_id).paid_date == ""
    assert InvoiceStore.load(entity_id).paid_date == "2026-10-20"


def test_paid_date_column_is_added_to_an_existing_version_1_table(tmp_path, monkeypatch):

    from invoicing.persistence import ensure_schema
    from qms_common.database import open_connection

    path = create_database_file(tmp_path / "old.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    with open_connection(path) as connection:
        ensure_schema(connection)
        connection.execute("ALTER TABLE invoices DROP COLUMN paid_date")
        connection.execute(
            "INSERT INTO invoices (id, invoice_number, date, customer, customer_po_number, terms, created_at, updated_at)"
            " VALUES ('old', 'OLD1', '2026-01-01', 'C', 'P', 'NET30', 'x', 'x')"
        )
    with open_connection(path) as connection:
        ensure_schema(connection)
        row = connection.execute("SELECT paid_date FROM invoices WHERE id = 'old'").fetchone()
    assert row["paid_date"] == ""


def test_attn_is_saved_and_printed(selected_database, po_line, tmp_path, monkeypatch):
    from reportlab import rl_config

    from invoicing.report_generator import generate_report

    monkeypatch.setattr(rl_config, "pageCompression", 0)

    po, line = po_line
    invoice = Invoice(invoice_number="SMT260928", purchase_order_id=po.entity_id, customer="Sampleton",
                      attn="Jane Smith, AP Clerk")
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=8, price_each=21.0)
    loaded = InvoiceStore.load(InvoiceStore.save(invoice, as_new=True))
    assert loaded.attn == "Jane Smith, AP Clerk"

    pdf = generate_report(loaded, None, tmp_path / "invoice.pdf")
    assert b"Attn: Jane Smith, AP Clerk" in pdf.read_bytes()


def test_invoice_letterhead_comes_from_company_profile(tmp_path, monkeypatch):
    import struct
    import zlib

    from reportlab import rl_config

    from invoicing.report_generator import generate_report
    from qms_common.company_profile import CompanyProfile

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))
    monkeypatch.setattr(rl_config, "pageCompression", 0)
    invoice = Invoice(invoice_number="INV1", customer="Customer")
    invoice.add_line_item("line", "PART-1", "A", quantity_invoiced=1, price_each=5.0)

    company = CompanyProfile("Acme Machine", "1 Main St\nSpringfield", "555-0100", "", png)
    data = generate_report(invoice, None, tmp_path / "with.pdf", company=company).read_bytes()
    assert b"Acme Machine" in data and b"Springfield" in data and b"/Subtype /Image" in data

    blank = generate_report(invoice, None, tmp_path / "blank.pdf", company=CompanyProfile()).read_bytes()
    assert b"Acme Machine" not in blank and b"/Subtype /Image" not in blank


def test_save_refuses_to_over_invoice_a_po_line(selected_database, po_line):
    from invoicing.persistence import OverInvoicedError

    po, line = po_line

    def invoice(number, quantity):
        result = Invoice(invoice_number=number, date="2026-09-28", purchase_order_id=po.entity_id, customer="Sampleton")
        result.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=quantity, price_each=21.0)
        return result

    first = invoice("SMT1", 5)
    first.entity_id = InvoiceStore.save(first, as_new=True)
    with pytest.raises(OverInvoicedError, match="4 on this invoice plus 5 already invoiced"):
        InvoiceStore.save(invoice("SMT2", 4), as_new=True)
    assert [s["invoice_number"] for s in InvoiceStore.list_summaries()] == ["SMT1"]
    InvoiceStore.save(invoice("SMT2", 3), as_new=True)

    first.line_items[0].quantity_invoiced = 6  # its own earlier 5 isn't counted twice
    with pytest.raises(OverInvoicedError):
        InvoiceStore.save(first)
    first.line_items[0].quantity_invoiced = 5
    InvoiceStore.save(first)


def test_clear_paid_refuses_a_payment_recorded_elsewhere(selected_database, po_line):
    from invoicing.persistence import StalePaymentError

    po, line = po_line
    invoice = Invoice(invoice_number="SMT260928", purchase_order_id=po.entity_id)
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=1, price_each=1.0)
    entity_id = InvoiceStore.save(invoice, as_new=True)
    InvoiceStore.set_paid_date(entity_id, "2026-10-20", expected=("", "", ""))

    InvoiceStore.record_payment([entity_id], "2026-10-22", "Check", "check.pdf")
    with pytest.raises(StalePaymentError, match="SMT260928"):
        InvoiceStore.set_paid_date(entity_id, "", expected=("2026-10-20", "", ""))
    assert InvoiceStore.load(entity_id).payment_document == "check.pdf"

    InvoiceStore.set_paid_date(entity_id, "", expected=("2026-10-22", "Check", "check.pdf"))
    assert InvoiceStore.load(entity_id).paid_date == ""
