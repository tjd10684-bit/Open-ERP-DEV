import tkinter as tk

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import create_database_file

from master_front_end import document_inbox


@pytest.fixture
def document_root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = create_database_file(tmp_path / "inbox.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return document_store.setup_document_root(tmp_path / "ERP", database_path=path)


def test_record_choices_label_each_record_type(document_root):
    customer = Customer(name="Acme", customer_code="ACM")
    CustomerStore.save(customer, as_new=True)
    order = PurchaseOrder(po_number="PO-9", customer="Acme", order_type="Standard")
    order.add_line_item("PART", "A", 5, "2027-01-01")
    PurchaseOrderStore.save(order)

    assert document_inbox.record_choices(document_inbox.CUSTOMER) == [(customer.entity_id, "ACM - Acme")]
    supplier = Customer(name="Supply Co", customer_code="SUP", is_customer=False, is_supplier=True)
    CustomerStore.save(supplier)
    assert document_inbox.CUSTOMER == "Contact"
    assert document_inbox.record_choices(document_inbox.CUSTOMER) == [
        (customer.entity_id, "ACM - Acme"), (supplier.entity_id, "SUP - Supply Co"),
    ]
    assert document_inbox.record_folder_resolver(document_inbox.CUSTOMER, supplier.entity_id)(
        document_root
    ).is_dir()
    [(order_id, label)] = document_inbox.record_choices(document_inbox.PURCHASE_ORDER)
    assert order_id == order.entity_id and label.startswith("PO PO-9  |  Acme")
    assert document_inbox.record_choices(document_inbox.PART_BUILD) == []
    assert document_inbox.record_choices(document_inbox.JOB) == []
    with pytest.raises(ValueError):
        document_inbox.record_choices("Supplier")


def test_inbox_labels_inactive_contacts_but_keeps_archival_filing_available(document_root):
    for code in ("", "OLD"):
        contact = Customer(
            name=f"Former Supplier {code}".strip(), customer_code=code,
            is_customer=False, is_supplier=True, inactive=True,
        )
        CustomerStore.save(contact)
        label = dict(document_inbox.record_choices(document_inbox.CUSTOMER))[contact.entity_id]
        assert label.endswith(f"{contact.name} (inactive)")
        resolve = document_inbox.record_folder_resolver(document_inbox.CUSTOMER, contact.entity_id)
        if code:
            assert resolve(document_root).is_dir()
        else:
            with pytest.raises(document_store.DocumentStoreError, match="Contact Code"):
                resolve(document_root)
        assert CustomerStore.load(contact.entity_id).inactive


def test_inbox_collects_files_and_files_them_to_a_record(document_root, tmp_path, monkeypatch):
    customer = Customer(name="Acme", customer_code="ACM")
    CustomerStore.save(customer, as_new=True)
    order = PurchaseOrder(po_number="PO-9", customer="Acme", order_type="Standard", date_received="2026-04-01")
    order.add_line_item("PART", "A", 5, "2027-01-01")
    PurchaseOrderStore.save(order)
    asked = []
    monkeypatch.setattr(document_inbox.messagebox, "askyesno", lambda *args, **kwargs: asked.append(args) or True)
    monkeypatch.setattr(document_inbox.messagebox, "showwarning", lambda *args, **kwargs: None)
    scan = tmp_path / "scan.pdf"
    scan.write_text("po", encoding="utf-8")
    root = tk.Tk()
    root.withdraw()
    try:
        dialog = document_inbox.DocumentInboxDialog(root, document_root)
        inbox = document_root / "900 INBOX"
        dialog.collect([scan, tmp_path])
        assert (inbox / "scan.pdf").is_file() and scan.exists()
        assert dialog.files.get_children("") == (str(inbox / "scan.pdf"),)

        dialog.kind_var.set(document_inbox.PURCHASE_ORDER)
        dialog.load_records()
        dialog.search_var.set("po-9 acme")
        assert dialog.records.get_children("") == (order.entity_id,)
        dialog.search_var.set("nothing")
        assert dialog.records.get_children("") == ()
        dialog.search_var.set("")
        dialog.files.selection_set(str(inbox / "scan.pdf"))
        dialog.records.selection_set(order.entity_id)
        dialog.file_selected()

        filed = document_root / "100 CUSTOMERS" / "ACM - Acme" / "ORDERS" / "2026" / "PO PO-9" / "scan.pdf"
        assert filed.read_text(encoding="utf-8") == "po"
        assert len(asked) == 1
        assert not (inbox / "scan.pdf").exists()
        assert dialog.files.get_children("") == ()
    finally:
        root.destroy()
