"""Blanket closeout: finish a blanket PO with one closeout invoice instead of a made-up release."""

import tkinter as tk
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import fitz
import pytest

from finance.persistence import load_data
from invoicing.gui import InvoicingFrame
from invoicing.invoice_model import DEFAULT_TERMS, Invoice
from invoicing.persistence import InvoiceStore
from invoicing.report_generator import generate_report
from master_schedule import gui
from master_schedule.blanket_closeout import build_closeout_plan, load_blanket_po, save_closeout
from master_schedule.gui import MasterScheduleFrame
from master_schedule.persistence import ScheduleStore
from master_schedule.schedule_model import BLANKET
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database

TODAY = date(2026, 11, 20)


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))


def _release(order, *lines):
    release = PurchaseOrder(po_number=f"{order.po_number}-REL", customer=order.customer, order_type="Release",
                            blanket_order_id=order.entity_id)
    for part, revision, quantity in lines:
        release.add_line_item(part, revision, quantity, "2026-12-01")
    PurchaseOrderStore.save(release)
    return release


@pytest.fixture
def blanket(selected_database):
    """BRKT 100 @ $2.50 and PIN 50 @ $1.00. R01 (BRKT 30, PIN 20) is invoiced; R02 (BRKT 20) is open."""
    order = PurchaseOrder(po_number="BL-9", customer="Acme", order_type="Blanket")
    order.add_line_item("BRKT", "B", 100, "2027-06-30", unit_price=2.5)
    order.add_line_item("PIN", "", 50, "2027-06-30", unit_price=1.0)
    PurchaseOrderStore.save(order)
    first = _release(order, ("BRKT", "B", 30), ("PIN", "", 20))
    invoice = Invoice(invoice_number="ACM-1", date="2026-10-01", customer="Acme", customer_po_number="BL-9",
                      purchase_order_id=first.entity_id)
    for line, price in zip(first.line_items, (2.5, 1.0)):
        invoice.add_line_item(line.entity_id, line.part_number, line.revision, line.quantity, price)
    InvoiceStore.save(invoice)
    second = _release(order, ("BRKT", "B", 20))
    return SimpleNamespace(order=order, first=first, second=second)


def _balance_rows(order_id):
    return [row for row in ScheduleStore.load_rows(include_closed=True)
            if row.purchase_order_id == order_id and row.is_blanket_balance]


def test_plan_bills_what_was_never_released_and_lists_every_release(blanket):
    plan = build_closeout_plan(blanket.order.entity_id, today=TODAY)

    invoice = plan.invoice
    assert (invoice.date, invoice.customer, invoice.customer_po_number, invoice.terms) == (
        "2026-11-20", "Acme", "BL-9", DEFAULT_TERMS)
    assert [(line.part_number, line.quantity_invoiced, line.quantity_shipped, line.price_each, line.extended_price)
            for line in invoice.line_items] == [("BRKT", 50, 50, 2.5, 125.0), ("PIN", 30, 30, 1.0, 30.0)]
    assert plan.total == 155.0
    assert [(row.kind, row.part_number, row.label, row.quantity, row.still_open, row.price_each)
            for row in plan.rows] == [
        ("part", "BRKT", "", 100, False, 2.5),
        ("release", "BRKT", "R01", 30, False, None),
        ("release", "BRKT", "R02", 20, True, None),
        ("part", "PIN", "", 50, False, 1.0),
        ("release", "PIN", "R01", 20, False, None),
    ]
    assert [part.open_releases for part in plan.parts] == [("R02",), ()]


def test_saved_closeout_finishes_the_blanket_until_paid_then_lines_close(blanket):
    plan = build_closeout_plan(blanket.order.entity_id, today=TODAY)
    invoice_id = save_closeout(plan)

    assert plan.invoice.invoice_number.startswith("ACM")
    assert InvoiceStore.closeout_invoices() == {blanket.order.entity_id: (invoice_id, plan.invoice.invoice_number)}
    assert InvoiceStore.closeout_rows(invoice_id) == plan.rows
    assert all(item.closed_out and item.remaining == 0 for item in load_blanket_po(blanket.order.entity_id))
    balance = _balance_rows(blanket.order.entity_id)
    assert [(row.billing_status, row.can_close, row.open_value) for row in balance] == [("INVOICED", False, 0.0)] * 2

    finance = load_data()
    assert next(revenue.amount for revenue in finance.revenues if revenue.entity_id == invoice_id) == Decimal("155.00")
    assert {(order.planned, order.blanket_remaining) for order in finance.orders if order.blanket} == {(Decimal(0), 0)}

    InvoiceStore.set_paid_date(invoice_id, "2026-12-15")
    balance = _balance_rows(blanket.order.entity_id)
    assert [(row.billing_status, row.can_close) for row in balance] == [("PAID", True)] * 2
    ScheduleStore.close_confirmed_lines([row.line_id for row in balance])
    assert all(row.closed for row in _balance_rows(blanket.order.entity_id))


def test_a_blanket_is_closed_out_once_and_then_locked(blanket):
    plan = build_closeout_plan(blanket.order.entity_id, today=TODAY)
    save_closeout(plan)
    number = plan.invoice.invoice_number

    with pytest.raises(ValueError, match="already closed out"):
        build_closeout_plan(blanket.order.entity_id, today=TODAY)
    again = Invoice(invoice_number="ACM-2", date="2026-11-21", customer="Acme", customer_po_number="BL-9",
                    purchase_order_id=blanket.order.entity_id)
    with pytest.raises(ValueError, match=f"already closed out on invoice {number}"):
        InvoiceStore.save_blanket_closeout(again, plan.rows)

    with pytest.raises(ValueError, match=f"closed out on invoice {number}, so it can't be changed"):
        PurchaseOrderStore.save(PurchaseOrderStore.load(blanket.order.entity_id))
    with pytest.raises(ValueError, match="nothing more can be released"):
        _release(blanket.order, ("BRKT", "B", 5))
    # The open release is still invoiced on its own, so it can be edited, but not grown.
    second = PurchaseOrderStore.load(blanket.second.entity_id)
    second.line_items[0].due_date = "2026-12-20"
    PurchaseOrderStore.save(second)
    second.line_items[0].quantity = 25
    with pytest.raises(ValueError, match="can't be increased"):
        PurchaseOrderStore.save(second)


def test_agent_blanket_query_reports_the_closeout(blanket):
    from master_front_end.access import Access
    from master_schedule.agent_api import query_blankets

    save_closeout(build_closeout_plan(blanket.order.entity_id, today=TODAY))

    records = query_blankets(database._database_path, Access(), {"po_number": "bl-9"})["records"]
    assert {(record["part_number"], record["closed_out"], record["remaining_unreleased"]) for record in records} == {
        ("BRKT", True, 0), ("PIN", True, 0)}


def test_closeout_header_can_change_but_its_lines_cannot(blanket):
    invoice_id = save_closeout(build_closeout_plan(blanket.order.entity_id, today=TODAY))
    invoice = InvoiceStore.load(invoice_id)
    invoice.attn = "Accounts Payable"
    invoice.terms = "NET30"
    InvoiceStore.save(invoice)
    assert InvoiceStore.load(invoice_id).attn == "Accounts Payable"

    invoice.line_items[0].set_price_each(3.0)
    with pytest.raises(ValueError, match="lines and PO can't be changed"):
        InvoiceStore.save(invoice)


def test_used_up_blanket_gets_a_paid_zero_closeout(selected_database):
    order = PurchaseOrder(po_number="BL-3", customer="Acme", order_type="Blanket")
    order.add_line_item("BRKT", "B", 30, "2027-06-30")  # No price is needed when nothing is billed.
    PurchaseOrderStore.save(order)
    _release(order, ("BRKT", "B", 30))

    plan = build_closeout_plan(order.entity_id, today=TODAY)
    assert plan.invoice.line_items == [] and plan.total == 0
    invoice_id = save_closeout(plan)

    assert InvoiceStore.load(invoice_id).paid_date == "2026-11-20"
    assert [(row.billing_status, row.can_close) for row in _balance_rows(order.entity_id)] == [("PAID", True)]
    assert next(revenue.amount for revenue in load_data().revenues if revenue.entity_id == invoice_id) == 0


def test_unpriced_blanket_with_quantity_left_is_refused(selected_database):
    order = PurchaseOrder(po_number="BL-4", customer="Acme", order_type="Blanket")
    order.add_line_item("BRKT", "B", 30, "2027-06-30")
    PurchaseOrderStore.save(order)
    with pytest.raises(ValueError, match="Set the price on the blanket PO in PO Builder first"):
        build_closeout_plan(order.entity_id, today=TODAY)
    assert InvoiceStore.closeout_invoices() == {}


def test_legacy_blanket_lists_its_release_lines_by_line_number(selected_database):
    legacy = PurchaseOrder(po_number="LEG-1", customer="Acme")
    legacy.add_line_item("BRKT", "B", 30, "2026-10-01")
    balance = legacy.add_line_item("BRKT", "B", 70, "2027-06-30", unit_price=2.0)
    PurchaseOrderStore.save(legacy)
    ScheduleStore.set_manual_status(balance.entity_id, BLANKET)

    plan = build_closeout_plan(legacy.entity_id, today=TODAY)
    assert [(row.label, row.quantity, row.still_open) for row in plan.rows] == [("", 100, False), ("Line 1", 30, True)]
    assert [(line.purchase_order_line_item_id, line.quantity_invoiced) for line in plan.invoice.line_items] == [
        (balance.entity_id, 70)]
    save_closeout(plan)
    with pytest.raises(ValueError, match="closed out on invoice"):
        PurchaseOrderStore.save(PurchaseOrderStore.load(legacy.entity_id))


def test_closeout_pdf_prints_the_blanket_history(blanket, tmp_path):
    plan = build_closeout_plan(blanket.order.entity_id, today=TODAY)
    invoice_id = save_closeout(plan)
    path = generate_report(InvoiceStore.load(invoice_id), None, tmp_path / "closeout.pdf",
                           closeout=InvoiceStore.closeout_rows(invoice_id))
    with fitz.open(path) as document:
        pages = [page.get_text().replace("\n", " ") for page in document]
    assert len(pages) == 3
    first = pages[0]
    for expected in ("CLOSEOUT INVOICE", "Blanket closeout", "BRKT", "\u203a R01", "\u203a R02 (open, invoiced separately)",
                     "\u00bb Remaining on blanket", "125.00", "30.00", "155.00", "finishes blanket PO BL-9"):
        assert expected in first, expected
    assert "Only the remaining blanket quantity ships" in pages[1]


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def _click_in_dialog(screen, label):
    def run():
        dialog = next(child for child in screen.winfo_children() if isinstance(child, tk.Toplevel))
        try:
            frame = dialog.winfo_children()[0]
            seen.append(" ".join(widget.cget("text") for widget in frame.winfo_children()
                                 if widget.winfo_class() == "TLabel"))
            buttons = frame.winfo_children()[-1].winfo_children()
            next(button for button in buttons if button.cget("text") == label).invoke()
        finally:
            if dialog.winfo_exists():  # Never leave a modal dialog blocking the test run.
                dialog.destroy()
    seen = []
    screen.after(50, run)
    return seen


def test_blankets_tab_closes_out_and_invoice_builder_keeps_the_lines(blanket, root, monkeypatch):
    opened = []
    screen = MasterScheduleFrame(root, on_open_invoice=opened.append)
    screen.refresh()
    key = "\x1f".join((blanket.order.entity_id, "brkt", "b"))
    screen.blanket_tree.selection_set(key)
    screen._update_blanket_buttons()
    assert screen.blanket_closeout_button.cget("text") == "Close Blanket..."
    assert MasterScheduleFrame(root).blanket_closeout_button is None  # No Invoice Builder to open it in.

    seen = _click_in_dialog(screen, "Cancel")
    screen._close_out_blanket()
    assert opened == [] and InvoiceStore.closeout_invoices() == {}
    assert "Total  $155.00" in seen[0] and "BRKT R02" in seen[0]

    _click_in_dialog(screen, "Create Closeout Invoice")
    screen._close_out_blanket()
    ((invoice_id, number),) = InvoiceStore.closeout_invoices().values()
    assert opened == [invoice_id]

    screen.show_used_blankets_var.set(True)
    screen._populate_blankets()
    screen.blanket_tree.selection_set(key)
    screen._update_blanket_buttons()
    assert screen.blanket_closeout_button.cget("text") == "Open Closeout Invoice"
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    screen._close_out_blanket()
    assert opened == [invoice_id, invoice_id]

    builder = InvoicingFrame(root)
    assert builder.open_invoice_id(invoice_id)
    assert "Blanket Closeout" in builder.lines_frame.cget("text")
    refused = []
    monkeypatch.setattr("invoicing.gui.messagebox.showinfo", lambda *args, **kwargs: refused.append(args[0]))
    builder.invoice_lines_tree.selection_set(builder.invoice.line_items[0].entity_id)
    builder._remove_invoice_line()
    builder._edit_price_each()
    builder._edit_quantity_shipped()
    builder._add_to_invoice()
    assert refused == ["Remove Line", "Edit Price Each", "Edit Qty Shipped", "Add to Invoice"]
    assert len(builder.invoice.line_items) == 2
    builder.attn_var.set("Accounts Payable")
    builder._save_invoice()
    assert InvoiceStore.load(invoice_id).attn == "Accounts Payable"
    assert InvoiceStore.load(invoice_id).invoice_number == number
    builder._reset_invoice()
    assert builder.lines_frame.cget("text") == "Invoice Lines"
