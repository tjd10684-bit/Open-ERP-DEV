from dataclasses import replace
from datetime import date
from decimal import Decimal
import sqlite3
import tkinter as tk
from tkinter import ttk

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from customer_registry.picker import customer_combobox
from finance.persistence import load_data
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from master_schedule.persistence import ScheduleStore
from master_schedule.schedule_model import BLANKET, blanket_lines
from part_builder.operation_rates import OperationRate, OperationRates
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import create_database_file, create_recovery_snapshot
from qms_common.theme import LIGHT, apply_theme
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem
from master_front_end.recovery import restore_database_from_exports


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "workflows.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def make_orders():
    blanket = PurchaseOrder(po_number="BL-1", customer="SAMPLETON MATERIALS", order_type="Blanket")
    blanket.add_line_item("PART", "A", 100, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(po_number="REL-1", customer=blanket.customer, order_type="Release",
                            blanket_order_id=blanket.entity_id)
    release.add_line_item("PART", "A", 30, "2026-11-01")
    PurchaseOrderStore.save(release)
    return blanket, release


@pytest.mark.parametrize("kind", ["part", "quote", "po", "invoice"])
def test_record_editors_have_no_save_as_and_reject_duplicate_new_records(selected_database, monkeypatch, kind):
    from copy import deepcopy
    from part_builder.gui import PartBuilderFrame
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore
    from quote_builder.gui import QuoteBuilderFrame
    from po_builder.gui import POBuilderFrame
    from invoicing.gui import InvoicingFrame
    from tkinter import messagebox

    errors = []
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"))
    root = tk.Tk()
    root.withdraw()
    try:
        if kind == "part":
            record = PartBuild(customer="Acme", part_number="PART", revision="A")
            store, frame_type, new_method, save_method, model_name = (
                PartBuildStore, PartBuilderFrame, "_new_part_build", "_save_part_build", "part_build",
            )
        elif kind == "quote":
            record = Quote(customer="Acme", quote_number="Q-1")
            store, frame_type, new_method, save_method, model_name = (
                QuoteStore, QuoteBuilderFrame, "_new_quote", "_save_quote", "quote",
            )
        else:
            po = PurchaseOrder(customer="Acme", po_number="PO-1", date_received="2026-10-14")
            po.add_line_item("PART", "A", 8, "2026-11-01")
            PurchaseOrderStore.save(po)
            if kind == "po":
                record = po
                store, frame_type, new_method, save_method, model_name = (
                    PurchaseOrderStore, POBuilderFrame, "_new_po", "_save_po", "purchase_order",
                )
            else:
                record = Invoice(customer="Acme", customer_po_number="PO-1",
                                 purchase_order_id=po.entity_id, invoice_number="ACM-1", date="2026-10-14")
                record.add_line_item(po.line_items[0].entity_id, "PART", "A", 8, 10)
                store, frame_type, new_method, save_method, model_name = (
                    InvoiceStore, InvoicingFrame, "_new_invoice", "_save_invoice", "invoice",
                )
        store.save(record)
        frame = frame_type(root)
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        assert not any(isinstance(widget, ttk.Button) and widget.cget("text").startswith("Save As")
                       for widget in descendants(frame))
        getattr(frame, new_method)()
        setattr(frame, model_name, deepcopy(record))
        writer = {"part": "_write_header_from_part_build", "quote": "_write_header_from_quote",
                  "po": "_write_header_from_po", "invoice": "_write_header_from_invoice"}[kind]
        if kind == "invoice":
            frame._purchase_order = po
        getattr(frame, writer)()
        before = len(store.list_summaries())
        getattr(frame, save_method)()
        assert errors
        assert len(store.list_summaries()) == before
        assert store.load(record.entity_id) is not None
    finally:
        root.destroy()


def test_distinct_blanket_releases_remain_separate_but_exact_duplicate_is_blocked(selected_database, monkeypatch):
    from copy import deepcopy
    from po_builder.gui import POBuilderFrame
    from tkinter import messagebox

    CustomerStore.save(Customer(name="SAMPLETON MATERIALS", customer_code="SMT"))
    blanket, first = make_orders()
    errors = []
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    root = tk.Tk()
    root.withdraw()
    try:
        frame = POBuilderFrame(root)
        frame._new_po()
        frame.purchase_order = deepcopy(first)
        frame.purchase_order.line_items[0].due_date = "2026-12-01"
        frame._write_header_from_po()
        frame._save_po()
        assert not errors
        assert len(PurchaseOrderStore.list_summaries()) == 3
        frame._new_po()
        frame.purchase_order = deepcopy(first)
        frame._write_header_from_po()
        frame._save_po()
        assert errors and "release details" in errors[-1][1]
        assert len(PurchaseOrderStore.list_summaries()) == 3
        assert PurchaseOrderStore.load(first.entity_id).line_items[0].due_date == "2026-11-01"
    finally:
        root.destroy()


def test_invoice_save_allows_remaining_partial_quantity_and_updates_same_record(selected_database, monkeypatch):
    from invoicing.gui import InvoicingFrame
    from tkinter import messagebox

    errors = []
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    po = PurchaseOrder(customer="Acme", po_number="PO-1")
    line = po.add_line_item("PART", "A", 8, "2026-11-01")
    PurchaseOrderStore.save(po)
    first = Invoice(customer="Acme", purchase_order_id=po.entity_id, invoice_number="ACM-FIRST")
    first.add_line_item(line.entity_id, "PART", "A", 4, 10)
    InvoiceStore.save(first)
    root = tk.Tk()
    root.withdraw()
    try:
        frame = InvoicingFrame(root)
        frame._new_invoice()
        frame._purchase_order = po
        frame.invoice = Invoice(customer="Acme", purchase_order_id=po.entity_id)
        frame.invoice.add_line_item(line.entity_id, "PART", "A", 4, 10)
        frame._write_header_from_invoice()
        frame._save_invoice()
        assert not errors
        identity = frame.current_invoice_id
        assert identity and len(InvoiceStore.list_summaries()) == 2
        frame._save_invoice()
        assert not errors
        assert frame.current_invoice_id == identity
        assert len(InvoiceStore.list_summaries()) == 2
        assert InvoiceStore.quantity_invoiced_for_line(line.entity_id) == 8
    finally:
        root.destroy()


def test_quote_override_round_trip_restore_and_downstream_match(selected_database):
    quote = Quote(customer="SAMPLETON MATERIALS", part_number="PART", revision="A", part_cost_snapshot=10)
    line = quote.add_line_item(30)
    calculated = line.price_each
    line.override_price("12.34")
    assert line.extended_price == 370.2
    assert line.markup_percent_applied == quote.markup_percent_for_quantity(30)
    line.override_price("11.11")
    QuoteStore.save(quote)
    restored = QuoteStore.load(quote.entity_id)
    assert restored.line_items[0].calculated_price_each == calculated
    assert restored.line_items[0].price_overridden
    assert Quote.from_dict(quote.to_dict()).line_items == quote.line_items
    assert QuoteStore.find_line_item(quote.customer, "PART", "A", 30)["price_each"] == 11.11
    restored.line_items[0].restore_price()
    assert restored.line_items[0].price_each == calculated
    assert not restored.line_items[0].price_overridden
    legacy = QuoteLineItem(quantity=3, price_each=20, extended_price=60)
    legacy.override_price("1.01")
    legacy.restore_price()
    assert legacy.extended_price == 60


@pytest.mark.parametrize("value", ["-1", "1.001", "NaN", "Infinity", "not money"])
def test_invalid_quote_override_does_not_change_line(value):
    line = QuoteLineItem(quantity=3, price_each=10, extended_price=30)
    with pytest.raises(ValueError, match="Price Each"):
        line.override_price(value)
    assert line.price_each == 10 and not line.price_overridden


def test_blanket_release_remaining_and_closed_release_history(selected_database):
    blanket, release = make_orders()
    rows = ScheduleStore.load_rows(include_closed=True)
    parent = next(row for row in rows if row.order_type == "Blanket")
    child = next(row for row in rows if row.order_type == "Release")
    assert parent.status == BLANKET and parent.is_blanket_balance
    assert parent.released_quantity == 30
    assert child.blanket_order_id == blanket.entity_id
    assert child.blanket_po_number == "BL-1"
    assert child.status == "NEW"
    summary = blanket_lines(rows)[0]
    assert summary.blanket_quantity == 100 and summary.released == 30 and summary.remaining == 70
    release.line_items[0].quantity = 40
    PurchaseOrderStore.save(release)
    PurchaseOrderStore.set_line_closed(release.line_items[0].entity_id, True)
    summary = blanket_lines(ScheduleStore.load_rows(include_closed=True))[0]
    assert summary.released == 40 and summary.remaining == 60
    assert PurchaseOrderStore.load(release.entity_id).blanket_order_id == blanket.entity_id


@pytest.mark.parametrize("change,message", [
    ({"quantity": 101}, "exceeds"),
    ({"revision": "B"}, "not on"),
    ({"customer": "Wrong"}, "customer"),
    ({"blanket_order_id": "missing"}, "not a saved"),
    ({"blanket_order_id": ""}, "must select"),
])
def test_invalid_release_is_atomic(selected_database, change, message):
    blanket, release = make_orders()
    if "quantity" in change:
        release.line_items[0].quantity = change["quantity"]
    elif "revision" in change:
        release.line_items[0].revision = change["revision"]
    else:
        for name, value in change.items():
            setattr(release, name, value)
    with pytest.raises(ValueError, match=message):
        PurchaseOrderStore.save(release)
    saved = PurchaseOrderStore.load(release.entity_id)
    assert saved.line_items[0].quantity == 30 and saved.line_items[0].revision == "A"
    assert saved.customer == blanket.customer and saved.blanket_order_id == blanket.entity_id


def test_all_releases_consume_capacity_and_parent_edits_cannot_orphan_them(selected_database):
    blanket, release = make_orders()
    second = replace(release, entity_id="second", po_number="REL-2",
                     line_items=[replace(release.line_items[0], entity_id="second-line", quantity=70)])
    PurchaseOrderStore.save(second)
    assert blanket_lines(ScheduleStore.load_rows(include_closed=True))[0].remaining == 0
    second.line_items[0].quantity = 71
    with pytest.raises(ValueError, match="exceeds"):
        PurchaseOrderStore.save(second)
    blanket.line_items[0].quantity = 99
    with pytest.raises(ValueError, match="cannot fall below"):
        PurchaseOrderStore.save(blanket)
    blanket.line_items[0].quantity = 100
    blanket.order_type = "Standard"
    with pytest.raises(ValueError, match="cannot change"):
        PurchaseOrderStore.save(blanket)


def test_blanket_commitments_cannot_be_invoiced(selected_database):
    blanket, _ = make_orders()
    invoice = Invoice(purchase_order_id=blanket.entity_id, invoice_number="BLOCKED")
    invoice.add_line_item(blanket.line_items[0].entity_id, "PART", "A", 1, 10)
    with pytest.raises(ValueError, match="linked Release"):
        InvoiceStore.save(invoice)
    assert not InvoiceStore.list_summaries()


def test_blanket_not_counted_twice_in_finance_or_crystal_ball(selected_database):
    from crystal_ball.persistence import CrystalBallStore
    blanket, release = make_orders()
    quote = Quote(customer=blanket.customer, part_number="PART", revision="A", part_cost_snapshot=10)
    quote.add_line_item(100).override_price("10")
    quote.add_line_item(30).override_price("15")
    QuoteStore.save(quote)
    rows = ScheduleStore.load_rows(include_closed=True)
    parent = next(row for row in rows if row.order_type == "Blanket")
    assert parent.open_value == 70 * parent.unit_price
    loaded = load_data()
    values, warnings = loaded.timed_revenue("PO Received Date", date(2028, 1, 1))
    assert len(values) == 2
    by_line = {value.record_id: value for value in values}
    balance = by_line[blanket.line_items[0].entity_id]
    released = by_line[release.line_items[0].entity_id]
    assert balance.amount == Decimal(700)
    assert "Unreleased blanket remainder: 70 pieces" in balance.description
    assert released.amount == Decimal(450)
    assert released.due_date == "2026-11-01"
    assert sum(value.amount for value in values) == Decimal(1150)
    assert not warnings
    parts = CrystalBallStore.load_parts()
    assert len(parts) == 1
    assert sum(order.quantity for order in parts[0].orders) == 30


def test_standard_operation_storage_and_sorting(selected_database, tmp_path):
    for store in (OperationRates(), OperationRates(tmp_path / "rates.json")):
        store.save(120, [OperationRate("ZZ Mill", 1, standard_minutes=2.5, standard_line_charge=3),
                         OperationRate("AA Outside", 0, value_add=False)])
        assert store.get_step_names() == ["ZZ Mill", "AA Outside", "Sub Component"]
        assert store.get_rate("ZZ Mill").standard_minutes == 2.5
        assert store.get_rate("ZZ Mill").standard_line_charge == 3
        from part_builder.part_model import OperationLine
        assert OperationLine("ZZ Mill", total_minutes=2.5, line_charge=3).op_total(store) == 8
        with pytest.raises(ValueError):
            store.save(120, [OperationRate("Bad", 1, standard_minutes=-1)])


@pytest.mark.parametrize("legacy_numbers", [False, True])
def test_new_workflow_fields_recover_with_out_of_order_parent_records(selected_database, tmp_path, monkeypatch, legacy_numbers):
    blanket, release = make_orders()
    quote = Quote(customer=blanket.customer, part_number="PART", revision="A", part_cost_snapshot=10)
    quote.add_line_item(30).override_price("12.34")
    QuoteStore.save(quote)
    rates = OperationRates()
    rates.save(120, [OperationRate("Mill", 1, standard_minutes=2, standard_line_charge=4)])
    snapshot = create_recovery_snapshot(selected_database)
    import json
    path = snapshot / "po_builder.json"
    export = json.loads(path.read_text(encoding="utf-8"))
    export["tables"]["purchase_orders"].reverse()
    for record in export["tables"]["purchase_orders"]:
        if legacy_numbers:
            record.pop("release_number")
            record.pop("release_counter")
        elif record["id"] == blanket.entity_id:
            record["release_counter"] = 5
    path.write_text(json.dumps(export), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    restore_database_from_exports(target, snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assert QuoteStore.load(quote.entity_id).line_items == quote.line_items
    assert OperationRates().get_rate("Mill").standard_line_charge == 4
    assert PurchaseOrderStore.load(release.entity_id).blanket_order_id == blanket.entity_id
    assert PurchaseOrderStore.load(release.entity_id).display_number == "BL-1-R01"
    assert blanket_lines(ScheduleStore.load_rows(include_closed=True))[0].remaining == 70
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    next_release = PurchaseOrder(customer=blanket.customer, po_number=blanket.po_number,
                                 order_type="Release", blanket_order_id=blanket.entity_id)
    next_release.add_line_item("PART", "A", 10, "2026-12-01")
    PurchaseOrderStore.save(next_release)
    assert next_release.release_number == (2 if legacy_numbers else 6)


def test_release_reference_flows_to_schedule_history_jobs_and_invoice_without_changing_customer_po(selected_database, tmp_path):
    import fitz
    from crystal_ball.persistence import CrystalBallStore
    from invoicing.report_generator import generate_report as invoice_report
    from job_traveler import po_review
    from job_traveler.persistence import JobStore
    from job_traveler.report_generator import default_report_filename, generate_report as traveler_report
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore
    from qms_common.company_profile import CompanyProfile

    blanket, release = make_orders()
    build = PartBuild(customer=blanket.customer, part_number="PART", revision="A")
    PartBuildStore.save(build)
    line = release.line_items[0]
    line.part_build_id = build.entity_id
    PurchaseOrderStore.save(release)
    job, traveler = po_review.save_reviewed(release.entity_id, line.entity_id,
        reviewed_version=po_review.source_version(release.entity_id, line.entity_id))
    assert job.po_number == traveler.po_number == "REL-1"
    assert not po_review.differences(release, line, job, traveler)
    assert JobStore.list_summaries()[0]["display_po_number"] == "BL-1-R01"
    row = next(row for row in ScheduleStore.load_rows() if row.line_id == line.entity_id)
    assert row.po_number == "REL-1" and row.display_number == "BL-1-R01"
    assert not row.traveler_out_of_sync
    history = CrystalBallStore.load_parts()[0].orders[0]
    assert history.po_number == "REL-1" and history.display_number == "BL-1-R01"
    name = default_report_filename(traveler, release.display_number)
    assert "BL-1-R01" in name
    path = traveler_report(traveler, tmp_path / name, company=CompanyProfile(),
                           order_reference=release.display_number)
    with fitz.open(path) as pdf:
        assert "BL-1-R01" in pdf[0].get_text()
    invoice = Invoice(customer=blanket.customer, customer_po_number="REL-1",
                      purchase_order_id=release.entity_id, invoice_number="TEST-1")
    invoice.add_line_item(line.entity_id, "PART", "A", 30, 10)
    InvoiceStore.save(invoice)
    assert InvoiceStore.list_summaries()[0]["display_po_number"] == "BL-1-R01"
    path = invoice_report(invoice, None, tmp_path / "invoice.pdf", company=CompanyProfile(),
                          release_number=release.release_number)
    with fitz.open(path) as pdf:
        text = pdf[0].get_text()
        assert "Customer PO" in text and "REL-1" in text and "Release\n01" in text
    assert InvoiceStore.load(invoice.entity_id).customer_po_number == "REL-1"


def test_customer_letter_jump_and_readonly_cycles(selected_database):
    CustomerStore.save(Customer(name="MAPLETON MATERIALS"), as_new=True)
    CustomerStore.save(Customer(name="MIDWEST"), as_new=True)
    root = tk.Tk()
    try:
        apply_theme(root, LIGHT)
        variable = tk.StringVar(root)
        picked = []
        combo = customer_combobox(root, variable, on_selected=picked.append)
        combo.pack()
        readonly = ttk.Combobox(root, values=("ACME", "MAPLETON MATERIALS", "MIDWEST"), state="readonly")
        readonly.pack()
        root.update()
        combo.focus_force()
        root.update()
        combo.event_generate("<KeyPress-m>")
        root.update()
        assert variable.get() == "MAPLETON MATERIALS"
        assert picked[-1].name == "MAPLETON MATERIALS"
        combo.event_generate("<KeyPress-i>")
        root.update()
        assert variable.get() == "MIDWEST"
        readonly.focus_force()
        root.update()
        readonly.event_generate("<KeyPress-m>")
        root.update()
        assert readonly.get() == "MAPLETON MATERIALS"
        readonly.event_generate("<KeyPress-m>")
        root.update()
        assert readonly.get() == "MIDWEST"
        combo.set("")
        combo.focus_force()
        root.update()
        for letter in "walkin":
            combo.event_generate(f"<KeyPress-{letter}>")
        root.update()
        assert combo.get() == "walkin"
        readonly.focus_force()
        root.update()
        root.tk.call("ttk::combobox::Post", str(readonly))
        root.update()
        popup = str(readonly) + ".popdown.f.l"
        root.tk.call("event", "generate", popup, "<KeyPress-a>")
        root.update()
        assert int(root.tk.call(popup, "index", "active")) == 0
        root.tk.call("ttk::combobox::Unpost", str(readonly))
    finally:
        root.destroy()


def test_quote_override_button_and_restore(selected_database, monkeypatch):
    from quote_builder import gui
    root = tk.Tk()
    try:
        screen = gui.QuoteBuilderFrame(root)
        screen.quote.part_number = "PART"
        screen.quote.part_cost_snapshot = 10
        line = screen.quote.add_line_item(5)
        calculated = line.price_each
        screen._refresh_line_items()
        screen.line_items_tree.selection_set("0")
        monkeypatch.setattr(gui.simpledialog, "askstring", lambda *args, **kwargs: "12.34")
        screen._override_price()
        assert screen.quote.line_items[0].price_each == 12.34
        assert screen.line_items_tree.item("0", "values")[5] == "Override"
        screen._restore_price()
        assert screen.quote.line_items[0].price_each == calculated
        assert screen.line_items_tree.item("0", "values")[5] == "Calculated"
    finally:
        root.destroy()


def test_po_type_and_parent_controls_round_trip(selected_database):
    from po_builder.gui import POBuilderFrame
    blanket, release = make_orders()
    root = tk.Tk()
    try:
        screen = POBuilderFrame(root)
        screen.open_po_id(release.entity_id)
        assert screen.order_type_var.get() == "Release"
        assert "BL-1" in screen.blanket_var.get()
        screen._read_header_into_po()
        assert screen.purchase_order.blanket_order_id == blanket.entity_id
        screen.open_po_id(blanket.entity_id)
        assert screen.order_type_var.get() == "Blanket"
        assert not screen.blanket_var.get()
    finally:
        root.destroy()


def test_build_step_standard_button_preserves_step_identity(selected_database, monkeypatch):
    from part_builder.gui import _OperationLineDialog
    from part_builder.part_model import OperationLine
    rates = OperationRates()
    rates.save(120, [OperationRate("Mill", 1, standard_minutes=2, standard_line_charge=4),
                     OperationRate("Outside", 0, value_add=False)])
    root = tk.Tk()
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    try:
        original = OperationLine("Mill", "Test step", total_minutes=7)
        dialog = _OperationLineDialog(root, rates, original)
        assert list(dialog.op_type.cget("values")) == ["Mill", "Outside", "Sub Component"]
        dialog._use_standard()
        dialog._save()
        assert dialog.result.entity_id == original.entity_id
        assert dialog.result.total_minutes == 2 and dialog.result.line_charge == 4
    finally:
        root.destroy()


def test_blanket_commitments_are_excluded_from_production_pickers(selected_database):
    blanket, release = make_orders()
    newer = PurchaseOrder(po_number="BL-NEW", customer=blanket.customer, order_type="Blanket")
    newer.add_line_item("PART", "A", 10, "2027-01-01")
    PurchaseOrderStore.save(newer)
    assert PurchaseOrderStore.newest_id() == newer.entity_id
    assert PurchaseOrderStore.newest_id(exclude_blankets=True) == release.entity_id
    assert [row["id"] for row in PurchaseOrderStore.list_summaries(
        exclude_fully_closed=True, exclude_blankets=True
    )] == [release.entity_id]


def test_blanket_schedule_delivery_actions_disabled(selected_database):
    from master_schedule.gui import MasterScheduleFrame
    blanket, release = make_orders()
    root = tk.Tk()
    try:
        screen = MasterScheduleFrame(root)
        screen.tree.selection_set(blanket.line_items[0].entity_id)
        screen._update_buttons()
        assert screen._status_choices(screen._selected_row()) == ()
        assert screen.set_status_button.instate(["disabled"])
        screen.tree.selection_set(release.line_items[0].entity_id)
        screen._update_buttons()
        assert screen._status_choices(screen._selected_row()) == ("(Automatic)",)
    finally:
        root.destroy()


def test_release_cannot_be_a_legacy_manual_balance(selected_database):
    blanket, release = make_orders()
    with pytest.raises(ValueError, match="manual blanket"):
        ScheduleStore.set_manual_status(release.line_items[0].entity_id, BLANKET)
    assert blanket_lines(ScheduleStore.load_rows(True))[0].remaining == 70
    legacy = PurchaseOrder(po_number="OLD", customer=blanket.customer)
    legacy.add_line_item("PART", "A", 10, "2027-01-01")
    PurchaseOrderStore.save(legacy)
    ScheduleStore.set_manual_status(legacy.line_items[0].entity_id, BLANKET)
    legacy.order_type = "Release"
    legacy.blanket_order_id = blanket.entity_id
    with pytest.raises(ValueError, match="legacy blanket"):
        PurchaseOrderStore.save(legacy)


def test_release_allocation_uses_consistent_casefold_matching(selected_database):
    blanket = PurchaseOrder(po_number="BL-U", customer="CUSTOMER", order_type="Blanket")
    blanket.add_line_item("STRASSE", "A", 100, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    for name in ("STRASSE", "stra\u00dfe"):
        release = PurchaseOrder(po_number=name, customer=blanket.customer, order_type="Release",
                                blanket_order_id=blanket.entity_id)
        release.add_line_item(name, "A", 20, "2026-11-01")
        PurchaseOrderStore.save(release)
    rows = ScheduleStore.load_rows(True)
    parent = next(row for row in rows if row.order_type == "Blanket")
    assert parent.released_quantity == 40
    assert blanket_lines(rows)[0].remaining == 60


def test_operation_rate_editor_and_part_picker_open(selected_database, monkeypatch):
    from part_builder import gui
    root = tk.Tk()
    try:
        editor = gui._OperationRateEditor(root, OperationRates())
        editor.pack(fill=tk.BOTH, expand=True)
        root.update()
        assert "Std Min" in [editor.tree.heading(column, "text")
                            for column in editor.tree["columns"]]
        monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
        picker = gui._PartBuildPicker(root)
        root.update()
        picker._dialog.destroy()
    finally:
        root.destroy()


def test_custom_operation_order_round_trips_and_drives_step_picker(selected_database, tmp_path, monkeypatch):
    from part_builder import gui
    operations = [
        OperationRate("Z Outside", 0, value_add=False, is_service=True),
        OperationRate("B Mill", 1, standard_minutes=2),
        OperationRate("A Turn", 0.7, standard_line_charge=3),
    ]
    for store in (OperationRates(), OperationRates(tmp_path / "ordered-rates.json")):
        store.save(120, operations)
        reloaded = OperationRates(store.data_path)
        assert reloaded.get_step_names() == ["Z Outside", "B Mill", "A Turn", "Sub Component"]
        assert reloaded.load()[1] == operations

    root = tk.Tk()
    try:
        monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
        dialog = gui._OperationLineDialog(root, OperationRates())
        assert list(dialog.op_type["values"]) == ["Z Outside", "B Mill", "A Turn", "Sub Component"]
        dialog._dialog.destroy()
    finally:
        root.destroy()


def test_operation_order_migration_and_recovery(selected_database, tmp_path, monkeypatch):
    import json
    store = OperationRates()
    store.save(120, [OperationRate("B Mill", 1), OperationRate("A Outside", 0, value_add=False)])
    with database.open_connection() as connection:
        connection.execute("ALTER TABLE operation_rates DROP COLUMN position")
    assert store.get_step_names() == ["B Mill", "A Outside", "Sub Component"]
    store.save(120, list(reversed(store.load()[1])))
    snapshot = create_recovery_snapshot(selected_database)
    exported = json.loads((snapshot / "part_builder.json").read_text(encoding="utf-8"))
    assert [row["position"] for row in exported["tables"]["operation_rates"]] == [0, 1]
    exported["tables"]["operation_rates"].reverse()
    (snapshot / "part_builder.json").write_text(json.dumps(exported), encoding="utf-8")
    restored = restore_database_from_exports(tmp_path / "ordered-restored.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", restored)
    assert OperationRates().get_step_names() == ["A Outside", "B Mill", "Sub Component"]

    for row in exported["tables"]["operation_rates"]:
        del row["position"]
    (snapshot / "part_builder.json").write_text(json.dumps(exported), encoding="utf-8")
    older = restore_database_from_exports(tmp_path / "older-restored.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", older)
    assert OperationRates().get_step_names() == ["B Mill", "A Outside", "Sub Component"]


def test_rate_editor_move_buttons_persist_order_and_scrollbars_align(selected_database, monkeypatch):
    from part_builder import gui
    store = OperationRates()
    store.save(120, [OperationRate("A", 1), OperationRate("B", 0.7), OperationRate("C", 1.2)])
    root = tk.Tk()
    try:
        root.geometry("850x500")
        editor = gui._OperationRateEditor(root, store)
        editor.pack(fill=tk.BOTH, expand=True)
        root.update()
        assert editor.vertical_scrollbar.winfo_y() == editor.tree.winfo_y()
        assert editor.vertical_scrollbar.winfo_height() == editor.tree.winfo_height()
        assert editor.vertical_scrollbar.winfo_x() == editor.tree.winfo_x() + editor.tree.winfo_width()
        assert editor.horizontal_scrollbar.winfo_y() == editor.tree.winfo_y() + editor.tree.winfo_height()
        editor.tree.selection_set("1")
        editor._move(-1)
        assert store.get_step_names() == ["B", "A", "C", "Sub Component"]
        assert editor.tree.selection() == ("0",)
        assert editor.move_up_button.instate(["disabled"])
        editor._move(1)
        assert store.get_step_names() == ["A", "B", "C", "Sub Component"]
        editor._move(1)
        assert store.get_step_names() == ["A", "C", "B", "Sub Component"]
        assert editor.move_down_button.instate(["disabled"])
        editor._move(1)
        assert store.get_step_names() == ["A", "C", "B", "Sub Component"]
        errors = []
        monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
        def fail_save(*args):
            raise RuntimeError("Test save failure")
        monkeypatch.setattr(store, "save", fail_save)
        editor._move(-1)
        assert errors and editor.tree.selection() == ("2",)
        assert [operation.name for operation in editor._operations] == ["A", "C", "B"]
    finally:
        root.destroy()


def test_schedule_open_po_uses_exact_release_identity_and_menu_order(selected_database, monkeypatch):
    from master_front_end.shell import MasterShell
    blanket, release = make_orders()
    release.po_number = blanket.po_number
    PurchaseOrderStore.save(release)
    root = tk.Tk()
    try:
        root.geometry("1000x600")
        shell = MasterShell(root)
        shell.open_module("master_schedule")
        root.update()
        screen = shell._containers["master_schedule"].winfo_children()[0]
        screen.tree.selection_set(release.line_items[0].entity_id)
        screen._populate_open_menu()
        labels = [screen.open_menu.entrycget(index, "label") for index in range(5)]
        assert labels == [
            "Open in Part Builder...", "Open in PO Builder...", "Open in Job Builder...",
            "Open in Invoice Builder...", "Review Invoice...",
        ]
        assert screen.open_menu.entrycget(2, "state") == "normal"
        screen.open_menu.invoke(1)
        root.update()
        assert shell._active_module_id == "po_builder"
        po_screen = shell._containers["po_builder"].winfo_children()[0]
        assert po_screen.current_po_id == release.entity_id
        assert po_screen.order_type_var.get() == "Release"
        shell.open_module("master_schedule")
        root.update()
        screen.tree.selection_set(blanket.line_items[0].entity_id)
        screen._populate_open_menu()
        assert screen.open_menu.entrycget(1, "state") == "normal"
        assert screen.open_menu.entrycget(2, "state") == "disabled"
        assert screen.open_menu.entrycget(3, "state") == "disabled"
        captured = []
        monkeypatch.setattr(tk.Menu, "tk_popup", lambda menu, *args: captured.append(menu))
        monkeypatch.setattr(screen.tree, "identify_row", lambda y: blanket.line_items[0].entity_id)
        from types import SimpleNamespace
        screen._show_context_menu(SimpleNamespace(y=1, x_root=0, y_root=0))
        assert [captured[0].entrycget(index, "label") for index in range(5)] == labels
        screen.open_menu.invoke(1)
        root.update()
        assert po_screen.current_po_id == blanket.entity_id
        assert po_screen.order_type_var.get() == "Blanket"
        assert all(child.cget("text") not in (
            "Deliver...", "Mark Paid...", "Open in Part Builder...", "Open in Invoice Builder..."
        ) for child in screen.open_button.master.winfo_children())
    finally:
        root.destroy()


def test_show_in_crystal_ball_from_selected_lines_and_whole_po(selected_database, monkeypatch):
    from types import SimpleNamespace
    from crystal_ball.persistence import CrystalBallStore
    from master_front_end.shell import MasterShell

    due = f"{date.today().year}-12-01"
    order = PurchaseOrder(customer="Example Shop", po_number="ORDER-1")
    for number, rev in (("AXLE", "A"), ("axle", "a"), ("CAP", "0"), ("AXLE", "B")):
        order.add_line_item(number, rev, 4, due)
    PurchaseOrderStore.save(order)
    for customer, po_number in ((order.customer, "OTHER-PO"), ("Different Shop", "ORDER-2")):
        po = PurchaseOrder(customer=customer, po_number=po_number)
        po.add_line_item("AXLE", "A", 10, due)
        PurchaseOrderStore.save(po)
    CrystalBallStore.set_stock(order.customer, "AXLE", "A", 7)
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("crystal_ball")
        crystal = shell._containers["crystal_ball"].winfo_children()[0]
        crystal.search_var.set("other search")
        crystal.customer_var.set("Different Shop")
        crystal.only_short_var.set(True)
        crystal.notebook.select(1)
        shell.open_module("master_schedule")
        schedule = shell._containers["master_schedule"].winfo_children()[0]
        schedule.schedule_view.set("By PO")
        ids = [line.entity_id for line in order.line_items]
        tree = schedule.tree
        parent = tree.parent(ids[0])
        tree.item(parent, open=True)
        tree.selection_set([parent, *ids[:3]])
        assert str(tree["selectmode"]) == "extended"

        def jump(item):
            menus = []
            monkeypatch.setattr(tree, "identify_row", lambda _: item)
            monkeypatch.setattr(schedule, "_popup_menu", lambda menu, _: menus.append(menu))
            schedule._show_context_menu(SimpleNamespace(y=0))
            menus[0].invoke("Show in Crystal Ball")
            assert shell._active_module_id == "crystal_ball"

        def visible():
            return {(crystal.tree.set(i, "part").upper(), crystal.tree.set(i, "rev").upper()): i
                    for i in crystal.tree.get_children()}

        jump(ids[1])
        assert crystal.notebook.index(crystal.notebook.select()) == 0
        assert set(visible()) == {("AXLE", "A"), ("CAP", "0")}
        assert len(crystal.tree.get_children()) == 2
        key = visible()["AXLE", "A"]
        assert crystal.tree.set(key, "stock") == "7"
        crystal.tree.selection_set(key)
        crystal._show_detail()
        assert {crystal.order_tree.set(i, "po") for i in crystal.order_tree.get_children()} == {"ORDER-1", "OTHER-PO"}
        crystal.refresh()
        assert len(crystal.tree.get_children()) == 2
        shell.open_module("master_schedule")
        schedule.search_var.set("CAP")
        assert tree.get_children(parent) == (ids[2],)
        jump(parent)
        assert set(visible()) == {("AXLE", "A"), ("CAP", "0"), ("AXLE", "B")}
        assert "ORDER-1" in crystal.schedule_notice.cget("text")
        shell.open_module("master_schedule")
        schedule.search_var.set("")
        schedule.schedule_view.set("By Job")
        tree.selection_set(ids[2:])
        jump(ids[3])
        assert set(visible()) == {("CAP", "0"), ("AXLE", "B")}
        crystal.clear_schedule_filter()
        assert (crystal.customer_var.get(), crystal.search_var.get(), crystal.only_short_var.get()) == (
            "Different Shop", "other search", True)
        assert not crystal.schedule_banner.winfo_manager()
        crystal.search_var.set("")
        crystal.only_short_var.set(False)
        crystal._populate()
        assert [crystal.tree.set(i, "customer") for i in crystal.tree.get_children()] == ["Different Shop"]
    finally:
        root.destroy()


def test_schedule_status_popup_only_manages_legacy_blankets(selected_database, monkeypatch):
    from master_schedule import gui
    from master_schedule.schedule_model import InvoiceRef, ScheduleRow
    root = tk.Tk()
    try:
        screen = gui.MasterScheduleFrame(root)
        row = ScheduleRow("line", "po", "78051", "SAMPLETON MATERIALS", "PART", "A", 10,
                          "2026-10-12", order_type="Release", release_number=2)
        invoice = InvoiceRef("inv", "SMT-TEST", "2026-10-01", "NET45", "", 4, 20)
        assert gui.BLANKET not in screen._status_choices(row)
        assert screen._status_choices(row) == ("(Automatic)",)
        row.invoices = [invoice]
        assert screen._status_choices(row) == ("(Automatic)",)
        captured = []
        class Choose:
            def __init__(self, parent, title, prompt, choices, initial):
                captured.append((prompt, choices))
                self.result = None
        monkeypatch.setattr(gui, "_ChoiceDialog", Choose)
        monkeypatch.setattr(screen, "_selected_row", lambda: row)
        calls = []
        monkeypatch.setattr(screen, "_mark_paid", lambda: calls.append("paid"))
        screen._set_status()
        assert calls == []
        assert "Release PO 78051-R02 | Due 2026-10-12" in captured[0][0]
        assert "Production status follows" in captured[0][0]
        assert "Billing: PARTIAL" in captured[0][0]
        invoice.quantity = 10
        assert screen._status_choices(row) == ("(Automatic)",)
        invoice.paid_date = "2026-10-03"
        assert screen._status_choices(row) == ("(Automatic)",)
        row.closed = True
        assert screen._status_choices(row) == ()
        row.closed = False
        row.order_type = "Blanket"
        assert screen._status_choices(row) == ()
    finally:
        root.destroy()


def test_schedule_payment_action_persists_billing_and_standalone_has_only_folder_targets(selected_database, monkeypatch):
    from master_schedule import gui
    _, release = make_orders()
    invoice = Invoice(purchase_order_id=release.entity_id, invoice_number="PAY-TEST",
                      date="2026-10-01", customer=release.customer)
    invoice.add_line_item(release.line_items[0].entity_id, "PART", "A", 30, 20)
    InvoiceStore.save(invoice)
    class RecordPayment:
        def __init__(self, parent, invoices, *, choose_invoices=False, store=None):
            assert choose_invoices
            assert store is InvoiceStore
            record = invoices[0]
            assert record.entity_id == invoice.entity_id
            store.record_payment(
                [record.entity_id], "2026-10-03", "Cash",
                expected_payments={
                    record.entity_id: (record.paid_date, record.payment_method, record.payment_document),
                },
            )
            self.saved = True
    monkeypatch.setattr(gui, "PaymentDialog", RecordPayment)
    root = tk.Tk()
    try:
        screen = gui.MasterScheduleFrame(root)
        screen.tree.selection_set(release.line_items[0].entity_id)
        assert [entry[0] for entry in screen._open_entries()] == [
            "Open PO Folder", "Open Part Folder", "Open Job Folder", "Gather Documents..."
        ]
        assert screen.open_button.winfo_manager() == "pack"
        screen._update_buttons()
        screen.payment_button.invoke()
        assert InvoiceStore.load(invoice.entity_id).paid_date == "2026-10-03"
        assert InvoiceStore.load(invoice.entity_id).payment_method == "Cash"
        assert screen._selected_row().status == "NEW"
        assert screen._selected_row().billing_status == "PAID"
    finally:
        root.destroy()


def test_schedule_reopens_fully_invoiced_paid_line_invoice_to_override_price(selected_database, monkeypatch):
    from master_front_end.shell import MasterShell
    from invoicing import gui as invoicing_gui
    _, release = make_orders()
    line = release.line_items[0]
    invoice = Invoice(purchase_order_id=release.entity_id, invoice_number="SMT-OVR",
                      date="2026-10-06", customer=release.customer, customer_po_number=release.po_number)
    invoice.add_line_item(line.entity_id, "PART", "A", line.quantity, 20)
    InvoiceStore.save(invoice)
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-10-07")
    monkeypatch.setattr(invoicing_gui.simpledialog, "askfloat", lambda *args, **kwargs: 43.0)
    confirmations = []
    monkeypatch.setattr(invoicing_gui.messagebox, "askyesno", lambda *a, **k: confirmations.append(a[1]) or True)
    root = tk.Tk()
    try:
        root.geometry("1000x600")
        shell = MasterShell(root)
        shell.open_module("master_schedule")
        root.update()
        screen = shell._containers["master_schedule"].winfo_children()[0]
        screen.tree.selection_set(line.entity_id)
        entries = {label: (command, enabled) for label, command, enabled in filter(None, screen._open_entries())}
        assert entries["Open in Invoice Builder..."][1] is False
        command, enabled = entries["Review Invoice..."]
        assert enabled
        command()
        root.update()
        assert shell._active_module_id == "invoicing"
        builder = shell._containers["invoicing"].winfo_children()[0]
        assert builder.current_invoice_id == invoice.entity_id
        builder.invoice_lines_tree.selection_set(builder.invoice.line_items[0].entity_id)
        builder._edit_price_each()
        builder._save_invoice()
        saved = InvoiceStore.load(invoice.entity_id)
        assert saved.line_items[0].price_each == 43.0
        assert len(confirmations) == 1 and "marked paid on 2026-10-07" in confirmations[0]
        assert saved.paid_date == "2026-10-07"
        screen.refresh()
        assert screen._selected_row().invoices[0].price_each == 43.0
    finally:
        root.destroy()

def test_schedule_opens_release_and_part_folders(selected_database, tmp_path, monkeypatch):
    from qms_common import document_store, folder_actions
    from master_schedule import gui
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root_folder = document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
    CustomerStore.save(Customer(name="SAMPLETON MATERIALS", customer_code="SMT"), as_new=True)
    blanket, release = make_orders()
    opened = []
    monkeypatch.setattr(folder_actions, "open_in_file_manager", lambda path, *args: opened.append(path))
    root = tk.Tk()
    try:
        screen = gui.MasterScheduleFrame(root)
        screen.tree.selection_set(release.line_items[0].entity_id)
        entries = {entry[0]: entry for entry in screen._open_entries() if entry is not None}
        assert entries["Open Job Folder"][2] is False
        entries["Open PO Folder"][1]()
        entries["Open Part Folder"][1]()
        customer = root_folder / "100 CUSTOMERS" / "SMT - SAMPLETON MATERIALS"
        year = blanket.date_received[:4]
        assert opened == [
            customer / "ORDERS" / year / "PO BL-1" / "RELEASE R01 - 2026-11-01",
            customer / "PARTS" / "PART" / "REV A",
        ]
        assert (customer / "PARTS" / "PART" / "REV A" / "DRAWINGS").is_dir()
    finally:
        root.destroy()

def test_customer_folder_opens_and_follows_a_rename(selected_database, tmp_path, monkeypatch):
    from customer_registry.gui import CustomerRegistryFrame
    from qms_common import document_store, folder_actions
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root_folder = document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
    opened, asked = [], []
    monkeypatch.setattr(folder_actions, "open_in_file_manager", lambda path, *args: opened.append(path))
    monkeypatch.setattr(folder_actions.messagebox, "askyesno", lambda *args, **kwargs: asked.append(args) or True)
    root = tk.Tk()
    try:
        screen = CustomerRegistryFrame(root)
        screen.name_var.set("Acme Tools")
        screen.customer_code_var.set("ACM")
        assert screen._save_customer()
        window = screen._documents()
        assert window.folder == root_folder / "100 CUSTOMERS" / "ACM - Acme Tools"
        window.window.destroy()
        opened.append(window.folder)
        screen.name_var.set("Acme Tooling")
        assert screen._save_customer()
        assert len(asked) == 1
        assert (root_folder / "100 CUSTOMERS" / "ACM - Acme Tooling").is_dir()
        assert not opened[0].exists()
        screen.street_address_var.set("1 Main St")
        assert screen._save_customer()
        assert len(asked) == 1
    finally:
        root.destroy()


def test_contact_documents_summary_counts_loose_files_without_creating_folders(
        selected_database, tmp_path, monkeypatch):
    from customer_registry.gui import CustomerRegistryFrame
    from qms_common import document_store, folder_actions
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root_folder = document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
    monkeypatch.setattr(folder_actions.messagebox, "askyesno", lambda *args, **kwargs: True)
    root = tk.Tk()
    try:
        screen = CustomerRegistryFrame(root)
        assert "Save the contact first" in screen.documents_var.get()
        screen.name_var.set("Acme Tools")
        screen.customer_code_var.set("ACM")
        assert screen._save_customer()
        assert "No documents yet" in screen.documents_var.get()
        assert not any((root_folder / "100 CUSTOMERS").iterdir())
        nda = tmp_path / "NDA signed.pdf"
        nda.write_bytes(b"%PDF-1.4")
        window = screen._documents()
        window.add([nda], None)
        (window.folder / "QUOTES").mkdir(exist_ok=True)
        (window.folder / "QUOTES" / "quote.pdf").write_bytes(b"%PDF-1.4")
        window.window.destroy()
        root.update()
        assert screen.documents_var.get().startswith("1 document in this company's folder")
        screen.tree.selection_set(screen.customer.entity_id)
        screen._new_customer()
        assert "Save the contact first" in screen.documents_var.get()
        screen.tree.selection_set(screen.tree.get_children()[0])
        screen._on_select()
        assert screen.documents_var.get().startswith("1 document in")
    finally:
        root.destroy()


def test_part_builder_keeps_clean_customer_drawings(selected_database, tmp_path, monkeypatch):
    from part_builder import gui as part_gui
    from part_builder.folders import customer_drawings
    from qms_common import document_store
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)
    drawing = tmp_path / "in" / "P-1 model.step"
    drawing.parent.mkdir()
    drawing.write_text("solid", encoding="utf-8")
    infos = []
    monkeypatch.setattr(part_gui.messagebox, "showinfo", lambda *args, **kwargs: infos.append(args))
    root = tk.Tk()
    root.withdraw()
    try:
        screen = part_gui.PartBuilderFrame(root)
        assert "Save the part build" in screen.drawing_status.cget("text")
        screen._add_drawings([drawing])
        assert len(infos) == 1

        screen.part_number_var.set("P-1")
        screen.revision_var.set("A")
        screen.customer_var.set("Acme")
        screen._save_part_build()
        assert "Document Folder" in screen.drawing_status.cget("text")

        root_folder = document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
        screen._refresh_drawings()
        assert "No manufacturing drawing on file" in screen.drawing_status.cget("text")
        assert customer_drawings(root_folder, screen.current_build_id) is None

        screen._add_drawings([drawing])
        drawings = root_folder / "100 CUSTOMERS" / "ACM - Acme" / "PARTS" / "P-1" / "REV A" / "DRAWINGS"
        assert screen.drawing_tree.get_children("") == (str(drawings / "P-1 model.step"),)
        assert "1 clean drawing(s)" in screen.drawing_status.cget("text")
        assert drawing.exists()
        original_id = screen.current_build_id

        screen._save_part_build()
        assert screen.current_build_id == original_id
        screen._load_part_build(original_id)
        assert len(screen.drawing_tree.get_children("")) == 1
    finally:
        root.destroy()


@pytest.mark.parametrize("action", ["remove", "remove-all", "cancel", "no-selection", "failure", "outside"])
def test_part_builder_removes_selected_drawing_copies(selected_database, tmp_path, monkeypatch, action):
    from pathlib import Path
    from part_builder import gui as part_gui
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)
    document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
    sources = [tmp_path / name for name in ("first.pdf", "second.pdf", "keep.pdf")]
    for source in sources:
        source.write_text(source.name, encoding="utf-8")
    confirmations, infos, errors = [], [], []
    monkeypatch.setattr(part_gui.messagebox, "showinfo", lambda *args, **kwargs: infos.append(args))
    monkeypatch.setattr(part_gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))

    def confirm(*args, **kwargs):
        confirmations.append(args)
        return action != "cancel"

    monkeypatch.setattr(part_gui.messagebox, "askyesno", confirm)
    root = tk.Tk()
    root.withdraw()
    try:
        screen = part_gui.PartBuilderFrame(root)
        screen.part_number_var.set("P-1")
        screen.revision_var.set("A")
        screen.customer_var.set("Acme")
        screen._save_part_build()
        screen._add_drawings(sources)
        copies = [Path(item) for item in screen.drawing_tree.get_children("")]
        if action == "outside":
            screen.drawing_tree.insert("", tk.END, iid=str(sources[0]), text=sources[0].name)
            screen.drawing_tree.selection_set([str(sources[0]), str(copies[1])])
        elif action == "remove-all":
            screen.drawing_tree.selection_set([str(path) for path in copies])
        elif action != "no-selection":
            screen.drawing_tree.selection_set([str(path) for path in copies[:2]])
        if action == "failure":
            unlink = Path.unlink

            def fail_first(path, *args, **kwargs):
                if path == copies[0]:
                    raise PermissionError("Drawing is in use")
                return unlink(path, *args, **kwargs)

            monkeypatch.setattr(Path, "unlink", fail_first)

        screen._remove_drawings()

        assert all(source.exists() for source in sources)
        assert copies[2].exists() == (action != "remove-all")
        if action in {"cancel", "no-selection"}:
            assert all(path.exists() for path in copies)
        else:
            assert not copies[1].exists()
            assert copies[0].exists() == (action in {"failure", "outside"})
        assert len(confirmations) == (0 if action == "no-selection" else 1)
        assert bool(infos) == (action == "no-selection")
        assert bool(errors) == (action in {"failure", "outside"})
        assert len(screen.drawing_tree.get_children("")) == sum(path.exists() for path in copies)
        if action == "failure":
            assert "Drawing is in use" in errors[0][1]
        if action == "outside":
            assert "DRAWINGS folder" in errors[0][1]
        if action == "remove-all":
            assert "No manufacturing drawing on file" in screen.drawing_status.cget("text")
        if confirmations:
            assert "permanently" in confirmations[0][1].lower()
            assert copies[0].name in confirmations[0][1]
    finally:
        root.destroy()


def test_po_builder_keeps_customer_documents(selected_database, tmp_path, monkeypatch):
    from pathlib import Path
    from po_builder import gui as po_gui
    from po_builder.folders import customer_documents
    from qms_common import document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"), as_new=True)
    sources = [tmp_path / name for name in ("PO 7.pdf", "terms.docx")]
    for source in sources:
        source.write_text(source.name, encoding="utf-8")
    infos, warnings, confirmations = [], [], []
    monkeypatch.setattr(po_gui.messagebox, "showinfo", lambda *args, **kwargs: infos.append(args))
    monkeypatch.setattr(po_gui.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    monkeypatch.setattr(po_gui.messagebox, "askyesno", lambda *args, **kwargs: confirmations.append(args) or True)
    root = tk.Tk()
    root.withdraw()
    try:
        screen = po_gui.POBuilderFrame(root)
        assert "on Save" in screen.customer_document_status.cget("text")
        screen._add_customer_documents(sources)
        assert len(infos) == 0
        assert screen.has_unsaved_changes()

        screen.po_number_var.set("7")
        screen.customer_var.set("Acme")
        screen.date_received_var.set("2026-03-01")
        screen._save_po()
        assert "pending" in screen.customer_document_status.cget("text")
        assert len(infos) == 1

        root_folder = document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
        screen._refresh_customer_documents()
        assert "pending" in screen.customer_document_status.cget("text")
        assert customer_documents(root_folder, screen.current_po_id) is None
        screen._save_po()
        assert not screen.has_unsaved_changes()

        screen._add_customer_documents(sources + [tmp_path])
        assert len(warnings) == 1
        folder = root_folder / "100 CUSTOMERS" / "ACM - Acme" / "ORDERS" / "2026" / "PO 7"
        (folder / "RELEASE 2026-04-01").mkdir()
        (folder / "RELEASE 2026-04-01" / "release.pdf").write_text("x", encoding="utf-8")
        screen._refresh_customer_documents()
        copies = [Path(item) for item in screen.customer_document_tree.get_children("")]
        assert copies == [folder / "PO 7.pdf", folder / "terms.docx"]
        assert "2 document(s)" in screen.customer_document_status.cget("text")
        assert all(source.exists() for source in sources)
        po_id = screen.current_po_id

        screen.customer_document_tree.selection_set(str(copies[1]))
        screen._remove_customer_documents()
        assert len(confirmations) == 1 and "terms.docx" in confirmations[0][1]
        assert not copies[1].exists() and copies[0].exists()
        assert screen.customer_document_tree.get_children("") == (str(copies[0]),)

        screen._new_po()
        assert screen.customer_document_tree.get_children("") == ()
        screen.open_po_id(po_id)
        assert screen.customer_document_tree.get_children("") == (str(copies[0]),)
    finally:
        root.destroy()
