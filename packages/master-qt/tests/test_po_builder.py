import json
import os
import threading
import time
from copy import deepcopy

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QAbstractAnimation, QItemSelectionModel, QMimeData, QPoint, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QGroupBox, QInputDialog, QLabel, QMessageBox

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.app import create_app
from erp_api.client import ApiClient, FileEntry, RemotePurchaseOrderStore
from erp_api.local import LocalApiServer
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from erp_api.access import FULL_ACCESS
from master_qt import document_panel
from master_qt.app_settings import SETTINGS_FILE_ENV
from master_qt.connection import WorkspaceSession
from master_qt.document_panel import DocumentList, DocumentPanel, DocumentSource
from master_qt.invoice_builder import InvoiceBuilderPage
from master_qt.order_lines import description_key, line_descriptions
from master_qt.po_builder import (
    PurchaseOrderBuilderPage, check_save_requirements, file_supporting_files, lookup_entry_unit_price,
)
from master_qt.shell import MasterQtShell
from master_qt.widgets import RecordPicker
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import DueDateChange, OrderAction, PurchaseOrderStore, QuantityChange
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import create_database_file
from qms_common.record_folders import PURCHASE_ORDER

from erp_api_testkit import serving, shop_and_office


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline and not condition():
            pytest.fail("PO request did not finish")
        time.sleep(0.01)
    app.processEvents()


def stored_bytes(tmp_path, entry: FileEntry) -> bytes:
    """A listed file's stored content, read from the test's document folder."""
    return (tmp_path / "Documents").joinpath(*entry.path.split("/")).read_bytes()


def test_po_entry_choices_preserve_customer_and_select_parent(app, monkeypatch):
    page = PurchaseOrderBuilderPage()
    page.set_customer_choices([{"id": "customer-1", "name": "PO Customer"}])
    page.customer.setCurrentText("Unregistered Customer")
    assert page.customer.currentText() == "Unregistered Customer"
    assert page.customer.findData("customer-1") >= 0

    page.show_purchase_order(PurchaseOrder(order_type="Release"), new=True)
    page.set_blanket_choices([{
        "id": "blanket-1", "order_type": "Blanket", "display_number": "BL-100", "customer": "PO Customer",
    }])
    page.blanket.setCurrentIndex(page.blanket.findData("blanket-1"))
    page.blanket_changed(page.blanket.currentText())
    assert page.selected_blanket_id() == "blanket-1"
    assert page.customer.currentText() == "PO Customer"

    page.set_po_search_choices([{
        "id": "po-1", "display_number": "PO-100", "customer": "PO Customer", "date_received": "2027-01-03",
    }])
    selected = []
    monkeypatch.setattr(page, "load_purchase_order", selected.append)
    page.select_po_search_result(page.po_search.findData("po-1"))
    assert selected == ["po-1"]
    page.dirty = False
    page.close()


def test_order_type_change_updates_release_controls_and_marks_dirty(app):
    page = PurchaseOrderBuilderPage()
    page.client = object()

    page.order_type_changed("Release")

    assert not page.blanket_label.isHidden()
    assert not page.blanket.isHidden()
    assert page.blanket.isEnabled()
    assert page.dirty
    page.close()


def test_price_preview_prefers_matching_blanket_line_quantity():
    blanket = PurchaseOrder(order_type="Blanket", customer="PO Customer")
    blanket.add_line_item("PART-100", "A", 10, "2027-02-01")

    class Client:
        def purchase_order(self, _entity_id):
            return blanket

        def quote_line_price(self, customer, part, revision, quantity):
            assert (customer, part, revision, quantity) == ("PO Customer", "PART-100", "A", 10)
            return {"price_each": "4.25"}

    assert lookup_entry_unit_price(
        Client(), "blanket-1", "PO Customer", "PART-100", "A", 3,
    ) == 4.25


def test_add_line_rejects_manual_part_without_saved_build(app):
    page = PurchaseOrderBuilderPage()
    page.show_purchase_order(PurchaseOrder(), new=True)
    page.customer.setCurrentText("PO Customer")
    page.part_number.setText("PART-101")
    page.quantity.setText("1")
    page.due_date.setText("2027-02-01")
    page.add_line()
    assert not page.purchase_order.line_items
    assert "saved part build" in page.notice.text()
    page.clear_entry()
    page.close()


def test_line_descriptions_come_from_linked_or_matching_part_builds(app):
    order = PurchaseOrder(customer="PO Customer")
    order.add_line_item("LINKED", "A", 1, "2027-01-01", "build-1")
    order.add_line_item("old-part", "b", 1, "2027-01-01")
    order.add_line_item("ELSEWHERE", "A", 1, "2027-01-01")

    class Client:
        def part_build_summaries(self, *, include_obsolete):
            assert include_obsolete
            return [
                {"id": "build-1", "customer": "PO Customer", "part_number": "LINKED", "revision": "A",
                 "description": "Linked bracket"},
                {"id": "build-2", "customer": " po customer", "part_number": "OLD-PART", "revision": "B",
                 "description": "Old plate"},
                {"id": "build-3", "customer": "Other", "part_number": "ELSEWHERE", "revision": "A",
                 "description": "Another customer's part"},
            ]

    page = PurchaseOrderBuilderPage()
    page.show_purchase_order(order, descriptions=line_descriptions(Client(), order))
    assert [page.lines.item(row, 5).text() for row in range(3)] == ["Linked bracket", "Old plate", ""]
    page.show_purchase_order(PurchaseOrder(), new=True)
    assert not page.line_descriptions
    page.close()


def test_po_line_columns_remember_widths_and_order(app):
    page = PurchaseOrderBuilderPage()
    header = page.lines.horizontalHeader()
    header.resizeSection(1, 133)
    header.moveSection(1, 0)
    page.close()

    again = PurchaseOrderBuilderPage()
    header = again.lines.horizontalHeader()
    assert header.logicalIndex(0) == 1 and header.sectionSize(1) == 133
    again.line_columns.reset()
    assert header.logicalIndex(0) == 0 and header.sectionSize(1) == 80
    header.moveSection(3, 0)
    again.close()

    settings = QSettings(os.environ[SETTINGS_FILE_ENV], QSettings.Format.IniFormat)
    settings.setValue("columns/po_builder/lines/labels", '["Part #", "Revision", "Qty"]')
    settings.sync()
    changed = PurchaseOrderBuilderPage()
    assert changed.lines.horizontalHeader().logicalIndex(0) == 0
    changed.close()


def test_line_layout_follows_changes_from_all_three_tables_and_resets_together(app):
    po = PurchaseOrderBuilderPage()
    invoice = InvoiceBuilderPage()
    order = po.lines.horizontalHeader()
    source = invoice.po_lines.horizontalHeader()
    billed = invoice.lines.horizontalHeader()
    order.moveSection(5, 1)
    order.resizeSection(5, 215)
    assert source.logicalIndex(1) == 7 and source.sectionSize(7) == 215
    assert billed.logicalIndex(1) == 6 and billed.sectionSize(6) == 215

    source.resizeSection(6, 136)
    source.moveSection(source.visualIndex(4), 0)
    billed.moveSection(billed.visualIndex(4), 0)
    billed.resizeSection(4, 152)
    assert order.sectionSize(4) == 136
    assert order.logicalIndex(0) == 3 and order.sectionSize(3) == 152
    assert source.logicalIndex(0) == 4 and source.logicalIndex(1) == 5 and source.sectionSize(5) == 152
    reopened = InvoiceBuilderPage()
    assert reopened.po_lines.horizontalHeader().logicalIndex(0) == 4
    assert reopened.lines.horizontalHeader().sectionSize(4) == 152
    reopened.line_columns.reset()
    for header in (order, source, billed):
        assert [header.logicalIndex(i) for i in range(header.count())] == list(range(header.count()))
    assert order.sectionSize(3) == source.sectionSize(5) == billed.sectionSize(4) == 100
    reopened.close()
    invoice.close()
    po.close()


def test_invoice_opened_first_inherits_existing_po_only_header(app):
    from master_qt.widgets import table
    from PySide6.QtWidgets import QHeaderView

    labels = ["Part #", "Revision", "Qty", "Unit Price", "Due Date", "Description"]
    old = table(labels)
    header = old.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    header.setSectionsMovable(True)
    header.setStretchLastSection(True)
    header.moveSection(5, 1)
    header.resizeSection(5, 234)
    settings = QSettings(os.environ[SETTINGS_FILE_ENV], QSettings.Format.IniFormat)
    settings.setValue("columns/po_builder/lines/labels", json.dumps(labels))
    settings.setValue("columns/po_builder/lines/state", header.saveState())
    old.close()

    invoice = InvoiceBuilderPage()
    assert invoice.po_lines.horizontalHeader().logicalIndex(1) == 7
    assert invoice.lines.horizontalHeader().sectionSize(6) == 234
    invoice.po_lines.horizontalHeader().resizeSection(2, 108)
    po = PurchaseOrderBuilderPage()
    assert po.lines.horizontalHeader().logicalIndex(1) == 5
    assert po.lines.horizontalHeader().sectionSize(2) == 108
    po.close()
    invoice.close()


def drop(widget, files):
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(path)) for path in files])
    center = QPointF(widget.rect().center())
    copy, left, none = Qt.DropAction.CopyAction, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    for event in (QDragEnterEvent(center, copy, data, left, none), QDropEvent(center, copy, data, left, none)):
        QApplication.sendEvent(widget, event)
        assert event.isAccepted()


def test_po_draft_keeps_unfinished_line_documents_and_original(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "draft-po.sqlite3"))
    order = PurchaseOrder(po_number="PO-DRAFT", customer="Customer")
    order.add_line_item("P1", "A", 2, "2027-02-01")
    PurchaseOrderStore.save(order)
    with LocalApiServer() as server:
        page = PurchaseOrderBuilderPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy)
            page.show_purchase_order(deepcopy(order), descriptions={description_key(order.line_items[0]): "Plate"})
            wait_for(app, lambda: not page.documents.busy)
            page.part_number.setText("P2")
            page.revision.setText("B")
            page.quantity.setText("unfinished")
            page.unit_price.setText("12.")
            page.part_id = "build-id"
            page.part_customer = "Customer"
            page.part_description = "Bracket"
            source = tmp_path / "pending.pdf"
            source.write_bytes(b"%PDF")
            page.documents.pending = [source]
            draft = json.loads(json.dumps(page.session_draft()))
            page.session_restore(draft)
            assert page.quantity.text() == "unfinished"
            assert page.unit_price.text() == "12."
            assert page.part_id == "build-id"
            assert page.part_description == "Bracket"
            assert page.lines.item(0, 5).text() == "Plate"
            assert page.documents.pending == [source]
            assert page.baseline == order
            assert page.has_unsaved_changes()
        finally:
            wait_for(app, lambda: not page.busy and not page.documents.busy)
            page.close()


@pytest.mark.parametrize("late_edit", [False, True])
def test_recovered_po_draft_rejects_concurrent_change(app, tmp_path, monkeypatch, late_edit):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "stale-draft-po.sqlite3"))
    CustomerStore.save(Customer(name="Customer", customer_code="CU"))
    order = PurchaseOrder(po_number="PO-DRAFT", customer="Customer")
    order.add_line_item("P1", "A", 2, "2027-02-01", unit_price=12.25)
    PurchaseOrderStore.save(order)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        other = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client)
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy)
            page.show_purchase_order(deepcopy(order))
            wait_for(app, lambda: not page.documents.busy)
            page.po_number.setText("Unfinished edit")
            draft = json.loads(json.dumps(page.session_draft()))
            changed = other.purchase_order(order.entity_id)
            changed.line_items[0].due_date = "2027-04-15"
            if late_edit:
                save = client.save_purchase_order

                def save_after_other(*args, **kwargs):
                    other.save_purchase_order(changed)
                    return save(*args, **kwargs)

                monkeypatch.setattr(client, "save_purchase_order", save_after_other)
            else:
                other.save_purchase_order(changed)
            page.session_restore(draft)
            wait_for(app, lambda: not page.documents.busy)
            page.save()
            wait_for(app, lambda: not page.busy)
            assert "changed" in page.notice.text().lower()
            assert client.purchase_order(order.entity_id) == changed
            assert page.po_number.text() == "Unfinished edit" and page.has_unsaved_changes()
        finally:
            wait_for(app, lambda: not page.busy and not page.documents.busy)
            page.close()


def test_po_builder_reads_latest_saved_order_through_api(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))
    part = PartBuild(customer="PO Customer", part_number="PART-901", revision="A", description="Mounting bracket")
    PartBuildStore.save(part)
    PartBuildStore.save(PartBuild(customer="PO Customer", part_number="PART-901", revision="B", status="Obsolete"))
    PartBuildStore.save(PartBuild(customer="Other", part_number="PART-902", revision="A"))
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
            assert {group.title() for group in page.findChildren(QGroupBox) if group.title()} == {
                "Customer / PO Info", "Add PO Line", "PO Lines",
            }
            assert page.purchase_order.entity_id == order.entity_id
            assert page.po_number.text() == "PO-900"
            assert page.customer.currentText() == "PO Customer"
            assert page.date_received.text() == "2027-01-03"
            assert page.order_type.currentText() == "Standard"
            assert page.lines.rowCount() == 1
            assert [page.lines.item(0, column).text() for column in range(6)] == [
                "PART-900", "B", "12", "3.50", "2027-02-10", "",
            ]
            assert not page.po_number.isReadOnly()
            assert not page.blanket.isVisible()
            assert page.actions["Open..."].isEnabled()

            def pick_part(picker):
                assert picker.customer_filter.currentData() == "po customer"
                assert picker.proxy.rowCount() == 1
                picker.customer_filter.setCurrentIndex(0)
                assert picker.proxy.rowCount() == 2
                picker.search.setText("part-910")
                assert "suggestions" in picker.match_hint.text()
                picker.search.setText("po customer")
                assert picker.proxy.rowCount() == 1
                picker.search.setText("part-901")
                assert picker.proxy.rowCount() == 1
                picker.table.selectRow(0)
                picker.open_button.click()
                return picker.result()

            monkeypatch.setattr(RecordPicker, "exec", pick_part)
            page.actions["Load Part Build..."].click()
            wait_for(app, lambda: not page.busy)
            assert page.part_id == part.entity_id and page.revision.text() == "A"
            page.quantity.setText("4")
            page.due_date.setText("2027-03-01")
            page.unit_price.setText("8.50")
            page.part_number.setFocus()
            page.part_number.selectAll()
            QTest.keyClicks(page.part_number, "part-90")
            assert not page.part_id and not page.revision.text() and not page.unit_price.text()
            popup = page.part_completer.popup()
            wait_for(app, popup.isVisible)
            assert popup.model().rowCount() == 1
            QTest.keyClick(popup, Qt.Key.Key_Down)
            QTest.keyClick(popup, Qt.Key.Key_Return)
            wait_for(app, lambda: not page.busy)
            assert page.part_id == part.entity_id and page.revision.text() == "A"
            assert page.quantity.text() == "4" and page.due_date.text() == "2027-03-01"
            page.unit_price.setText("2.50")
            page.actions["Save"].click()
            assert not page.busy and "Add to PO" in page.notice.text()
            assert page.part_number.text() == "PART-901"
            page.actions["Add to PO"].click()
            wait_for(app, lambda: not page.busy)
            assert page.lines.item(1, 5).text() == "Mounting bracket"
            page.actions["Save"].click()
            wait_for(app, lambda: not page.busy)
            saved = client.purchase_order(order.entity_id)
            assert saved.line_items[0] == order.line_items[0]
            assert saved.line_items[1].part_build_id == part.entity_id
            assert saved.line_items[1].unit_price == 2.5
            assert not page.dirty
            assert page.lines.item(1, 5).text() == "Mounting bracket"
            page.load_purchase_order(order.entity_id)
            wait_for(app, lambda: not page.busy)
            assert page.lines.item(1, 5).text() == "Mounting bracket"

            window.open_module("part_builder")
            window.go_back()
            assert window.stack.currentWidget() is page
        finally:
            window.close()


def test_part_selection_is_not_lost_while_previous_price_is_loading(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    first = PartBuild(customer="Example", part_number="OLD", revision="A")
    second = PartBuild(customer="Example", part_number="NEW", revision="B")
    PartBuildStore.save(first)
    PartBuildStore.save(second)
    reading, release = threading.Event(), threading.Event()

    def lookup(_customer, part, _revision, _quantity):
        if part == "OLD":
            reading.set()
            assert release.wait(10)
            return {"price_each": 100}
        return {"price_each": 25}

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        monkeypatch.setattr(client, "quote_line_price", lookup)
        page = PurchaseOrderBuilderPage(client)
        page.show()
        try:
            wait_for(app, lambda: not page.busy)
            page.stage(first)
            page.quantity.setText("5")
            wait_for(app, reading.is_set)
            page.part_number.setFocus()
            page.part_number.selectAll()
            QTest.keyClicks(page.part_number, "new")
            popup = page.part_completer.popup()
            wait_for(app, popup.isVisible)
            QTest.keyClick(popup, Qt.Key.Key_Down)
            QTest.keyClick(popup, Qt.Key.Key_Return)
            release.set()
            wait_for(app, lambda: not page.busy)
            assert page.part_id == second.entity_id and page.revision.text() == "B"
            wait_for(app, lambda: "$25.00" in page.unit_price_preview.text())
        finally:
            release.set()
            page.close()


def test_part_for_another_customer_switches_only_an_empty_non_release_po(app, monkeypatch):
    questions, notices = [], []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: questions.append(args[2]) or QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))
    part = PartBuild(customer="Other", part_number="SWITCH", revision="A")
    with_lines = PurchaseOrder(customer="Example", po_number="PO-2")
    with_lines.add_line_item("KEEP", "A", 1, "2027-01-01")
    page = PurchaseOrderBuilderPage()
    try:
        page.show_purchase_order(PurchaseOrder(customer="Example", po_number="PO-1"), new=True)
        page.stage(part)
        assert questions == ["SWITCH Rev A belongs to Other, but this PO is for Example.\n\nSwitch this PO to Other?"]
        assert page.customer.currentText() == "Other" and page.part_id == part.entity_id
        for order, reason in (
            (with_lines, "It already has lines for Example."),
            (PurchaseOrder(customer="Example", po_number="PO-3-R01", order_type="Release"),
             "A release's customer comes from its blanket PO."),
        ):
            page.show_purchase_order(order, new=True)
            page.stage(part)
            assert reason in notices[-1] and page.notice.text() == "Choose a part for this customer."
            assert page.customer.currentText() == "Example" and not page.part_id
        assert len(questions) == 1
    finally:
        page.close()


def test_release_save_prompts_to_remove_typed_suffix(app, monkeypatch):
    page = PurchaseOrderBuilderPage()
    draft = PurchaseOrder(po_number="PO-910-R04", order_type="Release")
    page.show_purchase_order(draft, new=True)
    answers = iter([
        QMessageBox.StandardButton.Yes,
        QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.Cancel,
    ])
    prompts = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: prompts.append(args) or next(answers),
    )
    try:
        assert page.confirm_release_suffix(draft, None)
        assert draft.po_number == "PO-910"
        assert page.po_number.text() == "PO-910"

        draft.po_number = "PO-911-R02"
        page.po_number.setText(draft.po_number)
        assert page.confirm_release_suffix(draft, None)
        assert draft.po_number == "PO-911-R02"

        draft.po_number = "PO-912-R01"
        page.po_number.setText(draft.po_number)
        assert not page.confirm_release_suffix(draft, None)
        assert len(prompts) == 3
        assert page.confirm_release_suffix(draft, deepcopy(draft))
        assert len(prompts) == 3
    finally:
        page.close()


def test_save_warns_before_accepting_unregistered_customer(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    prompts = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: prompts.append(args) or next(answers),
    )
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client)
        page.show()
        wait_for(app, lambda: not page.busy)
        page.show_purchase_order(PurchaseOrder(), new=True)
        page.po_number.setText("PO-911")
        page.customer.setCurrentText("Unregistered Customer")
        try:
            page.actions["Save"].click()
            wait_for(app, lambda: page.notice.text() == "Save cancelled.")
            assert client.purchase_order_summaries() == []
            assert "not marked as a Customer" in prompts[0][2]

            page.actions["Save"].click()
            wait_for(app, lambda: page.baseline is not None and not page.busy)
            assert page.baseline.customer == "Unregistered Customer"
            assert len(client.purchase_order_summaries()) == 1
        finally:
            page.close()


def test_save_confirms_obsolete_part_build_before_saving(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))
    component = PartBuild(customer="PO Customer", part_number="PART-912-C", revision="A")
    PartBuildStore.save(component)
    step = OperationLine(op_type="Sub Component")
    build = PartBuild(
        customer="PO Customer", part_number="PART-912", revision="A", operation_lines=[step],
        expense_lines=[ExpenseLine(
            name="Component", linked_operation_id=step.entity_id, component_build_id=component.entity_id,
        )],
    )
    PartBuildStore.save(build)
    PartBuildStore.set_status(component.entity_id, "Obsolete", "Replaced by revision B")
    order = PurchaseOrder(po_number="PO-912", customer="PO Customer", date_received="2027-01-05")
    order.add_line_item("PART-912", "A", 2, "2027-02-10", part_build_id=build.entity_id)
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    prompts = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: prompts.append(args) or next(answers),
    )
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client)
        page.show()
        wait_for(app, lambda: not page.busy)
        page.show_purchase_order(order, new=True)
        try:
            page.actions["Save"].click()
            wait_for(app, lambda: page.notice.text().startswith("Save cancelled;"))
            assert client.purchase_order_summaries() == []
            assert prompts[0][1] == "Obsolete Part"
            assert "PART-912-C" in prompts[0][2]
            assert "Replaced by revision B" in prompts[0][2]

            page.actions["Save"].click()
            wait_for(app, lambda: page.baseline is not None and not page.busy)
            assert len(client.purchase_order_summaries()) == 1
        finally:
            page.close()


def test_save_check_rejects_direct_due_date_drift(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))
    order = PurchaseOrder(po_number="PO-913", customer="PO Customer", date_received="2027-01-05")
    order.add_line_item("PART-913", "A", 2, "2027-02-10")
    PurchaseOrderStore.save(order)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        baseline = client.purchase_order(order.entity_id)
        draft = deepcopy(baseline)
        draft.line_items[0].due_date = "2027-02-11"
        with pytest.raises(ValueError, match="use Change Due Date"):
            check_save_requirements(client, draft, baseline)


def test_save_check_skips_unchanged_lines_that_later_turn_obsolete(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))
    build = PartBuild(customer="PO Customer", part_number="PART-913A", revision="A")
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="PO-913A", customer="PO Customer", date_received="2027-01-05")
    order.add_line_item("PART-913A", "A", 2, "2027-02-10", part_build_id=build.entity_id)
    PurchaseOrderStore.save(order)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        baseline = client.purchase_order(order.entity_id)
        PartBuildStore.set_status(build.entity_id, "Obsolete", "Superseded")
        draft = deepcopy(baseline)
        draft.po_number = "PO-913A-UPDATED"
        registered, obsolete = check_save_requirements(client, draft, baseline)
        assert registered
        assert obsolete == []


def test_save_offers_to_move_existing_po_folder_after_rename(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    root = document_store.setup_document_root(tmp_path / "Documents")
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))
    order = PurchaseOrder(po_number="PO-914", customer="PO Customer", date_received="2027-01-05")
    PurchaseOrderStore.save(order)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        old_folder = root / client.record_folder(PURCHASE_ORDER, order.entity_id, create=True)
        page = PurchaseOrderBuilderPage(client)
        page.show()
        reading, release = threading.Event(), threading.Event()
        try:
            wait_for(app, lambda: not page.busy and page.baseline is not None and not page.documents.busy)
            listing = document_panel.list_record_files

            def slow_listing(listing_client, listing_source, key):
                # Saving refreshes the file list; hold that read open, as a slow drive would.
                if key:
                    reading.set()
                    release.wait(10)
                return listing(listing_client, listing_source, key)

            monkeypatch.setattr(document_panel, "list_record_files", slow_listing)
            page.po_number.setText("PO-914-renamed")
            page.actions["Save"].click()
            wait_for(app, lambda: not page.busy and reading.is_set())
            # Windows refuses to rename a folder that is being read, so the move waits its turn.
            assert page.documents.busy and old_folder.exists()
            release.set()
            wait_for(app, lambda: not page.documents.busy and not old_folder.exists())
            new_folder = root / client.record_folder(PURCHASE_ORDER, order.entity_id)
            assert new_folder.is_dir() and new_folder.name == "PO PO-914-renamed"
            assert "moved its document folder" in page.notice.text()
        finally:
            release.set()
            page.close()


def test_delete_po_requires_reason_and_exact_confirmation(app, tmp_path, monkeypatch):
    from po_builder import deletion

    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    snapshot = tmp_path / "recovery.sqlite3"
    monkeypatch.setattr(deletion, "create_recovery_snapshot", lambda _target: snapshot)
    order = PurchaseOrder(po_number="PO-899", customer="PO Customer", date_received="2027-01-03")
    order.add_line_item("PART-899", "A", 2, "2027-02-10", unit_price=3.5)
    PurchaseOrderStore.save(order)
    prompts = []
    answers = iter([("Duplicate entry", True), ("delete", True), ("Duplicate entry", True), ("DELETE", True)])
    errors, notices = [], []
    monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: prompts.append(args) or next(answers))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client, "employee-1", "Employee One")
        menu = page.ribbon_menu()
        delete = menu.actions()[0]
        page.show()
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy and page.baseline is not None)
            assert delete.isEnabled()
            page.po_number.setText("Unsaved typo")
            assert page.dirty
            changed = QSignalSpy(page.changed)

            delete.trigger()
            wait_for(app, lambda: bool(errors))
            assert "Type DELETE to confirm." in errors[0]
            assert client.purchase_order(order.entity_id) == order
            assert delete.isEnabled()
            assert "Unsaved changes on this screen will be discarded." in prompts[0][2]

            delete.trigger()
            wait_for(app, lambda: page.is_new and not page.busy)
            assert client.purchase_order(order.entity_id) is None
            assert not delete.isEnabled()
            assert changed.count() == 1
            assert f"Recovery snapshot:\n{snapshot}" in notices[-1]
        finally:
            page.close()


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
        assert page.blanket.currentText().startswith("BL-901")
        assert page.file_label.text().startswith("BL-901-R02")
    finally:
        page.close()


def test_customer_documents_are_held_until_the_first_save_then_filed(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))
    source = tmp_path / "customer po.pdf"
    source.write_bytes(b"%PDF-1.4")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client)
        page.show()
        try:
            wait_for(app, lambda: not page.busy and page.purchase_order is not None)
            documents = page.documents
            warned = []
            monkeypatch.setattr(QMessageBox, "warning", lambda *args: warned.append(args[2]))
            drop(page.widget(), [source, tmp_path])
            assert warned and "not a folder" in warned[0]
            assert [path.name for path in documents.pending] == ["customer po.pdf"]
            assert documents.list.item(0, 1).text() == "Filed on Save" and page.dirty
            page.po_number.setText("PO-902")
            page.customer.setCurrentText("PO Customer")
            page.date_received.setText("2027-01-05")
            page.actions["Save"].click()
            wait_for(app, lambda: "Saved PO" in page.notice.text() and not documents.busy)
            assert documents.key == page.purchase_order.entity_id and documents.pending == []
            assert [entry.name for entry in documents.entries] == ["customer po.pdf"]
            assert stored_bytes(tmp_path, documents.entries[0]) == b"%PDF-1.4" and source.exists()
            documents.list.selectRow(0)
            monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
            documents.remove_selected()
            wait_for(app, lambda: not documents.busy and documents.list.rowCount() == 0)
            assert source.exists()
        finally:
            page.close()


def test_cancelling_stored_document_removal_keeps_selected_pending_files(app, tmp_path, monkeypatch):
    pending = tmp_path / "pending.pdf"
    pending.write_bytes(b"%PDF-1.4")
    source = DocumentSource(
        title="Documents",
        noun="document",
        add_label="Add",
        save_first="Save first",
        record_type="purchase_order",
        unsaved="Not saved.",
        empty="Nothing on file.",
        remove_question="Remove these files?",
        pending=True,
        pending_message="{count} pending.",
    )
    deleted = []
    monkeypatch.setattr(document_panel, "delete_documents", lambda _client, selected: deleted.extend(selected) or [])
    panel = DocumentPanel(None, source)
    panel.client = object()
    panel.key = "record"
    stored = FileEntry("Orders/PO/stored.pdf", "stored.pdf", "file", 8, "2027-01-05T12:00:00+00:00")
    panel.listing = DocumentList([stored], "", folder="Orders/PO")
    panel.pending = [pending]
    panel.render()
    selection = panel.list.selectionModel()
    selection.select(
        panel.list.model().index(0, 0),
        QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
    )
    selection.select(
        panel.list.model().index(1, 0),
        QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
    )
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.No)

    panel.remove_selected()

    assert panel.pending == [pending]
    assert deleted == []
    assert panel.list.rowCount() == 2
    panel.close()


def test_customer_documents_slide_open_and_reverse_part_way(app):
    page = PurchaseOrderBuilderPage()
    page.resize(1000, 700)
    page.show()
    try:
        documents = page.documents
        drawer, toggle, animation = documents.drawer, documents.toggle, documents.drawer.animation
        add_line = next(box for box in page.findChildren(QGroupBox) if box.title() == "Add PO Line")
        app.processEvents()
        header, below = toggle.mapTo(page, QPoint()), add_line.y()
        assert not drawer.isVisible()
        toggle.click()
        assert documents.expanded and animation.state() == QAbstractAnimation.State.Running
        animation.setCurrentTime(animation.duration() // 2)
        halfway = drawer.height()
        assert drawer.isVisible() and 0 < halfway < drawer.gap + documents.list.height()
        # The page follows in the same frame and the header row never moves.
        assert add_line.y() == below + halfway and toggle.mapTo(page, QPoint()) == header
        toggle.click()
        assert not documents.expanded and drawer.height() == halfway
        animation.setCurrentTime(animation.duration() // 4)
        quarter = drawer.height()
        assert 0 < quarter < halfway
        assert add_line.y() == below + quarter and toggle.mapTo(page, QPoint()) == header
        assert QSignalSpy(animation.finished).wait(1000)
        assert not drawer.isVisible() and add_line.y() == below
    finally:
        page.close()


def test_line_actions_menu_and_right_click_act_on_the_line(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    order = PurchaseOrder(po_number="PO-903", customer="PO Customer", date_received="2027-01-06")
    order.add_line_item("PART-903", "A", 2, "2027-02-10", unit_price=1.0)
    order.add_line_item("PART-904", "A", 3, "2027-02-11", unit_price=2.0)
    PurchaseOrderStore.save(order)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client)
        page.show()
        try:
            wait_for(app, lambda: not page.busy and page.lines.rowCount() == 2)
            assert [action.text() for action in page.line_menu.actions()] == [
                "Remove", "Edit Unit Price...", "Change Quantity...", "Change Due Date...", "Cancel / Review Line...",
            ]
            assert not page.actions["Cancel / Review Line..."].isEnabled()
            popped = []
            monkeypatch.setattr(page.line_menu, "popup", lambda position: popped.append(position))
            page.lines.selectRow(0)
            assert page.actions["Cancel / Review Line..."].isEnabled()
            rect = page.lines.visualRect(page.lines.model().index(1, 0))
            page.line_menu_at(rect.center())
            assert popped and [index.row() for index in page.lines.selectionModel().selectedRows()] == [1]
            monkeypatch.setattr(QInputDialog, "getText", lambda *_a, **_k: ("4.25", True))
            page.actions["Edit Unit Price..."].trigger()
            assert page.purchase_order.line_items[1].unit_price == 4.25 and page.dirty
            assert not page.actions["Cancel / Review Line..."].isEnabled()
            page.line_menu_at(QPoint(5, page.lines.viewport().height() - 2))
            assert len(popped) == 2 and len(page.lines.selectionModel().selectedRows()) == 1
        finally:
            page.close()


@pytest.fixture
def po_documents(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "purchase-orders.sqlite3"))
    document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))

    def unavailable(_client):
        raise document_store.DocumentRootUnavailable("This PC has no shared document folder.")

    monkeypatch.setattr(ApiClient, "document_root_setting", unavailable)


def test_cancel_review_line_holds_then_finalizes_with_supporting_file(app, po_documents, tmp_path, monkeypatch):
    order = PurchaseOrder(po_number="PO-905", customer="PO Customer", date_received="2027-01-08")
    line = order.add_line_item("PART-905", "A", 6, "2027-02-10", unit_price=2.0)
    PurchaseOrderStore.save(order)
    invoice = Invoice(
        invoice_number="INV-905", customer=order.customer, customer_po_number=order.po_number,
        purchase_order_id=order.entity_id,
    )
    invoice.add_line_item(line.entity_id, line.part_number, line.revision, 2, 2.0)
    InvoiceStore.save(invoice)
    supporting_file = tmp_path / "customer-cancellation.pdf"
    supporting_file.write_bytes(b"%PDF-1.4")
    answers = iter([
        ("Customer withdrew part", True), ("cancel", True),
        ("Customer withdrew part", True), ("CANCEL", True),
        ("Reviewed remaining work", True), ("CANCEL", True),
    ])
    prompts = []

    def enter_text(*args, **_kwargs):
        prompts.append(args[2])
        return next(answers)

    monkeypatch.setattr(QInputDialog, "getText", enter_text)
    questions = iter([
        QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No,
    ])
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: next(questions))
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *_args: ([str(supporting_file)], ""))
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    notices = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client, "employee-1", "Employee One")
        page.show()
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy and page.baseline is not None)
            page.lines.selectRow(0)
            action = page.actions["Cancel / Review Line..."]
            assert action.isEnabled()
            action.trigger()
            wait_for(app, lambda: bool(errors))
            assert "Type CANCEL to confirm." in errors[0]
            assert not page.po_store.action_history(order.entity_id)
            assert action.isEnabled()

            action.trigger()
            wait_for(app, lambda: not page.busy and bool(page.po_store.action_history(order.entity_id)))
            pending = page.po_store.action_history(order.entity_id)[0]
            assert pending.action == "cancellation_pending"
            assert pending.cancelled_quantity == 0
            assert pending.review_reasons == ["Existing billing or shipments"]
            assert pending.documents == ["customer-cancellation.pdf"]
            assert "Cancellation hold:" in notices[-1]
            assert action.isEnabled()

            action.trigger()
            wait_for(app, lambda: not page.busy and page.po_store.action_history(order.entity_id)[0].action == "cancelled")
            finalized = page.po_store.action_history(order.entity_id)[0]
            assert finalized.cancelled_quantity == 4
            assert finalized.reason == "Reviewed remaining work"
            assert finalized.documents == []
            assert "Finalize cancellation only after reviewing work, material and billing." in prompts[-2]
            assert notices[-1] == "Cancelled remaining quantity: 4."
            wait_for(app, lambda: not page.documents.busy and page.documents.list.rowCount() == 1)
            assert stored_bytes(tmp_path, page.documents.entries[0]) == supporting_file.read_bytes()
        finally:
            page.close()


def test_server_cancellation_retries_partial_upload_and_records_the_stored_name(
    app, po_documents, tmp_path, monkeypatch,
):
    order = PurchaseOrder(po_number="PO-CANCEL", customer="PO Customer", date_received="2027-01-08")
    order.add_line_item("BRACKET", "A", 6, "2027-02-10")
    PurchaseOrderStore.save(order)
    notice = tmp_path / "notice.pdf"
    notice.write_bytes(b"original")
    revised = tmp_path / "updated" / notice.name
    revised.parent.mkdir()
    revised.write_bytes(b"revised")
    selections = iter([[str(notice), str(revised), str(tmp_path / "missing.pdf")], [str(revised)]])
    answers = iter(["Customer withdrew order", "CANCEL"] * 2)
    errors = []
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *_: (next(selections), ""))
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: (next(answers), True))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *_: None)

    with serving(create_app(None)) as url:
        owner, shop, office = shop_and_office(url)
        with pytest.raises(ValueError, match="business role"):
            file_supporting_files(shop, order.entity_id, [notice], [], "Cancellation not recorded.")
        assert office.record_folder(PURCHASE_ORDER, order.entity_id) is None
        page = PurchaseOrderBuilderPage(office, "employee-1", "Employee One")
        page.show()
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy and page.baseline is not None)
            page.lines.selectRow(0)
            page.cancel_line()
            wait_for(app, lambda: not page.busy and not page.documents.busy)
            assert not page.po_store.action_history(order.entity_id)
            assert "Cancellation not recorded" in errors[0] and "missing.pdf" in errors[0]
            assert "Supporting files already filed remain" in errors[0]
            assert {item.name: stored_bytes(tmp_path, item) for item in page.documents.entries} == {
                "notice.pdf": b"original", "notice-02.pdf": b"revised",
            }

            page.cancel_line()
            wait_for(app, lambda: not page.busy and not page.documents.busy)
            entry, = page.po_store.action_history(order.entity_id)
            assert entry.action == "cancelled" and entry.documents == ["notice-02.pdf"]
            assert len(errors) == 1 and len(page.documents.entries) == 2
            uploads = [entry.target_id for entry in owner.auth_audit_history() if entry.action == "file.add"]
            assert sorted(uploads) == sorted(item.path for item in page.documents.entries)
        finally:
            page.close()


def test_due_date_dialog_shows_history_attaches_files_and_reports_skips(app, po_documents, tmp_path, monkeypatch):
    order = PurchaseOrder(po_number="PO-906", customer="PO Customer", date_received="2027-01-09")
    first = order.add_line_item("PART-906A", "A", 2, "2027-01-15")
    held = order.add_line_item("PART-906B", "B", 3, "2027-02-15")
    already_due = order.add_line_item("PART-906C", "C", 4, "2027-03-01")
    PurchaseOrderStore.save(order)
    PurchaseOrderStore.change_due_date(
        order.entity_id, first.entity_id,
        DueDateChange("2027-01-15", "2027-02-10", "employee-1", "Employee One", ["previous-note.pdf"]),
    )
    supporting_file = tmp_path / "reschedule-notice.pdf"
    supporting_file.write_bytes(b"%PDF-1.4")
    dialogs = []

    def accept_dialog(dialog):
        dialogs.append(dialog)
        assert dialog.save_button.isEnabled()
        assert "Employee One" in dialog.findChildren(QLabel)[1].text()
        assert "previous-note.pdf" in dialog.history.toPlainText()
        dialog.date_field.setText("2027-03-01")
        dialog.add_files([supporting_file])
        assert dialog.file_list.count() == 1
        dialog.accept()
        return QDialog.DialogCode.Accepted

    from master_qt import po_builder

    no_employee = po_builder.DueDateDialog(None, order, [first], [], "", "")
    assert not no_employee.save_button.isEnabled()
    no_employee.deleteLater()
    monkeypatch.setattr(po_builder.DueDateDialog, "exec", accept_dialog)
    notices = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        store = RemotePurchaseOrderStore(client)
        _, version = client.purchase_order_deletion_references(order.entity_id)
        store.cancel_line(
            order.entity_id, held.entity_id, version,
            OrderAction("employee-1", "Employee One", "Customer cancelled", "CANCEL"),
        )
        page = PurchaseOrderBuilderPage(client, "employee-1", "Employee One")
        page.show()
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy and page.baseline is not None)
            selection = page.lines.selectionModel()
            for row in range(3):
                selection.select(
                    page.lines.model().index(row, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
                )
            page.reschedule()
            wait_for(app, lambda: not page.busy and page.purchase_order.line_items[0].due_date == "2027-03-01")
            dates = [line.due_date for line in page.purchase_order.line_items]
            assert dates == ["2027-03-01", "2027-02-15", "2027-03-01"]
            assert len(dialogs) == 1
            assert "Changed 1 of 3 lines to 2027-03-01." in notices[-1]
            assert "PART-906B Rev B - cancelled or on cancellation hold" in notices[-1]
            assert "PART-906C Rev C - already due 2027-03-01" in notices[-1]
            history = store.date_history(order.entity_id, first.entity_id)
            assert history[0].documents == ["reschedule-notice.pdf"]
            assert history[0].old_date == "2027-02-10" and history[0].new_date == "2027-03-01"
            assert not page.dirty and len(selection.selectedRows()) == 3
            wait_for(app, lambda: not page.documents.busy and page.documents.list.rowCount() == 1)
            assert page.documents.entries[0].name == "reschedule-notice.pdf"
        finally:
            page.close()


def test_quantity_dialog_changes_several_lines_with_history_and_keeps_prices(app, po_documents, tmp_path, monkeypatch):
    order = PurchaseOrder(po_number="PO-907", customer="PO Customer", date_received="2027-01-10")
    billed = order.add_line_item("PART-907A", "A", 10, "2027-02-10", unit_price=3.0)
    second = order.add_line_item("PART-907B", "B", 5, "2027-02-11", unit_price=4.0)
    untouched = order.add_line_item("PART-907C", "C", 7, "2027-02-12")
    PurchaseOrderStore.save(order)
    PurchaseOrderStore.change_quantities(order.entity_id, [(
        untouched.entity_id, QuantityChange(7, 8, "employee-1", "Employee One", ["earlier.pdf"]),
    )])
    invoice = Invoice(
        invoice_number="INV-907", customer=order.customer, customer_po_number=order.po_number,
        purchase_order_id=order.entity_id,
    )
    invoice.add_line_item(billed.entity_id, billed.part_number, billed.revision, 4, 3.0)
    InvoiceStore.save(invoice)
    first_file, revised_file = tmp_path / "first-notice.pdf", tmp_path / "revised-po.pdf"
    first_file.write_bytes(b"%PDF-1.4 first")
    revised_file.write_bytes(b"%PDF-1.4 revised")
    attempts = iter([(first_file, "3"), (revised_file, "12")])
    dialogs = []

    def accept_dialog(dialog):
        dialogs.append(dialog)
        assert dialog.save_button.text() == "Save Quantity Change" and dialog.save_button.isEnabled()
        assert "Qty 7 -> 8" in dialog.history.toPlainText() and "earlier.pdf" in dialog.history.toPlainText()
        supporting_file, billed_quantity = next(attempts)
        dialog.quantity_fields[billed.entity_id].setText(billed_quantity)
        dialog.quantity_fields[second.entity_id].setText("6")
        dialog.add_files([supporting_file])
        dialog.accept()
        return QDialog.DialogCode.Accepted

    from master_qt import po_builder

    no_employee = po_builder.QuantityDialog(None, order, [billed], [], "", "")
    assert not no_employee.save_button.isEnabled()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    no_employee.accept()
    assert warnings == ["Enter a different quantity for at least one line."] and not no_employee.new_quantities
    no_employee.deleteLater()
    monkeypatch.setattr(po_builder.QuantityDialog, "exec", accept_dialog)
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PurchaseOrderBuilderPage(client, "employee-1", "Employee One")
        page.show()
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy and page.baseline is not None)
            selection = page.lines.selectionModel()
            for row in range(3):
                selection.select(
                    page.lines.model().index(row, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
                )
            page.actions["Change Quantity..."].trigger()
            wait_for(app, lambda: not page.busy and bool(errors))
            assert "can't go below 4" in errors[0]
            assert errors[0].count("Supporting files already filed remain in PO Documents.") == 1
            assert [line.quantity for line in PurchaseOrderStore.load(order.entity_id).line_items] == [10, 5, 8]

            page.change_quantity()
            wait_for(app, lambda: not page.busy and page.purchase_order.line_items[0].quantity == 12)
            assert len(dialogs) == 2 and len(errors) == 1
            saved = PurchaseOrderStore.load(order.entity_id)
            assert [(line.quantity, line.unit_price) for line in saved.line_items] == [(12, 3.0), (6, 4.0), (8, None)]
            assert page.notice.text() == "Changed the quantity of 2 lines. Review affected travelers in Job Builder."
            assert not page.dirty and len(selection.selectedRows()) == 3
            history = PurchaseOrderStore.quantity_history(order.entity_id, billed.entity_id)
            assert [(item.old_quantity, item.new_quantity, item.documents) for item in history] == [
                (10, 12, ["revised-po.pdf"])]
            assert page.po_store.quantity_history(order.entity_id, second.entity_id)[0].documents == ["revised-po.pdf"]
            wait_for(app, lambda: not page.documents.busy and page.documents.list.rowCount() == 2)
            assert sorted(entry.name for entry in page.documents.entries) == ["first-notice.pdf", "revised-po.pdf"]
        finally:
            page.close()
