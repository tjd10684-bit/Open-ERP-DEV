import json
import os
import time
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDate, QSettings, Qt
from PySide6.QtGui import QContextMenuEvent, QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QGroupBox, QInputDialog, QLineEdit, QMenu, QMessageBox, QTreeWidget,
)

from customer_registry.customer_model import Contact, Customer
from employee_registry.persistence import Employee, EmployeeStore
from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer
from erp_api.access import FULL_ACCESS, Access
from master_qt import generated_files
from master_qt.connection import WorkspaceSession
from master_qt.date_field import DateField
from master_qt.quote_builder import QuoteBuilderPage
from master_qt.quote_history import QuoteHistoryDialog
from master_qt.shell import MasterQtShell
from master_qt.widgets import RecordPicker
from part_builder.operation_rates import OperationRate
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from qms_common import database, document_store, inflation
from qms_common.company_profile import CompanyProfile
from qms_common.database import create_database_file
from qms_common.theme import LIGHT
from quote_builder.followup import default_follow_up_date
from quote_builder.margin import MARGIN_FILLS, MarginLimits
from quote_builder.persistence import QuoteSettingsStore, QuoteStore
from quote_builder.quote_model import QuantityTier, Quote, default_requested_date


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "workspace.sqlite3"))
    root = document_store.setup_document_root(tmp_path / "ERP Documents")
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files.GeneratedFilesDialog, "show", lambda self: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token), root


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
            "Customer / Quote Info", "Part Build", "Quantity && Pricing", "Quote Lines",
        }
        assert isinstance(page.requested_date, DateField) and page.requested_date.clearable
        assert all(not button.isEnabled() for button in page.actions.values())
        window.open_module("part_builder")
        window.go_back()
        assert window.stack.currentWidget() is page
        window.dark_mode_action.trigger()
        assert window.theme_mode == LIGHT
        window.resize(1000, 600)
        app.processEvents()
        assert page.widget().width() <= page.viewport().width()
    finally:
        window.close()


def test_quote_preserves_saved_prices_until_explicit_save(app, tmp_path, monkeypatch):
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
            assert not page.fields["quote_number"].isReadOnly()
            assert page.actions["Save"].isEnabled()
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
            page.quantity.setValue(7)
            page.actions["Add to Quote"].click()
            page.actions["Save"].click()
            wait_for(app, lambda: not page.busy)
            saved = client.quote(quote.entity_id)
            assert [(item.quantity, item.price_each) for item in saved.line_items] == [(5, 19), (10, 0), (7, 17.25)]
            assert not page.dirty
            page.lines.selectRow(0)
            page.lines.clearSelection()
            assert not page.actions["Override Price..."].isEnabled()
            page.lines.selectAll()
            assert not page.actions["Override Price..."].isEnabled()
            monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
            page.actions["Remove Line"].click()
            assert page.lines.rowCount() == 3
            monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Discard)
            page.actions["Restore Calculated"].click()
            assert [item.price_each for item in page.quote.line_items] == [17.25, 14.75, 17.25]
            assert not any(item.price_overridden for item in page.quote.line_items)
        finally:
            window.close()


def test_zero_override_and_no_quote_prompt_before_changing_the_selected_line(app, workspace, monkeypatch):
    client, _ = workspace
    quote = Quote(quote_number="Decline", part_number="P-1", value_add_cost_snapshot=10)
    quote.add_line_item(5)
    quote.add_line_item(10)
    saved = client.save_quote(quote, as_new=True)
    page = QuoteBuilderPage(client)
    prices = iter(["0.00", "0", "12.50"])
    monkeypatch.setattr("master_qt.quote_builder.edit_fields", lambda *args: [next(prices)])
    prompts = []
    answers = iter([("", False), ("Cannot hold tolerance", True), ("Out of scope", True)])

    def reason(parent, title, prompt, *, text):
        prompts.append((title, prompt, text))
        return next(answers)

    monkeypatch.setattr(QInputDialog, "getText", reason)
    try:
        page.load_quote(saved.entity_id)
        wait_for(app, lambda: not page.busy)
        page.lines.selectRow(1)
        before = page.quote.to_dict()
        page.actions["Override Price..."].click()
        assert len(prompts) == 1 and prompts[0][0] == "No Quote Reason"
        assert "P-1" in prompts[0][1] and "line 2" in prompts[0][1]
        assert not page.dirty and page.quote.to_dict() == before

        page.actions["Override Price..."].click()
        assert page.lines.item(1, 5).text() == "No Quote"
        assert page.lines.item(1, 6).text() == "Cannot hold tolerance"
        page.actions["No Quote..."].click()
        assert prompts[-1][2] == "Cannot hold tolerance"
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        first, second = client.quote(saved.entity_id).line_items
        assert not first.is_no_quote and second.is_no_quote and second.no_quote_reason == "Out of scope"

        page.lines.selectRow(1)
        page.actions["Override Price..."].click()
        assert len(prompts) == 3
        assert page.lines.item(1, 3).text() == "12.50" and not page.lines.item(1, 6).text()
        page.lines.selectAll()
        assert not page.actions["No Quote..."].isEnabled()
    finally:
        page.close()


def test_quantity_crossing_four_digit_total_keeps_pricing_and_lines_in_place(app, workspace, tmp_path):
    client, _ = workspace
    quote = client.save_quote(Quote(
        quote_number="Layout", part_number="P", value_add_cost_snapshot=19.90, non_value_add_cost_snapshot=5.17,
    ), as_new=True)
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Shop"),
        settings=QSettings(str(tmp_path / "theme.ini"), QSettings.Format.IniFormat),
    )
    window.resize(1600, 850)
    window.setFont(QFont("Segoe UI", 9))
    window.show()
    try:
        window.open_module("quote_builder")
        page = window.stack.currentWidget()
        page.load_quote(quote.entity_id)
        wait_for(app, lambda: not page.busy)
        part_width, pricing_width = page.splitter.sizes()
        assert abs(part_width - pricing_width) <= 1

        def layout_at(quantity, total):
            page.quantity.setValue(quantity)
            QTest.qWait(20)
            assert total in page.preview.text()
            return (page.pricing.geometry(), page.quantity.geometry(), page.lines.parentWidget().geometry(),
                    page.verticalScrollBar().maximum(), page.pricing.verticalScrollBar().maximum())

        before = layout_at(26, "$975.00 total")
        assert layout_at(27, "$1,012.50 total") == before
        assert layout_at(26, "$975.00 total") == before
        assert page.pricing.verticalScrollBar().maximum() == 0
    finally:
        window.close()


def test_pricing_menu_and_typed_quantity_use_the_intended_tier(app, workspace, monkeypatch):
    client, _ = workspace
    quote = client.save_quote(Quote(
        quote_number="Tiers", part_number="P", value_add_cost_snapshot=10,
        quantity_tiers=[QuantityTier(5, 50), QuantityTier(10, 25)],
    ), as_new=True)
    page = QuoteBuilderPage(client)
    page.resize(1000, 800)
    page.show()
    table = page.pricing
    viewport = table.viewport()

    def open_menu(row=None, *, keyboard=False):
        pos = table.visualItemRect(table.item(row, 0)).center() if row is not None else viewport.rect().center()
        reason = QContextMenuEvent.Reason.Keyboard if keyboard else QContextMenuEvent.Reason.Mouse
        app.sendEvent(viewport, QContextMenuEvent(reason, pos, viewport.mapToGlobal(pos)))
        menu = app.activePopupWidget()
        assert isinstance(menu, QMenu)
        return menu

    def choose(menu, name):
        action = next(action for action in menu.actions() if action.text() == name)
        assert action.isEnabled()
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
        app.processEvents()

    try:
        page.load_quote(quote.entity_id)
        wait_for(app, lambda: not page.busy)
        table.setFocus()
        table.selectRow(0)
        monkeypatch.setattr("master_qt.quote_builder.edit_fields", lambda *args: ["10", "40"])
        choose(open_menu(1), "Edit Tier...")
        assert [(tier.quantity, tier.markup_percent) for tier in page.quote.quantity_tiers] == [(5, 50), (10, 40)]
        assert page.quantity.value() == 10
        # The offscreen platform deactivates the window when the popup closes.
        page.activateWindow()
        app.processEvents()
        QTest.mouseClick(page.quantity.lineEdit(), Qt.MouseButton.LeftButton)
        app.processEvents()
        QTest.keyClicks(page.quantity, "1000")
        assert page.quantity.value() == 1000
        assert "$14,000.00 total" in page.preview.text()
        page.actions["Add to Quote"].click()
        choose(open_menu(0, keyboard=True), "Remove Tier")
        assert [tier.quantity for tier in page.quote.quantity_tiers] == [5]
        choose(open_menu(0), "Remove Tier")
        assert not page.actions["Add to Quote"].isEnabled()
        assert not page.actions["Markup Reference..."].isEnabled()
        menu = open_menu()
        assert [a.text() for a in menu.actions() if a.isEnabled() and not a.isSeparator()] == ["Add Tier..."]
        monkeypatch.setattr("master_qt.quote_builder.edit_fields", lambda *args: ["25", "20"])
        choose(menu, "Add Tier...")
        assert page.quantity.value() == 25 and page.actions["Add to Quote"].isEnabled()
        assert [(line.quantity, line.price_each) for line in page.quote.line_items] == [(1000, 14)]
    finally:
        page.close()


def test_new_quote_uses_registry_choices_and_preserves_manual_entries(app, workspace, tmp_path, monkeypatch):
    client, _ = workspace
    employee = client.save_employee(Employee(name="Sales Staff", employee_number="E-1"))
    client.save_quote(Quote(quote_number="Earlier", salesperson_id=employee.entity_id), as_new=True)
    company = client.save_customer(Customer(name="Current", customer_code="CU", contacts=[
        Contact(name="Buyer"), Contact(name="Former", inactive=True),
    ]), as_new=True)
    client.save_customer(Customer(name="Retired", inactive=True), as_new=True)
    client.save_customer(Customer(name="Supplier", is_customer=False, is_supplier=True), as_new=True)
    access = Access(permissions=frozenset({"quote_builder"}))
    window = MasterQtShell(
        session=WorkspaceSession(client, access, "Shop"),
        settings=QSettings(str(tmp_path / "theme.ini"), QSettings.Format.IniFormat),
    )
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Discard)
    window.resize(1000, 600)
    window.show()
    try:
        window.open_module("quote_builder")
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        assert page.horizontalScrollBar().maximum() == 0
        assert not any(action.isEnabled() for action in window.module_menus["quote_builder"].actions())
        assert page.is_new and not page.dirty and not page.fields["customer"].isReadOnly()
        assert page.fields["salesperson"].text() == "Sales Staff"
        assert page.requested_date.date().toString("yyyy-MM-dd") == default_requested_date()
        assert not page.actions["Generate Quote"].isEnabled()
        customers = page.customer_combo
        customers.setFocus()
        customers.showPopup()
        wait_for(app, lambda: not customers.busy)
        assert customers.count() == 1 and not page.dirty
        QTest.keyClick(customers.view(), Qt.Key.Key_Down)
        QTest.keyClick(customers.view(), Qt.Key.Key_Return)
        assert page.fields["customer_code"].text() == "CU"
        people = page.requested_by_combo
        people.refresh()
        wait_for(app, lambda: not people.busy)
        assert [people.itemText(i) for i in range(people.count())] == ["Buyer"]
        people.setEditText("One-off requester")
        company.contacts[0].name = "New buyer"
        client.save_customer(company)
        people.refresh()
        wait_for(app, lambda: not people.busy)
        assert people.itemText(0) == "New buyer" and people.currentText() == "One-off requester"
        people.refresh()
        customers.setEditText("Walk-in")
        wait_for(app, lambda: not people.busy)
        assert not people.count() and not page.fields["customer_code"].text()
        page.fields["quote_number"].setText("Draft 1")
        page.fields["quote_number"].setFocus()
        QTest.keyClick(page.fields["quote_number"], Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: not page.busy)
        saved = client.quote(page.quote.entity_id)
        assert (saved.customer, saved.requested_by, saved.salesperson_id) == (
            "Walk-in", "One-off requester", employee.entity_id,
        )
        customers.refresh()
        wait_for(app, lambda: not customers.busy)
        assert customers.currentText() == "Walk-in" and not page.dirty
    finally:
        window.close()


def test_quote_draft_preserves_invalid_fields_and_stale_version(app, workspace):
    client, _ = workspace
    quote = client.save_quote(Quote(quote_number="Q-DRAFT"), as_new=True)
    page = QuoteBuilderPage(client)
    try:
        page.load_quote(quote.entity_id)
        wait_for(app, lambda: not page.busy)
        page.fields["requested_by"].setText("Local edit")
        page.fields["lead_time"].setText("unfinished")
        draft = json.loads(json.dumps(page.session_draft()))
        quote.requested_by = "Concurrent change"
        client.save_quote(quote)
        page.session_restore(draft)
        assert page.fields["lead_time"].text() == "unfinished"
        assert page.fields["requested_by"].text() == "Local edit"
        assert page.has_unsaved_changes()
        page.fields["lead_time"].setText("4")
        page.save()
        wait_for(app, lambda: not page.busy)
        assert "changed after you opened" in page.notice.text()
        assert client.quote(quote.entity_id).requested_by == "Concurrent change"
    finally:
        page.close()


def test_historical_salesperson_and_stale_quote_keep_the_draft(app, workspace, monkeypatch):
    client, _ = workspace
    employee = client.save_employee(Employee(name="Previous salesperson"))
    quote = client.save_quote(Quote(quote_number="Q1", salesperson_id=employee.entity_id), as_new=True)
    employee.active = False
    client.save_employee(employee)
    client.save_employee(Employee(name="Active salesperson", employee_number="S-9"))
    page = QuoteBuilderPage(client)
    try:
        page.load_quote(quote.entity_id)
        wait_for(app, lambda: not page.busy)
        assert page.fields["salesperson"].text() == "Previous salesperson"
        choices = []

        def select(picker):
            choices.extend(row["name"] for row in picker.summaries)
            picker.search.setText("S-9")
            picker.table.selectRow(0)
            picker.open_selected()
            return picker.result()

        monkeypatch.setattr(RecordPicker, "exec", select)
        page.actions["Choose Salesperson..."].click()
        wait_for(app, lambda: not page.busy)
        assert choices == ["(No salesperson)", "Active salesperson"]
        quote.requested_by = "Concurrent change"
        client.save_quote(quote)
        page.fields["requested_by"].setText("Keep my edit")
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        assert page.dirty and "changed after you opened" in page.notice.text()
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel)
        page.actions["New Quote"].click()
        assert page.fields["requested_by"].text() == "Keep my edit"
        assert page.fields["salesperson"].text() == "Active salesperson"
        assert client.quote(quote.entity_id).requested_by == "Concurrent change"
    finally:
        page.close()


def test_part_autocomplete_stages_revision_and_edit_clears_only_the_preview(app, workspace):
    client, _ = workspace
    part = client.save_part_build(PartBuild(
        part_number="BRK-1042", customer="Example", revision="B", description="Bracket",
        expense_lines=[ExpenseLine(name="Stock", cost=10)],
    ), as_new=True)
    client.save_part_build(PartBuild(part_number="BRK-1042", customer="Other", revision="B"), as_new=True)
    page = QuoteBuilderPage(client)
    page.show()
    try:
        wait_for(app, lambda: not page.busy)
        page.fields["customer"].setText("Example")
        field = page.fields["part_number"]
        assert not field.isReadOnly()
        field.setFocus()
        QTest.keyClicks(field, "1042")
        popup = page.part_completer.popup()
        wait_for(app, popup.isVisible)
        assert popup.model().rowCount() == 1
        assert not page.actions["Add to Quote"].isEnabled()
        QTest.keyClick(popup, Qt.Key.Key_Down)
        QTest.keyClick(popup, Qt.Key.Key_Return)
        wait_for(app, lambda: not page.busy)
        assert page.quote.part_build_id == part.entity_id and page.fields["revision"].text() == "B"
        assert page.quote.part_cost_snapshot == 10
        page.actions["Add to Quote"].click()
        page.fields["quote_number"].setText("SEARCH-1")
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        frozen = page.quote.to_dict()["line_items"]
        field.setFocus()
        field.selectAll()
        QTest.keyClicks(field, "different")
        wait_for(app, lambda: not page.part_completer.busy)
        assert not page.quote.part_build_id and not page.fields["revision"].text()
        assert not page.quote.part_cost_snapshot and not page.actions["Add to Quote"].isEnabled()
        assert page.quote.to_dict()["line_items"] == frozen
        page.session_restore(page.session_draft())
        assert field.text() == "different" and not page.actions["Add to Quote"].isEnabled()
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        saved = client.quote(page.quote.entity_id)
        assert not saved.part_number and not saved.part_build_id
        assert saved.to_dict()["line_items"] == frozen
    finally:
        page.close()


@pytest.mark.parametrize("change", ["obsolete", "missing"])
def test_part_suggestion_rechecks_the_build_while_the_popup_is_open(app, workspace, monkeypatch, change):
    client, _ = workspace
    part = client.save_part_build(PartBuild(part_number="CAP-918", revision="A"), as_new=True)
    page = QuoteBuilderPage(client)
    page.show()
    try:
        wait_for(app, lambda: not page.busy)
        field = page.fields["part_number"]
        field.setFocus()
        QTest.keyClicks(field, "918")
        popup = page.part_completer.popup()
        wait_for(app, popup.isVisible)
        if change == "obsolete":
            client.set_part_build_status(part.entity_id, "Obsolete", "Superseded", part.loaded_version)
        else:
            monkeypatch.setattr(client, "part_build", lambda _key: None)
        QTest.keyClick(popup, Qt.Key.Key_Down)
        QTest.keyClick(popup, Qt.Key.Key_Return)
        wait_for(app, lambda: not page.busy)
        message = "obsolete" if change == "obsolete" else "no longer exists"
        assert message in page.notice.text() and not page.quote.part_build_id
        assert field.text() == "918" and not page.actions["Add to Quote"].isEnabled()
    finally:
        page.close()


def test_assembly_reference_and_workspace_settings_only_reprice_future_lines(app, workspace, monkeypatch, tmp_path):
    client, _ = workspace
    client.save_margin_limits(MarginLimits(Decimal(".4"), Decimal(".6")))
    client.save_operation_rates(60, [
        OperationRate("Mill", 1),
        OperationRate("Finish", 0, value_add=False, is_service=True, min_charge=100, min_cost=1, markup=1.2),
    ])
    cap = client.save_part_build(PartBuild(part_number="CAP", revision="A", operation_lines=[
        OperationLine(op_type="Mill", total_minutes=20), OperationLine(op_type="Finish"),
    ]), as_new=True)
    step = OperationLine(op_type="Sub Component")
    client.save_part_build(PartBuild(
        part_number="UNIT", operation_lines=[OperationLine(op_type="Mill", total_minutes=5), step],
        expense_lines=[ExpenseLine(name="Cap", linked_operation_id=step.entity_id,
                                   component_build_id=cap.entity_id, component_quantity=2)],
    ), as_new=True)
    previews, components = [], []

    def pick(dialog):
        if dialog.windowTitle() == "Load Part Build":
            assert dialog.customer_filter.currentText() == "All customers"
            dialog.search.setText("UNIT")
        else:
            previews.append((dialog.proxy.index(0, 0).data(), dialog.proxy.index(0, 1).data()))
        dialog.table.selectRow(0)
        dialog.open_selected()
        return dialog.result()

    def breakdown(dialog):
        row = dialog.findChild(QTreeWidget).topLevelItem(1)
        components.append([row.text(i) for i in range(5)] + [row.child(2).text(0)])
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(RecordPicker, "exec", pick)
    monkeypatch.setattr(QDialog, "exec", breakdown)
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Shop"),
        settings=QSettings(str(tmp_path / "theme.ini"), QSettings.Format.IniFormat),
    )
    window.open_module("quote_builder")
    page = window.stack.currentWidget()
    try:
        wait_for(app, lambda: not page.busy)
        assert not page.actions["Assembly Breakdown..."].isEnabled()
        page.fields["quote_number"].setText("Assembly")
        page.actions["Load Part Build..."].click()
        wait_for(app, lambda: not page.busy)
        page.pricing.selectRow(page.pricing.rowCount() - 1)
        assert page.quantity.value() == 100
        assert page.pricing.item(6, 3).background().color().name() == MARGIN_FILLS["Red"]
        page.actions["Add to Quote"].click()
        page.actions["Markup Reference..."].click()
        assert previews == [("10%", "$52.00")]
        page.actions["Assembly Breakdown..."].click()
        assert components[0][:5] == ["CAP Rev A", "2", "200", "10%", "$46.4000"]
        assert "Finish" in components[0][5]
        page.actions["Settings..."].click()
        settings = window.stack.currentWidget()
        wait_for(app, lambda: not settings.busy)
        assert settings.tabs.tabText(settings.tabs.currentIndex()) == "Business Defaults"
        settings.rounding.setText("0.10")
        settings.quote_messages.setPlainText("First\n\nSecond")
        settings.save.click()
        wait_for(app, lambda: not settings.busy)
        assert client.quote_settings()["closing_messages"] == ("First", "Second")
        window.go_back()
        assert window.stack.currentWidget() is page
        assert page.pricing.item(6, 2).text() == "51.90"
        assert page.lines.item(0, 3).text() == "65.50"
        page.actions["Add to Quote"].click()
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        saved = client.quote(page.quote.entity_id)
        assert [line.price_each for line in saved.line_items] == [65.5, 51.9]
        assert [line.assembly_pricing_snapshot["rounding_increment"] for line in saved.line_items] == [.5, .1]
    finally:
        window.close()


def test_history_uses_selected_line_and_filters_the_table_and_cpi_plot(app, workspace, monkeypatch):
    client, _ = workspace
    # Keep the quotes' UTC creation dates in the chart's local year even on New Year's Eve.
    today = date.today()
    monkeypatch.setattr("quote_builder.persistence.datetime", SimpleNamespace(
        now=lambda tz: datetime(today.year, today.month, today.day, 12, tzinfo=tz),
    ))
    quote = Quote(customer="A", quote_number="H-1", part_number="P-4", revision="B", part_cost_snapshot=8)
    quote.add_line_item(2)
    quote.add_line_item(10)
    quote.add_line_item(4).override_price("0", "Declined")
    quote.part_number = "STAGED"
    saved = client.save_quote(quote, as_new=True)
    other = Quote(customer="Other", quote_number="H-2", part_number="p-4", part_cost_snapshot=7)
    other.add_line_item(2)
    client.save_quote(other, as_new=True)
    year = today.year - 1
    monkeypatch.setattr(inflation, "fetch_annual_cpi", lambda: {year: 320.5})
    monkeypatch.setattr(inflation, "CPI_ANNUAL", inflation.CPI_ANNUAL.copy())
    monkeypatch.setattr(inflation, "_refresh_state", None)
    page = QuoteBuilderPage(client)
    page.show()
    try:
        page.load_quote(saved.entity_id)
        wait_for(app, lambda: not page.busy)
        page.ribbon_menu().actions()[1].trigger()
        wait_for(app, lambda: not page.busy)
        assert client.cpi_values()[str(year)] == 320.5
        page.lines.selectRow(0)
        page.actions["Quote History..."].click()
        dialog = page.findChild(QuoteHistoryDialog)
        wait_for(app, lambda: not dialog.request.running)
        assert dialog.number.text() == "P-4" and dialog.table.topLevelItemCount() == 3
        assert set(dialog.chart.series) == {("A", "B", 2), ("A", "B", 10), ("Other", "", 2)}
        dialog.filters["quantity"].setCurrentText("2")
        dialog.search.setText("h-2")
        dialog.adjusted.click()
        wait_for(app, lambda: not dialog.request.running)
        visible = [item for item, _ in dialog.records if not item.isHidden()]
        assert len(visible) == 1 and visible[0].text(3) == "(unknown)"
        assert dialog.chart.base_year == year and len(dialog.chart.hover_points) == 1
        assert "Other" in dialog.chart.hover_points[0][2]
        reloads = []
        original_load = dialog.load
        monkeypatch.setattr(dialog, "load", lambda **kwargs: (reloads.append(kwargs), original_load(**kwargs))[1])
        monkeypatch.setattr(inflation, "fetch_annual_cpi", lambda: {year: 321.5})
        page.update_cpi()
        wait_for(app, lambda: not page.busy and not dialog.busy)
        assert client.cpi_values()[str(year)] == 321.5
        assert reloads == [{"queue": True}]
        assert dialog.loaded_number == "P-4" and dialog.adjusted.isChecked()
        dialog.filters["customer"].setCurrentText("A")
        app.processEvents()
        assert not dialog.chart.hover_points and not page.dirty
        dialog.close()
    finally:
        page.close()


def test_quote_cpi_command_requires_admin(app, workspace):
    client, _ = workspace
    no_workspace = QuoteBuilderPage()
    restricted = QuoteBuilderPage(client, access=Access(permissions=frozenset({"quote_builder"})))
    admin = QuoteBuilderPage(client)
    try:
        wait_for(app, lambda: not restricted.busy and not admin.busy)
        assert not no_workspace.ribbon_menu().actions()[1].isEnabled()
        assert not restricted.ribbon_menu().actions()[1].isEnabled()
        assert admin.ribbon_menu().actions()[1].isEnabled()
    finally:
        no_workspace.close()
        restricted.close()
        admin.close()


def test_unsaved_pdf_uses_workspace_records_and_waits_for_first_successful_save(app, workspace, tmp_path):
    import fitz

    client, root = workspace
    client.save_company_profile(CompanyProfile(address="123 Workspace Street"))
    client.save_customer(Customer(name="Example", customer_code="EX", street_address="456 Customer Road"), as_new=True)
    salesperson = client.save_employee(Employee(name="Quote Sales", work_email="sales@example.test"))
    previous = client.save_quote(Quote(
        customer="Example", quote_number="Previous", salesperson_id=salesperson.entity_id,
    ), as_new=True)
    part = client.save_part_build(PartBuild(
        customer="Example", part_number="PRINT", revision="B", expense_lines=[ExpenseLine(name="Stock", cost=8.25)],
    ), as_new=True)
    page = QuoteBuilderPage(client)
    try:
        wait_for(app, lambda: not page.busy)
        client.save_quote_settings(.25, "Workspace closing message")
        page.fields["quote_number"].setText("PDF-1")
        page.fields["requested_by"].setText("Buyer One")
        page.fields["lead_time"].setText("2")
        page.stage(part)
        wait_for(app, lambda: not page.busy)
        assert page.fields["customer_code"].text() == "EX"
        page.quantity.setValue(3)
        page.actions["Add to Quote"].click()
        page.actions["Generate Quote"].click()
        wait_for(app, lambda: not page.busy)
        original, = root.rglob("QUOTE PDF-1.pdf")
        copy = tmp_path / "Downloads" / "Open ERP - Quotes" / original.name
        assert original.parent.name == str(date.today().year) and original.parent.parent.name == "QUOTES"
        assert original.read_bytes() == copy.read_bytes()
        with fitz.open(copy) as pdf:
            text = pdf[0].get_text()
            for value in ("123 Workspace Street", "456 Customer Road", "sales@example.test", "Buyer One",
                          "Lead time: 2 weeks", "PRINT - B", "$8.25", "$24.75", "Workspace closing message"):
                assert value in text
        assert page.dirty and page.is_new and len(client.quote_summaries()) == 1
        assert not client.sent_quote_follow_ups()

        page.stage(part)
        wait_for(app, lambda: not page.busy)
        page.fields["quote_number"].setText("Previous")
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        assert "already has a quote" in page.notice.text() and page.dirty
        assert not client.quote_follow_up(previous.entity_id).sent_date
        page.fields["quote_number"].setText("PDF-1")
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        reminder = client.quote_follow_up(page.quote.entity_id)
        assert reminder.sent_date == date.today().isoformat()
        assert reminder.follow_up_date == default_follow_up_date(reminder.sent_date)
        assert not page.pending_sent_date and not page.dirty
    finally:
        page.close()


def test_part_for_another_customer_offers_to_switch_an_empty_quote(app, workspace, monkeypatch):
    client, _ = workspace
    client.save_customer(Customer(name="Other", customer_code="OT"), as_new=True)
    other = client.save_part_build(PartBuild(
        customer="Other", part_number="SWITCH", revision="A", expense_lines=[ExpenseLine(name="Stock", cost=4)],
    ), as_new=True)
    example = client.save_part_build(PartBuild(customer="Example", part_number="STAY", revision="B"), as_new=True)
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    questions, notices = [], []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: questions.append(args[2]) or next(answers))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notices.append(args[2]))
    page = QuoteBuilderPage(client)
    try:
        wait_for(app, lambda: not page.busy)
        page.fields["customer"].setText("Example")
        page.fields["requested_by"].setText("Example Buyer")
        page.stage(other)
        assert questions == ["SWITCH Rev A belongs to Other, but this quote is for Example.\n\nSwitch this quote to Other?"]
        assert "Choose a part for this customer." in page.notice.text() and not page.fields["part_number"].text()
        page.stage(other)
        wait_for(app, lambda: not page.busy)
        assert page.fields["part_number"].text() == "SWITCH" and page.fields["customer"].text() == "Other"
        assert page.fields["customer_code"].text() == "OT" and not page.fields["requested_by"].text()
        page.quantity.setValue(3)
        page.actions["Add to Quote"].click()
        wait_for(app, lambda: not page.busy)
        assert page.lines.rowCount() == 1
        page.stage(example)
        assert notices == [
            "STAY Rev B belongs to Example, but this quote is for Other. It already has lines for Other."
            "\n\nChoose a part build for Other instead."
        ]
        assert len(questions) == 2 and page.fields["customer"].text() == "Other"
    finally:
        page.close()


def test_pdf_cancel_failure_and_partial_success_do_not_lose_the_quote(app, workspace, tmp_path, monkeypatch):
    client, root = workspace
    quote = Quote(customer="Walk-in", quote_number="Local", part_number="P", part_cost_snapshot=12.5)
    quote.add_line_item(1).override_price("0", "Long reason. " * 2000)
    saved = client.save_quote(quote, as_new=True)
    local = tmp_path / "Local.pdf"
    page = QuoteBuilderPage(client)
    try:
        page.load_quote(saved.entity_id)
        wait_for(app, lambda: not page.busy)
        page.actions["Generate Quote"].click()  # Walk-in has no customer folder; decline saving elsewhere.
        wait_for(app, lambda: not page.busy)
        assert not client.quote_follow_up(saved.entity_id).sent_date and not list(root.rglob("*.pdf"))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(local), "PDF"))
        page.actions["Generate Quote"].click()
        wait_for(app, lambda: not page.busy)
        assert "could not fit" in page.notice.text() and not local.exists()
        assert not client.quote_follow_up(saved.entity_id).sent_date

        def unavailable(*args):
            raise ApiError("Follow-up temporarily unavailable")

        page.lines.selectRow(0)
        page.actions["Restore Calculated"].click()
        with monkeypatch.context() as patch:
            patch.setattr(client, "mark_quote_sent", unavailable)
            page.actions["Generate Quote"].click()
            wait_for(app, lambda: not page.busy)
        assert local.is_file() and not list(root.rglob("*.pdf"))
        assert "Saved outside ERP" in page.notice.text() and "temporarily unavailable" in page.notice.text()
        assert page.dirty and not client.quote_follow_up(saved.entity_id).sent_date
        page.actions["Save"].click()
        wait_for(app, lambda: not page.busy)
        assert client.quote_follow_up(saved.entity_id).sent_date == date.today().isoformat()
        assert not client.quote(saved.entity_id).line_items[0].is_no_quote
    finally:
        page.close()


def test_regenerating_keeps_existing_reminder_and_not_sent_clears_it(app, workspace, monkeypatch):
    client, root = workspace
    client.save_customer(Customer(name="Buyer", customer_code="B"), as_new=True)
    quote = Quote(customer="Buyer", quote_number="Reminder", part_number="Part", part_cost_snapshot=5)
    quote.add_line_item(5)
    saved = client.save_quote(quote, as_new=True)
    reminder = client.save_quote_follow_up(
        saved.entity_id, sent_date="2023-01-01", follow_up_date="2023-02-01", status="Open",
    )
    page = QuoteBuilderPage(client)
    try:
        page.load_quote(saved.entity_id)
        wait_for(app, lambda: not page.busy)
        page.actions["Generate Quote"].click()
        wait_for(app, lambda: not page.busy)
        assert list(root.rglob("QUOTE Reminder.pdf"))
        assert client.quote_follow_up(saved.entity_id) == reminder
        with monkeypatch.context() as patch:
            patch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
            page.actions["Generate Quote"].click()
            wait_for(app, lambda: not page.busy)
        replaced = list(root.rglob("QUOTE Reminder.pdf"))  # The new PDF, and the old one in the recycle area.
        assert sorted(document_store.RECYCLE_FOLDER_NAME in path.parts for path in replaced) == [False, True]
        assert "ERP copy saved" in page.notice.text() and client.quote_follow_up(saved.entity_id) == reminder
        transitions = []

        def change_status(dialog):
            dialog.findChild(QComboBox).setCurrentText(status)
            _, due = dialog.findChildren(QLineEdit)
            transitions.append((due.isEnabled(), due.text()))
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", change_status)
        with monkeypatch.context() as patch:
            patch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
            for status in ("Won", "Open", "Not sent"):
                page.actions["Follow-up..."].click()
                wait_for(app, lambda: not page.busy)
        assert transitions == [(False, ""), (True, default_follow_up_date(date.today())), (False, "")]
        assert not client.sent_quote_follow_ups()
        page.actions["Generate Quote"].click()  # Decline replacing the existing PDF.
        wait_for(app, lambda: not page.busy)
        assert len(list(root.rglob("QUOTE Reminder.pdf"))) == 2 and not client.sent_quote_follow_ups()
    finally:
        page.close()
