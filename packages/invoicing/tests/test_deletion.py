import sqlite3
import tkinter as tk
from uuid import uuid4

import pytest

from invoicing import deletion, gui
from invoicing.deletion import InvoiceDeletionSnapshotError
from invoicing.invoice_model import CLOSEOUT_PART, CloseoutRow, Invoice
from invoicing.persistence import InvoiceStore
from job_traveler.persistence import ensure_schema as ensure_job_schema
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import create_database_file, open_connection


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "invoice-delete.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    monkeypatch.setattr("invoicing.deletion.create_recovery_snapshot", lambda _target: tmp_path / "snapshot.sqlite3")
    with open_connection(path) as connection:
        ensure_job_schema(connection)
    return path


def _saved_invoice(po, line, *, number="SMT261214"):
    invoice = Invoice(invoice_number=number, date="2026-12-14", purchase_order_id=po.entity_id, customer=po.customer)
    invoice.add_line_item(line.entity_id, line.part_number, line.revision, 4, 10.0)
    return InvoiceStore.save(invoice, as_new=True)


def test_delete_unpaid_invoice_releases_quantities_and_keeps_purchase_order(
    selected_database, monkeypatch,
):
    monkeypatch.setattr(deletion, "create_recovery_snapshot", database.create_recovery_snapshot)
    po = PurchaseOrder(po_number="79549", customer="SAMPLETON MATERIALS")
    line = po.add_line_item("SMT410120", "B", 8, "2026-12-20")
    PurchaseOrderStore.save(po)
    invoice_id = _saved_invoice(po, line)
    blockers, version, closeout = InvoiceStore.deletion_references(invoice_id)

    assert blockers == []
    assert not closeout
    snapshot = InvoiceStore.delete_invoice(
        invoice_id, version, confirmed_unissued_and_unshipped=True,
    )

    backup = snapshot / selected_database.name
    assert backup.is_file()
    with sqlite3.connect(backup) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert InvoiceStore.load(invoice_id) is None
    assert InvoiceStore.quantity_invoiced_for_line(line.entity_id) == 0
    assert PurchaseOrderStore.load(po.entity_id) is not None


def test_delete_refuses_paid_invoice_and_requires_explicit_confirmation(selected_database):
    po = PurchaseOrder(po_number="79550", customer="SAMPLETON MATERIALS")
    line = po.add_line_item("SMT410120", "B", 8, "2026-12-20")
    PurchaseOrderStore.save(po)
    invoice_id = _saved_invoice(po, line)
    InvoiceStore.set_paid_date(invoice_id, "2026-12-15")
    blockers, version, _ = InvoiceStore.deletion_references(invoice_id)

    assert any("marked paid" in blocker for blocker in blockers)
    with pytest.raises(ValueError, match="cannot be deleted"):
        InvoiceStore.delete_invoice(invoice_id, version, confirmed_unissued_and_unshipped=True)
    with pytest.raises(ValueError, match="Confirm that the invoice"):
        InvoiceStore.delete_invoice(invoice_id, version, confirmed_unissued_and_unshipped=False)
    assert InvoiceStore.load(invoice_id) is not None


def test_delete_refuses_invoice_with_ledger_reference(selected_database):
    po = PurchaseOrder(po_number="79552", customer="SAMPLETON MATERIALS")
    line = po.add_line_item("SMT410120", "B", 8, "2026-12-20")
    PurchaseOrderStore.save(po)
    invoice_id = _saved_invoice(po, line)
    with open_connection() as connection:
        connection.execute("CREATE TABLE gl_journal_entries (origin_id TEXT NOT NULL)")
        connection.execute("INSERT INTO gl_journal_entries VALUES (?)", (invoice_id,))

    blockers, version, _ = InvoiceStore.deletion_references(invoice_id)

    assert any("General Ledger journal entry" in blocker for blocker in blockers)
    with pytest.raises(ValueError, match="cannot be deleted"):
        InvoiceStore.delete_invoice(invoice_id, version, confirmed_unissued_and_unshipped=True)
    assert InvoiceStore.load(invoice_id) is not None


def test_delete_refuses_invoice_changed_after_confirmation(selected_database):
    po = PurchaseOrder(po_number="79553", customer="SAMPLETON MATERIALS")
    line = po.add_line_item("SMT410120", "B", 8, "2026-12-20")
    PurchaseOrderStore.save(po)
    invoice_id = _saved_invoice(po, line)
    _, version, _ = InvoiceStore.deletion_references(invoice_id)
    with open_connection() as connection:
        connection.execute("UPDATE invoices SET updated_at='changed elsewhere' WHERE id=?", (invoice_id,))

    with pytest.raises(ValueError, match="changed on another computer"):
        InvoiceStore.delete_invoice(invoice_id, version, confirmed_unissued_and_unshipped=True)
    assert InvoiceStore.load(invoice_id) is not None


def test_delete_does_not_proceed_when_recovery_snapshot_fails(selected_database, monkeypatch):
    po = PurchaseOrder(po_number="79554", customer="SAMPLETON MATERIALS")
    line = po.add_line_item("SMT410120", "B", 8, "2026-12-20")
    PurchaseOrderStore.save(po)
    invoice_id = _saved_invoice(po, line)
    _, version, _ = InvoiceStore.deletion_references(invoice_id)

    def fail_snapshot(_target):
        raise OSError("snapshot disk unavailable")

    monkeypatch.setattr(deletion, "create_recovery_snapshot", fail_snapshot)
    with pytest.raises(InvoiceDeletionSnapshotError, match="invoice was not deleted"):
        InvoiceStore.delete_invoice(invoice_id, version, confirmed_unissued_and_unshipped=True)
    assert InvoiceStore.load(invoice_id) is not None


def test_delete_closeout_removes_only_generated_jobs_and_reopens_blanket(
    selected_database,
):
    po = PurchaseOrder(po_number="BL-95", customer="SAMPLETON MATERIALS", order_type="Blanket")
    line = po.add_line_item("SMT410120", "B", 12, "2026-12-20", unit_price=10.0)
    PurchaseOrderStore.save(po)
    invoice = Invoice(
        invoice_number="SMT261215", date="2026-12-15", purchase_order_id=po.entity_id,
        customer=po.customer,
    )
    invoice.add_line_item(line.entity_id, line.part_number, line.revision, 12, 10.0)
    invoice_id = InvoiceStore.save_blanket_closeout(
        invoice,
        [CloseoutRow(CLOSEOUT_PART, line.part_number, line.revision, 12, price_each=10.0)],
    )

    job_id, traveler_id = str(uuid4()), str(uuid4())
    with open_connection() as connection:
        connection.execute(
            """INSERT INTO jobs
               (id,purchase_order_id,purchase_order_line_item_id,part_number,revision,quantity,
                customer,po_number,status,parent_job_id,quantity_per_parent,due_date_override,
                created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, po.entity_id, line.entity_id, line.part_number, line.revision, 12,
             po.customer, po.po_number, "Open", "", 1, 0, "now", "now"),
        )
        connection.execute(
            """INSERT INTO job_travelers
               (id,job_id,part_number,revision,quantity,due_date,customer,po_number,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (traveler_id, job_id, line.part_number, line.revision, 12, line.due_date,
             po.customer, po.po_number, "now", "now"),
        )
        connection.execute(
            "INSERT INTO job_traveler_operation_steps "
            "(id,traveler_id,position,op_type,description,value_add,step_kind) VALUES (?,?,?,?,?,?,?)",
            (str(uuid4()), traveler_id, 0, "Inspect", "Final check", 1, "operation"),
        )

    blockers, version, closeout = InvoiceStore.deletion_references(invoice_id)
    assert blockers == []
    assert closeout
    InvoiceStore.delete_invoice(invoice_id, version, confirmed_unissued_and_unshipped=True)

    assert InvoiceStore.load(invoice_id) is None
    assert InvoiceStore.closeout_rows(invoice_id) == []
    assert PurchaseOrderStore.load(po.entity_id) is not None
    assert PurchaseOrderStore.load(po.entity_id).line_items[0].quantity == 12
    release = PurchaseOrder(
        po_number="BL-95-R01",
        customer=po.customer,
        order_type="Release",
        blanket_order_id=po.entity_id,
    )
    release.add_line_item(line.part_number, line.revision, 4, "2026-12-21")
    PurchaseOrderStore.save(release)
    assert PurchaseOrderStore.load(release.entity_id) is not None
    with open_connection() as connection:
        assert connection.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone() is None
        assert connection.execute("SELECT 1 FROM job_travelers WHERE id=?", (traveler_id,)).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM job_traveler_operation_steps WHERE traveler_id=?", (traveler_id,),
        ).fetchone() is None


def test_delete_closeout_refuses_started_job(selected_database):
    po = PurchaseOrder(po_number="BL-96", customer="SAMPLETON MATERIALS", order_type="Blanket")
    line = po.add_line_item("SMT410120", "B", 12, "2026-12-20", unit_price=10.0)
    PurchaseOrderStore.save(po)
    invoice = Invoice(
        invoice_number="SMT261216", date="2026-12-16", purchase_order_id=po.entity_id,
        customer=po.customer,
    )
    invoice.add_line_item(line.entity_id, line.part_number, line.revision, 12, 10.0)
    invoice_id = InvoiceStore.save_blanket_closeout(
        invoice,
        [CloseoutRow(CLOSEOUT_PART, line.part_number, line.revision, 12, price_each=10.0)],
    )
    with open_connection() as connection:
        connection.execute(
            """INSERT INTO jobs
               (id,purchase_order_id,purchase_order_line_item_id,part_number,revision,quantity,
                customer,po_number,status,parent_job_id,quantity_per_parent,due_date_override,
                created_at,updated_at)
               VALUES ('started-job',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (po.entity_id, line.entity_id, line.part_number, line.revision, 12,
             po.customer, po.po_number, "Complete", "", 1, 0, "now", "now"),
        )

    blockers, version, _ = InvoiceStore.deletion_references(invoice_id)
    assert any("status Complete" in blocker for blocker in blockers)
    with pytest.raises(ValueError, match="cannot be deleted"):
        InvoiceStore.delete_invoice(invoice_id, version, confirmed_unissued_and_unshipped=True)
    assert InvoiceStore.load(invoice_id) is not None


def test_invoice_screen_requires_typed_confirmation_then_deletes(selected_database, monkeypatch):
    po = PurchaseOrder(po_number="79551", customer="SAMPLETON MATERIALS")
    line = po.add_line_item("SMT410120", "B", 8, "2026-12-20")
    PurchaseOrderStore.save(po)
    invoice_id = _saved_invoice(po, line)
    prompts = []
    notices = []
    monkeypatch.setattr(
        gui.simpledialog,
        "askstring",
        lambda _title, message, **_kwargs: prompts.append(message) or "DELETE",
    )
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *args, **_kwargs: notices.append(args))
    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.InvoicingFrame(root)
        assert str(screen.delete_invoice_button.cget("state")) == tk.DISABLED
        assert screen.open_invoice_id(invoice_id)
        assert str(screen.delete_invoice_button.cget("state")) == tk.NORMAL

        screen._delete_invoice()

        assert InvoiceStore.load(invoice_id) is None
        assert screen.current_invoice_id is None
        assert prompts and "no goods have shipped" in prompts[0]
        assert notices and notices[-1][0] == "Invoice Deleted"
    finally:
        root.destroy()
