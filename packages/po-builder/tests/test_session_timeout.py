"""Session timeout: unattended save and draft recovery for purchase orders."""

import json
import tkinter as tk

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.gui import POBuilderFrame
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.session import autosave, is_participant


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    CustomerStore.save(Customer(name="Acme Co", customer_code="ACM"))
    return path


@pytest.fixture
def frame(selected_database):
    root = tk.Tk()
    root.withdraw()
    screen = POBuilderFrame(root)
    root.update()
    yield screen
    root.destroy()


def test_untouched_screen_has_nothing_to_save(frame):
    assert is_participant(frame)
    assert autosave(frame) is None


def test_header_help_is_hover_only_and_document_rows_are_compact(frame):
    header = frame.blanket_combo.master
    labels = {child.cget("text"): child for child in header.winfo_children()
              if child.winfo_class() == "TLabel"}
    assert not any("Default: today" in text or "Blanket lines are total" in text for text in labels)
    assert labels["Date Received"].bind("<Enter>")
    assert labels["Parent Blanket (Release)"].bind("<Enter>")
    assert frame.date_received_entry.bind("<Enter>")
    assert frame.blanket_combo.bind("<Enter>")
    frame.order_type_var.set("Release")
    assert frame.blanket_combo.grid_info()["row"] == 2
    assert labels["Customer Documents"].grid_info()["row"] == 3


def test_parent_blanket_is_only_visible_and_selectable_for_releases(frame):
    for order_type in ("Standard", "Blanket", "Release", "Standard", "Release"):
        frame.order_type_var.set(order_type)
        if order_type == "Release":
            assert frame.blanket_label.winfo_manager() == "grid"
            assert frame.blanket_combo.winfo_manager() == "grid"
            assert str(frame.blanket_combo.cget("state")) == "readonly"
        else:
            assert frame.blanket_label.winfo_manager() == ""
            assert frame.blanket_combo.winfo_manager() == ""
            assert str(frame.blanket_combo.cget("state")) == "disabled"


def test_parent_blanket_visibility_tracks_loaded_records_and_restored_drafts(frame, monkeypatch):
    monkeypatch.setattr("po_builder.gui.messagebox.askyesnocancel", lambda *a, **k: False)
    blanket = PurchaseOrder(po_number="BL-1", customer="Acme Co", order_type="Blanket")
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(
        po_number="REL-1", customer="Acme Co", order_type="Release",
        blanket_order_id=blanket.entity_id,
    )
    PurchaseOrderStore.save(release)
    assert frame.open_po_id(release.entity_id)
    assert frame.blanket_combo.winfo_manager() == "grid"
    assert frame._blanket_choices[frame.blanket_var.get()] == blanket.entity_id
    draft = frame.session_draft()
    frame.order_type_var.set("Standard")
    frame._read_header_into_po()
    assert frame.purchase_order.blanket_order_id == ""
    frame.session_restore(draft)
    assert frame.blanket_combo.winfo_manager() == "grid"
    assert frame._blanket_choices[frame.blanket_var.get()] == blanket.entity_id
    assert frame.open_po_id(blanket.entity_id)
    assert frame.blanket_combo.winfo_manager() == ""


def test_customer_documents_uses_compact_three_button_layout_and_open(frame, monkeypatch, tmp_path):
    tree = frame.customer_document_tree
    box = tree.master
    buttons = [child for child in box.winfo_children() if child.winfo_class() == "TButton"]
    assert [button.cget("text") for button in buttons] == [
        "Add Documents...", "Open", "Remove Selected...",
    ]
    assert int(tree.cget("height")) == 2
    assert tree.grid_info()["rowspan"] == 3
    assert frame.customer_document_status.grid_info()["row"] == 3
    document = tmp_path / "customer-po.pdf"
    document.write_bytes(b"example")
    tree.insert("", tk.END, iid=str(document), text=document.name)
    tree.selection_set(str(document))
    opened = []
    monkeypatch.setattr("po_builder.gui.open_file", opened.append)
    buttons[1].invoke()
    assert opened == [document]
    assert tree.bind("<Double-1>")


def test_add_po_line_inputs_align_below_labels_in_one_compact_row(frame):
    panel = frame.part_search.master
    fields = [
        frame.part_search,
        next(child for child in panel.winfo_children()
             if child.winfo_class() == "TEntry"
             and str(child.cget("textvariable")) == str(frame.revision_var)),
        next(child for child in panel.winfo_children()
             if child.winfo_class() == "TEntry"
             and str(child.cget("textvariable")) == str(frame.line_quantity_var)),
        frame.line_due_date_entry.master,
    ]
    labels = {
        child.cget("text"): child for child in panel.winfo_children()
        if child.winfo_class() == "TLabel"
    }
    for column, (label, field) in enumerate(zip(("Part #", "Revision", "Quantity", "Due Date"), fields)):
        assert labels[label].grid_info()["row"] == 1
        assert labels[label].grid_info()["column"] == column
        assert field.grid_info()["row"] == 2
        assert field.grid_info()["column"] == column
    assert fields[1].cget("width") == fields[2].cget("width") == 10
    assert str(fields[1].cget("state")) == "readonly"
    frame.master.geometry("1000x800")
    frame.master.deiconify()
    frame.pack(fill=tk.BOTH, expand=True)
    frame.master.update()
    assert len({field.winfo_rooty() for field in fields}) == 1
    button = next(child for child in panel.winfo_children()
                  if child.winfo_class() == "TButton" and child.cget("text") == "Add to PO")
    assert button.winfo_ismapped()
    assert button.winfo_rootx() + button.winfo_width() <= panel.winfo_rootx() + panel.winfo_width()


def test_loaded_existing_purchase_order_has_nothing_to_save(frame):
    purchase_order = PurchaseOrder(po_number="PO-100", customer="Acme Co")
    PurchaseOrderStore.save(purchase_order)

    assert frame.open_po_id(purchase_order.entity_id)

    assert autosave(frame) is None


def test_valid_purchase_order_edit_saves_unattended(frame):
    part_build = PartBuild(part_number="P-1", revision="A", customer="Acme Co")
    PartBuildStore.save(part_build)
    frame.po_number_var.set("PO-101")
    frame.customer_var.set("Acme Co")
    frame._stage_part_build_id(part_build.entity_id)
    frame.line_quantity_var.set("2")
    frame.line_due_date_var.set("2026-10-15")
    frame._add_to_po()

    result = autosave(frame)

    assert result is not None and result.status == "saved"
    saved = PurchaseOrderStore.load(frame.current_po_id)
    assert saved.po_number == "PO-101"
    assert saved.line_items[0].quantity == 2
    assert not frame.has_unsaved_changes()


@pytest.mark.parametrize("answer", [None, False, True])
def test_new_po_asks_to_save_unsaved_work(frame, monkeypatch, answer):
    frame.po_number_var.set("PO-300")
    frame.customer_var.set("Acme Co")
    asked = []
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel",
                        lambda *a, **k: asked.append(a) or answer)

    frame._new_po()

    assert len(asked) == 1 and "purchase order" in asked[0][1]
    assert (frame.po_number_var.get() == "PO-300") is (answer is None)
    saved = [row for row in PurchaseOrderStore.list_summaries() if row["po_number"] == "PO-300"]
    assert bool(saved) is bool(answer)


def test_incomplete_purchase_order_becomes_draft_and_restores(frame):
    frame.po_number_var.set("PO-102")
    frame.customer_var.set("")
    frame.line_quantity_var.set("abc")
    frame.line_due_date_var.set("not-a-date")

    result = autosave(frame)

    assert result is not None and result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame.po_number_var.set("other")
    frame.line_quantity_var.set("")
    frame.session_restore(draft)

    assert frame.po_number_var.get() == "PO-102"
    assert frame.line_quantity_var.get() == "abc"
    assert frame.line_due_date_var.get() == "not-a-date"
    assert frame.has_unsaved_changes()
