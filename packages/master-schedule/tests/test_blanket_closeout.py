"""Blanket closeout: finish a blanket PO with one closeout invoice instead of a made-up release."""

import tkinter as tk
import os
from pathlib import Path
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
from job_traveler import po_review
from job_traveler.persistence import JobStore, JobTravelerStore
from job_traveler.review_screen import POReviewFrame
from master_schedule import gui
from master_schedule.blanket_closeout import build_closeout_plan, load_blanket_po, save_closeout
from master_schedule.gui import MasterScheduleFrame
from master_schedule.persistence import ScheduleStore
from master_schedule.schedule_model import BLANKET
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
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


def _build(part, revision):
    build = PartBuild(customer="Acme", part_number=part, revision=revision,
                      operation_lines=[OperationLine(op_type="Inspect", description="Check final dimensions")])
    PartBuildStore.save(build)
    return build


@pytest.fixture
def blanket(selected_database):
    """BRKT 100 @ $2.50 and PIN 50 @ $1.00. R01 (BRKT 30, PIN 20) is invoiced; R02 (BRKT 20) is open."""
    order = PurchaseOrder(po_number="BL-9", customer="Acme", order_type="Blanket")
    order.add_line_item("BRKT", "B", 100, "2027-06-30", _build("BRKT", "B").entity_id, unit_price=2.5)
    order.add_line_item("PIN", "", 50, "2027-06-30", _build("PIN", "").entity_id, unit_price=1.0)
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
    assert JobStore.list_for_purchase_order(blanket.order.entity_id) == []
    assert [(item.tree.job.part_number, item.tree.job.quantity) for item in plan.jobs] == [("BRKT", 50), ("PIN", 30)]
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
    jobs = [JobStore.load(row["id"]) for row in JobStore.list_for_purchase_order(blanket.order.entity_id)]
    assert {(job.part_number, job.quantity) for job in jobs} == {("BRKT", 50), ("PIN", 30)}
    for job in jobs:
        traveler, = JobTravelerStore.list_for_job(job.entity_id)
        assert po_review.require_current(traveler.entity_id) == (job, traveler)
        updated_job, updated_traveler = po_review.save_reviewed(
            job.purchase_order_id, job.purchase_order_line_item_id, traveler.entity_id,
            reviewed_version=po_review.source_version(job.purchase_order_id, job.purchase_order_line_item_id),
        )
        assert (updated_job.entity_id, updated_traveler.entity_id, updated_job.quantity) == (
            job.entity_id, traveler.entity_id, job.quantity,
        )
    assert [line.quantity for line in PurchaseOrderStore.load(blanket.order.entity_id).line_items] == [100, 50]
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
    from erp_api.access import Access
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
    assert JobStore.list_for_purchase_order(order.entity_id) == []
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
    balance = legacy.add_line_item("BRKT", "B", 70, "2027-06-30", _build("BRKT", "B").entity_id, unit_price=2.0)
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
    synced = []
    screen = MasterScheduleFrame(root, on_open_invoice=opened.append)
    screen.on_traveler_saved = lambda job, traveler: (
        synced.append((job.entity_id, traveler.entity_id)) or Path(__file__), "Inspection ready",
    )
    screen.refresh()
    key = "\x1f".join((blanket.order.entity_id, "brkt", "b"))
    screen.blanket_tree.selection_set(key)
    screen._update_blanket_buttons()
    assert screen.blanket_closeout_button.cget("text") == "Close Blanket..."
    assert MasterScheduleFrame(root).blanket_closeout_button is None  # No Invoice Builder to open it in.

    seen = _click_in_dialog(screen, "Cancel")
    screen._close_out_blanket()
    assert opened == [] and InvoiceStore.closeout_invoices() == {}
    assert JobStore.list_for_purchase_order(blanket.order.entity_id) == [] and synced == []
    assert "Total  $155.00" in seen[0] and "BRKT R02" in seen[0]

    _click_in_dialog(screen, "Create Closeout Invoice")
    screen._close_out_blanket()
    ((invoice_id, number),) = InvoiceStore.closeout_invoices().values()
    assert opened == [invoice_id]
    assert len(synced) == 2

    screen.show_used_blankets_var.set(True)
    screen._populate_blankets()
    screen.blanket_tree.selection_set(key)
    screen._update_blanket_buttons()
    assert screen.blanket_closeout_button.cget("text") == "Open Closeout Invoice"
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    screen._close_out_blanket()
    assert opened == [invoice_id, invoice_id]

    builder = InvoicingFrame(root)
    jobs_opened = []
    builder.on_open_job = lambda po_id, line_id: jobs_opened.append((po_id, line_id)) or True
    assert builder.open_invoice_id(invoice_id)
    assert "Blanket Closeout" in builder.lines_frame.cget("text")
    refused = []
    monkeypatch.setattr("invoicing.gui.messagebox.showinfo", lambda *args, **kwargs: refused.append(args[0]))
    builder.invoice_lines_tree.selection_set(builder.invoice.line_items[0].entity_id)
    builder._open_closeout_job()
    assert jobs_opened == [(blanket.order.entity_id, blanket.order.line_items[0].entity_id)]
    review = POReviewFrame(root)
    assert review.open_po_line(*jobs_opened[0])
    assert review.quantity_var.get() == "50"
    assert review.save_button.cget("text") == "Update Traveler"
    assert str(review.report_button.cget("state")) == "normal"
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
    assert not builder.closeout_job_button.winfo_manager()


def test_closeout_jobs_roll_back_with_the_invoice(blanket, monkeypatch):
    plan = build_closeout_plan(blanket.order.entity_id, today=TODAY)
    save_tree = po_review._save_job_tree_with_connection
    saved = []

    def fail_second(connection, tree, **kwargs):
        if saved:
            raise ValueError("Cannot save second closeout job")
        save_tree(connection, tree, **kwargs)
        saved.append(tree.job.entity_id)

    with monkeypatch.context() as patch:
        patch.setattr(po_review, "_save_job_tree_with_connection", fail_second)
        with pytest.raises(ValueError, match="second closeout job"):
            save_closeout(plan)
    assert saved
    assert InvoiceStore.closeout_invoices() == {}
    assert JobStore.list_for_purchase_order(blanket.order.entity_id) == []
    assert [part.remaining for part in load_blanket_po(blanket.order.entity_id)] == [50, 30]
    save_closeout(plan)
    assert len(JobStore.list_for_purchase_order(blanket.order.entity_id)) == 2


@pytest.mark.parametrize("change", ["build", "release", "customer"])
def test_closeout_requires_a_build_and_rejects_stale_job_previews(blanket, change):
    order = blanket.order
    build_id = order.line_items[0].part_build_id
    order.line_items[0].part_build_id = ""
    PurchaseOrderStore.save(order)
    with pytest.raises(ValueError, match="Closeout job for BRKT.*no available part build"):
        build_closeout_plan(order.entity_id, today=TODAY)
    assert InvoiceStore.closeout_invoices() == {}
    order.line_items[0].part_build_id = build_id
    PurchaseOrderStore.save(order)
    if change == "customer":
        build = PartBuildStore.load(build_id)
        build.customer = "Other Example Customer"
        PartBuildStore.save(build)
        with pytest.raises(ValueError, match="different customer"):
            build_closeout_plan(order.entity_id, today=TODAY)
        assert InvoiceStore.closeout_invoices() == {}
        return
    plan = build_closeout_plan(order.entity_id, today=TODAY)
    if change == "build":
        build = PartBuildStore.load(build_id)
        build.operation_lines[0].description = "Revised inspection"
        PartBuildStore.save(build)
    else:
        _release(order, ("BRKT", "B", 5))
    with pytest.raises(ValueError, match="changed since preview"):
        save_closeout(plan)
    assert InvoiceStore.closeout_invoices() == {}
    assert JobStore.list_for_purchase_order(order.entity_id) == []


@pytest.mark.parametrize("missing_build_link", [False, True])
def test_existing_closeout_can_get_a_job_without_another_invoice(
    blanket, root, tmp_path, monkeypatch, missing_build_link,
):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from qms_common import generated_files
    from qms_common.document_store import setup_document_root

    CustomerStore.save(Customer(name="Acme", customer_code="ACM"))
    plan = build_closeout_plan(blanket.order.entity_id, today=TODAY)
    plan.invoice.invoice_number = "ACM-OLD-CLOSEOUT"
    line = blanket.order.line_items[0]
    build_id = line.part_build_id
    if missing_build_link:
        line.part_build_id = ""
        PurchaseOrderStore.save(blanket.order)
    invoice_id = InvoiceStore.save_blanket_closeout(plan.invoice, plan.rows)
    saved_invoice = InvoiceStore.load(invoice_id)
    saved_history = InvoiceStore.closeout_rows(invoice_id)
    review = POReviewFrame(root)
    opened = review.open_po_line(blanket.order.entity_id, line.entity_id)
    if missing_build_link:
        assert not opened
        assert [candidate["id"] for candidate in review._relink_candidates] == [build_id]
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
        review._relink_selected()
        assert review._selection_valid
        repaired = PurchaseOrderStore.load(blanket.order.entity_id).line_items[0]
        assert (repaired.entity_id, repaired.part_build_id, repaired.quantity, repaired.due_date,
                repaired.unit_price) == (line.entity_id, build_id, 100, line.due_date, line.unit_price)
        assert not JobStore.list_for_purchase_order(blanket.order.entity_id)
    else:
        assert opened
    assert review.quantity_var.get() == "50"
    assert review.save_button.cget("text") == "Create Traveler"
    review._save_selected()
    assert review.current_traveler_id
    assert review.job.quantity == 50
    assert InvoiceStore.load(invoice_id) == saved_invoice
    assert InvoiceStore.closeout_rows(invoice_id) == saved_history
    assert InvoiceStore.closeout_invoices() == {
        blanket.order.entity_id: (invoice_id, "ACM-OLD-CLOSEOUT"),
    }

    setup_document_root(tmp_path / "ERP")
    notices = []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append(args[2]))
    review._generate_report()
    assert len(notices) == 1
    with fitz.open(notices[0]) as document:
        assert "Quantity 50" in " ".join(document[0].get_text().split())


@pytest.mark.parametrize("closed_out", [False, True])
def test_relink_still_rejects_unbilled_blanket_lines(blanket, closed_out):
    line = blanket.order.line_items[1]
    build_id = line.part_build_id
    line.part_build_id = ""
    PurchaseOrderStore.save(blanket.order)
    if closed_out:
        _release(blanket.order, ("PIN", "", 30))
        save_closeout(build_closeout_plan(blanket.order.entity_id, today=TODAY))
    version = po_review.source_version(blanket.order.entity_id, line.entity_id)
    with pytest.raises(ValueError, match="selected production PO line no longer exists"):
        po_review.relink_build(
            blanket.order.entity_id, line.entity_id, build_id, reviewed_version=version,
        )
    assert not PurchaseOrderStore.load(blanket.order.entity_id).line_items[1].part_build_id


def test_closeout_creates_components_at_the_closeout_quantity(blanket):
    assembly = PartBuildStore.load(blanket.order.line_items[0].part_build_id)
    component = _build("INSERT", "A")
    step = OperationLine(op_type="Sub Component", description="Install inserts")
    assembly.operation_lines.append(step)
    assembly.expense_lines.append(ExpenseLine(
        name="Insert", component_build_id=component.entity_id, component_quantity=2,
        linked_operation_id=step.entity_id,
    ))
    PartBuildStore.save(assembly)
    plan = build_closeout_plan(blanket.order.entity_id, today=TODAY)
    save_closeout(plan)
    job = next(item.tree.job for item in plan.jobs if item.tree.job.part_number == "BRKT")
    child, = JobStore.children(job.entity_id)
    traveler, = JobTravelerStore.list_for_job(child.entity_id)
    assert child.quantity == traveler.quantity == 100
    assert po_review.require_current(traveler.entity_id) == (child, traveler)


@pytest.mark.parametrize("problem", ["Document folder is offline", "Inspection plan needed"])
def test_inspection_setup_failure_keeps_saved_closeout_and_jobs(blanket, root, monkeypatch, problem):
    opened, warnings = [], []
    screen = MasterScheduleFrame(root, on_open_invoice=opened.append)

    def fail_inspection(job, traveler):
        if problem == "Inspection plan needed":
            return Path("waiting.xlsx"), f"{problem}: inspection job created without a plan."
        raise OSError(problem)

    screen.on_traveler_saved = fail_inspection
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    screen.refresh()
    screen.blanket_tree.selection_set("\x1f".join((blanket.order.entity_id, "brkt", "b")))
    _click_in_dialog(screen, "Create Closeout Invoice")
    screen._close_out_blanket()
    assert len(opened) == 1 and len(JobStore.list_for_purchase_order(blanket.order.entity_id)) == 2
    assert len(warnings) == 1 and "and its jobs were saved" in warnings[0][1]
    assert problem in warnings[0][1] and "Update Traveler" in warnings[0][1]


def test_closeout_inspection_and_materials_gather_without_release_documents(blanket, root, tmp_path, monkeypatch):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from inspection_front_end.gui.job_info import JobInfoFrame
    from inspection_front_end.modules.excel_storage import (
        Characteristic, Document, InspectionPlan, Measurement, Part, create_plan_workbook,
        load_workbook_data, save_workbook_data,
    )
    from inspection_front_end.modules.general_inspection import get_inspection_filename
    from inspection_front_end.modules.report_generator import generate_summary_report
    from inspection_front_end.traveler_jobs import sync_traveler_inspection
    from invoicing import document_packet
    from job_traveler.scanning import scan_payload
    from master_front_end.shell import MasterShell
    from part_builder.folders import ensure_part_build_folder
    from qms_common.company_profile import CompanyProfile
    from qms_common.document_store import setup_document_root

    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    notices = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *args, **kwargs: notices.append(args))
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"))
    documents = setup_document_root(tmp_path / "ERP")
    build = PartBuildStore.load(blanket.order.line_items[0].part_build_id)
    folder = ensure_part_build_folder(documents, build)
    create_plan_workbook(folder / get_inspection_filename(build.revision), InspectionPlan(
        customer=build.customer, part_number=build.part_number, revision=build.revision,
        characteristics=[Characteristic(balloon=1, nominal=1, plus_tolerance=.01)],
    ))
    other = PartBuildStore.load(blanket.order.line_items[1].part_build_id)
    other_folder = ensure_part_build_folder(documents, other)
    create_plan_workbook(other_folder / get_inspection_filename(other.revision), InspectionPlan(
        customer=other.customer, part_number=other.part_number, revision=other.revision,
        characteristics=[Characteristic(balloon=1, nominal=1)],
    ))
    release = blanket.second
    release.line_items[0].part_build_id = build.entity_id
    PurchaseOrderStore.save(release)
    release_job, release_traveler = po_review.save_reviewed(
        release.entity_id, release.line_items[0].entity_id,
        reviewed_version=po_review.source_version(release.entity_id, release.line_items[0].entity_id),
    )
    release_path, _ = sync_traveler_inspection(release_job, release_traveler)
    release_report = generate_summary_report(release_path, company=CompanyProfile())
    release_bytes = release_path.read_bytes()

    shell = MasterShell(root)
    shell.open_module("master_schedule")
    schedule = shell._containers["master_schedule"].winfo_children()[0]
    schedule.refresh()
    schedule.blanket_tree.selection_set("\x1f".join((blanket.order.entity_id, "brkt", "b")))
    _click_in_dialog(schedule, "Create Closeout Invoice")
    schedule._close_out_blanket()
    invoice_builder = shell._containers["invoicing"].winfo_children()[0]
    assert invoice_builder.current_invoice_id == InvoiceStore.closeout_invoices()[blanket.order.entity_id][0]
    invoice_builder.invoice_lines_tree.selection_set(invoice_builder.invoice.line_items[0].entity_id)
    invoice_builder._open_closeout_job()
    review = shell._containers["job_traveler"].winfo_children()[0]
    job = review.job
    assert job.part_number == "BRKT" and job.quantity == 50
    traveler, = JobTravelerStore.list_for_job(job.entity_id)
    expected_path = folder / f"BRKT INSPECTION PO {blanket.order.display_number}.xlsx"
    assert expected_path.is_file()
    path, _ = sync_traveler_inspection(job, traveler)
    assert path != release_path
    inspection = load_workbook_data(path)
    assert inspection.batch.expected_quantity == 50
    certificate = documents / "200 MATERIAL CERTS" / "2026" / "closeout-material.pdf"
    certificate.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "CLOSEOUT MATERIAL CERTIFICATE")
        pdf.save(certificate)
    batch_id = inspection.batch.batch_id
    inspection.documents.append(Document(
        "closeout-cert", batch_id, "material_cert", certificate.name,
        Path(os.path.relpath(certificate, path.parent)).as_posix(),
    ))
    inspection.parts.append(Part(part_id="part", batch_id=batch_id, part_sequence=1))
    inspection.measurements.append(Measurement(
        measurement_id="measurement", batch_id=batch_id, part_id="part",
        balloon=1, final_measurement=1, result="PASS",
    ))
    save_workbook_data(path, inspection)
    report = generate_summary_report(path, company=CompanyProfile())
    updated, _ = sync_traveler_inspection(job, traveler)
    assert updated == path and load_workbook_data(path).measurements == inspection.measurements
    assert release_path.read_bytes() == release_bytes

    shell.open_module("inspection_front_end")
    notebook = shell._containers["inspection_front_end"].winfo_children()[0]
    editor = next(child for child in notebook.winfo_children() if isinstance(child, JobInfoFrame))
    editor.traveler_scan_var.set(scan_payload(traveler.entity_id))
    editor.scan_traveler()
    assert editor.current_job_path == path and editor.quantity_var.get() == "50"
    assert notices[-1][0] == "Job Loaded"
    assert any(row["line_id"] == job.purchase_order_line_item_id and row["quantity"] == 50
               for row in PurchaseOrderStore.list_line_summaries())

    packets = []

    def packet_dialog(parent, items, **options):
        packets.append((items, options))
        return SimpleNamespace(show=lambda: None)

    monkeypatch.setattr(document_packet, "PdfPacketDialog", packet_dialog)
    invoice_builder._gather_documents()
    items, options = packets[0]
    paths = {item.path.resolve() for item in items}
    assert {certificate.resolve(), report.resolve()} <= paths
    assert release_report.resolve() in options["initially_excluded_paths"]
    assert not {certificate.resolve(), report.resolve()} & options["initially_excluded_paths"]
    assert options["categories"][release_report.resolve()] == "Other PO Documents - BL-9-R02"
    assert options["categories"][certificate.resolve()] == "Material Certificates"
    assert options["categories"][report.resolve()] == "Inspection Reports"
