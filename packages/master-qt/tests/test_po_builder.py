import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QGroupBox

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_front_end.access import FULL_ACCESS
from master_qt.connection import WorkspaceSession
from master_qt.po_builder import PurchaseOrderBuilderPage
from master_qt.shell import MasterQtShell
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import create_database_file


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("PO request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_po_builder_reads_latest_saved_order_through_api(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    order = PurchaseOrder(po_number="PO-900", customer="PO Customer", date_received="2027-01-03")
    order.add_line_item("PART-900", "B", 12, "2027-02-10", unit_price=3.5)
    PurchaseOrderStore.save(order)
    internal = PurchaseOrder(po_number="INT-900", customer="Internal", date_received="2027-01-04")
    PurchaseOrderStore.save(internal)

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test API"))
        window.show()
        try:
            assert window.open_module("po_builder")
            page = window.stack.currentWidget()
            assert isinstance(page, PurchaseOrderBuilderPage)
            wait_for(app, lambda: not page.busy and page.purchase_order is not None)
            assert {group.title() for group in page.findChildren(QGroupBox)} == {
                "Customer / PO Info", "Add PO Line", "PO Lines",
            }
            assert page.purchase_order.entity_id == order.entity_id
            assert page.po_number.text() == "PO-900"
            assert page.customer.text() == "PO Customer"
            assert page.date_received.text() == "2027-01-03"
            assert page.order_type.text() == "Standard"
            assert page.lines.rowCount() == 1
            assert [page.lines.item(0, column).text() for column in range(5)] == [
                "PART-900", "B", "12", "3.50", "2027-02-10",
            ]
            assert not page.po_number.isReadOnly()
            assert not page.blanket.isVisible()
            assert page.actions["Open..."].isEnabled()
            page.part_number.setText("PART-901")
            page.quantity.setText("4")
            page.unit_price.setText("2.50")
            page.due_date.setText("2027-03-01")
            page.actions["Save"].click()
            assert not page.busy and "Add to PO" in page.notice.text()
            assert page.part_number.text() == "PART-901"
            page.actions["Add to PO"].click()
            page.actions["Save"].click()
            wait_for(app, lambda: not page.busy)
            saved = client.purchase_order(order.entity_id)
            assert saved.line_items[0] == order.line_items[0]
            assert saved.line_items[1].unit_price == 2.5
            assert not page.dirty

            window.open_module("part_builder")
            window.go_back()
            assert window.stack.currentWidget() is page
        finally:
            window.close()


def test_po_builder_layout_fits_minimum_shell_width(app, tmp_path):
    from PySide6.QtCore import QSettings

    window = MasterQtShell(settings=QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat))
    window.resize(1000, 600)
    window.show()
    try:
        assert window.open_module("po_builder")
        app.processEvents()
        page = window.stack.currentWidget()
        assert isinstance(page, PurchaseOrderBuilderPage)
        assert page.widget().width() <= page.viewport().width()
        assert page.horizontalScrollBar().maximum() == 0
    finally:
        window.close()


def test_release_parent_blanket_is_shown(app):
    page = PurchaseOrderBuilderPage()
    order = PurchaseOrder(
        po_number="PO-901", customer="Customer", order_type="Release", release_number=2,
        blanket_order_id="blanket-id", blanket_po_number="BL-901",
    )
    page.show_purchase_order(order)
    try:
        assert not page.blanket_label.isHidden()
        assert not page.blanket.isHidden()
        assert page.blanket.text() == "BL-901"
        assert page.file_label.text().startswith("BL-901-R02")
    finally:
        page.close()
