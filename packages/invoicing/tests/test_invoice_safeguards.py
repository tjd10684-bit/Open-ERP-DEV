"""Invoice Builder safeguards: whole-number quantities, closed lines, one PO per invoice,
and the packing slip's Qty Ordered."""

import tkinter as tk

import fitz
import pytest

from invoicing import gui
from invoicing.invoice_model import Invoice
from invoicing.report_generator import generate_report
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.company_profile import CompanyProfile


def test_invoice_pdf_prints_special_characters_as_typed(tmp_path):
    from customer_registry.customer_model import Customer

    invoice = Invoice(
        invoice_number="INV<1>", date="2026-11-08", customer="Smith & Sons <LLC>",
        customer_po_number="PO&7", terms="NET30", attn="A <b>B",
    )
    invoice.add_line_item("line-1", "P<1> & 2", "A", 2, 10.0)
    bill_to = Customer(name="Smith & Sons <LLC>", street_address="1 A&B <St>", city="Erie", state="PA", zip_code="16501")

    path = generate_report(invoice, bill_to, tmp_path / "special.pdf", CompanyProfile())

    with fitz.open(path) as pdf:
        text = " ".join("".join(page.get_text() for page in pdf).split())
    for typed in ("INV<1>", "Smith & Sons <LLC>", "PO&7", "Attn: A <b>B", "P<1> & 2", "1 A&B <St>"):
        assert typed in text


@pytest.fixture
def orders(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "open_erp.sqlite3"))
    first = PurchaseOrder(po_number="PO-100", customer="Acme Co")
    first.add_line_item("P-1", "A", 10, "2026-12-01", unit_price=5.0)
    first.add_line_item("P-2", "A", 4, "2026-12-01", unit_price=7.0)
    PurchaseOrderStore.save(first)
    second = PurchaseOrder(po_number="PO-200", customer="Acme Co")
    second.add_line_item("P-3", "B", 3, "2026-12-15", unit_price=9.0)
    PurchaseOrderStore.save(second)
    return first, second


@pytest.fixture
def frame(orders, monkeypatch):
    root = tk.Tk()
    root.withdraw()
    screen = gui.InvoicingFrame(root)
    screen.errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: screen.errors.append(args[1]))
    root.update()
    yield screen
    root.destroy()


def _stage(frame, order, line_index, quantity):
    frame._use_purchase_order(PurchaseOrderStore.load(order.entity_id))
    frame.po_lines_tree.selection_set(order.line_items[line_index].entity_id)
    frame.invoice_quantity_var.set(quantity)
    frame._add_to_invoice()


@pytest.mark.parametrize("typed, added", [("2.5", None), ("abc", None), ("0", None), ("3.0", 3), ("3", 3)])
def test_qty_to_invoice_must_be_a_whole_number(frame, orders, typed, added):
    _stage(frame, orders[0], 0, typed)
    if added is None:
        assert frame.invoice.line_items == []
        assert frame.errors and ("whole number" in frame.errors[-1] or "greater than zero" in frame.errors[-1])
    else:
        assert [line.quantity_invoiced for line in frame.invoice.line_items] == [added]


def test_a_line_closed_on_the_master_schedule_cannot_be_added(frame, orders):
    first, _second = orders
    PurchaseOrderStore.set_line_closed(first.line_items[0].entity_id, True)
    _stage(frame, first, 0, "2")
    assert frame.invoice.line_items == []
    assert "closed on the Master Schedule" in frame.errors[-1]
    _stage(frame, first, 1, "2")  # the PO's other, open line is fine
    assert [line.part_number for line in frame.invoice.line_items] == ["P-2"]


def _select(frame, monkeypatch, order, answer):
    asked = []
    monkeypatch.setattr(gui, "_RecordPicker", lambda *args, **kwargs: type("Pick", (), {"result": order.entity_id})())
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: asked.append(args[1]) or answer)
    frame._select_po()
    return asked


def test_selecting_another_po_on_an_invoice_with_lines_asks_first(frame, orders, monkeypatch):
    first, second = orders
    _stage(frame, first, 0, "2")
    asked = _select(frame, monkeypatch, second, False)
    assert len(asked) == 1 and "only one PO" in asked[0] and "Unsaved changes" in asked[0]
    assert frame._purchase_order.entity_id == first.entity_id
    assert len(frame.invoice.line_items) == 1

    asked = _select(frame, monkeypatch, second, True)
    assert frame._purchase_order.entity_id == second.entity_id
    assert frame.invoice.line_items == [] and frame.current_invoice_id is None
    assert frame.invoice.purchase_order_id == second.entity_id


def test_selecting_a_po_on_an_empty_invoice_does_not_ask(frame, orders, monkeypatch):
    first, second = orders
    frame._use_purchase_order(PurchaseOrderStore.load(first.entity_id))
    assert _select(frame, monkeypatch, second, False) == []
    assert frame._purchase_order.entity_id == second.entity_id


def test_packing_slip_shows_the_po_ordered_quantity_for_a_partial_shipment(tmp_path, orders):
    first, _second = orders
    line = first.line_items[0]
    invoice = Invoice(invoice_number="ACM261101", customer="Acme Co", customer_po_number="PO-100",
                      purchase_order_id=first.entity_id)
    invoice.add_line_item(line.entity_id, line.part_number, line.revision, 4, 5.0, quantity_shipped=3)
    path = generate_report(invoice, None, tmp_path / "invoice.pdf", CompanyProfile(name="Shop"),
                           ordered_quantities={line.entity_id: line.quantity})
    with fitz.open(path) as document:
        slip = document[1]
        table = [cell for cell in slip.get_text().split("\n") if cell.strip()]
    start = table.index("Qty Shipped")
    assert table[start + 1:start + 4] == ["P-1", "10", "3"]  # ordered 10, shipped 3 (invoiced 4)


def test_invoice_generates_erp_and_downloads_copies(frame, orders, tmp_path, monkeypatch):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from qms_common import generated_files
    from qms_common.document_store import setup_document_root

    root = setup_document_root(tmp_path / "ERP")
    CustomerStore.save(Customer(name="Acme Co", customer_code="ACM"))
    _stage(frame, orders[0], 0, "2")
    frame.invoice.invoice_number = "ACM-123"
    frame._write_header_from_invoice()
    notices = []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append((args, kwargs)))
    frame._generate_report()
    assert not frame.errors
    originals = list(root.rglob("INVOICE ACM-123.pdf"))
    assert len(originals) == 1 and "INVOICES" in originals[0].parts
    copy = notices[-1][0][2]
    assert copy.parent == tmp_path / "Downloads" / "Open ERP - Invoices"
    assert copy.read_bytes() == originals[0].read_bytes()
    with fitz.open(copy) as document:
        assert len(document) == 3
    assert str(originals[0]) not in notices[-1][1]["erp_message"]
    before = originals[0].read_bytes()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
    frame._generate_report()
    assert originals[0].read_bytes() == before and len(notices) == 1
