import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDate, QSettings
from PySide6.QtWidgets import QApplication, QGroupBox

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from employee_registry.persistence import Employee, EmployeeStore
from master_qt.connection import WorkspaceSession
from master_qt.quote_builder import QuoteBuilderPage
from master_qt.shell import MasterQtShell
from master_qt.widgets import RecordPicker
from master_front_end.access import FULL_ACCESS
from qms_common import database
from qms_common.database import create_database_file
from qms_common.theme import LIGHT
from quote_builder.persistence import QuoteSettingsStore, QuoteStore
from quote_builder.quote_model import QuantityTier, Quote


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Quote request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_quote_layout_fits_and_survives_navigation_and_theme(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "theme.ini"), QSettings.Format.IniFormat))
    window.show()
    try:
        window.open_module("quote_builder")
        app.processEvents()
        page = window.stack.currentWidget()
        assert isinstance(page, QuoteBuilderPage)
        assert {group.title() for group in page.findChildren(QGroupBox)} == {
            "Customer / Quote Info", "Part Build", "Quantity & Pricing", "Quote Lines",
        }
        assert page.requested_date.calendarPopup()
        assert all(not button.isEnabled() for button in page.actions.values())
        window.open_module("part_builder")
        window.go_back()
        assert window.stack.currentWidget() is page
        window.theme_selector.setCurrentIndex(window.theme_selector.findData(LIGHT))
        window.resize(1000, 600)
        app.processEvents()
        assert page.widget().width() <= page.viewport().width()
    finally:
        window.close()


def test_quote_reads_saved_prices_and_does_not_write(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "quotes.sqlite3"))
    employee = Employee(name="Sales Person")
    EmployeeStore.save(employee)
    QuoteSettingsStore.save_settings(0.25, "")
    quote = Quote(
        quote_number="QT-Q-100", customer="API Customer", customer_code="AC",
        requested_by="Buyer", date_requested="2027-01-12", salesperson_id=employee.entity_id,
        part_number="PART-100", revision="A", value_add_cost_snapshot=10.13,
        non_value_add_cost_snapshot=2, quantity_tiers=[QuantityTier(5, 50), QuantityTier(10, 25)],
    )
    quote.add_line_item(5, 0.25)
    quote.line_items[0].override_price("19.00")
    quote.add_line_item(10, 0.25)
    quote.line_items[1].override_price("0.00", "Cannot meet tolerance")
    QuoteStore.save(quote)
    before = QuoteStore.load(quote.entity_id).to_dict()
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test API"))
        window.show()
        window.open_module("quote_builder")
        page = window.stack.currentWidget()
        try:
            page.load_quote(quote.entity_id)
            wait_for(app, lambda: not page.busy)
            assert page.fields["quote_number"].text() == "QT-Q-100"
            assert page.fields["customer"].text() == "API Customer"
            assert page.fields["salesperson"].text() == "Sales Person"
            assert page.requested_date.date() == QDate(2027, 1, 12)
            assert page.pricing.item(0, 2).text() == "17.25"
            assert page.lines.item(0, 3).text() == "19.00"
            assert page.lines.item(0, 5).text() == "Override"
            assert page.lines.item(1, 5).text() == "No Quote"
            assert page.lines.item(1, 6).text() == "Cannot meet tolerance"
            assert page.fields["quote_number"].isReadOnly()
            assert not page.actions["Save"].isEnabled()
            picker = RecordPicker(page, client.quote_summaries(), title="Open Quote",
                                  columns=(("Quote #", "quote_number"), ("Customer", "customer")))
            picker.search.setText("qt-q-100")
            assert picker.proxy.rowCount() == 1
            picker.table.horizontalHeader().moveSection(0, 1)
            picker.table.selectRow(0)
            picker.open_selected()
            assert picker.selected_id == quote.entity_id
            picker.close()
            page.load_quote("missing")
            wait_for(app, lambda: not page.busy)
            assert "no longer exists" in page.notice.text()
            assert page.fields["quote_number"].text() == "QT-Q-100"
            assert QuoteStore.load(quote.entity_id).to_dict() == before
        finally:
            window.close()
