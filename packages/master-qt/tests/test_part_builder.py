import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QGroupBox, QInputDialog, QMessageBox

from master_qt import part_dialogs
from master_qt.part_builder import DUPLICATE_MESSAGE, PartBuilderPage, calculate_part
from master_qt.part_churn import PartChurnDialog
from master_qt.part_dialogs import ExpenseDialog, RateBook, SaveAsDialog, StepDialog, SubComponentDialog
from master_qt.document_panel import DocumentPanel
from master_qt.part_files import DRAWINGS, add_drawings
from master_qt.part_rates import OperationRateDialog, RatesDialog, load_rates
from master_qt.shell import MasterQtShell
from qms_common.theme import LIGHT
from erp_api.client import ApiClient
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.local import LocalApiServer
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from qms_common import database, document_store
from qms_common.database import create_database_file
from master_qt.part_builder import PartPicker


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Qt request did not finish")
        time.sleep(0.01)
    app.processEvents()


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_part_builder_layout_is_embedded_and_retained(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "theme.ini"), QSettings.Format.IniFormat))
    window.show()
    app.processEvents()
    try:
        page = window.stack.currentWidget()
        assert isinstance(page, PartBuilderPage)
        assert {group.title() for group in page.findChildren(QGroupBox) if group.title()} == {
            "Part Info", "Ordered Build Steps", "Additional Expenses",
        }
        info = next(group for group in page.findChildren(QGroupBox) if group.title() == "Part Info")
        drawings = page.drawing_panel.parentWidget()
        assert info.geometry().bottom() < drawings.y() < page.splitter.y() and not page.drawing_panel.expanded
        assert page.part_number.completer() is not None
        assert page.save_button.menu().actions()[0].text() == "Save As..."
        assert all(not button.isEnabled() for button in page.actions.values())
        assert not page.part_number.isEnabled()
        assert page.operations.rowCount() == page.expenses.rowCount() == 0
        assert page.operations.horizontalHeaderItem(6).text() == "Op Total"
        assert "--" in page.build_summary.text()
        assert page.splitter.count() == 2
        toolbar_row = page.actions["New Part Build"].geometry()
        toggle = page.include_obsolete.geometry()
        assert abs(toggle.center().y() - toolbar_row.center().y()) < toolbar_row.height()
        assert toggle.left() > page.actions["Documents..."].geometry().right()
        up, down = page.actions["Move Up"], page.actions["Move Down"]
        assert up.text() == down.text() == "" and not up.icon().isNull() and not down.icon().isNull()
        assert up.toolTip().startswith("Move Up:") and "later" in down.toolTip()
        assert up.geometry().right() < page.operations.x()
        for height in (220, 450):
            page.splitter.setSizes([height, page.splitter.height() - height])
            app.processEvents()
            rows = page.operations.viewport().geometry().translated(page.operations.pos())
            assert up.geometry().top() == rows.top()
            assert down.geometry().bottom() == rows.bottom()
            assert abs(up.height() - down.height()) <= 1
            assert up.geometry().bottom() < down.y()
        window.open_module("master_schedule")
        window.go_back()
        assert window.stack.currentWidget() is page
        page.include_obsolete.setChecked(True)
        assert page.show_obsolete_action.isChecked()
        page.show_obsolete_action.setChecked(False)
        assert not page.include_obsolete.isChecked()
        window.dark_mode_action.trigger()
        app.processEvents()
        assert window.theme_mode == LIGHT
        assert window.stack.currentWidget() is page
        window.resize(1000, 600)
        app.processEvents()
        assert page.widget().width() <= page.viewport().width()
    finally:
        window.close()


def test_part_builder_reads_real_api_and_preserves_data_on_failure(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "parts.sqlite3"))
    OperationRates().save(60, [OperationRate("Mill", 1)])
    build = PartBuild(
        part_number="QT-100", revision="B", customer="Test customer", description="API part",
        operation_lines=[OperationLine("Mill", "Mill profile", 10)],
        expense_lines=[ExpenseLine(name="Stock", cost=2)],
    )
    PartBuildStore.save(build)
    before = PartBuildStore.load(build.entity_id).to_dict()
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PartBuilderPage(client)
        page.resize(1000, 600)
        page.show()
        try:
            app.processEvents()
            info = next(group for group in page.findChildren(QGroupBox) if group.title() == "Part Info")
            assert not page.notice.text()
            assert info.y() - page.actions["New Part Build"].geometry().bottom() <= page.save_button.height()
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy)
            assert page.part_number.text() == "QT-100"
            assert build.entity_id[:8] in page.part_number.toolTip()
            assert page.customer.currentText() == "Test customer"
            assert not page.part_number.isReadOnly()
            assert page.operations.item(0, 2).text() == "Mill profile"
            assert page.operations.item(0, 6).text() == "10.00"
            assert page.expenses.item(0, 0).text() == "Stock"
            assert page.build_summary.text() == "Total Build Cost: $12.00"
            assert page.save_button.isEnabled()
            page.load_part("missing")
            wait_for(app, lambda: not page.busy)
            assert "no longer exists" in page.notice.text()
            assert page.part_number.text() == "QT-100"
            assert PartBuildStore.load(build.entity_id).to_dict() == before
            page.description.setText("Reviewed for production")
            page.save_button.click()
            wait_for(app, lambda: not page.busy)
            assert client.part_build(build.entity_id).description == "Reviewed for production"
            assert not page.dirty
            picker = PartPicker(page, client.part_build_summaries(include_obsolete=False))
            picker.search.setText("no match")
            assert picker.proxy.rowCount() == 0
            picker.search.setText("qt-100")
            assert picker.proxy.rowCount() == 1
            picker.table.selectRow(0)
            picker.open_button.click()
            assert picker.selected_id == build.entity_id
            picker.close()
        finally:
            page.close()


def book():
    return RateBook(60, [
        OperationRate("Mill", 1, standard_minutes=5, standard_line_charge=2),
        OperationRate("Purchase Stock", 0),
        OperationRate("Outside", 0, is_service=True),
    ], ["Mill", "Purchase Stock", "Outside"], [])


def test_step_dialog_zeroes_time_for_stock_and_services_and_offers_standard_time(app):
    dialog = StepDialog(None, book(), OperationLine("Mill", "Cut", 9, 3))
    dialog.use_standard()
    assert dialog.value().total_minutes == 5 and dialog.value().line_charge == 2
    for name in ("Purchase Stock", "Outside"):
        dialog.op_type.setCurrentText(name)
        assert not dialog.minutes.isEnabled()
        assert dialog.value().total_minutes == 0 and dialog.value().line_charge == 0
    dialog.op_type.setCurrentText("")
    dialog.description.clear()
    with pytest.raises(ValueError, match="description"):
        dialog.value()


def test_expense_dialog_calculates_and_round_trips_stock(app):
    dialog = ExpenseDialog(None, book())
    dialog.mode_buttons["bar"].click()
    dialog.name.setText("Bar")
    dialog.bar_ft.setText("2")
    dialog.bar_in.setText("1")
    dialog.cut_in.setText("5")
    dialog.calculate_bar()
    dialog.cost_per_bar.setText("10")
    assert dialog.parts_per_bar.text() == "5"
    assert dialog.bar_raw.text() == "Cost per part (raw): $2.00"
    saved = dialog.value()
    assert (saved.stock_kind, saved.parts_per_container, saved.cut_length_in) == ("bar", 5, 5)
    plate = ExpenseDialog(None, book())
    plate.mode_buttons["plate"].click()
    plate.name.setText("Plate")
    for field, text in ((plate.part_x, "2"), (plate.part_y, "3"), (plate.plate_x, "10"), (plate.plate_y, "10")):
        field.setText(text)
    plate.calculate_plate()
    plate.cost_per_plate.setText("30")
    reopened = ExpenseDialog(None, book(), plate.value())
    assert reopened.mode == "plate" and reopened.parts_per_plate.text() == "15"
    assert reopened.value().cost_per_container == 30
    reopened.package_quantity.setText("0")
    reopened.mode_buttons["component"].click()
    with pytest.raises(ValueError, match="Pkg Qty"):
        reopened.value()


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "parts.sqlite3"))
    OperationRates().save(60, [OperationRate("Mill", 1)])
    messages = []
    monkeypatch.setattr(QMessageBox, "information", lambda _p, title, text, *_a: messages.append((title, text)))
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, title, text, *_a: messages.append((title, text)))
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    return messages


def saved_part(number="QT-200", revision="A", **extra):
    build = PartBuild(
        part_number=number, revision=revision, customer="Test customer",
        operation_lines=[OperationLine("Mill", "Cut", 10)], **extra,
    )
    PartBuildStore.save(build)
    return build


def accepting(monkeypatch, dialog_class, fill):
    def run(dialog):
        fill(dialog)
        dialog.accept()
        return True
    monkeypatch.setattr(dialog_class, "exec", run)


def test_step_and_expense_dialogs_edit_the_build_and_mark_it_dirty(app, shop, monkeypatch):
    build = saved_part()
    with LocalApiServer() as server:
        page = PartBuilderPage(ApiClient(server.base_url, server.token))
        page.show()
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy)
            accepting(monkeypatch, StepDialog, lambda d: (
                d.op_type.setCurrentText("Mill"), d.description.setText("Drill"), d.minutes.setText("30"),
            ))
            page.edit_step()
            wait_for(app, lambda: page.operations.rowCount() == 2 and not page.busy)
            assert page.operations.item(1, 2).text() == "Drill" and page.dirty
            accepting(monkeypatch, ExpenseDialog, lambda d: (d.name.setText("Anodize"), d.cost.setText("7")))
            page.edit_expense()
            wait_for(app, lambda: page.expenses.rowCount() == 1 and not page.busy)
            assert page.expenses.item(0, 0).text() == "Anodize"
            assert page.build_summary.text() == "Total Build Cost: $47.00"
        finally:
            page.close()


def test_step_move_buttons_reorder_the_selected_step_and_follow_the_theme(app, shop):
    build = PartBuild(
        part_number="QT-210", revision="A", customer="Test customer",
        operation_lines=[OperationLine("Mill", "First", 10), OperationLine("Mill", "Second", 20)],
    )
    PartBuildStore.save(build)
    with LocalApiServer() as server:
        page = PartBuilderPage(ApiClient(server.base_url, server.token))
        page.show()
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy and page.operations.rowCount() == 2)
            descriptions = lambda: [page.operations.item(row, 2).text() for row in range(2)]
            page.operations.selectRow(0)
            page.actions["Move Down"].click()
            wait_for(app, lambda: descriptions() == ["Second", "First"] and not page.busy)
            assert page.operations.currentRow() == 1
            page.actions["Move Up"].click()
            wait_for(app, lambda: descriptions() == ["First", "Second"] and not page.busy)

            button = page.actions["Move Up"]
            before = button.icon().pixmap(16, 16).toImage()
            palette = page.palette()
            palette.setColor(QPalette.ColorGroup.Active, QPalette.ColorRole.ButtonText, QColor("#ff0000"))
            page.setPalette(palette)
            app.processEvents()
            assert button.icon().pixmap(16, 16).toImage() != before
        finally:
            page.close()


def test_save_rejects_duplicate_identity_and_save_as_creates_a_copy(app, shop, monkeypatch):
    first, second = saved_part("QT-300"), saved_part("QT-301")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PartBuilderPage(client)
        page.show()
        try:
            page.load_part(second.entity_id)
            wait_for(app, lambda: not page.busy)
            page.part_number.setText("qt-300")
            page.save_button.click()
            wait_for(app, lambda: not page.busy)
            assert DUPLICATE_MESSAGE in page.notice.text()
            assert client.part_build(second.entity_id).part_number == "QT-301"
            accepting(monkeypatch, SaveAsDialog, lambda d: (d.part_number.setText("QT-302"), d.revision.setText("B")))
            page.save(as_new=True)
            wait_for(app, lambda: "Saved QT-302" in page.notice.text())
            copy = page.build
            assert copy.entity_id not in (first.entity_id, second.entity_id) and copy.revision == "B"
            assert client.part_build(second.entity_id).part_number == "QT-301"
        finally:
            page.close()


def test_lifecycle_and_delete_flows(app, shop, monkeypatch):
    unused = saved_part("QT-400")
    saved_part("QT-401")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PartBuilderPage(client)
        page.show()
        try:
            page.load_part(unused.entity_id)
            wait_for(app, lambda: not page.busy)
            monkeypatch.setattr(QInputDialog, "getText", lambda *_a: ("Superseded", True))
            page.change_status()
            wait_for(app, lambda: page.build.is_obsolete and not page.busy)
            assert "OBSOLETE" in page.lifecycle_label.text() and "Superseded" in page.lifecycle_label.text()
            page.change_status()
            wait_for(app, lambda: not page.build.is_obsolete and not page.busy)
            page.description.setText("edited")
            page.change_status()
            assert shop[-1][0] == "Part Lifecycle" and not page.build.is_obsolete
            page.save_button.click()
            wait_for(app, lambda: not page.dirty and not page.busy)
            monkeypatch.setattr(QInputDialog, "getText", lambda *_a: ("DELETE", True))
            page.delete_part()
            wait_for(app, lambda: page.is_new and not page.busy)
            assert page.part_number.text() == "" and shop[-1][0] == "Part Deleted"
            assert [s["part_number"] for s in client.part_build_summaries(include_obsolete=True)] == ["QT-401"]
        finally:
            page.close()


def test_drawings_add_remove_and_save_as_copy_them(app, shop, tmp_path, monkeypatch):
    document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="Test customer", customer_code="TC"))
    source = tmp_path / "print.pdf"
    source.write_bytes(b"%PDF-1.4")
    build = saved_part("QT-500")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PartBuilderPage(client)
        page.show()
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy and not page.drawing_panel.busy)
            panel = page.drawing_panel
            panel.add([source])
            wait_for(app, lambda: not panel.busy and panel.list.rowCount() == 1)
            assert panel.list.item(0, 0).text() == "print.pdf"
            accepting(monkeypatch, SaveAsDialog, lambda d: (
                d.part_number.setText("QT-501"), d.copy_drawings.setChecked(True),
            ))
            page.save(as_new=True)
            wait_for(app, lambda: "Saved QT-501" in page.notice.text() and not panel.busy)
            wait_for(app, lambda: panel.list.rowCount() == 1)
            assert panel.list.item(0, 0).text() == "print.pdf"
            panel.list.selectRow(0)
            panel.remove_selected()
            wait_for(app, lambda: not panel.busy and panel.list.rowCount() == 0)
        finally:
            page.close()


def test_rates_dialog_saves_each_change_to_the_workspace(app, shop, monkeypatch):
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        dialog = RatesDialog(None, client, *load_rates(client))
        accepting(monkeypatch, OperationRateDialog, lambda d: (
            d.name.setText("Turn"), *(field.setText("2" if key == "shop_rate_ratio" else "0")
                                      for key, field in d.fields.items()),
            d.classification.setCurrentText("Yes"),
        ))
        dialog.add()
        wait_for(app, lambda: not dialog.busy and len(dialog.operations) == 2)
        dialog.shop_field.setText("90")
        dialog.update_shop_rate()
        wait_for(app, lambda: not dialog.busy and dialog.shop_rate == 90)
        dialog.view.selectRow(1)
        dialog.move(-1)
        wait_for(app, lambda: not dialog.busy and dialog.operations[0].name == "Turn")
        shop_rate, operations, _centers = load_rates(client)
        assert shop_rate == 90 and [op.name for op in operations] == ["Turn", "Mill"]
        assert operations[0].shop_rate_ratio == 2
        dialog.deleteLater()


def test_sub_component_dialog_links_a_saved_part_and_refuses_a_circular_link(app, shop):
    child = saved_part("QT-600", expense_lines=[ExpenseLine(name="Stock", cost=2)])
    assembly = saved_part("QT-601")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        link = ExpenseLine(name="Op2 - Sub Component", linked_operation_id="op-2")
        dialog = SubComponentDialog(None, client, link, assembly, set())
        with pytest.raises(ValueError, match="Select a saved"):
            dialog.value()
        dialog.component_id = child.entity_id
        dialog.quantity.setText("3")
        dialog.accept()
        wait_for(app, lambda: not dialog.busy)
        assert dialog.result.component_build_id == child.entity_id and dialog.result.component_quantity == 3
        circular = SubComponentDialog(None, client, link, child, set())
        circular.component_id = child.entity_id
        circular.accept()
        wait_for(app, lambda: not circular.busy)
        assert circular.result is None and "Circular" in circular.error.text()


def test_drawings_panel_ignores_stale_listings_and_queues_clicks(app, shop, tmp_path):
    document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="Test customer", customer_code="TC"))
    first, second = saved_part("QT-510"), saved_part("QT-511")
    files = {name: tmp_path / name for name in ("a.pdf", "b.pdf", "c.pdf")}
    for path in files.values():
        path.write_bytes(b"%PDF-1.4")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        add_drawings(client, first.entity_id, [files["a.pdf"]])
        add_drawings(client, second.entity_id, [files["b.pdf"]])
        panel = DocumentPanel(client, DRAWINGS)
        panel.set_record(first.entity_id)
        panel.set_record(second.entity_id)
        assert panel.list.rowCount() == 0
        wait_for(app, lambda: not panel.busy and panel.list.rowCount() == 1)
        assert [path.name for path in panel.paths] == ["b.pdf"]
        panel.refresh()
        panel.add([files["c.pdf"]])
        assert panel.busy
        wait_for(app, lambda: not panel.busy and panel.list.rowCount() == 2)
        assert sorted(path.name for path in panel.paths) == ["b.pdf", "c.pdf"]
        panel.deleteLater()


def test_sub_component_dialog_keeps_the_obsolete_prompt_when_the_quantity_is_invalid(app, shop, monkeypatch):
    child = saved_part("QT-620", status="Obsolete", status_reason="Superseded")
    assembly = saved_part("QT-621")
    asked = []
    monkeypatch.setattr(part_dialogs, "confirm", lambda _parent, title, text: asked.append(title) or False)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        link = ExpenseLine(name="Op2 - Sub Component", linked_operation_id="op-2")
        dialog = SubComponentDialog(None, client, link, assembly, set())
        dialog.quantity.setText("abc")
        dialog.revert_to, dialog.component_id = dialog.component_id, child.entity_id
        dialog.refresh_preview()
        assert dialog.cost_label.text() and dialog.revert_to == ""
        dialog.quantity.setText("2")
        wait_for(app, lambda: asked and dialog.component_id == "")
        assert asked == ["Obsolete Part"]
        dialog.deleteLater()


def test_unfinished_sub_component_and_churn_are_reported_and_applied(app, shop, monkeypatch):
    build = saved_part()
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PartBuilderPage(client)
        page.show()
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy)
            accepting(monkeypatch, PartChurnDialog, lambda d: (d.add(), d.view.selectRow(0)))
            page.edit_churn()
            wait_for(app, lambda: not page.busy and page.dirty)
            assert [profile.op_type for profile in page.build.tooling_churn] == ["Mill"]
            draft = page.draft()
            draft.operation_lines.append(OperationLine("Sub Component", "Unfinished"))
            details = calculate_part(client, draft)
            assert details.total.startswith("Build cost unavailable")
        finally:
            page.close()
