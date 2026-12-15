"""Session timeout: unattended save and draft recovery for invoices."""

import json
import tkinter as tk

import pytest

from invoicing.gui import InvoicingFrame
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.session import autosave, is_participant


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def po_line(selected_database):
    purchase_order = PurchaseOrder(po_number="PO-100", customer="Acme Co")
    line = purchase_order.add_line_item("P-1", "A", 10, "2026-10-15")
    PurchaseOrderStore.save(purchase_order)
    return purchase_order, line


@pytest.fixture
def frame(selected_database):
    root = tk.Tk()
    root.withdraw()
    screen = InvoicingFrame(root)
    root.update()
    yield screen
    root.destroy()


def test_untouched_screen_has_nothing_to_save(frame):
    assert is_participant(frame)
    assert autosave(frame) is None


def test_po_price_is_invoice_default_without_quote_lookup(frame, po_line, monkeypatch):
    purchase_order, line = po_line
    line.unit_price = 17.25
    PurchaseOrderStore.save(purchase_order)
    frame._use_purchase_order(PurchaseOrderStore.load(purchase_order.entity_id))
    frame.po_lines_tree.selection_set(line.entity_id)
    frame.invoice_quantity_var.set("3")
    monkeypatch.setattr("invoicing.gui.QuoteStore.find_line_item",
                        lambda *a: pytest.fail("PO price must take precedence"))
    monkeypatch.setattr(frame, "_price_non_quoted_line",
                        lambda *a: pytest.fail("PO price needs no cost calculation"))
    frame._add_to_invoice()
    assert frame.invoice.line_items[0].price_each == 17.25
    assert frame.invoice.line_items[0].extended_price == 51.75


def test_quote_price_uses_the_injected_store(frame, po_line, monkeypatch):
    purchase_order, line = po_line
    frame._use_purchase_order(PurchaseOrderStore.load(purchase_order.entity_id))
    frame.po_lines_tree.selection_set(line.entity_id)
    frame.invoice_quantity_var.set("4")
    lookups = []

    class RemoteQuoteStore:
        def find_line_item(self, customer, part_number, revision, quantity):
            lookups.append((customer, part_number, revision, quantity))
            return {"price_each": 18.5}

    frame._quote_store = RemoteQuoteStore()
    monkeypatch.setattr(
        "invoicing.gui.QuoteStore.find_line_item",
        lambda *_args: pytest.fail("Invoicing bypassed its injected Quote store"),
    )

    frame._add_to_invoice()

    assert lookups == [("Acme Co", "P-1", "A", 10)]
    assert frame.invoice.line_items[0].price_each == 18.5
    assert frame.invoice.line_items[0].extended_price == 74.0


def test_generate_invoice_button_and_empty_invoice_prompt(frame, monkeypatch):
    buttons = [
        child for section in frame.winfo_children() for child in section.winfo_children()
        if child.winfo_class() == "TButton"
    ]
    button = next(child for child in buttons if child.cget("text") == "Generate Invoice")
    prompts = []
    monkeypatch.setattr("invoicing.gui.messagebox.showinfo", lambda *a, **k: prompts.append(a))
    monkeypatch.setattr(frame, "_lookup_selection_valid", lambda: True)
    button.invoke()
    assert prompts == [("Generate Invoice", "Add at least one line before generating an invoice PDF.")]


def test_loaded_existing_invoice_has_nothing_to_save(frame, po_line):
    purchase_order, line = po_line
    invoice = Invoice(invoice_number="ACM261006", purchase_order_id=purchase_order.entity_id)
    invoice.add_line_item(line.entity_id, "P-1", "A", 2, 12.5)
    InvoiceStore.save(invoice, as_new=True)

    assert frame.open_invoice_id(invoice.entity_id)

    assert autosave(frame) is None


def test_valid_invoice_edit_saves_unattended(frame, po_line):
    purchase_order, line = po_line
    frame._use_purchase_order(purchase_order)
    frame.invoice.add_line_item(line.entity_id, "P-1", "A", 3, 10.0)
    frame._refresh_invoice_lines()
    frame.terms_var.set("NET45")

    result = autosave(frame)

    assert result is not None and result.status == "saved"
    saved = InvoiceStore.load(frame.current_invoice_id)
    assert saved.terms == "NET45"
    assert saved.line_items[0].extended_price == 30.0
    assert not frame.has_unsaved_changes()


@pytest.mark.parametrize("answer", [None, False, True])
def test_new_invoice_asks_to_save_unsaved_work(frame, po_line, monkeypatch, answer):
    purchase_order, line = po_line
    frame._use_purchase_order(purchase_order)
    frame.invoice.add_line_item(line.entity_id, "P-1", "A", 3, 10.0)
    frame._refresh_invoice_lines()
    asked = []
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel",
                        lambda *a, **k: asked.append(a) or answer)

    frame._new_invoice()

    assert len(asked) == 1 and "this invoice" in asked[0][1]
    assert bool(frame.invoice.line_items) is (answer is None)
    assert bool(InvoiceStore.list_summaries()) is bool(answer)


def test_incomplete_invoice_becomes_draft_and_restores(frame):
    frame.terms_var.set("NETabc")
    frame.invoice_quantity_var.set("not a number")

    result = autosave(frame)

    assert result is not None and result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame._reset_invoice()
    frame.session_restore(draft)

    assert frame.terms_var.get() == "NETabc"
    assert frame.invoice_quantity_var.get() == "not a number"
    assert frame.has_unsaved_changes()
