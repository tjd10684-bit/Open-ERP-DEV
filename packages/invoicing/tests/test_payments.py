import tkinter as tk
from tkinter import ttk

import pytest

from invoicing import gui, payment_gui
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore, ensure_schema
from qms_common import database
from qms_common.document_store import (
    DocumentRootNotConfigured, DocumentRootUnavailable, resolve_link, setup_document_root,
)
from qms_common.file_field import FileField


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def invoices(selected_database):
    records = [Invoice(invoice_number=f"ACM-TEST-{i}", customer="Acme") for i in range(2)]
    for record in records:
        InvoiceStore.save(record)
    return records


@pytest.fixture
def document_root(selected_database, tmp_path):
    return setup_document_root(tmp_path / "ERP", database_path=selected_database)


@pytest.fixture
def root(selected_database):
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def invoke(dialog, label):
    next(w for w in widgets(dialog) if isinstance(w, ttk.Button) and w.cget("text") == label).invoke()


def run_dialog(root, monkeypatch, invoices, drive, **kwargs):
    monkeypatch.setattr(payment_gui, "center_window", lambda dialog, _: dialog.after_idle(
        lambda: drive(dialog),
    ))
    return payment_gui.PaymentDialog(root, invoices, **kwargs)


def test_payment_survives_stale_save_and_paid_date_only_update(invoices):
    invoice = invoices[0]
    stale = InvoiceStore.load(invoice.entity_id)
    InvoiceStore.record_payment(
        [invoice.entity_id], "2026-10-08", "Check", "300 FINANCE/PAYMENTS/2026/check.jpg",
    )
    with pytest.raises(ValueError, match="marked paid"):
        InvoiceStore.save(stale)
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-10-09")
    loaded = InvoiceStore.load(invoice.entity_id)
    assert (loaded.paid_date, loaded.payment_method, loaded.payment_document) == (
        "2026-10-09", "Check", "300 FINANCE/PAYMENTS/2026/check.jpg",
    )
    InvoiceStore.set_paid_date(invoice.entity_id, "")
    loaded = InvoiceStore.load(invoice.entity_id)
    assert (loaded.paid_date, loaded.payment_method, loaded.payment_document) == ("", "", "")


def test_copy_of_paid_invoice_has_no_payment_record(invoices):
    invoice = invoices[0]
    InvoiceStore.record_payment([invoice.entity_id], "2026-10-08", "Cash", "proof.pdf")
    copy = InvoiceStore.load(invoice.entity_id)
    copy.invoice_number = "COPY"
    InvoiceStore.save(copy, as_new=True)
    assert (copy.paid_date, copy.payment_method, copy.payment_document) == ("", "", "")
    assert InvoiceStore.load(copy.entity_id).payment_document == ""
    assert InvoiceStore.load(invoice.entity_id).payment_method == "Cash"


def test_bulk_payment_is_atomic_and_validated(invoices):
    with pytest.raises(database.DatabaseError, match="No payments"):
        InvoiceStore.record_payment([invoices[0].entity_id, "missing"], "2026-10-08", "Cash")
    assert not InvoiceStore.load(invoices[0].entity_id).paid_date
    for ids, when, method in [
        ([], "2026-10-08", ""), ([invoices[0].entity_id], "invalid", ""),
        ([invoices[0].entity_id], "2026-10-08", "invalid"),
    ]:
        with pytest.raises(ValueError):
            InvoiceStore.record_payment(ids, when, method)
    InvoiceStore.record_payment([record.entity_id for record in invoices], "2026-10-08", "Cash")
    assert all(InvoiceStore.load(record.entity_id).payment_method == "Cash" for record in invoices)


@pytest.mark.parametrize("already_paid", [False, True])
def test_stale_payment_snapshot_rolls_back_every_selected_invoice(invoices, already_paid):
    ids = [invoice.entity_id for invoice in invoices]
    if already_paid:
        InvoiceStore.record_payment(ids, "2026-10-07", "Cash")
    expected = {}
    for invoice_id in ids:
        loaded = InvoiceStore.load(invoice_id)
        expected[invoice_id] = (loaded.paid_date, loaded.payment_method, loaded.payment_document)
    InvoiceStore.record_payment([ids[1]], "2026-10-08", "Check", "new-check.pdf")
    with pytest.raises(database.DatabaseError, match="payment changed"):
        InvoiceStore.record_payment(ids, "2026-10-09", expected_payments=expected)
    first, second = [InvoiceStore.load(invoice_id) for invoice_id in ids]
    assert (first.paid_date, first.payment_method, first.payment_document) == expected[ids[0]]
    assert (second.paid_date, second.payment_method, second.payment_document) == (
        "2026-10-08", "Check", "new-check.pdf",
    )
    fresh = {ids[1]: (second.paid_date, second.payment_method, second.payment_document)}
    InvoiceStore.record_payment([ids[1]], "2026-10-09", "Card", expected_payments=fresh)
    assert InvoiceStore.load(ids[1]).payment_method == "Card"


def test_missing_payment_snapshot_is_rejected(invoices):
    with pytest.raises(ValueError, match="snapshot"):
        InvoiceStore.record_payment([invoices[0].entity_id], "2026-10-08", expected_payments={})
    assert not InvoiceStore.load(invoices[0].entity_id).paid_date


@pytest.mark.parametrize("already_paid", [False, True])
def test_two_open_dialogs_cannot_overwrite_newer_payment(root, monkeypatch, invoices, already_paid):
    invoice_id = invoices[0].entity_id
    if already_paid:
        InvoiceStore.record_payment([invoice_id], "2026-10-07", "Cash")
    errors = []
    monkeypatch.setattr(payment_gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    outer = InvoiceStore.load(invoice_id)
    def open_inner(outer_dialog, _):
        def inner_edit():
            current = InvoiceStore.load(invoice_id)
            def accept_inner(inner_dialog, _):
                def accept():
                    next(w for w in widgets(inner_dialog) if isinstance(w, ttk.Combobox)).set("Check")
                    invoke(inner_dialog, "Record Payment")
                inner_dialog.after_idle(accept)
            monkeypatch.setattr(payment_gui, "center_window", accept_inner)
            assert payment_gui.PaymentDialog(root, [current]).saved
            invoke(outer_dialog, "Record Payment")
            invoke(outer_dialog, "Cancel")
        outer_dialog.after_idle(inner_edit)
    monkeypatch.setattr(payment_gui, "center_window", open_inner)
    assert not payment_gui.PaymentDialog(root, [outer]).saved
    assert errors and "payment changed" in errors[0][1]
    assert InvoiceStore.load(invoice_id).payment_method == "Check"


@pytest.mark.parametrize("offline_root", [False, True])
def test_metadata_edit_preserves_unavailable_attachment(
    root, monkeypatch, invoices, document_root, offline_root,
):
    invoice_id = invoices[0].entity_id
    link = "300 FINANCE/PAYMENTS/2026/missing.pdf"
    InvoiceStore.record_payment([invoice_id], "2026-10-07", "Check", link)
    loaded = InvoiceStore.load(invoice_id)
    if offline_root:
        def unavailable():
            raise DocumentRootUnavailable("Shared drive is offline.")
        monkeypatch.setattr(payment_gui, "current_document_root", unavailable)
    def unexpected_copy(*args):
        pytest.fail("An unchanged attachment must not be copied or validated.")
    monkeypatch.setattr(payment_gui, "file_payment_document", unexpected_copy)
    def drive(dialog):
        entry = next(
            w for w in widgets(dialog) if isinstance(w, ttk.Entry) and w.cget("width") == 14
        )
        entry.delete(0, tk.END)
        entry.insert(0, "2026-10-08")
        next(w for w in widgets(dialog) if isinstance(w, ttk.Combobox)).set("Bank transfer")
        invoke(dialog, "Record Payment")
    assert run_dialog(root, monkeypatch, [loaded], drive).saved
    updated = InvoiceStore.load(invoice_id)
    assert (updated.paid_date, updated.payment_method, updated.payment_document) == (
        "2026-10-08", "Bank transfer", link,
    )


def test_unavailable_replacement_keeps_original_payment(
    root, monkeypatch, invoices, document_root, tmp_path,
):
    invoice_id = invoices[0].entity_id
    original = "300 FINANCE/PAYMENTS/2026/original.pdf"
    InvoiceStore.record_payment([invoice_id], "2026-10-07", "Check", original)
    errors = []
    monkeypatch.setattr(payment_gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    def drive(dialog):
        field = next(w for w in widgets(dialog) if isinstance(w, FileField))
        field.variable.set(str(tmp_path / "missing-replacement.pdf"))
        invoke(dialog, "Record Payment")
        invoke(dialog, "Cancel")
    loaded = InvoiceStore.load(invoice_id)
    assert not run_dialog(root, monkeypatch, [loaded], drive).saved
    assert errors
    updated = InvoiceStore.load(invoice_id)
    assert (updated.paid_date, updated.payment_method, updated.payment_document) == (
        "2026-10-07", "Check", original,
    )


def test_migration_preserves_existing_paid_date(invoices, selected_database):
    InvoiceStore.set_paid_date(invoices[0].entity_id, "2026-10-08")
    with database.open_connection() as connection:
        connection.execute("ALTER TABLE invoices DROP COLUMN payment_method")
        connection.execute("ALTER TABLE invoices DROP COLUMN payment_document")
        ensure_schema(connection)
    loaded = InvoiceStore.load(invoices[0].entity_id)
    assert loaded.paid_date == "2026-10-08"
    assert loaded.payment_method == loaded.payment_document == ""


@pytest.mark.parametrize("suffix", [".pdf", ".jpg", ".png"])
def test_payment_document_is_copied_and_portable(document_root, tmp_path, suffix):
    source = tmp_path / f"remittance{suffix}"
    source.write_bytes(b"synthetic payment proof")
    link = payment_gui.file_payment_document(str(source), "2026-10-08", "ACM-1")
    assert link.startswith("300 FINANCE/PAYMENTS/2026/")
    assert resolve_link(link, document_root).read_bytes() == source.read_bytes()
    assert source.exists()
    assert payment_gui.file_payment_document(link, "2026-10-09", "ACM-1") == link
    assert payment_gui.file_payment_document(str(document_root / link), "2026-10-09", "ACM-1") == link


def test_document_copy_does_not_overwrite(document_root, tmp_path):
    source = tmp_path / "check.jpg"
    source.write_bytes(b"first")
    first = payment_gui.file_payment_document(str(source), "2026-10-08", "ACM-1")
    source.write_bytes(b"second")
    second = payment_gui.file_payment_document(str(source), "2026-10-08", "ACM-1")
    assert first != second
    assert resolve_link(first, document_root).read_bytes() == b"first"
    assert resolve_link(second, document_root).read_bytes() == b"second"


def test_attachment_errors_are_explicit(selected_database, tmp_path, monkeypatch):
    assert payment_gui.file_payment_document("", "2026-10-08", "ACM-1") == ""
    source = tmp_path / "check.jpg"
    source.write_bytes(b"check")
    with pytest.raises(DocumentRootNotConfigured):
        payment_gui.file_payment_document(str(source), "2026-10-08", "ACM-1")
    setup_document_root(tmp_path / "ERP")
    with pytest.raises(ValueError, match="cannot be found"):
        payment_gui.file_payment_document(str(tmp_path / "missing.pdf"), "2026-10-08", "ACM-1")
    bad = tmp_path / "script.exe"
    bad.write_bytes(b"not an image")
    with pytest.raises(ValueError, match="PDF or image"):
        payment_gui.file_payment_document(str(bad), "2026-10-08", "ACM-1")


@pytest.mark.parametrize("method", ["", "Cash"])
def test_dialog_records_without_attachment_or_document_root(root, monkeypatch, invoices, method):
    def drive(dialog):
        next(w for w in widgets(dialog) if isinstance(w, ttk.Combobox)).set(method)
        invoke(dialog, "Record Payment")
    dialog = run_dialog(root, monkeypatch, [invoices[0]], drive)
    assert dialog.saved
    loaded = InvoiceStore.load(invoices[0].entity_id)
    assert loaded.paid_date
    assert loaded.payment_method == method
    assert not loaded.payment_document


def test_dialog_records_shared_remittance_for_multiple_invoices(
    root, monkeypatch, invoices, document_root, tmp_path,
):
    source = tmp_path / "remittance.pdf"
    source.write_bytes(b"synthetic proof")
    def drive(dialog):
        next(w for w in widgets(dialog) if isinstance(w, FileField)).set_path(source)
        next(w for w in widgets(dialog) if isinstance(w, ttk.Combobox)).set("Bank transfer")
        invoke(dialog, "Record Payment")
    dialog = run_dialog(root, monkeypatch, invoices, drive, choose_invoices=True)
    assert dialog.saved
    loaded = [InvoiceStore.load(record.entity_id) for record in invoices]
    assert loaded[0].payment_document == loaded[1].payment_document
    assert loaded[0].payment_method == loaded[1].payment_method == "Bank transfer"
    assert resolve_link(loaded[0].payment_document, document_root).is_file()


def test_dialog_selection_and_cancel(root, monkeypatch, invoices):
    def select_one(dialog):
        next(w for w in widgets(dialog) if isinstance(w, ttk.Checkbutton)).invoke()
        invoke(dialog, "Record Payment")
    assert run_dialog(root, monkeypatch, invoices, select_one, choose_invoices=True).saved
    assert not InvoiceStore.load(invoices[0].entity_id).paid_date
    assert InvoiceStore.load(invoices[1].entity_id).paid_date
    def cancel(dialog):
        next(w for w in widgets(dialog) if isinstance(w, ttk.Combobox)).set("Cash")
        invoke(dialog, "Cancel")
    assert not run_dialog(root, monkeypatch, [invoices[0]], cancel).saved
    assert not InvoiceStore.load(invoices[0].entity_id).paid_date


def test_failed_attachment_does_not_mark_invoice_paid(root, monkeypatch, invoices, tmp_path):
    errors = []
    monkeypatch.setattr(payment_gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    def drive(dialog):
        field = next(w for w in widgets(dialog) if isinstance(w, FileField))
        field.variable.set(str(tmp_path / "missing.pdf"))
        invoke(dialog, "Record Payment")
        invoke(dialog, "Cancel")
    assert not run_dialog(root, monkeypatch, [invoices[0]], drive).saved
    assert errors
    assert not InvoiceStore.load(invoices[0].entity_id).paid_date


def test_invoice_builder_can_view_edit_and_clear_payment(
    root, monkeypatch, invoices, document_root, tmp_path,
):
    source = tmp_path / "check.jpg"
    source.write_bytes(b"check")
    link = payment_gui.file_payment_document(str(source), "2026-10-08", "ACM-TEST-0")
    InvoiceStore.record_payment([invoices[0].entity_id], "2026-10-08", "Check", link)
    frame = gui.InvoicingFrame(root)
    assert frame.open_invoice_id(invoices[0].entity_id)
    assert "Check" in frame.payment_record_label.cget("text")
    opened = []
    monkeypatch.setattr(payment_gui, "open_file", lambda path: opened.append(path))
    frame._open_payment_document()
    assert opened == [resolve_link(link, document_root)]
    def edit(dialog, _):
        def accept():
            next(w for w in widgets(dialog) if isinstance(w, ttk.Combobox)).set("Cash")
            invoke(dialog, "Clear")
            invoke(dialog, "Record Payment")
        dialog.after_idle(accept)
    monkeypatch.setattr(payment_gui, "center_window", edit)
    frame._mark_paid()
    assert frame.invoice.payment_method == "Cash"
    assert not frame.invoice.payment_document
    assert InvoiceStore.load(invoices[0].entity_id).payment_method == "Cash"
    assert resolve_link(link, document_root).exists()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    frame._clear_paid()
    assert not frame.invoice.paid_date
    assert not frame.invoice.payment_method
    assert frame.payment_record_label.cget("text") == ""
    assert resolve_link(link, document_root).exists()


def test_master_schedule_uses_payment_dialog_and_refreshes_status(root, monkeypatch, invoices):
    from master_schedule.gui import MasterScheduleFrame
    from master_schedule.schedule_model import PAID
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder

    po = PurchaseOrder(po_number="PO-PAYMENT", customer="Acme")
    line = po.add_line_item("PART", "A", 1, "2026-10-15")
    PurchaseOrderStore.save(po)
    invoice = invoices[0]
    invoice.purchase_order_id = po.entity_id
    invoice.add_line_item(line.entity_id, "PART", "A", 1, 10)
    InvoiceStore.save(invoice)
    frame = MasterScheduleFrame(root)
    frame.tree.selection_set(line.entity_id)
    def drive(dialog, _):
        def accept():
            next(w for w in widgets(dialog) if isinstance(w, ttk.Combobox)).set("Cash")
            invoke(dialog, "Record Payment")
        dialog.after_idle(accept)
    monkeypatch.setattr(payment_gui, "center_window", drive)
    frame._mark_paid()
    assert InvoiceStore.load(invoice.entity_id).payment_method == "Cash"
    row = next(row for row in frame._rows if row.line_id == line.entity_id)
    assert row.status == "NEW"
    assert row.billing_status == PAID
