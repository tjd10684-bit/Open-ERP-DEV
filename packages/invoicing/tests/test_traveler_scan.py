import tkinter as tk
from uuid import uuid4

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from invoicing import gui
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from job_traveler import po_review
from job_traveler.persistence import JobStore, JobTravelerStore
from job_traveler.scanning import scan_payload
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import open_connection


@pytest.fixture
def screen(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    CustomerStore.save(Customer(name="Example", customer_code="EX", default_terms="NET45"))
    build = PartBuild(customer="Example", part_number="PART-1", revision="A")
    PartBuildStore.save(build)
    po = PurchaseOrder(customer="Example", po_number="78051")
    line = po.add_line_item("PART-1", "A", 10, "2026-11-01", build.entity_id)
    po.add_line_item("PART-1", "A", 20, "2026-12-01", build.entity_id)
    PurchaseOrderStore.save(po)
    _job, traveler = po_review.save_reviewed(
        po.entity_id, line.entity_id, reviewed_version=po_review.source_version(po.entity_id, line.entity_id),
    )
    root = tk.Tk()
    monkeypatch.setattr(tk, "_default_root", root)
    root.withdraw()
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    frame = gui.InvoicingFrame(root)
    frame.traveler_scan_var.set(scan_payload(traveler.entity_id))
    yield frame, po, traveler, errors
    root.destroy()


def test_scan_loads_exact_po_line_customer_terms_and_remaining_quantity(screen):
    frame, po, _traveler, errors = screen
    duplicate = PurchaseOrder(customer="Example", po_number=po.po_number)
    duplicate.add_line_item("OTHER", "B", 90, "2026-12-01")
    PurchaseOrderStore.save(duplicate)
    previous = Invoice(invoice_number="EX-OLD", customer="Example", purchase_order_id=po.entity_id)
    previous.add_line_item(po.line_items[0].entity_id, "PART-1", "A", 3, 10)
    InvoiceStore.save(previous)
    assert frame._scan_traveler() == "break"
    assert not errors
    assert frame.invoice.purchase_order_id == po.entity_id
    assert frame.customer_po_var.get() == "78051"
    assert frame.customer_var.get() == "Example" and frame.terms_var.get() == "NET45"
    assert frame.po_lines_tree.selection() == (po.line_items[0].entity_id,)
    assert frame.invoice_quantity_var.get() == "7"
    assert not frame.invoice.line_items and frame.current_invoice_id is None
    assert len(InvoiceStore.list_summaries()) == 1
    assert not frame.traveler_scan_var.get()


def test_scan_uses_injected_traveler_lookups(screen, monkeypatch):
    from erp_api.client import ApiClient, RemoteProductionLookups
    from erp_api.local import LocalApiServer

    original = po_review.require_current

    def require_current(traveler_id):
        import threading

        assert threading.current_thread() is not threading.main_thread()
        return original(traveler_id)

    frame, po, _traveler, errors = screen
    server = LocalApiServer()
    try:
        monkeypatch.setattr(po_review, "require_current", require_current)
        frame._traveler_lookups = RemoteProductionLookups(ApiClient(server.base_url, server.token))
        assert frame._scan_traveler() == "break"
        assert not errors
        assert frame.po_lines_tree.selection() == (po.line_items[0].entity_id,)
    finally:
        server.stop()


@pytest.mark.parametrize("problem", ["invalid", "unknown", "out_of_sync", "closed", "removed"])
def test_rejected_scan_preserves_invoice(screen, problem):
    frame, po, _traveler, errors = screen
    identity = frame.invoice.entity_id
    frame.invoice_number_var.set("KEEP")
    if problem == "invalid":
        frame.traveler_scan_var.set("78051")
    elif problem == "unknown":
        frame.traveler_scan_var.set(scan_payload(str(uuid4())))
    elif problem == "closed":
        PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    elif problem == "removed":
        # PO saves now refuse this; an older client or legacy data can still leave the orphan.
        with open_connection() as connection:
            connection.execute("DELETE FROM purchase_order_line_items WHERE id=?", (po.line_items[0].entity_id,))
    else:
        po.line_items[0].quantity = 30
        PurchaseOrderStore.save(po)
    frame._scan_traveler()
    assert errors
    assert frame.invoice.entity_id == identity and frame.invoice_number_var.get() == "KEEP"


def test_cancel_preserves_unsaved_invoice(screen, monkeypatch):
    frame, _po, _traveler, errors = screen
    identity = frame.invoice.entity_id
    frame.attn_var.set("KEEP")
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: None)
    frame._scan_traveler()
    assert not errors and frame.invoice.entity_id == identity
    assert frame.attn_var.get() == "KEEP"


def test_source_change_during_confirmation_is_rejected(screen, monkeypatch):
    frame, po, _traveler, errors = screen
    identity = frame.invoice.entity_id

    def confirm(*args):
        po.line_items[0].quantity = 30
        PurchaseOrderStore.save(po)
        return True

    monkeypatch.setattr(frame, "_confirm_discard_changes", confirm)
    frame._scan_traveler()
    assert errors and frame.invoice.entity_id == identity


def test_component_traveler_is_rejected_for_invoice(screen):
    frame, po, traveler, errors = screen
    assembly = PartBuildStore.load(po.line_items[0].part_build_id)
    component = PartBuild(customer="Example", part_number="COMP-1", revision="A")
    PartBuildStore.save(component)
    component_step = OperationLine(op_type="Sub Component", description="Install component")
    assembly.operation_lines.append(component_step)
    assembly.expense_lines.append(ExpenseLine(
        name="Component", component_build_id=component.entity_id, component_quantity=1,
        linked_operation_id=component_step.entity_id,
    ))
    PartBuildStore.save(assembly)
    job, _traveler = po_review.save_reviewed(
        po.entity_id, po.line_items[0].entity_id, traveler.entity_id,
        reviewed_version=po_review.source_version(po.entity_id, po.line_items[0].entity_id),
    )
    component_job = JobStore.children(job.entity_id)[0]
    component_traveler = JobTravelerStore.list_for_job(component_job.entity_id)[0]
    frame.traveler_scan_var.set(scan_payload(component_traveler.entity_id))

    frame._scan_traveler()

    assert errors and "component of assembly" in errors[-1][1]
    assert not frame.invoice.line_items and frame.invoice.purchase_order_id == ""


def test_scanner_enter_loads_without_saving(screen):
    frame, po, _traveler, errors = screen
    root = frame.winfo_toplevel()
    frame.pack(fill="both", expand=True)
    root.deiconify()
    root.update()
    frame.traveler_scan_entry.focus_force()
    root.update()
    frame.traveler_scan_entry.event_generate("<Return>")
    root.update()
    assert not errors and frame.invoice.purchase_order_id == po.entity_id
    assert not InvoiceStore.list_summaries()
