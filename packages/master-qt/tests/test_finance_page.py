import calendar
import csv
import json
import os
import time
from copy import deepcopy
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QSettings, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox, QPlainTextEdit, QPushButton,
)

from erp_api.client import ApiClient, RemoteExpenseStore, RemoteFinanceStore, RemoteReconciliationStore
from erp_api.local import LocalApiServer
from expense_tracker.expense_model import BUSINESS_FUNDS, OWNER_FUNDS, ExpenseLine, Purchase
from finance.finance_model import Adjustment, BudgetItem, CashEntry, FinanceData, Revenue, TimedRevenue
from finance.reconciliation import parse_interim_statement
from finance.tax import UNMAPPED, TaxReport
from invoicing.invoice_model import Invoice
from ledger.persistence import close_accounting_period, ensure_schema
from erp_api.access import FULL_ACCESS
from master_qt.connection import WorkspaceSession
from master_qt.finance import (
    CashPostingDialog,
    FinancePage,
    FinanceTaxPage,
    ManualJournalDialog,
    OpeningBalancesDialogQt,
    PeriodCloseDialogQt,
    TaxEstimateDialogQt,
    _AddOpeningAccountDialog,
)
from master_qt.reconciliation_board import ReconciliationBoard
from master_qt.shell import MasterQtShell
from master_qt.widgets import colors_for
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.document_store import setup_document_root


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "finance.sqlite3"))
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


def wait_for(app, page):
    deadline = time.monotonic() + 10
    while page.busy:
        app.processEvents()
        if time.monotonic() > deadline and page.busy:
            pytest.fail("Finance API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def wait_for_finance_children(app, page):
    deadline = time.monotonic() + 15
    children = (page.tax_page, page.reconciliation_page, page.ledger_page)
    while page.busy or any(child.busy for child in children):
        app.processEvents()
        if time.monotonic() > deadline and (page.busy or any(child.busy for child in children)):
            pytest.fail("A Finance child-page API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_finance_reports_and_scenario_save_use_workspace_api(app, workspace, tmp_path, monkeypatch):
    client = workspace
    expenses = RemoteExpenseStore(client)
    supplier_id = expenses.save_reference("suppliers", "Finance Test Supplier")
    category_id = next(row["id"] for row in expenses.references("categories") if row["name"] == "MATERIALS")
    expense = Purchase(
        supplier_id=supplier_id, expense_date=date.today().isoformat(), reference="FIN-1",
        lines=[ExpenseLine(category_id=category_id, description="Report item", price=Decimal("45.00"))],
    )
    expenses.save(expense)

    page = FinancePage(client, period_actor="Tester", can_reopen_periods=False)
    try:
        wait_for(app, page)
        assert page.data is not None
        assert page.months.rowCount() >= 1
        assert page.detail_table.rowCount() == 1
        assert page.detail_table.item(0, 2).text() == "FIN-1"
        assert "$45.00" in page.overview_summary.text()
        month = date.today().month - 1
        assert page.months.item(month, 3).text() == "$-45.00"
        assert page.months.item(month, 3).foreground().color().name() == colors_for(page)["warning"]
        assert page.months.item(month, 4).text() == "N/A"
        assert "through today" in page.months.item(month, 6).text()
        assert page.net_chart.series[0][1][-1] == page.tax_page.pnl_net == Decimal("-45.00")

        scenario = RemoteFinanceStore(client).load_scenario(page.scenario.entity_id)
        scenario.start_month = 1
        scenario.budgets = [BudgetItem(
            name="Shop rent", category_id=category_id, basis="Hourly", amount=Decimal("50"),
            hours_per_week=Decimal("10"), weeks_per_month=Decimal("4"),
            starts=f"{date.today().year}-01-01",
        )]
        scenario.adjustments = [Adjustment(
            name="Year-end repair", month=12, kind="Expense", amount=Decimal("25.00"),
        )]
        RemoteFinanceStore(client).save_scenario(scenario)
        page._set_scenario(scenario)
        page._render_scenario()
        assert page.forecast_chart.labels == [calendar.month_abbr[month] for month in range(1, 13)]
        assert len(page.forecast_chart.series) == 2
        assert page.forecast_table.columnCount() == 9
        assert page.forecast_table.horizontalHeaderItem(7).text() == "Total Expenses"
        assert page.budgets.item(0, 4).text() == "$2,000.00"
        assert page.budgets.item(0, 5).text() == "10 hrs/wk x 4 wk/mo"
        assert page.budgets.item(0, 6).text() == f"{date.today().year}-01-01"
        assert page.budget_total.text() == "All budget monthly equivalents: $2,000.00"
        assert page.adjustments.item(0, 3).text() == "$25.00"
        assert "Negative net does not imply a refund" in page.forecast_note.text()
        page.monthly_revenue.setText("123.45")
        page.save_scenario()
        wait_for(app, page)
        saved = RemoteFinanceStore(client).load_scenario(scenario.entity_id)
        assert saved.monthly_revenue == Decimal("123.45")
        assert not page.dirty
        assert page.forecast_table.rowCount() >= 1
        assert "do not create actual transactions" in page.forecast_note.text()
        export_path = tmp_path / "projection.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(export_path), ""))
        page.tabs.setCurrentWidget(page.tabs.widget(2))
        page.export_button.click()
        with export_path.open(encoding="utf-8-sig", newline="") as stream:
            exported = list(csv.DictReader(stream))
        assert exported[0]["Total Expenses"]
        assert exported[0]["Net"]
        assert "saved to" in page.status.text()
    finally:
        page.close()


def test_projection_removing_assumptions_requires_confirmation(app, workspace, monkeypatch):
    page = FinancePage(workspace)
    try:
        wait_for(app, page)
        category_id = next(row["id"] for row in page.data.categories if row["name"] == "MATERIALS")
        page.scenario.budgets = [BudgetItem(name="Shop rent", category_id=category_id)]
        page._render_scenario()
        page.budgets.setCurrentCell(0, 0)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
        page.remove_budget()
        assert len(page.scenario.budgets) == 1
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        page.remove_budget()
        assert page.scenario.budgets == []
        assert page.budgets.rowCount() == 0
    finally:
        page.close()


def test_pl_order_timing_chart_export_and_month_drilldown(app, workspace, tmp_path, monkeypatch):
    year = date.today().year - 1
    po = PurchaseOrder(po_number="FIN-PO", customer="Report Customer", date_received=f"{year}-01-01")
    po.add_line_item("Part", "A", 10, f"{year}-03-10", unit_price=25)
    po.add_line_item("No price", "", 2, f"{year}-04-10")
    po = workspace.save_purchase_order(po)
    invoice = Invoice(invoice_number="FIN-INV", date=f"{year}-01-10", customer=po.customer,
                      purchase_order_id=po.entity_id, customer_po_number=po.po_number, terms="NET30")
    invoice.add_line_item(po.line_items[0].entity_id, "Part", "A", 4, 25)
    workspace.save_invoice(invoice)
    page = FinancePage(workspace)
    page.resize(1000, 600)
    page.show()
    try:
        wait_for_finance_children(app, page)
        page._today = date(year + 1, 5, 1)
        page.year.setValue(year)
        wait_for_finance_children(app, page)
        assert page.months.rowCount() == 12
        assert "Revenue: $100.00" in page.overview_summary.text()
        assert "Margin: 100.0%" in page.overview_summary.text()
        assert not page.timing_exclusions_button.isEnabled()
        page.basis.setCurrentText("PO Line Due Date")
        wait_for_finance_children(app, page)
        assert "Order Value: $250.00" in page.overview_summary.text()
        assert "Timing Difference: $250.00" in page.overview_summary.text()
        assert "Not actual P&L" in page.overview_note.text()
        assert "not actual P&L" in page.tax_page.planning_context
        assert page.months.item(2, 1).text() == "$250.00"
        assert "order lines" in page.months.item(2, 6).text()
        assert page.net_chart.series[0][1][:4] == [0, 0, 250, 250]
        assert "unpriced remaining work" in page.timing_warning.text()
        shown = []
        monkeypatch.setattr(QDialog, "exec", lambda dialog: shown.append(dialog.findChild(QPlainTextEdit).toPlainText()))
        page.timing_exclusions_button.click()
        assert "FIN-PO / No price" in shown[0]
        path = tmp_path / "overview.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        page.export_button.click()
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert rows[2]["Source"] == "Timing - not actual P&L"
        assert rows[2]["Timing Value"] == "250.00"
        assert rows[2]["Revenue Timing"] == "PO Line Due Date"
        assert page.width() == 1000 and page.height() == 600
        assert page.overview_tab.horizontalScrollBar().maximum() == 0
        chart = page.comparison_chart
        chart.grab()
        march = QPointF(chart.plot.left() + chart.plot.width() * 2.5 / 12, chart.plot.center().y())
        QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=march.toPoint())
        wait_for_finance_children(app, page)
        assert page.tabs.currentWidget() == page.breakdown_tab
        assert page.period.currentText() == "March"
        assert page.view.currentText() == "Revenue"
        assert page.detail_table.rowCount() == 1
        assert page.detail_table.item(0, 2).text() == "FIN-PO"
        assert page.detail_table.item(0, 4).text() == "$250.00"
        assert "PO Line Due Date" in page.breakdown_hint.text()
    finally:
        page.close()


def test_pl_receivables_history_and_double_click(app, workspace, monkeypatch):
    year = date.today().year
    data = FinanceData([
        Revenue("1", "A", "First", f"{year - 1}-10-11", "", "NET30", Decimal("120")),
        Revenue("2", "B", "Second", f"{year}-01-01", "", "Unknown", Decimal("75")),
        Revenue("3", "C", "Third", f"{year}-01-03", f"{year}-02-03", "NET30", Decimal("30")),
    ], [], [], [], historical_orders=[
        TimedRevenue("PO", "P", "L", f"{year}-01-16", "First", "OLD", "History", Decimal("1200")),
    ])
    monkeypatch.setattr(RemoteFinanceStore, "load_data", lambda self: data)
    page = FinancePage(workspace)
    page.resize(1000, 760)
    page.show()
    try:
        wait_for_finance_children(app, page)
        page._today = date(year, 4, 10)
        page.refresh_button.click()
        wait_for_finance_children(app, page)
        assert page.months.rowCount() == 4
        assert "Revenue: $105.00" in page.overview_summary.text()
        assert "Historical order value (separate): $1,200.00" in page.overview_summary.text()
        assert page.months.item(0, 5).text() == "$1,200.00"
        assert page.comparison_chart.series[2][1] == [1200, 0, 0, 0]
        assert page.tax_page.pnl_net == 105
        assert "Overdue: $120.00" in page.receivable_summary.text()
        assert "in selected period: $30.00" in page.receivable_summary.text()
        table = page.months
        position = table.visualItemRect(table.item(0, 0)).center()
        QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=position)
        QTest.mouseDClick(table.viewport(), Qt.MouseButton.LeftButton, pos=position)
        wait_for_finance_children(app, page)
        assert page.tabs.currentWidget() == page.breakdown_tab
        assert page.period.currentText() == "January"
        assert "in selected period: $0.00" in page.receivable_summary.text()
        page.tabs.setCurrentWidget(page.overview_tab)
        calculations = []
        period_detail = page._period_detail

        def calculate():
            calculations.append(page.view.currentText())
            return period_detail()

        monkeypatch.setattr(page, "_period_detail", calculate)
        page.receivables_button.click()
        assert calculations == ["Receivables"]
        assert page.tabs.currentWidget() == page.breakdown_tab
        assert page.view.currentText() == "Receivables"
        assert {page.detail_table.item(i, 2).text() for i in range(page.detail_table.rowCount())} == {"A", "B"}
        assert page.group_by.currentText() == "Customer"
        page.group_by.setCurrentText("Aging")
        assert page.group_by.currentText() == "Aging"
        assert all(page.group_table.item(i, 1).text() == "--" for i in range(page.group_table.rowCount()))
        assert {page.group_table.item(i, 0).text() for i in range(page.group_table.rowCount())} == {
            "90+ Days", "Due Date Unknown",
        }
        page.view.setCurrentText("Historical Orders")
        assert page.group_by.currentText() == "Customer"
        assert page.rank_chart.role == "historical"
        assert page.detail_table.rowCount() == 1
        assert page.detail_table.item(0, 2).text() == "OLD"
    finally:
        page.close()


def test_breakdown_groups_monthly_totals_and_opens_api_sources(app, workspace, monkeypatch, tmp_path):
    expenses = RemoteExpenseStore(workspace)
    suppliers = {row["name"]: row["id"] for row in expenses.references("suppliers")}
    supplier_two = expenses.save_reference("suppliers", "Second Breakdown Supplier")
    categories = {row["name"]: row["id"] for row in expenses.references("categories")}
    year = date.today().year
    first = Purchase(
        supplier_id=suppliers["McMaster-Carr"], expense_date=f"{year}-01-05", reference="MIXED",
        lines=[
            ExpenseLine(category_id=categories["MATERIALS"], description="Material", price=Decimal("20")),
            ExpenseLine(category_id=categories["OFFICE"], description="Office", price=Decimal("10")),
        ],
    )
    second = Purchase(
        supplier_id=supplier_two, expense_date=f"{year}-01-15", reference="MATERIALS",
        lines=[ExpenseLine(category_id=categories["MATERIALS"], description="More material", price=Decimal("50"))],
    )
    expenses.save(first)
    expenses.save(second)
    opened = []
    page = FinancePage(workspace, open_source=lambda source, identity: opened.append((source, identity)))
    try:
        wait_for_finance_children(app, page)
        page._today = date(year, 1, 31)
        page.period.setCurrentText("Full Year")
        wait_for_finance_children(app, page)
        assert page.view.currentText() == "Expenses"
        assert [page.group_by.itemText(i) for i in range(page.group_by.count())] == ["Category", "Supplier"]
        assert page.group_table.rowCount() == 2
        material_row = next(
            index for index in range(page.group_table.rowCount())
            if page.group_table.item(index, 0).text() == "MATERIALS"
        )
        assert page.group_table.item(material_row, 1).text() == "$70.00"
        assert page.group_table.item(material_row, 13).text() == "$70.00"
        assert page.group_table.item(material_row, 14).text() == "87.5%"
        assert page.rank_chart.names == ["MATERIALS", "OFFICE"]
        assert page.rank_chart.amounts == [Decimal("70.00"), Decimal("10.00")]
        assert page.detail_table.rowCount() == 3
        assert "supplier totals = category totals = recorded expenses ($80.00)" in page.breakdown_hint.text()

        page.group_table.setCurrentCell(material_row, 0)
        assert page.detail_table.rowCount() == 2
        assert page.detail_caption.text().startswith("MATERIALS: 2 lines / $70.00")
        page.detail_table.setCurrentCell(0, 0)
        page.open_source()
        assert opened == [("Expense", page.detail_table.item(0, 0).data(Qt.ItemDataRole.UserRole)[1])]
        export_path = tmp_path / "selected-group.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(export_path), ""))
        page.tabs.setCurrentWidget(page.breakdown_tab)
        page.export_button.click()
        with export_path.open(encoding="utf-8-sig", newline="") as stream:
            exported = list(csv.DictReader(stream))
        assert len(exported) == 2
        assert {row["Description"] for row in exported} == {"Material", "More material"}
        page.show_all_button.click()
        assert page.detail_table.rowCount() == 3
        assert page.group_table.currentRow() == -1

        page.group_by.setCurrentText("Supplier")
        assert page.detail_table.rowCount() == 3
        assert page.group_table.rowCount() == 2
        page.view.setCurrentText("Revenue")
        assert [page.group_by.itemText(i) for i in range(page.group_by.count())] == ["Customer"]
        assert page.detail_table.rowCount() == 0
    finally:
        page.close()


def test_pl_cash_notices_follow_period_and_future_ytd_is_empty(app, workspace, monkeypatch, tmp_path):
    year = date.today().year
    data = FinanceData([], [], [], [], cash_entries=[
        CashEntry("Invoice", "1", "bank", f"{year}-01-10", "Customer", "A", "", Decimal("320")),
        CashEntry("Expense", "2", "bank", f"{year}-01-12", "Supplier", "B", "", Decimal("100"), True),
    ], cash_warnings=[(f"{year}-01-10", "Unmatched January"), (f"{year}-02-03", "Unmatched February")])
    monkeypatch.setattr(RemoteFinanceStore, "load_data", lambda self: data)
    page = FinancePage(workspace)
    try:
        wait_for_finance_children(app, page)
        page._today = date(year, 3, 10)
        page.basis.setCurrentText("Reconciled Cash")
        wait_for_finance_children(app, page)
        page.period.setCurrentText("January")
        wait_for_finance_children(app, page)
        assert "PROVISIONAL" in page.overview_note.text()
        assert "Net: $220.00" in page.overview_summary.text()
        assert "PROVISIONAL" in page.tax_page.planning_context
        assert page.tax_page.pnl_net == 220
        assert "PROVISIONAL" in page.tax_page.planning_hint.text()
        assert page.tax_page.planning_estimate.text() == "$43.05"
        path = tmp_path / "cash.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        page.export_button.click()
        with path.open(encoding="utf-8-sig", newline="") as stream:
            row, = csv.DictReader(stream)
        assert row["Coverage / Exclusions"] == "Unmatched January"
        assert row["Source"] == "PROVISIONAL confirmed cash"
        assert row["Net"] == "220.00"
        details_path = tmp_path / "cash-breakdown.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(details_path), ""))
        page.tabs.setCurrentWidget(page.breakdown_tab)
        page.export_button.click()
        with details_path.open(encoding="utf-8-sig", newline="") as stream:
            details_rows = list(csv.DictReader(stream))
        warnings = [item["Description"] for item in details_rows if item["Source"] == "WARNING"]
        assert warnings == ["Unmatched January"]
        page.period.setCurrentText("Year to Date")
        wait_for_finance_children(app, page)
        page.year.setValue(year + 1)
        wait_for_finance_children(app, page)
        assert page.months.rowCount() == 0
        assert page.comparison_chart.labels == page.net_chart.labels == []
        assert page.tax_page.pnl_net == 0
        assert not page.timing_exclusions_button.isEnabled()
    finally:
        page.close()


def test_saved_scenario_stays_clean_when_list_refresh_fails(app, workspace, monkeypatch):
    page = FinancePage(workspace)
    try:
        wait_for_finance_children(app, page)
        page.new_scenario()
        page.scenario_name.setText("New shop plan")

        def unavailable():
            raise OSError("List offline")

        monkeypatch.setattr(page.store, "list_scenarios", unavailable)
        page.save_scenario()
        wait_for(app, page)
        assert "Scenario saved" in page.status.text() and "List offline" in page.status.text()
        assert not page.dirty
        saved = page.store.load_scenario(page.scenario_choice.currentData())
        assert saved.name == "New shop plan"
        assert saved.entity_id == page.scenario.entity_id == page._original_scenario.entity_id
    finally:
        page.close()


def test_finance_scenario_validations_prevent_invalid_persisted_forecast(app, workspace):
    page = FinancePage(workspace)
    try:
        wait_for(app, page)
        identity = page.scenario.entity_id
        page.tax_percent.setText("101")
        page.save_scenario()
        assert not page.busy
        assert "between 0 and 100" in page.status.text()
        assert RemoteFinanceStore(workspace).load_scenario(identity).tax_percent == Decimal("40")
    finally:
        page.close()


def test_finance_scenario_stale_edit_guard_keeps_concurrent_api_update(app, workspace):
    page = FinancePage(workspace)
    try:
        wait_for(app, page)
        store = RemoteFinanceStore(workspace)
        identity = page.scenario.entity_id
        external = deepcopy(store.load_scenario(identity))
        external.monthly_revenue = Decimal("77.00")
        store.save_scenario(external)
        page.monthly_revenue.setText("88.00")
        page.save_scenario()
        wait_for(app, page)
        assert "changed on another computer" in page.status.text()
        assert store.load_scenario(identity).monthly_revenue == Decimal("77.00")
    finally:
        page.close()


def test_finance_draft_preserves_invalid_fields_and_stale_write_protection(app, workspace):
    page = FinancePage(workspace)
    try:
        wait_for(app, page)
        store = RemoteFinanceStore(workspace)
        identity = page.scenario.entity_id
        page.tax_percent.setText("unfinished")
        page.monthly_revenue.setText("88.00")
        draft = json.loads(json.dumps(page.session_draft()))
        external = deepcopy(store.load_scenario(identity))
        external.monthly_revenue = Decimal("77.00")
        store.save_scenario(external)
        page.session_restore(draft)
        assert page.tax_percent.text() == "unfinished"
        assert page.monthly_revenue.text() == "88.00"
        assert page.has_unsaved_changes()
        page.tax_percent.setText("40")
        page.save_scenario()
        wait_for(app, page)
        assert "changed on another computer" in page.status.text()
        assert store.load_scenario(identity).monthly_revenue == Decimal("77.00")
    finally:
        page.close()


def test_tax_planning_rates_follow_displayed_net_not_the_report_year(app):
    page = FinanceTaxPage(None)
    try:
        page.set_planning_net(Decimal("42"), "January")
        assert page.net_display.text() == "$42.00"
        assert page.federal_percent.text() == "16.5"
        assert page.planning_estimate.text() == "$8.22"
        page.federal_percent.setText("25")
        page.state_percent.setText("4")
        page.set_planning_net(Decimal("42.00"), "Full Year")
        assert page.planning_estimate.text() == "$12.18"
        assert "Full Year" in page.planning_hint.text()
        page.federal_percent.setText("invalid")
        assert page.planning_estimate.text() == "Invalid percentage"
        assert "enter a number" in page.planning_hint.text()
        page.suggest_button.click()
        assert page.planning_estimate.text() == "$8.61"
        page.federal_percent.setText("25")
        page.set_planning_net(Decimal("-100"), "Loss")
        assert page.federal_percent.text() == "0"
        assert page.state_percent.text() == "4"
        assert page.planning_estimate.text() == "$0.00"
        page.set_planning_net(Decimal("200000"), "Upper band")
        assert "placeholder" not in page.planning_hint.text()
        page.set_planning_net(Decimal("200000.01"), "Outside bands")
        assert page.federal_percent.text() == "26.4"
        assert "placeholder" in page.planning_hint.text()
    finally:
        page.close()


def test_tax_preparation_mapping_and_ledger_reports_use_existing_api(app, workspace, monkeypatch, tmp_path):
    expenses = RemoteExpenseStore(workspace)
    supplier_id = expenses.save_reference("suppliers", "Tax Test Supplier")
    categories = {row["name"]: row["id"] for row in expenses.references("categories")}
    category_id = categories["MATERIALS"]
    year = date.today().year
    expenses.save(Purchase(
        supplier_id=supplier_id, expense_date=f"{year}-01-01", reference="TAX-1",
        lines=[ExpenseLine(category_id=category_id, description="Tax report material", price=Decimal("80.00"))],
    ))
    page = FinancePage(workspace, period_actor="Tester", can_reopen_periods=False)
    try:
        wait_for_finance_children(app, page)
        page._today = date(year, 3, 1)
        page.period.setCurrentText("February")
        wait_for_finance_children(app, page)
        page.tabs.setCurrentWidget(page.tax_tab)
        tax_page = page.tax_page
        assert tax_page.pnl_net == 0
        assert tax_page.report.totals == {UNMAPPED: Decimal("80")}
        assert not tax_page.save_mapping_button.isEnabled()
        tax_page.category.setCurrentIndex(tax_page.category.findData(category_id))
        assert tax_page.tax_category.currentText() == UNMAPPED
        target = "Inventory / manufacturing costs - COGS review"
        tax_page.tax_category.setCurrentText(target)
        tax_page.save_mapping_button.click()
        wait_for(app, tax_page)
        assert tax_page.category.currentData() == category_id
        assert tax_page.report.mappings[category_id] == target
        tax_page.review_only.click()
        assert tax_page.details.rowCount() == 0
        assert tax_page.totals.item(0, 1).text() == "$80.00"

        for month in (2, 4):
            expenses.save(Purchase(
                supplier_id=supplier_id, expense_date=f"{year}-{month:02}-01", reference=f"TAX-{month}",
                lines=[ExpenseLine(category_id=categories["OFFICE"], description="Paper", price=Decimal("10"))],
            ))
        path = tmp_path / "review.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        page.export_button.click()
        wait_for(app, tax_page)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert "payment is not verified" in rows[0]["Notes / Assumptions"]
        assert {row["Through"] for row in rows} == {f"{year}-03-01"}
        assert {row["Reference"] for row in rows if row["Record Type"] == "DETAIL"} == {"TAX-1", "TAX-2"}
        assert len([row for row in rows if row["Record Type"] == "MAPPING"]) == len(categories)
        assert tax_page.details.rowCount() == 1
        assert tax_page.details.item(0, 2).text() == "TAX-2"
        assert "Gross costs: $90.00" in tax_page.summary.text()

        assert page.ledger_page.headers
        assert page.ledger_page.report_title == f"Trial Balance through {date.today().isoformat()}"
        assert "Debits" in page.ledger_page.summary.text()
    finally:
        page.close()


def test_tax_review_opens_sorted_filtered_expenses_on_first_visit(app, workspace, tmp_path):
    expenses = RemoteExpenseStore(workspace)
    supplier = expenses.save_reference("suppliers", "Tax Navigation Supplier")
    categories = {row["name"]: row["id"] for row in expenses.references("categories")}
    RemoteFinanceStore(workspace).save_tax_mapping(categories["OFFICE"], "Office expenses")
    for reference, category, price in (
        ("Mapped", "OFFICE", "12"), ("Small", "MATERIALS", "9"), ("Large", "MATERIALS", "1000"),
    ):
        expenses.save(Purchase(
            supplier_id=supplier, reference=reference, expense_date=date.today().isoformat(),
            lines=[ExpenseLine(category_id=categories[category], description=reference, price=Decimal(price))],
        ))
    window = MasterQtShell(
        session=WorkspaceSession(workspace, FULL_ACCESS, "Tax review test"),
        settings=QSettings(str(tmp_path / "tax-review.ini"), QSettings.Format.IniFormat),
    )
    window.resize(1000, 600)
    window.show()
    try:
        assert window.open_module("finance")
        page = window.stack.currentWidget()
        page.tabs.setCurrentWidget(page.tax_tab)
        wait_for_finance_children(app, page)
        tax = page.tax_page
        tax.review_only.click()
        tax.details.sortItems(6, Qt.SortOrder.DescendingOrder)
        app.processEvents()
        assert page.tax_tab.horizontalScrollBar().maximum() == 0
        assert [tax.details.item(i, 2).text() for i in range(tax.details.rowCount())] == ["Large", "Small"]
        assert "expense_tracker" not in window.pages
        page.tax_tab.ensureWidgetVisible(tax.details)
        position = tax.details.visualItemRect(tax.details.item(0, 0)).center()
        QTest.mouseClick(tax.details.viewport(), Qt.MouseButton.LeftButton, pos=position)
        QTest.mouseDClick(tax.details.viewport(), Qt.MouseButton.LeftButton, pos=position)
        assert window.active_module_id == "expense_tracker"
        tracker = window.stack.currentWidget()
        wait_for(app, tracker)
        assert tracker.reference.text() == "Large"
        assert tracker.tabs.currentWidget() == tracker.entry_tab
        window.go_back()
        tax.details.selectRow(1)
        tax.open_expense_button.click()
        wait_for(app, tracker)
        assert tracker.reference.text() == "Small"
    finally:
        window.close()


def test_tax_estimate_refreshes_latest_year_and_mappings_before_opening(app, workspace, monkeypatch):
    expenses = RemoteExpenseStore(workspace)
    supplier = expenses.save_reference("suppliers", "Worksheet Supplier")
    categories = {row["name"]: row["id"] for row in expenses.references("categories")}
    expenses.save(Purchase(
        supplier_id=supplier, reference="Worksheet", expense_date="2025-02-01",
        lines=[ExpenseLine(category_id=categories["OFFICE"], description="Paper", price=Decimal("40"))],
        shipping=Decimal("5"),
    ))
    opened = []
    monkeypatch.setattr(TaxEstimateDialogQt, "exec", lambda dialog: opened.append(dialog.report))
    page = FinanceTaxPage(workspace)
    try:
        page.refresh(2024, date(2025, 3, 1))
        page.refresh(2025, date(2025, 3, 1))
        wait_for(app, page)
        assert page.report.totals == {UNMAPPED: Decimal("45")}
        RemoteFinanceStore(workspace).save_tax_mapping(categories["OFFICE"], "Office expenses")
        page.estimate_button.click()
        wait_for(app, page)
        report, = opened
        assert report.year == 2025 and report.through == "2025-03-01"
        assert report.totals == {"Office expenses": Decimal("40"), UNMAPPED: Decimal("5")}
        dialog = TaxEstimateDialogQt(page, report)
        assert set(dialog.approvals) == {"Office expenses"}
        assert dialog.approvals["Office expenses"].text() == "0"
        dialog.inputs["receipts"].setText("100")
        dialog.inputs["pa_other_income"].setText("0")
        dialog.confirm_scope.setChecked(True)
        assert dialog.calculate()
        dialog.approvals["Office expenses"].setText("41")
        assert dialog.results.rowCount() == 0
        assert not dialog.calculate()
        assert "recorded gross cost" in dialog.status.text()
    finally:
        page.close()


def test_tax_worksheet_validates_invalidates_exports_and_guards_close(app, tmp_path, monkeypatch):
    parent = FinanceTaxPage(None)
    dialog = TaxEstimateDialogQt(parent, TaxReport(2026, "2026-03-15", [], {}, []))
    path = tmp_path / "estimate.csv"
    prompts = []

    def destination(*args):
        prompts.append(args[2])
        return str(path), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", destination)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.No)
    dialog.show()
    try:
        dialog.inputs["receipts"].setText("100000")
        dialog.inputs["pa_other_income"].setText("0")
        dialog.export_button.click()
        assert not prompts
        assert "Confirm" in dialog.status.text()
        dialog.confirm_scope.click()
        assert dialog.calculate()
        assert "INCOMPLETE" in dialog.status.text()
        assert "NOT a combined total" in dialog.status.text()
        dialog.results.sortItems(1, Qt.SortOrder.AscendingOrder)
        assert dialog.results.item(dialog.results.rowCount() - 1, 1).text() == "INCOMPLETE"
        dialog.inputs["local_wages"].setText("0")
        assert dialog.results.rowCount() == 0
        dialog.inputs["eit_percent"].setText("1")
        dialog.inputs["lst"].setText("52")
        dialog.inputs["federal_paid"].setText("1000")
        dialog.export_button.click()
        assert "liability BEFORE credits: $26,750.15" in dialog.status.text()
        assert "balance before credits: $25,750.15" in dialog.status.text()
        assert all(dialog.results.item(i, 1).text() != "INCOMPLETE" for i in range(dialog.results.rowCount()))
        assert prompts == ["tax-estimate-2026.csv"]
        with path.open(encoding="utf-8-sig", newline="") as stream:
            values = {row["Item"]: row["Amount / Value"] for row in csv.DictReader(stream)}
        assert values["Tax year"] == "2026" and values["Tax rules basis year"] == "2025"
        assert values["Combined baseline liability"] == "26750.15"
        assert dialog.exported
        dialog.confirm_scope.click()
        assert not dialog.exported and dialog.results.rowCount() == 0
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        assert dialog.isVisible()
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
        dialog.close_button.click()
        assert not dialog.isVisible()
    finally:
        dialog.done(QDialog.DialogCode.Rejected)
        parent.close()


def test_reconciliation_page_loads_accounts_periods_and_bank_report(app, workspace):
    reconciliation = RemoteReconciliationStore(workspace)
    account_id = reconciliation.add_account("Qt Test Checking", "Checking")
    period_id = reconciliation.save_period(
        account_id, date.today().replace(day=1).isoformat(), date.today().isoformat(),
        "0.00", "0.00", "Qt test statement",
    )
    page = FinancePage(workspace)
    try:
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        panel.refresh()
        wait_for(app, panel)
        assert panel.account.currentData() == account_id
        panel.period.setCurrentIndex(1)
        panel.refresh()
        wait_for(app, panel)
        assert panel.period.currentData() == period_id
        assert panel.report is not None
        assert panel.entries.rowCount() == 0
        assert "0 bank transaction" in panel.summary.text()
    finally:
        page.close()


@pytest.fixture
def supply_statement(workspace, tmp_path):
    reconciliation = RemoteReconciliationStore(workspace)
    account_id = reconciliation.add_account("Qt Reconciliation Checking", "Checking")
    today = date.today()
    starts = today.replace(day=1).isoformat()
    csv_path = tmp_path / "interim.csv"
    csv_path.write_text(
        "Transaction Date,Transaction Description,Amount\n"
        f"{today.isoformat()},QT SUPPLIES,-25.00\n",
        encoding="utf-8",
    )
    preview = parse_interim_statement(csv_path)
    reconciliation.import_csv(
        account_id, preview, csv_path.name, create_period=(starts, today.isoformat(), "", ""),
    )
    expenses = RemoteExpenseStore(workspace)
    supplier = expenses.save_reference("suppliers", "Qt Reconciliation Supplier")
    category = next(row for row in expenses.references("categories") if row["name"] == "MATERIALS")
    purchase = Purchase(
        supplier_id=supplier, expense_date=today.isoformat(), reference="QT-SUP-1",
        lines=[ExpenseLine(category_id=category["id"], description="Shop supplies", price=Decimal("25.00"))],
    )
    expenses.save(purchase)
    return reconciliation, account_id, purchase


def reconciliation_commands(panel):
    return {
        button.text(): {action.text(): action for action in button.menu().actions() if not action.isSeparator()}
        for button in panel.findChildren(QPushButton) if button.menu() is not None
    }


def test_reconciliation_menus_require_a_workspace(app):
    page = FinancePage()
    try:
        panel = page.reconciliation_page
        buttons = [button for button in panel.findChildren(QPushButton) if button.menu() is not None]
        assert buttons and not any(button.isEnabled() for button in buttons)
        menus = reconciliation_commands(panel)
        assert not any(action.isEnabled() for menu in menus.values() for action in menu.values())
    finally:
        page.close()


def test_reconciliation_menus_follow_selection_and_save_notes(app, workspace, supply_statement, monkeypatch, tmp_path):
    store, account, purchase = supply_statement
    page = FinancePage(workspace)
    page.resize(1329, 761)
    page.tabs.setCurrentWidget(page.reconciliation_tab)
    page.show()
    try:
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        commands = reconciliation_commands(panel)
        transaction = commands["Transaction"]
        payments = commands["Payments"]
        assert not any(action.isEnabled() for action in (*transaction.values(), *payments.values()))
        assert commands["Review"]["Review Warnings..."].isEnabled()
        assert commands["Reports"]["Export Statement Review..."].isEnabled()
        assert commands["Bank Setup"]["Bank Rules..."].isEnabled()
        assert commands["Statements"]["Add Statement..."].isEnabled()

        source = panel.board.positions[("Expense", purchase.entity_id)]
        QTest.mouseClick(panel.board.viewport(), Qt.MouseButton.LeftButton, pos=source.center().toPoint())
        assert payments["Mark Source Owner Paid..."].isEnabled()
        assert not payments["Record Invoice Paid..."].isEnabled()
        assert not any(action.isEnabled() for action in transaction.values())
        panel.view_group.button(1).click()
        panel.sources.clearSelection()
        panel.entries.selectRow(0)
        assert not payments["Mark Source Owner Paid..."].isEnabled()
        assert payments["Record Invoice Paid..."].isEnabled()
        assert all(action.isEnabled() for action in transaction.values())
        answers = iter(("Checked receipt", ""))
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: (next(answers), True))
        transaction["Notes / Evidence..."].trigger()
        wait_for_finance_children(app, page)
        period = store.periods(account)[0]["id"]
        assert store.report(period)["entries"][0]["notes"] == "Checked receipt"
        root = setup_document_root(tmp_path / "Finance Documents")
        source = tmp_path / "notice.txt"
        source.write_bytes(b"Bank evidence")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(source), ""))
        monkeypatch.setattr("erp_api.client.locate_document_root", lambda *_: pytest.fail("Desktop folder lookup"))
        panel.entries.selectRow(0)
        transaction["Attach Evidence..."].trigger()
        wait_for_finance_children(app, page)
        entry = store.report(period)["entries"][0]
        assert entry["notes"] == "Checked receipt"
        assert entry["evidence"].endswith(" - Bank evidence - notice.txt")
        assert (root / entry["evidence"]).read_bytes() == source.read_bytes()
        panel.entries.selectRow(0)
        store.annotate(entry["id"], "Newer note", entry["evidence"], entry["token"])
        source.write_bytes(b"Different evidence")
        transaction["Attach Evidence..."].trigger()
        wait_for_finance_children(app, page)
        assert "changed since preview" in panel.status.text()
        current = store.report(period)["entries"][0]
        assert (current["notes"], current["evidence"]) == ("Newer note", entry["evidence"])
        assert (root / entry["evidence"]).read_bytes() == b"Bank evidence"
    finally:
        page.close()


def test_reconciliation_details_slide_over_the_board_without_moving_cards(app, workspace, supply_statement):
    page = FinancePage(workspace)
    page.resize(1329, 761)
    page.tabs.setCurrentWidget(page.reconciliation_tab)
    page.show()
    try:
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        drawer = page.reconciliation_drawer
        viewport = page.reconciliation_tab.viewport()
        board = panel.board
        bounds = board.geometry()
        assert panel.details_button.isVisible() and not drawer.isVisible()
        assert f"{len(panel.report['warnings'])} review note" in panel.details_button.text()
        bank = ("Bank", panel.report["entries"][0]["id"])
        QTest.mouseClick(board.viewport(), Qt.MouseButton.LeftButton, pos=board.positions[bank].center().toPoint())
        app.processEvents()
        assert board.geometry() == bounds and not panel.detail.isVisible()

        animation = drawer.animation
        panel.details_button.click()
        animation.setCurrentTime(animation.duration() // 2)
        halfway = drawer.y()
        assert viewport.height() - drawer.height() < halfway < viewport.height()
        panel.details_button.click()
        assert drawer.y() == halfway
        animation.setCurrentTime(animation.duration() // 4)
        assert drawer.y() > halfway
        panel.details_button.click()
        animation.setCurrentTime(animation.duration())
        app.processEvents()
        assert drawer.geometry().bottom() == viewport.rect().bottom()
        assert panel.detail.isVisible() and "QT SUPPLIES" in panel.detail.text()
        assert panel.summary.isVisible() and panel.report["warnings"][0] in panel.summary.text()
        assert board.geometry() == bounds and board.bank_id == bank[1]

        panel.view_group.button(1).click()
        panel.entries.clearSelection()
        app.processEvents()
        assert not panel.detail.isVisible() and panel.summary.isVisible()
        QTest.keyClick(panel.details_button, Qt.Key.Key_Escape)
        assert QSignalSpy(animation.finished).wait(1000)
        assert not drawer.isVisible() and not panel.details_button.isChecked()
        page.tabs.setCurrentWidget(page.overview_tab)
        assert not panel.details_button.isVisible() and page.status.isVisible()
    finally:
        page.close()


def test_reconciliation_board_suggestions_filter_and_confirm(app, workspace, supply_statement, monkeypatch):
    store, account, purchase = supply_statement
    period = store.periods(account)[0]["id"]
    opened = []
    page = FinancePage(workspace, open_source=lambda *record: opened.append(record))
    page.resize(1200, 800)
    page.tabs.setCurrentWidget(page.reconciliation_tab)
    page.show()
    try:
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        board = panel.board
        source = ("Expense", purchase.entity_id)
        bank = ("Bank", panel.report["entries"][0]["id"])
        assert board.isVisible() and not panel.entries.isVisible()
        panel.filter.setText("QT SUPPLIES")
        assert set(board.positions) == {bank, source}
        assert [link.state for link in board.links] == ["amount"]
        panel.show_suggestions.click()
        assert not board.links and set(board.positions) == {bank}
        panel.show_suggestions.click()
        prompts = []
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: (kwargs["text"], True))
        monkeypatch.setattr(
            QMessageBox, "question", lambda _, title, *args: prompts.append(title) or QMessageBox.StandardButton.No,
        )
        line = board.links[0].path
        QTest.mouseClick(board.viewport(), Qt.MouseButton.LeftButton, pos=line.pointAtPercent(.04).toPoint())
        wait_for_finance_children(app, page)
        assert prompts == ["Confirm Link"] and not store.report(period)["entries"][0]["allocations"]
        assert panel.selected_bank_id == bank[1] and panel.selected_source == source
        assert panel.link_button.isEnabled()

        store.save_payee_rule(None, "QT SUPPLIES", "Supplier", purchase.supplier_id, True)
        panel.refresh()
        wait_for(app, panel)
        strong, = board.links
        assert strong.state == "strong" and "Payee hint + amount" in strong.tip
        panel.view_group.button(1).click()
        assert panel.entries.isVisible() and not board.isVisible()
        assert panel.entries.currentRow() == panel.sources.currentRow() == 0
        assert panel.sources.item(0, 6).text() == "Payee hint + amount"
        panel.view_group.button(0).click()
        app.processEvents()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        QTest.mouseClick(board.viewport(), Qt.MouseButton.LeftButton, pos=strong.badge.center().toPoint())
        wait_for_finance_children(app, page)
        assert store.report(period)["entries"][0]["status"] == "Matched"
        assert [link.state for link in board.links] == ["matched"]
        panel.show_suggestions.click()
        panel.filter.setText("no text matches this")
        assert set(board.positions) == {bank, source}
        QTest.mouseClick(board.viewport(), Qt.MouseButton.LeftButton, pos=board.viewport().rect().center())
        assert not board.positions
        panel.filter.setText("QT SUPPLIES")
        assert set(board.positions) == {bank, source}
        assert board.positions[bank].top() == board.positions[source].top()
        pos = board.positions[source].center().toPoint()
        QTest.mouseClick(board.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        QTest.mouseDClick(board.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        assert opened == [source]
    finally:
        page.close()


def test_reconciliation_board_drag_rechecks_source_and_shows_partial_and_changed_links(
    app, workspace, supply_statement, monkeypatch,
):
    store, account, purchase = supply_statement
    period = store.periods(account)[0]["id"]
    expenses = RemoteExpenseStore(workspace)
    page = FinancePage(workspace)
    page.resize(1200, 800)
    page.tabs.setCurrentWidget(page.reconciliation_tab)
    page.show()
    try:
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        board = panel.board
        source = ("Expense", purchase.entity_id)
        bank = ("Bank", panel.report["entries"][0]["id"])

        def drag(first, last):
            start, end = (board.positions[key].center().toPoint() for key in (first, last))
            QTest.mousePress(board.viewport(), Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(board.viewport(), end)
            QTest.mouseRelease(board.viewport(), Qt.MouseButton.LeftButton, pos=end)
            wait_for_finance_children(app, page)

        purchase.reference = "Edited since display"
        expenses.save(purchase)
        prompts = []
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: (prompts.append(args[1]) or "10.00", True))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        drag(bank, source)
        assert "changed since it was displayed" in panel.status.text()
        assert not prompts and not store.report(period)["entries"][0]["allocations"]
        panel.refresh()
        wait_for(app, panel)
        drag(source, bank)
        assert prompts == ["Allocation Amount"]
        assert [link.state for link in board.links] == ["partial"]
        assert store.report(period)["entries"][0]["allocations"][0]["amount"] == "10.00"
        purchase.reference = "Edited after allocation"
        expenses.save(purchase)
        panel.refresh()
        wait_for(app, panel)
        assert [link.state for link in board.links] == ["changed"]
        drag(bank, source)
        assert "A linked source changed" in panel.status.text() and prompts == ["Allocation Amount"]
    finally:
        page.close()


def test_reconciliation_board_reveals_filtered_deposit_and_offers_payment_separately(
    app, workspace, tmp_path, monkeypatch,
):
    store = RemoteReconciliationStore(workspace)
    account = store.add_account("Deposit account", "Checking")
    csv_path = tmp_path / "deposits.csv"
    csv_path.write_text(
        "Transaction Date,Transaction Description,Amount\n"
        "2026-01-20,Customer deposit,100.00\n2026-01-19,Other transaction,45.00\n", encoding="utf-8",
    )
    store.import_csv(
        account, parse_interim_statement(csv_path), csv_path.name, create_period=("2026-01-01", "2026-01-31", "", ""),
    )
    period = store.periods(account)[0]["id"]
    deposit = store.report(period)["entries"][1]
    po = PurchaseOrder(po_number="DEP-PO", customer="Deposit customer", date_received="2026-01-01")
    po.add_line_item("Part", "A", 4, "2026-01-10", unit_price=25)
    po = workspace.save_purchase_order(po)
    invoice = Invoice(invoice_number="DEP-1", date="2026-01-10", customer=po.customer,
                      purchase_order_id=po.entity_id, customer_po_number=po.po_number, terms="NET30")
    invoice.add_line_item(po.line_items[0].entity_id, "Part", "A", 4, 25)
    invoice = workspace.save_invoice(invoice)
    page = FinancePage(workspace)
    page.resize(1200, 800)
    page.tabs.setCurrentWidget(page.reconciliation_tab)
    page.show()
    try:
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        panel.filter.setText("not a match")
        panel.open_transaction(deposit["id"])
        wait_for(app, panel)
        assert panel.entries.rowCount() == 1 and panel.entries.currentRow() == 0
        assert panel.board.bank_id == deposit["id"] and "Customer deposit" in panel.detail.text()
        prompts = []

        def confirm(_parent, title, *args):
            prompts.append(title)
            return QMessageBox.StandardButton.Yes if title == "Confirm Link" else QMessageBox.StandardButton.No

        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: (kwargs["text"], True))
        monkeypatch.setattr(QMessageBox, "question", confirm)
        link, = panel.board.links
        QTest.mouseClick(panel.board.viewport(), Qt.MouseButton.LeftButton, pos=link.badge.center().toPoint())
        wait_for_finance_children(app, page)
        assert prompts == ["Confirm Link", "Explicit Invoice Payment"]
        assert store.report(period)["entries"][1]["status"] == "Matched"
        assert not workspace.invoice(invoice.entity_id).paid_date
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        reconciliation_commands(panel)["Payments"]["Record Invoice Paid..."].trigger()
        wait_for_finance_children(app, page)
        assert workspace.invoice(invoice.entity_id).paid_date == deposit["date"]
    finally:
        page.close()


def test_reconciliation_board_scrolled_refund_bypasses_unrelated_debit_and_delivery(app):
    board = ReconciliationBoard()
    board.resize(800, 260)
    entry = dict(date="2026-01-20", status="Unresolved", description="Bank", allocations=[], outside_expense_links=[])
    refund = dict(kind="Expense", date="2026-01-18", reference="Credit", description="Shop", state="open",
                  total=Decimal("-25"), remaining=Decimal("25"), po="")
    delivery = dict(kind="Delivery", po_number="PO1", customer="Example", part_number="Part", invoiced=0, quantity=1)
    entries, sources = [], []
    for index in range(5):
        entries.extend([dict(entry, id=f"d{index}", amount="-10"), dict(entry, id=f"c{index}", amount="25")])
        sources.extend([dict(refund, id=f"r{index}"), dict(delivery, id=f"p{index}")])
    board.set_records(entries, sources, [dict(bank_id="c4", source="Expense", source_id="r4", confidence="amount")])
    requested = []
    board.selectionRequested.connect(board.set_selection)
    board.linkRequested.connect(lambda: requested.append((board.bank_id, board.source)))
    board.show()
    try:
        app.processEvents()
        board.reveal(("Delivery", "p4"))
        offset = QPointF(board.horizontalScrollBar().value(), board.verticalScrollBar().value())
        assert offset.x() > 0 and offset.y() > 0
        link, = board.links
        debit = board.positions[("Bank", "d4")]
        assert not any(debit.contains(link.path.pointAtPercent(i / 100)) for i in range(101))
        QTest.mouseClick(board.viewport(), Qt.MouseButton.LeftButton, pos=(link.badge.center() - offset).toPoint())
        assert requested == [("c4", ("Expense", "r4"))]
        bank = board.positions[("Bank", "c4")].center() - offset
        po = board.positions[("Delivery", "p4")].center() - offset
        QTest.mousePress(board.viewport(), Qt.MouseButton.LeftButton, pos=bank.toPoint())
        QTest.mouseRelease(board.viewport(), Qt.MouseButton.LeftButton, pos=po.toPoint())
        assert len(requested) == 1
    finally:
        board.close()


def test_reconciliation_link_review_and_report_exports_use_workspace_api(
    app, workspace, tmp_path, monkeypatch, supply_statement,
):
    reconciliation, account_id, purchase = supply_statement
    today = date.today()
    setup_document_root(tmp_path / "Finance Documents")
    receipt = tmp_path / "receipt.txt"
    receipt.write_bytes(b"Saved supplier receipt")
    purchase.receipt = workspace.file_receipt(receipt, today.isoformat(), "Qt Reconciliation Supplier")
    RemoteExpenseStore(workspace).save(purchase)
    page = FinancePage(workspace)
    try:
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        panel.refresh_calendar(today.year, today.month)
        wait_for(app, panel)
        assert panel.report is not None
        assert panel.report["warnings"]
        panel.view_group.button(1).click()
        panel.entries.selectRow(0)
        row = next(
            index for index in range(panel.sources.rowCount())
            if panel.sources.item(index, 0).data(Qt.ItemDataRole.UserRole)
            and panel.sources.item(index, 0).data(Qt.ItemDataRole.UserRole)[1] == purchase.entity_id
        )
        assert panel.sources.item(row, 6).text() == "Amount match"
        panel.sources.selectRow(row)
        assert panel.link_button.isEnabled()
        prompts = []
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: (prompts.append(args[1]) or "25.00", True))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        panel.link_button.click()
        wait_for_finance_children(app, page)
        linked = reconciliation.report(reconciliation.periods(account_id)[0]["id"])["entries"][0]
        assert [(item["source"], item["source_id"], item["amount"]) for item in linked["allocations"]] == [
            ("Expense", purchase.entity_id, "25.00"),
        ]
        assert prompts == ["Allocation Amount"]
        assert "Source linked" in panel.status.text()

        panel.period.setCurrentIndex(1)
        wait_for(app, panel)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *args: pytest.fail("Interim statement must not prompt to review."),
        )
        reconciliation_commands(panel)["Review"]["Mark Statement Reviewed..."].trigger()
        assert "Balance verification pending" in panel.status.text()
        assert not reconciliation.report(reconciliation.periods(account_id)[0]["id"])["period"]["reviewed_hash"]

        export_path = tmp_path / "bank-review.csv"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(export_path), ""))
        page.tabs.setCurrentWidget(page.reconciliation_tab)
        page.export_button.click()
        wait_for_finance_children(app, page)
        with export_path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        assert any(row[0] == "MATCH_DETAIL_NOT_ADDITIONAL_MONEY" for row in rows)

        monkeypatch.setattr("erp_api.client.locate_document_root", lambda *_: pytest.fail("Desktop folder lookup"))
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
        opened = []
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        reconciliation_commands(panel)["Reports"]["Interactive Report..."].trigger()
        wait_for_finance_children(app, page)
        generated, = tmp_path.glob("Reconciliation */report.html")
        assert [Path(value) for value in opened] == [generated]
        assert "Receipt</a>" in generated.read_text(encoding="utf-8")
        copied, = (generated.parent / "documents").iterdir()
        assert copied.read_bytes() == receipt.read_bytes()
        assert (generated.parent / "printable.pdf").is_file()
    finally:
        page.close()


def test_reconciliation_review_confirms_a_balanced_complete_statement(app, workspace, monkeypatch):
    reconciliation = RemoteReconciliationStore(workspace)
    account_id = reconciliation.add_account("Qt Review Checking", "Checking")
    today = date.today()
    starts = today.replace(day=1).isoformat()
    reconciliation.save_period(
        account_id, starts, today.isoformat(), "100.00", "100.00", "Verified statement",
    )
    page = FinancePage(workspace)
    try:
        page.tabs.setCurrentWidget(page.reconciliation_tab)
        wait_for_finance_children(app, page)
        panel = page.reconciliation_page
        panel.refresh_calendar(today.year, today.month)
        wait_for(app, panel)
        assert Decimal(panel.report["statements"][0]["difference"]) == 0
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        reconciliation_commands(panel)["Review"]["Mark Statement Reviewed..."].trigger()
        wait_for_finance_children(app, page)
        period = reconciliation.periods(account_id)[0]
        assert reconciliation.report(period["id"])["period"]["reviewed_hash"]
        assert "Statement marked reviewed" in panel.status.text()
    finally:
        page.close()


def test_reconciliation_layout_fits_1000_pixel_shell(app, workspace, tmp_path):
    window = MasterQtShell(
        session=WorkspaceSession(workspace, FULL_ACCESS, "Finance reconciliation layout"),
        settings=QSettings(str(tmp_path / "finance-reconciliation.ini"), QSettings.Format.IniFormat),
    )
    window.resize(1000, 600)
    window.show()
    try:
        assert window.open_module("finance")
        page = window.stack.currentWidget()
        wait_for_finance_children(app, page)
        page.tabs.setCurrentWidget(page.reconciliation_tab)
        app.processEvents()
        assert page.reconciliation_tab.horizontalScrollBar().maximum() == 0
        panel = page.reconciliation_page
        for button in panel.findChildren(QPushButton):
            if button.isVisible():
                assert button.mapTo(panel, button.rect().bottomLeft()).y() < panel.board.y()
        panel.summary.setText("\n".join(f"Statement {index}" for index in range(60)))
        panel.details_button.click()
        drawer = page.reconciliation_drawer
        drawer.animation.setCurrentTime(drawer.animation.duration())
        app.processEvents()
        assert drawer.verticalScrollBar().maximum() > 0
        window.resize(1200, 700)
        app.processEvents()
        viewport = page.reconciliation_tab.viewport()
        assert drawer.width() == viewport.width()
        assert drawer.geometry().bottom() == viewport.rect().bottom()
        assert drawer.height() <= viewport.height() // 2
        assert page.reconciliation_tab.horizontalScrollBar().maximum() == 0
    finally:
        window.close()


def test_ledger_manual_journal_report_reversal_and_pdf_export(app, workspace, monkeypatch, tmp_path):
    roles = {row["system_role"]: row["id"] for row in RemoteFinanceStore(workspace).accounts() if row["system_role"]}
    today = date.today().isoformat()
    page = FinancePage(workspace, period_actor="Tester")
    try:
        wait_for_finance_children(app, page)
        ledger = page.ledger_page
        assert not ledger.account.isEnabled() and not ledger.reverse_button.isEnabled()
        ledger.start.setText("2026-13-01")
        ledger.refresh_button.click()
        assert ledger.status.text() == "Ledger Report Failed: Choose dates in YYYY-MM-DD format."
        assert ledger.table.rowCount() == 0
        ledger.start.setText("2026-01-01")
        seen = []

        def journal(dialog):
            (debit_account, debit, _credit, detail), (credit_account, _debit, credit, _detail) = dialog.line_rows
            debit_account.setCurrentIndex(debit_account.findData(roles["other_expense"]))
            credit_account.setCurrentIndex(credit_account.findData(roles["owner_contributions"]))
            debit.setText("1.234")
            credit.setText("$1,234.50")
            dialog.post_button.click()
            seen.append(dialog.status.text())
            debit.setText("1,234.50")
            detail.setText("Shop supplies")
            dialog.memo.setText("Qt journal")
            dialog.post_button.click()
            wait_for(app, dialog)

        monkeypatch.setattr(ManualJournalDialog, "exec", journal)
        ledger.journal_button.click()
        wait_for(app, ledger)
        assert "at most two decimals" in seen[0]
        assert ledger.status.text().startswith("Posted journal entry ")

        ledger.report.setCurrentText("Profit & Loss")
        wait_for(app, ledger)
        assert ledger.report_title == f"Cash-Basis Profit & Loss: 2026-01-01 through {today}"
        assert ledger.summary.text() == "Income $0.00  |  Expenses $1,234.50  |  Net -$1,234.50"

        ledger.report.setCurrentText("General Ledger")
        wait_for(app, ledger)
        assert ledger.account.isEnabled()
        ledger.account.setCurrentIndex(ledger.account.findData(roles["other_expense"]))
        wait_for(app, ledger)
        assert ledger.headers == ("Date", "Entry ID", "Memo / Detail", "Debit", "Credit", "Running Balance")
        assert ledger.rows[0][2:] == ["Shop supplies", "$1,234.50", "$0.00", "$1,234.50"]
        assert ledger.table.item(0, 3).textAlignment() & Qt.AlignmentFlag.AlignRight.value
        assert ledger.summary.text() == "Ending balance for selected period: $1,234.50"
        entry_id = ledger.rows[0][1]
        ledger.table.selectRow(0)
        assert ledger.reverse_button.isEnabled()
        prompts = []
        monkeypatch.setattr(
            QInputDialog, "getText", lambda *args, **kwargs: prompts.append(kwargs["text"]) or ("Undo supplies", True),
        )
        monkeypatch.setattr(
            QMessageBox, "question", lambda *args: prompts.append(args[2]) or QMessageBox.StandardButton.Yes,
        )
        ledger.reverse_button.click()
        wait_for(app, ledger)
        assert prompts == ["Reverse Shop supplies", f"Create a reversing entry dated {today} for {entry_id}?"]
        assert ledger.status.text().startswith("Posted reversing entry ")
        assert [row[3:] for row in ledger.rows] == [
            ["$1,234.50", "$0.00", "$1,234.50"], ["$0.00", "$1,234.50", "$0.00"],
        ]
        assert ledger.summary.text() == "Ending balance for selected period: $0.00"
        assert not ledger.reverse_button.isEnabled()

        path = tmp_path / "ledger.pdf"
        defaults = []
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: defaults.append(args[2]) or (str(path), ""))
        page.tabs.setCurrentWidget(page.ledger_tab)
        page.export_button.click()
        wait_for(app, ledger)
        assert defaults[0].endswith(f"ledger-{today}.pdf")
        assert path.read_bytes().startswith(b"%PDF")
        assert ledger.status.text() == f"Ledger report exported: {path}"
    finally:
        page.close()


def test_ledger_cash_posting_preview_posts_only_verified_candidates(app, workspace, monkeypatch):
    expenses = RemoteExpenseStore(workspace)
    supplier_id = expenses.save_reference("suppliers", "Ledger Test Supplier")
    category_id = next(row["id"] for row in expenses.references("categories") if row["name"] == "MATERIALS")
    today = date.today().isoformat()
    for reference, paid_from in (("GL-BANK", BUSINESS_FUNDS), ("GL-OWNER", OWNER_FUNDS)):
        expenses.save(Purchase(
            supplier_id=supplier_id, expense_date=today, reference=reference, paid_from=paid_from,
            lines=[ExpenseLine(category_id=category_id, description="Ledger material", price=Decimal("25.00"))],
        ))
    page = FinancePage(workspace)
    try:
        wait_for_finance_children(app, page)
        ledger = page.ledger_page
        seen = {}
        shown = []
        monkeypatch.setattr(QMessageBox, "information", lambda *args: shown.append(args[2]))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)

        def review(dialog):
            seen["tabs"] = [dialog.tabs.tabText(index) for index in range(dialog.tabs.count())]
            seen["candidate"] = [dialog.candidates.item(0, column).text() for column in range(4)]
            seen["issue"] = dialog.issues.item(0, 2).text()
            dialog.candidates.cellDoubleClicked.emit(0, 1)
            dialog.post_button.click()
            wait_for(app, dialog)

        monkeypatch.setattr(CashPostingDialog, "exec", review)
        ledger.postings_button.click()
        wait_for(app, ledger)
        assert seen["tabs"] == ["Postable (1)", "Needs Review (1)"]
        assert seen["candidate"] == [today, "owner_expense", "Owner-funded expense: GL-OWNER", "$25.00"]
        assert seen["issue"] == "No confirmed bank payment; held for review."
        assert "Owner-funded payment: Debit $0.00 / Credit $25.00" in shown[0]
        assert ledger.status.text() == "Posted 1 entries. 1 item(s) still need review."
    finally:
        page.close()


def test_ledger_period_close_shows_lock_and_only_admins_reopen(app, workspace, monkeypatch):
    today = date.today()
    year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    starts = f"{year:04d}-{month:02d}-01"
    with database.open_connection() as connection:
        ensure_schema(connection)
        close_accounting_period(
            connection, starts, f"{starts[:8]}{calendar.monthrange(year, month)[1]:02d}", "Admin", "test-snapshot",
        )
    page = FinancePage(workspace, period_actor="Operator", can_reopen_periods=False)
    try:
        wait_for_finance_children(app, page)
        ledger = page.ledger_page
        seen = []

        def inspect(dialog):
            wait_for(app, dialog)
            seen.append((dialog.status.text(), dialog.close_button.isEnabled(), dialog.reopen_button.isEnabled()))
            dialog.month.setCurrentIndex(month % 12)
            seen.append((dialog.status.text(), dialog.close_button.isEnabled(), dialog.reopen_button.isEnabled()))

        monkeypatch.setattr(PeriodCloseDialogQt, "exec", inspect)
        ledger.period_close()
        assert seen[0][0].startswith(f"{starts[:7]} is CLOSED since ") and seen[0][0].endswith(" by Admin.")
        assert seen[0][1:] == (False, False)
        assert seen[1] == ("Check readiness for the selected month.", False, False)

        page.can_reopen_periods = True
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("Correct a source record", True))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)

        def reopen(dialog):
            wait_for(app, dialog)
            seen.append(dialog.reopen_button.isEnabled())
            dialog.reopen_button.click()
            wait_for(app, dialog)
            seen.append((dialog.status.text(), dialog.details.toPlainText()))

        monkeypatch.setattr(PeriodCloseDialogQt, "exec", reopen)
        ledger.period_close()
        assert seen[2] is True
        assert seen[3][0] == f"{starts[:7]} is not ready to close."
        assert "Reopened by Operator: Correct a source record" in seen[3][1]
        assert RemoteFinanceStore(workspace).period_close_readiness(year, month)["closed"] is None
    finally:
        page.close()


def test_ledger_opening_balances_preview_confirm_and_locked_view(app, workspace, monkeypatch):
    page = FinancePage(workspace, period_actor="Owner")
    try:
        wait_for_finance_children(app, page)
        ledger = page.ledger_page
        assert "Opening balances are unverified for " in ledger.note.text()
        seen = {}
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)

        def add_account(dialog):
            dialog.name.setText("Qt Savings")
            dialog.add_button.click()
            wait_for(app, dialog)

        def enter(dialog):
            dialog.add_account_button.click()
            identity = next(row["id"] for row in dialog.accounts if row["name"] == "Qt Savings")
            dialog.amounts[identity].setText("125.00")
            dialog.preview_button.click()
            wait_for(app, dialog)
            seen["before"] = dialog.confirm_button.isEnabled()
            dialog.authorized.setChecked(True)
            seen["after"] = dialog.confirm_button.isEnabled()
            table = dialog.preview_table
            seen["rows"] = [[table.item(row, 1).text(), table.item(row, 2).text(), table.item(row, 3).text(),
                             table.item(row, 4).text()] for row in range(table.rowCount())]
            seen["summary"] = dialog.summary.text()
            dialog.confirm_button.click()
            wait_for(app, dialog)

        monkeypatch.setattr(_AddOpeningAccountDialog, "exec", add_account)
        monkeypatch.setattr(OpeningBalancesDialogQt, "exec", enter)
        ledger.opening_button.click()
        wait_for(app, ledger)
        assert (seen["before"], seen["after"]) == (False, True)
        assert ["$125.00", "$125.00", "", "Opening journal line"] in seen["rows"]
        assert seen["rows"][-1] == ["Balancing amount", "", "$125.00", "Equity offset"]
        assert seen["summary"].startswith("Debits $125.00  |  Credits $125.00  |  1 account(s) entered")
        assert ledger.status.text().startswith("Balances were recorded. Journal entry ")
        assert "Qt Savings" not in ledger.note.text()

        locked = {}

        def view(dialog):
            locked["button"] = (dialog.confirm_button.text(), dialog.confirm_button.isEnabled())
            locked["editable"] = any(editor.isEnabled() for editor in dialog.amounts.values())
            locked["summary"] = dialog.summary.text()

        monkeypatch.setattr(OpeningBalancesDialogQt, "exec", view)
        ledger.opening_button.click()
        wait_for(app, ledger)
        assert locked["button"] == ("Already Confirmed", False)
        assert locked["editable"] is False
        confirmed_on = RemoteFinanceStore(workspace).confirmed_opening_balances()[0]["confirmed_at"][:10]
        assert locked["summary"].startswith(f"Opening balances were confirmed by Owner on {confirmed_on}.")
    finally:
        page.close()
