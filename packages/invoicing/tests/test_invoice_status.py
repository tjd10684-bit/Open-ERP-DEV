from datetime import date
from decimal import Decimal

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder

from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from invoicing.status import invoice_statuses


@pytest.fixture
def invoices(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "open_erp.sqlite3"))
    po = PurchaseOrder(po_number="12357", customer="Sampleton")
    line = po.add_line_item("SMT520760", "A", 100, "2026-10-15")
    PurchaseOrderStore.save(po)

    def add(number: str, invoice_date: str, quantity: int, price: float, terms: str = "NET30") -> str:
        invoice = Invoice(
            invoice_number=number, date=invoice_date, terms=terms, purchase_order_id=po.entity_id,
            customer="Sampleton", customer_po_number="12357",
        )
        invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=quantity, price_each=price)
        return InvoiceStore.save(invoice, as_new=True)

    return add


def test_statuses_report_paid_and_overdue_invoices(invoices):
    invoices("SMT260801", "2026-08-01", 3, 0.1)
    paid = invoices("SMT260901", "2026-09-01", 2, 21.0)
    InvoiceStore.set_paid_date(paid, "2026-09-20")

    late, settled = invoice_statuses(date(2026, 10, 15))

    assert (late.invoice_number, late.customer, late.po_number) == ("SMT260801", "Sampleton", "12357")
    assert late.total == Decimal("0.30")
    assert (late.due_date, late.outstanding, late.aging, late.days_overdue) == ("2026-08-31", True, "31-60 Days", 45)
    assert (settled.paid, settled.outstanding, settled.aging, settled.days_overdue) == (True, False, "Paid", 0)


def test_payment_after_the_as_of_date_still_counts_as_open(invoices):
    entity_id = invoices("SMT260901", "2026-09-01", 2, 21.0)
    InvoiceStore.set_paid_date(entity_id, "2026-10-20")

    (status,) = invoice_statuses(date(2026, 10, 15), open_only=True)

    assert status.outstanding and status.aging == "1-30 Days"


def test_number_filter_ignores_case_and_open_only_skips_future_invoices(invoices):
    invoices("SMT260901", "2026-09-01", 1, 5.0)
    invoices("SMT261101", "2026-11-01", 1, 5.0, terms="Due on Receipt")

    assert [s.invoice_number for s in invoice_statuses(date(2026, 10, 1), number=" smt261101 ")] == ["SMT261101"]
    assert [s.invoice_number for s in invoice_statuses(date(2026, 10, 1), open_only=True)] == ["SMT260901"]
