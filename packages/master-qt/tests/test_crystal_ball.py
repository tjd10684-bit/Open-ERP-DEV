import os
import time
from datetime import date

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QMessageBox

from crystal_ball.persistence import CrystalBallStore
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_front_end.access import FULL_ACCESS
from master_qt.connection import WorkspaceSession
from master_qt.crystal_ball import CUSTOMER_COMPARISON, FORECASTING, PRICING, RANKINGS, CrystalBallPage
from master_qt.shell import MasterQtShell
from master_qt.toggle_switch import ToggleSwitch
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database

YEAR = date.today().year


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    for name, code in (("Acme", "AC"), ("Example", "EX")):
        CustomerStore.save(Customer(name=name, customer_code=code))
    OperationRates().save(60, [OperationRate("Mill", 2)])
    build = PartBuild(
        customer="Example", part_number="P-1", revision="A",
        operation_lines=[OperationLine(op_type="Mill", description="Mill the profile", total_minutes=5)],
    )
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="PO-1", customer="Example")
    order.add_line_item("P-1", "A", 5, f"{YEAR - 1}-03-01", build.entity_id, unit_price=10)
    order.add_line_item("P-1", "A", 9, f"{YEAR}-06-01", build.entity_id, unit_price=12)
    PurchaseOrderStore.save(order)
    other = PurchaseOrder(po_number="PO-2", customer="Acme")
    other.add_line_item("BRKT", "B", 20, f"{YEAR}-02-01", unit_price=2.5)
    other.add_line_item("BRKT", "B", 30, f"{YEAR - 2}-05-01", unit_price=2.5)
    PurchaseOrderStore.save(other)
    CrystalBallStore.set_stock("Example", "P-1", "A", 2, date(YEAR, 1, 15))


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Crystal Ball request did not finish")
        time.sleep(0.01)
    app.processEvents()


def open_page(app, server) -> CrystalBallPage:
    page = CrystalBallPage(ApiClient(server.base_url, server.token))
    wait_for(app, lambda: page.loaded and not page.busy)
    return page


def select(page: CrystalBallPage, part_number: str) -> None:
    for index in range(page.table.topLevelItemCount()):
        item = page.table.topLevelItem(index)
        if item.text(1) == part_number:
            page.table.setCurrentItem(item)
            return
    pytest.fail(f"{part_number} is not listed")


def test_projections_load_filter_totals_and_update_stock(app, shop, monkeypatch):
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            assert sorted(page.table.topLevelItem(i).text(1) for i in range(2)) == ["BRKT", "P-1"]
            current = next(i for i in range(page.table.columnCount())
                           if page.table.headerItem().text(i) == f"{YEAR} YTD")
            assert page.totals.topLevelItem(0).text(current) == "29"

            page.search.setText("brkt")
            wait_for(app, lambda: page.table.topLevelItemCount() == 1)
            assert page.totals.topLevelItem(0).text(current) == "20"
            page.search.clear()
            wait_for(app, lambda: page.table.topLevelItemCount() == 2)

            select(page, "P-1")
            monkeypatch.setattr(page, "ask", lambda *_args: {"Stock": "1,234"})
            page.update_stock()
            wait_for(app, lambda: "Stock: 1,234 (counted" in page.detail_info.text())
            assert page.selected_part().part_number == "P-1"
        finally:
            page.close()


def test_revision_change_respects_prior_year_history(app, shop, monkeypatch):
    CrystalBallStore.set_history("Example", "P-1", "A", YEAR - 1, 12, 120)
    CrystalBallStore.set_stock("Example", "P-1", "B", 6, date(YEAR, 1, 15))
    warnings = []
    switches = {}

    def rename(dialog):
        for switch in dialog.findChildren(ToggleSwitch):
            switches[switch.text()] = switch.isEnabled()
            switch.setChecked(switch.isEnabled())
        target, typed = dialog.findChildren(QLineEdit)
        target.setText("C")
        typed.setText("P-1")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", rename)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda _, title, message: warnings.append(message))
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            select(page, "P-1")
            page.combine_revisions()
            wait_for(app, lambda: not page.busy)
            assert switches == {"Rev A": False, "Rev B": True}
            assert not warnings
            assert {usage.revision for usage in page.store.revision_usage("Example", "P-1")} == {"A", "C"}
        finally:
            page.close()


def test_rankings_forecast_and_customer_comparison(app, shop):
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            page.tabs.setCurrentIndex(RANKINGS)
            app.processEvents()
            assert page.rank_table.topLevelItemCount() == 2
            assert page.rank_table.topLevelItem(0).text(4) == "BRKT"
            assert "BRKT" in page.trend.title.text()

            page.tabs.setCurrentIndex(FORECASTING)
            app.processEvents()
            assert page.forecast_summary.text().startswith(f"{YEAR} Demand Outlook | Recorded 29")

            page.forecast_view.setCurrentText(CUSTOMER_COMPARISON)
            app.processEvents()
            comparison = page.comparison
            assert len(comparison.visible_selected()) == 2
            assert comparison.totals.topLevelItemCount() == 2
            comparison.customers.setFocus()
            comparison.customers.setCurrentItem(comparison.customers.topLevelItem(0))
            QTest.keyClick(comparison.customers, Qt.Key.Key_Space)
            assert comparison.customers.topLevelItem(0).checkState(0) == Qt.CheckState.Unchecked
            assert comparison.totals.topLevelItemCount() == 1

            comparison.view.setCurrentText("Multi-Year Trend")
            app.processEvents()
            assert comparison.trend_controls.isVisibleTo(comparison)
            assert comparison.summary.text().startswith(f"Annual trend {YEAR - 5}-{YEAR - 1} | 1 customers")
            assert comparison.totals.topLevelItemCount() == 1
        finally:
            page.close()


def test_pricing_loads_in_background_and_prices_a_proposal(app, shop):
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            select(page, "P-1")
            page.tabs.setCurrentIndex(PRICING)
            pricing = page.pricing
            wait_for(app, lambda: pricing.loaded is not None)
            assert pricing.title.text() == f"Example - P-1 REV A - {YEAR} PRICING ANALYSIS"
            assert pricing.quantity_label.text().startswith("Total: 9\nPOs: 1")
            assert pricing.order_tree.topLevelItemCount() == 1
            assert pricing.cost_label.text() == "Total build cost: $10.00"
            assert pricing.cost_tree.topLevelItem(pricing.cost_tree.topLevelItemCount() - 1).text(2) == (
                "Total build cost")
            assert pricing.proposed.isEnabled()
            pricing.proposed.setText("20")
            assert pricing.proposed_margin.text() == "Margin: 50.00%"
            assert pricing.proposed_profit.text() == "Profit per part: $10.00"

            select(page, "BRKT")
            app.processEvents()
            assert pricing.loaded is None and pricing.proposed.text() == ""
            wait_for(app, lambda: not pricing.request.running)
            assert pricing.title.text() == f"Acme - BRKT REV B - {YEAR} PRICING ANALYSIS"
        finally:
            page.close()


def test_crystal_ball_opens_in_shell_and_fits_minimum_width(app, shop, tmp_path):
    with LocalApiServer() as server:
        session = WorkspaceSession(ApiClient(server.base_url, server.token), FULL_ACCESS, "Test API")
        window = MasterQtShell(
            session=session, settings=QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat),
        )
        window.resize(1000, 600)
        window.show()
        try:
            assert window.open_module("crystal_ball")
            page = window.stack.currentWidget()
            assert isinstance(page, CrystalBallPage)
            wait_for(app, lambda: page.loaded and not page.busy)
            for index in range(page.tabs.count()):
                page.tabs.setCurrentIndex(index)
                app.processEvents()
                assert page.horizontalScrollBar().maximum() == 0
                assert page.widget().height() >= page.widget().minimumSizeHint().height()
            menu = window.module_menus["crystal_ball"]
            assert [(action.text(), action.isEnabled()) for action in menu.actions()] == [
                ("Combine / Set Revision...", True), ("Update CPI Data...", False),
            ]
        finally:
            window.close()
