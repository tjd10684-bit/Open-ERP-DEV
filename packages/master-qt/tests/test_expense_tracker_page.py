import json
import os
import time
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QFileDialog

from erp_api.client import ApiClient, RemoteExpenseStore
from erp_api.local import LocalApiServer
from expense_tracker.expense_model import ExpenseLine, Purchase
from master_qt.expense_tracker import ExpenseTrackerPage
from qms_common import database
from qms_common.document_store import setup_document_root


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "expenses.sqlite3"))
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


def wait_for(app, page):
    deadline = time.monotonic() + 10
    while page.busy:
        app.processEvents()
        if time.monotonic() > deadline and page.busy:
            pytest.fail("Expense Tracker API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def prepare_references(client):
    store = RemoteExpenseStore(client)
    supplier_id = store.save_reference("suppliers", "Qt Test Supplier")
    category_id = next(row["id"] for row in store.references("categories") if row["name"] == "MATERIALS")
    return store, supplier_id, category_id


def add_page_line(page):
    page.category.setCurrentText("MATERIALS")
    page.part.setText("RAW-1")
    page.description.setPlainText("Test raw material")
    page.quantity.setText("2")
    page.price.setText("12.50")
    page.add_line()


def test_expense_draft_preserves_unfinished_item_and_receipt(app, workspace):
    prepare_references(workspace)
    page = ExpenseTrackerPage(workspace)
    try:
        wait_for(app, page)
        page.supplier.setCurrentText("Qt Test Supplier")
        page.reference.setText("DRAFT-1")
        add_page_line(page)
        page.lines.selectRow(0)
        page.edit_line()
        page.price.setText("not a number")
        page.tax.setText("unfinished")
        page.receipt_path.setText("C:\\receipts\\pending.pdf")
        page._receipt_source = "C:\\receipts\\pending.pdf"
        draft = json.loads(json.dumps(page.session_draft()))

        page.reference.clear()
        page.price.clear()
        page.session_restore(draft)

        assert page.reference.text() == "DRAFT-1"
        assert page.price.text() == "not a number"
        assert page.tax.text() == "unfinished"
        assert page.lines.currentRow() == 0
        assert page._receipt_source == "C:\\receipts\\pending.pdf"
        assert page.has_unsaved_changes()
    finally:
        page.close()


def test_expense_draft_detects_an_unfinished_line_on_a_clean_purchase(app, workspace):
    prepare_references(workspace)
    page = ExpenseTrackerPage(workspace)
    try:
        wait_for(app, page)
        assert not page.has_unsaved_changes()
        page.description.setPlainText("unfinished line")
        assert page.has_unsaved_changes()
        draft = page.session_draft()
        page.description.clear()
        page.session_restore(draft)
        assert page.description.toPlainText() == "unfinished line"
    finally:
        page.close()


def test_entry_groups_fit_shell_and_preview_line_total(app, workspace, tmp_path):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QGroupBox

    from erp_api.access import FULL_ACCESS
    from master_qt.connection import WorkspaceSession
    from master_qt.shell import MasterQtShell

    client = workspace
    prepare_references(client)
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Shop"),
        settings=QSettings(str(tmp_path / "theme.ini"), QSettings.Format.IniFormat),
    )
    window.resize(1000, 600)
    window.show()
    try:
        window.open_module("expense_tracker")
        page = window.pages["expense_tracker"]
        wait_for(app, page)
        assert [box.title() for box in page.entry_tab.findChildren(QGroupBox)] == [
            "Purchase", "Payment", "Receipt", "Item", "Lines",
        ]
        assert page.entry_tab.horizontalScrollBar().maximum() == 0
        purchase, payment, receipt = page.entry_tab.findChildren(QGroupBox)[:3]
        assert payment.y() > purchase.y() and payment.y() == receipt.y()
        window.resize(1800, 900)
        app.processEvents()
        assert purchase.y() == payment.y() == receipt.y()
        assert page.entry_tab.horizontalScrollBar().maximum() == 0
        width = page.line_total.width()
        page.quantity.setText("3")
        page.price.setText("2.50")
        assert (page.price_label.text(), page.line_total.text()) == ("Unit price", "Line total: $7.50")
        page.price.setText("123456.78")
        app.processEvents()
        assert page.line_total.width() == width
        page.pricing_mode.setCurrentText("Flat Amount")
        assert (page.price_label.text(), page.line_total.text()) == ("Amount", "Line total: $123456.78")
        page.price.setText("abc")
        assert page.line_total.text() == "Line total: --"
        assert page.line_total.toolTip()
    finally:
        window.close()


def test_expense_entry_saves_valid_purchase_and_credit_via_api(app, workspace, tmp_path, monkeypatch):
    client = workspace
    store, supplier_id, _ = prepare_references(client)
    page = ExpenseTrackerPage(client)
    try:
        wait_for(app, page)
        page.supplier.setCurrentText("Qt Test Supplier")
        page.reference.setText("QTX-1")
        add_page_line(page)
        page.tax.setText("1.25")
        page.save()
        wait_for(app, page)
        saved = store.all_purchases()[0]
        assert saved.supplier_id == supplier_id
        assert saved.reference == "QTX-1"
        assert saved.total == 26.25
        assert saved.lines[0].quantity == 2
        assert not page.dirty

        page._new("Supplier Credit")
        page.supplier.setCurrentText("Qt Test Supplier")
        page.reference.setText("QTX-CREDIT")
        add_page_line(page)
        root = setup_document_root(tmp_path / "ERP")
        source = tmp_path / "credit.pdf"
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(source), ""))
        page.browse_receipt()
        wait_for(app, page)
        page.save()
        wait_for(app, page)
        assert "Could not read credit.pdf" in page.status.text() and len(store.all_purchases()) == 1
        source.write_bytes(b"credit note")
        page.save()
        wait_for(app, page)
        credit = next(row for row in store.all_purchases() if row.reference == "QTX-CREDIT")
        assert credit.receipt.startswith("300 FINANCE/RECEIPTS/")
        assert (root / credit.receipt).read_bytes() == source.read_bytes()
        assert credit.kind == "Supplier Credit"
        assert credit.total > 0 and credit.signed_total < 0
        assert credit.paid_from == "Business account"
        assert not credit.is_bill
    finally:
        page.close()


def test_expense_rejects_invalid_bill_and_remote_receipts_are_not_opened(app, workspace, tmp_path):
    client = workspace
    store, _, _ = prepare_references(client)
    page = ExpenseTrackerPage(client)
    try:
        wait_for(app, page)
        page.supplier.setCurrentText("Qt Test Supplier")
        page.bill.setChecked(True)
        page.due_date.setText("not-a-date")
        add_page_line(page)
        page.save()
        assert not page.busy
        assert "valid date" in page.status.text()
        assert store.all_purchases() == []
        page.browse_receipt()
        wait_for(app, page)
        assert "No document folder has been set up" in page.status.text()
        assert not any(path.name == "300 FINANCE" for path in tmp_path.iterdir())
    finally:
        page.close()


def test_receipt_upload_and_viewing_copy_need_no_shared_folder(app, workspace, tmp_path, monkeypatch):
    client = workspace
    store, _, _ = prepare_references(client)
    root = setup_document_root(tmp_path / "server-documents")
    monkeypatch.setattr("erp_api.client.locate_document_root", lambda *_: pytest.fail("Desktop folder lookup"))
    source = tmp_path / "outside-receipt.pdf"
    source.write_bytes(b"receipt test data")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(source), ""))
    page = ExpenseTrackerPage(client)
    opened = []
    monkeypatch.setattr(
        "PySide6.QtGui.QDesktopServices.openUrl",
        lambda url: opened.append(url.toLocalFile()) or True,
    )
    try:
        wait_for(app, page)
        page.supplier.setCurrentText("Qt Test Supplier")
        page.reference.setText("RECEIPT-1")
        page.browse_receipt()
        wait_for(app, page)
        assert page.receipt_path.text() == str(source)
        add_page_line(page)
        page.save()
        wait_for(app, page)

        saved = next(row for row in store.all_purchases() if row.reference == "RECEIPT-1")
        assert saved.receipt.startswith(f"300 FINANCE/RECEIPTS/{saved.expense_date[:4]}/")
        copied = root / saved.receipt
        assert copied.read_bytes() == source.read_bytes()

        assert page.receipt_path.text() == saved.receipt
        page.open_receipt()
        wait_for(app, page)
        assert len(opened) == 1
        assert Path(opened[0]).is_relative_to(tmp_path / "opened-files")
        assert Path(opened[0]).read_bytes() == source.read_bytes()
        copied.unlink()
        page.open_receipt()
        wait_for(app, page)
        assert "Nothing named" in page.status.text() and len(opened) == 1

        for invalid in ("../outside-receipt.pdf", "C:outside-receipt.pdf", "900 INBOX/shortcut.lnk"):
            page.receipt_path.setText(invalid)
            page.open_receipt()
            wait_for(app, page)
            assert len(opened) == 1 and "Nothing named" not in page.status.text()

        outside_link = str(source.resolve())
        page.receipt_path.setText(outside_link)
        page.open_receipt()
        assert not page.busy
        assert "cannot be opened safely" in page.status.text()
        assert len(opened) == 1
    finally:
        page.close()


def test_expense_stale_edit_guard_keeps_concurrent_api_update(app, workspace):
    client = workspace
    store, supplier_id, category_id = prepare_references(client)
    purchase = Purchase(
        supplier_id=supplier_id, reference="STALE-1",
        lines=[ExpenseLine(category_id=category_id, description="Earlier", price=Decimal("3.00"))],
    )
    store.save(purchase)
    page = ExpenseTrackerPage(client)
    try:
        wait_for(app, page)
        page.register.selectRow(0)
        page.open_selected()
        wait_for(app, page)
        assert page.purchase.entity_id == purchase.entity_id
        page.notes.setText("My local edit")
        external = deepcopy(store.load(purchase.entity_id))
        external.notes = "Saved by another client"
        store.save(external)
        page.save()
        wait_for(app, page)
        assert "changed on another computer" in page.status.text()
        assert store.load(purchase.entity_id).notes == "Saved by another client"
    finally:
        page.close()


def test_recovered_expense_draft_keeps_original_for_stale_edit_guard(app, workspace):
    store, supplier_id, category_id = prepare_references(workspace)
    purchase = Purchase(
        supplier_id=supplier_id, reference="DRAFT-STALE",
        lines=[ExpenseLine(category_id=category_id, description="Earlier", price=Decimal("3.00"))],
    )
    store.save(purchase)
    page = ExpenseTrackerPage(workspace)
    try:
        wait_for(app, page)
        page.register.selectRow(0)
        page.open_selected()
        wait_for(app, page)
        page.notes.setText("My local edit")
        draft = json.loads(json.dumps(page.session_draft()))
        external = deepcopy(store.load(purchase.entity_id))
        external.notes = "Saved by another client"
        store.save(external)
        page.session_restore(draft)
        page.save()
        wait_for(app, page)
        assert "changed on another computer" in page.status.text()
        assert store.load(purchase.entity_id).notes == "Saved by another client"
        assert page.notes.text() == "My local edit"
    finally:
        page.close()
