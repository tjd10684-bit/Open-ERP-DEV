import csv
from decimal import Decimal

import pytest

from expense_tracker.expense_model import ExpenseLine, Purchase
from expense_tracker.persistence import ExpenseStore
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import create_database_file


@pytest.fixture
def paired_files(tmp_path, request):
    import fitz

    text = """PNC
For the Period 01/01/2026 to 01/31/2026
Balance Summary
Beginning balance
Deposits and other additions
Checks and other deductions
Ending balance
100.00
50.00
15.00
135.00
Daily Balance
01/01
100.00
01/02
150.00
01/03
135.00
Activity Detail
Deposits
01/02
50.00
Deposit
Debit Card Purchases
01/03
5.00
Purchase A
01/03
10.00
Purchase B
Detail of Services
"""
    pdf = tmp_path / "synthetic-statement.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), text, fontsize=9)
        document.save(pdf)
    csv_path = tmp_path / "synthetic-activity.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        if getattr(request, "param", "legacy") == "posted":
            writer.writerow(["Date", "Description", "Withdrawals", "Deposits", "Category"])
            writer.writerows([
                ["01/03/2026", "Purchase B", "-10.0", "", "Utilities"],
                ["01/03/2026", "Purchase A", "-5", "", "Miscellaneous"],
                ["01/02/2026", "Deposit", "", "50", "Uncategorized"],
            ])
        else:
            writer.writerow(["Transaction Date", "Transaction Description", "Amount"])
            writer.writerows([
                ["PENDING - 02/01/2026", "Pending", "-1"],
                ["2026-01-03", "Purchase B", "-10"],
                ["2026-01-03", "Purchase A", "-5"],
                ["2026-01-02", "Deposit", "50"],
            ])
    return csv_path, pdf


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "finance.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def transactions(selected_database):
    suppliers = {row["name"]: row["id"] for row in ExpenseStore.references("suppliers")}
    categories = {row["name"]: row["id"] for row in ExpenseStore.references("categories")}
    purchase = Purchase(
        supplier_id=suppliers["McMaster-Carr"], expense_date="2026-01-05", reference="SYNTHETIC",
        lines=[
            ExpenseLine(category_id=categories["MATERIALS"], description="Synthetic material",
                        quantity=Decimal(2), price=Decimal("20")),
            ExpenseLine(category_id=categories["OFFICE"], description="Synthetic office",
                        quantity=None, pricing_mode="Flat Amount", price=Decimal("10")),
        ], tax=Decimal("3"), shipping=Decimal("5"),
    )
    ExpenseStore.save(purchase)
    po = PurchaseOrder(po_number="TEST-PO", customer="Synthetic Customer", date_received="2026-01-01")
    po.add_line_item("TEST-PART", "A", 10, "2026-11-10")
    PurchaseOrderStore.save(po)
    invoice = Invoice(invoice_number="SYNTHETIC-1", date="2026-01-10", customer=po.customer,
                      purchase_order_id=po.entity_id, customer_po_number=po.po_number, terms="NET30")
    invoice.add_line_item(po.line_items[0].entity_id, "TEST-PART", "A", 4, 25)
    InvoiceStore.save(invoice)
    return purchase, po, invoice, categories
