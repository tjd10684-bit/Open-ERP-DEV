"""Pending customer PO documents, adapted from local commit 20cb160."""

import json
import tkinter as tk

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from po_builder import gui
from po_builder.folders import customer_documents, ensure_purchase_order_folder
from po_builder.gui import POBuilderFrame
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common import database, document_store
from qms_common.administrator import set_signed_in_employee
from qms_common.documents import AddedDocument, add_documents
from qms_common.record_folders import PURCHASE_ORDER, locate_record_folder
from qms_common.session import autosave


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    CustomerStore.save(Customer(name="Acme Co", customer_code="ACM"))
    document_store.setup_document_root(tmp_path / "ERP", database_path=path)
    root = tk.Tk()
    root.withdraw()
    screen = POBuilderFrame(root)
    root.update()
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: None)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: None)
    yield screen
    root.destroy()


@pytest.fixture
def order_pdf(tmp_path):
    path = tmp_path / "customer-po.pdf"
    path.write_bytes(b"%PDF customer order")
    return path


def rows(frame):
    tree = frame.customer_document_tree
    return [(tree.item(iid, "text"), tree.set(iid, "modified"))
            for iid in tree.get_children("")]


def save(frame):
    frame.po_number_var.set("4410")
    frame.customer_var.set("Acme Co")
    frame._save_po()


def test_date_dialog_files_evidence_and_records_signed_in_employee(frame, order_pdf, monkeypatch):
    from job_traveler.document_gathering import collect_documents
    from qms_common.document_gathering import DocumentPart

    order = PurchaseOrder(po_number="4410", customer="Acme Co")
    line = order.add_line_item("A1", "A", 2, "2026-10-01")
    PurchaseOrderStore.save(order)
    assert frame.open_po_id(order.entity_id)
    frame.line_items_tree.selection_set("0")
    set_signed_in_employee(frame, "E123", "Test Employee")
    frame._add_customer_documents([order_pdf])
    order_pdf.write_bytes(b"%PDF revised date")

    def submit(dialog, *args):
        dialog._add([order_pdf])
        dialog.new_date.set("2026-10-15")
        dialog.ok()

    monkeypatch.setattr(gui._DueDateDialog, "wait_window", submit)
    frame._change_due_date()
    assert not frame.has_unsaved_changes()
    assert frame.line_items_tree.set("0", "due_date") == "2026-10-15"
    entry, = PurchaseOrderStore.date_history(order.entity_id, line.entity_id)
    assert (entry.old_date, entry.new_date) == ("2026-10-01", "2026-10-15")
    assert (entry.employee_id, entry.employee_name) == ("E123", "Test Employee")
    assert entry.changed_at and entry.documents == ["customer-po-02.pdf"]
    root = document_store.current_document_root()
    packet = collect_documents(root, order.customer, [DocumentPart("A1", "A", line.entity_id)], order.entity_id)
    stored = next(doc.path for doc in packet.unique_documents() if doc.path.name == entry.documents[0])
    assert packet.categories[stored.resolve()] == "PO Attachments"
    assert stored.read_bytes() == order_pdf.read_bytes()


def test_date_dialog_changes_selected_lines_together_and_reports_skipped(frame, monkeypatch):
    from po_builder import deletion
    from po_builder.persistence import OrderAction

    order = PurchaseOrder(po_number="4410", customer="Acme Co")
    lines = [order.add_line_item(part, "A", 2, due) for part, due in (
        ("A1", "2026-12-31"), ("A2", "2026-12-31"), ("A3", "2027-03-01"), ("A4", "2026-12-31"))]
    PurchaseOrderStore.save(order)
    _, version = deletion.references(order.entity_id)
    PurchaseOrderStore.cancel_line(order.entity_id, lines[3].entity_id, version,
                                   OrderAction("E1", "Employee One", "Withdrawn", "CANCEL"))
    assert frame.open_po_id(order.entity_id)
    set_signed_in_employee(frame, "E123", "Test Employee")
    notices = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda title, text, **kwargs: notices.append(text))
    frame.line_items_tree.selection_set(("0", "1"))
    frame._remove_line_item()
    frame._edit_unit_price()
    assert notices == ["Select only one PO line for this action."] * 2
    assert len(frame.purchase_order.line_items) == 4

    def submit(dialog, *args):
        dialog.new_date.set("2027-03-01")
        dialog.ok()

    monkeypatch.setattr(gui._DueDateDialog, "wait_window", submit)
    frame.line_items_tree.selection_set(("0", "1", "2", "3"))
    frame._change_due_date()
    assert [frame.line_items_tree.set(str(row), "due_date") for row in range(4)] == [
        "2027-03-01", "2027-03-01", "2027-03-01", "2026-12-31"]
    assert frame.line_items_tree.selection() == ("0", "1", "2", "3")
    assert not frame.has_unsaved_changes()
    assert "Changed 2 of 4 lines to 2027-03-01" in notices[-1]
    assert "A3 Rev A - already due 2027-03-01" in notices[-1] and "A4 Rev A - cancelled" in notices[-1]
    assert [[(entry.old_date, entry.new_date, entry.employee_id)
             for entry in PurchaseOrderStore.date_history(order.entity_id, line.entity_id)] for line in lines] == [
        [("2026-12-31", "2027-03-01", "E123")]] * 2 + [[], []]


def test_date_dialog_rejects_missing_login_invalid_date_and_failed_copy(frame, order_pdf, monkeypatch):
    order = PurchaseOrder(po_number="4410", customer="Acme Co")
    line = order.add_line_item("A1", "A", 2, "2026-10-01")
    PurchaseOrderStore.save(order)
    assert frame.open_po_id(order.entity_id)
    frame.line_items_tree.selection_set("0")
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, text, **kwargs: errors.append(text))

    def attempt(dialog, *args):
        dialog.new_date.set("2026-11-01")
        if dialog.employee.employee_id:
            for invalid in ("", "2026-02-30", line.due_date):
                dialog.new_date.set(invalid)
                assert not dialog.validate()
            dialog.new_date.set("2026-11-01")
            dialog._add([order_pdf])
            order_pdf.unlink()
        assert not dialog.validate()
        dialog.cancel()

    monkeypatch.setattr(gui._DueDateDialog, "wait_window", attempt)
    frame._change_due_date()
    assert "Sign in" in errors[-1]
    set_signed_in_employee(frame, "E123", "Test Employee")
    frame._change_due_date()
    assert "Not added" in errors[-1]
    assert PurchaseOrderStore.date_history(order.entity_id, line.entity_id) == []
    assert PurchaseOrderStore.load(order.entity_id).line_items[0].due_date == line.due_date


def test_cancel_line_files_customer_notice_and_uses_signed_in_employee(frame, order_pdf, monkeypatch):
    order = PurchaseOrder(po_number="4410", customer="Acme Co")
    line = order.add_line_item("A1", "A", 2, "2026-10-01")
    PurchaseOrderStore.save(order)
    assert frame.open_po_id(order.entity_id)
    frame.line_items_tree.selection_set("0")
    set_signed_in_employee(frame, "E123", "Test Employee")
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *args, **kwargs: None)
    monkeypatch.setattr(gui.filedialog, "askopenfilenames", lambda **kwargs: (str(order_pdf),))
    answers = iter(("Customer email", "CANCEL"))
    monkeypatch.setattr(gui.simpledialog, "askstring", lambda *args, **kwargs: next(answers))

    frame._cancel_line()

    (entry,) = PurchaseOrderStore.action_history(order.entity_id)
    assert (entry.line_id, entry.employee_id, entry.reason, entry.cancelled_quantity) == (
        line.entity_id, "E123", "Customer email", 2,
    )
    assert entry.documents == [order_pdf.name]
    assert [name for name, _ in rows(frame)] == [order_pdf.name]


def test_unsaved_drop_opens_source_then_files_on_save(frame, order_pdf, monkeypatch):
    frame._documents([order_pdf, order_pdf])
    assert rows(frame) == [(order_pdf.name, "Filed on Save")]
    assert frame.has_unsaved_changes()
    assert not frame._form_is_blank()
    assert frame.current_po_id is None
    opened = []
    monkeypatch.setattr(gui, "open_file", opened.append)
    frame.customer_document_tree.selection_set(str(order_pdf))
    frame._open_customer_documents()
    assert opened == [order_pdf]

    save(frame)

    folder = locate_record_folder(document_store.current_document_root(), PURCHASE_ORDER, frame.current_po_id)
    assert (folder / order_pdf.name).read_bytes() == order_pdf.read_bytes()
    assert not (folder / "CUSTOMER PO").exists()
    assert frame._pending_customer_files == []
    assert not frame.has_unsaved_changes()
    assert order_pdf.exists()


def test_browse_before_save_and_remove_preserves_source(frame, order_pdf, monkeypatch):
    monkeypatch.setattr(gui.filedialog, "askopenfilenames", lambda **k: (str(order_pdf),))
    frame._browse_customer_documents()
    frame.customer_document_tree.selection_set(str(order_pdf))
    frame._remove_customer_documents()
    assert rows(frame) == []
    assert order_pdf.exists()
    assert not frame.has_unsaved_changes()


def test_saved_po_files_immediately_and_removes_only_copy(frame, order_pdf, monkeypatch):
    save(frame)
    frame._add_customer_documents([order_pdf])
    stored = customer_documents(document_store.current_document_root(), frame.current_po_id)[0]
    assert stored != order_pdf
    assert not frame.has_unsaved_changes()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    frame.customer_document_tree.selection_set(str(stored))
    frame._remove_customer_documents()
    assert not stored.exists()
    assert order_pdf.exists()


def test_pending_survives_draft_even_with_missing_source(frame, order_pdf):
    frame._add_customer_documents([order_pdf])
    draft = json.loads(json.dumps(frame.session_draft()))
    order_pdf.unlink()
    frame._pending_customer_files = []
    frame.session_restore(draft)
    assert frame._pending_customer_files == [order_pdf]
    assert "Missing source" in rows(frame)[0][1]
    assert frame.has_unsaved_changes()
    save(frame)
    assert frame.current_po_id is not None
    assert frame._pending_customer_files == [order_pdf]
    assert frame.has_unsaved_changes()


def test_partial_failure_keeps_only_failed_sources_and_retry_is_safe(frame, order_pdf, tmp_path, monkeypatch):
    second = tmp_path / "terms.pdf"
    second.write_bytes(b"terms")
    frame._add_customer_documents([order_pdf, second])

    def partially_copy(folder, files, destination):
        return add_documents(folder, [files[0]], destination) + [
            AddedDocument(files[1], error="Simulated copy failure")
        ]

    monkeypatch.setattr(gui, "add_documents", partially_copy)
    save(frame)
    assert frame._pending_customer_files == [second]
    assert frame.has_unsaved_changes()
    monkeypatch.setattr(gui, "add_documents", add_documents)
    frame._save_po()
    assert frame._pending_customer_files == []
    assert not frame.has_unsaved_changes()
    assert {p.name for p in customer_documents(document_store.current_document_root(), frame.current_po_id)} == {
        order_pdf.name, second.name,
    }


def test_cancelled_folder_setup_preserves_pending_and_autosave_draft(frame, order_pdf, monkeypatch):
    frame._add_customer_documents([order_pdf])
    monkeypatch.setattr(gui, "resolve_record_folder", lambda *a, **k: None)
    frame.po_number_var.set("4410")
    frame.customer_var.set("Acme Co")
    result = autosave(frame)
    assert result.status == "draft"
    assert result.draft["pending_customer_files"] == [str(order_pdf)]
    assert frame.current_po_id is not None
    assert frame.has_unsaved_changes()


def test_pending_guards_new_and_open_then_clears_on_confirm(frame, order_pdf, monkeypatch):
    other = PurchaseOrder(po_number="other", customer="Acme Co")
    PurchaseOrderStore.save(other)
    frame._add_customer_documents([order_pdf])
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: None)
    frame._new_po()
    assert frame._pending_customer_files == [order_pdf]
    assert not frame.open_po_id(other.entity_id)
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: False)
    assert frame.open_po_id(other.entity_id)
    assert frame._pending_customer_files == []
    frame._new_po()
    frame._add_customer_documents([order_pdf])
    frame._new_po()
    assert frame._pending_customer_files == []
    assert order_pdf.exists()


def test_invalid_sources_report_warning(frame, tmp_path, monkeypatch):
    warnings = []
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warnings.append(a))
    frame._add_customer_documents([tmp_path, tmp_path / "missing.pdf"])
    assert frame._pending_customer_files == []
    assert warnings


def test_drop_binding_stages_files_with_spaces(frame, tmp_path):
    source = tmp_path / "emailed PO with spaces.pdf"
    source.write_bytes(b"order")
    target = frame.customer_document_tree
    if not getattr(target, "_open_erp_drop_registered", False):
        pytest.skip("tkdnd is unavailable")
    command = target.tk.call("bind", str(target), "<<Drop>>")
    target.tk.call("set", "po_drop_test", (str(source),))
    target.tk.eval(command.replace("%D", "$po_drop_test"))
    assert frame._pending_customer_files == [source]


def test_validation_failure_keeps_attachment_and_valid_autosave_files_it(frame, order_pdf):
    frame._add_customer_documents([order_pdf])
    frame._save_po()
    assert frame.current_po_id is None
    assert frame._pending_customer_files == [order_pdf]
    frame.po_number_var.set("4410")
    frame.customer_var.set("Acme Co")
    result = autosave(frame)
    assert result.status == "saved"
    assert not frame.has_unsaved_changes()
    assert customer_documents(document_store.current_document_root(), frame.current_po_id)


def test_blanket_does_not_list_release_documents(frame):
    blanket = PurchaseOrder(
        po_number="B-1", customer="Acme Co", order_type="Blanket",
        line_items=[PurchaseOrderLineItem(part_number="P-1", quantity=10, due_date="2026-12-31")],
    )
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(
        po_number="B-1", customer="Acme Co", order_type="Release", blanket_order_id=blanket.entity_id,
        line_items=[PurchaseOrderLineItem(part_number="P-1", quantity=1, due_date="2026-11-02")],
    )
    PurchaseOrderStore.save(release)
    root = document_store.current_document_root()
    release_folder = ensure_purchase_order_folder(root, release)
    (release_folder / "release.pdf").write_bytes(b"release")
    assert customer_documents(root, blanket.entity_id) == []
    assert customer_documents(root, release.entity_id) == [release_folder / "release.pdf"]
