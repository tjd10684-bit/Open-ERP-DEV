import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from customer_registry.sales_documents import NOTES_NAME
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_qt import document_panel, opened_files, sales
from master_qt.sales import SalesPage
from qms_common import database, document_store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "sales.sqlite3"))
    document_store.setup_document_root(tmp_path / "Documents")
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
    CustomerStore.save(Customer(name="Workspace Customer", customer_code="WSC", city="Example"))
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


def wait_for(app, page):
    def busy():
        return page.busy or page.files.panel.busy or opened_files.tracker()._offering

    deadline = time.monotonic() + 10
    while busy():
        app.processEvents()
        if time.monotonic() > deadline and busy():
            pytest.fail("Sales API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_sales_add_open_send_back_and_export_without_a_shared_folder(app, workspace, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(document_panel, "open_document", lambda _parent, _title, path: opened.append(path))
    monkeypatch.setattr(sales, "open_document", lambda _parent, _title, path, _what: opened.append(path))
    monkeypatch.setattr(QMessageBox, "information", lambda *_: QMessageBox.StandardButton.Ok)
    exported = tmp_path / "copy.docx"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args, **_kwargs: (str(exported), ""))
    page = SalesPage(workspace)
    try:
        page.resize(1000, 600)
        page.show()
        wait_for(app, page)
        assert page.table.rowCount() == 1
        assert page.table.item(0, 0).text() == "Workspace Customer"
        assert page.table.item(0, 1).text() == "WSC"
        assert not page.open_button.isEnabled()
        assert not page.copy_button.isEnabled()
        page.table.selectRow(0)
        page.open_button.click()
        wait_for(app, page)
        panel = page.files.panel
        assert page.files.expanded and not panel.entries and not (tmp_path / "Documents/Sales").exists()
        page.files.set_expanded(False, animate=False)
        center = page.table.visualItemRect(page.table.item(0, 0)).center()
        QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=center)
        QTest.mouseDClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=center)
        assert page.files.expanded and page.width() == 1000
        assert page.files.parentWidget().y() > page.copy_button.geometry().bottom()
        notes = tmp_path / NOTES_NAME
        notes.write_bytes(b"first version")
        project = tmp_path / "Project.pdf"
        project.write_bytes(b"project")
        panel.add([notes, project])
        wait_for(app, page)
        assert [item.name for item in panel.entries] == [NOTES_NAME, project.name]
        panel.list.selectRow(0)
        panel.buttons["Open"].click()
        wait_for(app, page)
        assert opened[0].parent.parent == tmp_path / "opened-files"
        opened[0].write_bytes(b"saved follow-up notes")
        panel.buttons["Send Back Changes"].click()
        wait_for(app, page)
        page.copy_button.click()
        wait_for(app, page)
        assert opened[-1] == exported and exported.read_bytes() == b"saved follow-up notes"
        assert notes.read_bytes() == b"first version"
        assert not (tmp_path / "Sales").exists()
        page.search.setText("not visible")
        assert not panel.key and not panel.entries and not page.copy_button.isEnabled()
    finally:
        page.close()


def test_sales_search_and_inactive_filter_are_api_backed(app, workspace):
    inactive = Customer(name="Former Customer", customer_code="OLD", inactive=True)
    CustomerStore.save(inactive)
    page = SalesPage(workspace)
    try:
        wait_for(app, page)
        assert page.table.rowCount() == 1
        page.search.setText("WSC")
        assert page.table.rowCount() == 1
        page.search.setText("missing")
        assert page.table.rowCount() == 0
        page.search.clear()
        page.inactive.setChecked(True)
        wait_for(app, page)
        assert page.table.rowCount() == 2
        page.table.setCurrentCell(0, 0)
        QTest.keyClick(page.table, Qt.Key.Key_Return)
        assert page.files.expanded and page.files.panel.key == inactive.entity_id
        page.table.selectRow(1)
        wait_for(app, page)
        assert page.files.panel.key == page.table.item(1, 0).data(Qt.ItemDataRole.UserRole)
        assert page.files.panel.key != inactive.entity_id
    finally:
        page.close()
