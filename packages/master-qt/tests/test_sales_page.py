import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_qt.sales import SalesPage
from qms_common import database


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "sales.sqlite3"))
    CustomerStore.save(Customer(name="Workspace Customer", customer_code="WSC", city="Example"))
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


def wait_for(app, page):
    deadline = time.monotonic() + 10
    while page.busy:
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Sales API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_sales_lists_workspace_customers_but_disables_local_document_actions(app, workspace, tmp_path):
    page = SalesPage(workspace)
    try:
        wait_for(app, page)
        assert page.table.rowCount() == 1
        assert page.table.item(0, 0).text() == "Workspace Customer"
        assert page.table.item(0, 1).text() == "WSC"
        page.table.selectRow(0)
        assert not page.open_button.isEnabled()
        assert not page.copy_button.isEnabled()
        assert "no workspace-aware API contract" in page.document_notice.text()
        assert not (tmp_path / "Sales").exists()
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
    finally:
        page.close()
