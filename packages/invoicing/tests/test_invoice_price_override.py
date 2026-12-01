import tkinter as tk

import pytest

from invoicing import gui
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database


@pytest.mark.parametrize("price", [0, -1, float("nan"), float("inf"), float("-inf"), 1e308])
def test_invalid_override_preserves_existing_amounts(price):
    invoice = Invoice()
    line = invoice.add_line_item("PO-line", "P-1", "A", 10, 25)
    with pytest.raises(ValueError):
        line.set_price_each(price)
    assert line.price_each == 25
    assert line.extended_price == 250


def test_invoice_override_updates_only_selected_line_and_survives_save(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    po = PurchaseOrder(po_number="B-100", customer="Acme")
    po_line = po.add_line_item("P-1", "A", 10, "2026-10-15")
    PurchaseOrderStore.save(po)
    root = tk.Tk()
    root.withdraw()
    try:
        frame = gui.InvoicingFrame(root)
        frame.invoice = Invoice(invoice_number="ACM-TEST", purchase_order_id=po.entity_id)
        frame._write_header_from_invoice()
        selected = frame.invoice.add_line_item(po_line.entity_id, "P-1", "A", 4, 25, quantity_shipped=2)
        other = frame.invoice.add_line_item(po_line.entity_id, "P-1", "A", 2, 25)
        frame._refresh_invoice_lines()
        frame._saved_snapshot = frame._current_snapshot()
        frame.invoice_lines_tree.selection_set(selected.entity_id)
        monkeypatch.setattr(gui.simpledialog, "askfloat", lambda *a, **k: 18.75)
        frame._edit_price_each()
        assert selected.price_each == 18.75
        assert selected.extended_price == 75
        assert selected.quantity_shipped == 2
        assert other.price_each == 25
        assert frame.total_label.cget("text") == "Total: $125.00"
        assert frame._current_snapshot() != frame._saved_snapshot
        saved = InvoiceStore.save(frame.invoice, as_new=True)
        loaded = InvoiceStore.load(saved)
        assert loaded.line_items[0].price_each == 18.75
        assert loaded.line_items[0].extended_price == 75
        assert loaded.total == 125
        frame._refresh_invoice_lines()
        frame.invoice_lines_tree.selection_set(selected.entity_id)
        monkeypatch.setattr(gui.simpledialog, "askfloat", lambda *a, **k: None)
        frame._edit_price_each()
        assert selected.price_each == 18.75
        errors = []
        monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
        monkeypatch.setattr(gui.simpledialog, "askfloat", lambda *a, **k: float("nan"))
        frame._edit_price_each()
        assert errors
        assert selected.price_each == 18.75
        frame.invoice_lines_tree.selection_remove(selected.entity_id)
        notices = []
        monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: notices.append(a))
        frame._edit_price_each()
        assert notices
    finally:
        root.destroy()
