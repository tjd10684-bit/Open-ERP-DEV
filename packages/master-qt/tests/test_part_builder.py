import json
import os
import time
import tkinter as tk

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QDialog, QGroupBox, QInputDialog, QMessageBox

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


def test_part_draft_restores_build_and_keeps_stale_write_protection(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "draft.sqlite3"))
    OperationRates().save(60, [OperationRate("Mill", 1)])
    build = PartBuild(
        part_number="QT-DRAFT", revision="B", description="Original",
        operation_lines=[OperationLine("Mill", "Profile", 10)],
        expense_lines=[ExpenseLine(name="Stock", cost=2)],
    )
    PartBuildStore.save(build)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PartBuilderPage(client)
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy)
            page.description.setText("Local unfinished edit")
            draft = json.loads(json.dumps(page.session_draft()))
            changed = client.part_build(build.entity_id)
            changed.description = "Changed elsewhere"
            client.save_part_build(changed)
            page.session_restore(draft)
            wait_for(app, lambda: not page.busy)
            assert page.description.text() == "Local unfinished edit"
            assert page.operations.item(0, 2).text() == "Profile"
            assert page.expenses.item(0, 0).text() == "Stock"
            assert page.has_unsaved_changes()
            page.save()
            wait_for(app, lambda: not page.busy)
            assert "changed" in page.notice.text().lower()
            assert client.part_build(build.entity_id).description == "Changed elsewhere"
        finally:
            page.close()


def test_tk_part_draft_restores_in_qt_without_overwriting_newer_record(app, tmp_path, monkeypatch):
    from part_builder.gui import PartBuilderFrame

    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "tk-part-draft.sqlite3"))
    build = PartBuild(part_number="TK-DRAFT", description="Original")
    PartBuildStore.save(build)
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk, "_default_root", root)
    frame = PartBuilderFrame(root)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = PartBuilderPage(client)
        try:
            assert frame._load_part_build(build.entity_id)
            frame.description_var.set("Unfinished Tk edit")
            draft = json.loads(json.dumps(frame.session_draft()))
            changed = client.part_build(build.entity_id)
            changed.description = "Changed elsewhere"
            client.save_part_build(changed)
            page.session_restore(draft)
            wait_for(app, lambda: not page.busy)
            assert page.description.text() == "Unfinished Tk edit"
            page.save()
            wait_for(app, lambda: not page.busy)
            assert "changed" in page.notice.text().lower()
            assert client.part_build(build.entity_id).description == "Changed elsewhere"
        finally:
            frame.destroy()
            root.destroy()
            page.close()


def test_part_draft_retains_changes_when_recalculation_fails(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "draft-failed.sqlite3"))
    with LocalApiServer() as server:
        page = PartBuilderPage(ApiClient(server.base_url, server.token))
        try:
            page.part_number.setText("QT-RECOVER")
            page.description.setText("Still here")
            draft = page.session_draft()

            def unavailable(*_args):
                raise ValueError("Rates are unavailable")

            monkeypatch.setattr("master_qt.part_builder.calculate_part", unavailable)
            page.session_restore(draft)
            wait_for(app, lambda: not page.busy)
            assert page.part_number.text() == "QT-RECOVER"
            assert page.description.text() == "Still here"
            assert page.has_unsaved_changes()
            assert "Rates are unavailable" in page.notice.text()
        finally:
            page.close()


@pytest.mark.parametrize("kind", ["step", "expense"])
@pytest.mark.parametrize("editing", [False, True])
def test_part_draft_recovers_open_line_dialog(app, tmp_path, monkeypatch, kind, editing):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "line-draft.sqlite3"))
    OperationRates().save(60, [OperationRate("Mill", 1)])
    build = PartBuild(
        part_number="QT-LINE", operation_lines=[OperationLine("Mill", "Original step", 10)],
        expense_lines=[ExpenseLine(name="Original expense", cost=2)],
    )
    PartBuildStore.save(build)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page, restored = PartBuilderPage(client), PartBuilderPage(client)
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy)
            book = RateBook(step_names=["Mill"], work_centers=["Mill"])
            monkeypatch.setattr(page, "with_rates", lambda callback: callback(book))
            monkeypatch.setattr(restored, "with_rates", lambda callback: callback(book))
            if editing:
                (page.operations if kind == "step" else page.expenses).selectRow(0)
            captured, seen = [], []

            def capture():
                dialog = page._active_line_editor[0]
                if kind == "step":
                    dialog.op_type.setCurrentText("Mill")
                    dialog.description.setText("  recovered step  ")
                    dialog.minutes.setText("unfinished")
                else:
                    dialog.mode_buttons["bar"].click()
                    dialog.name.setText("  recovered expense  ")
                    dialog.cut_in.setText("unfinished")
                    dialog.parts_per_bar.setText("3")
                    dialog.cost_per_bar.setText("12")
                    dialog.part_x.setText("hidden value")
                captured.append(json.loads(json.dumps(page.session_draft())))
                dialog.reject()

            QTimer.singleShot(0, capture)
            page.edit_step(editing) if kind == "step" else page.edit_expense(editing)
            restored.session_restore(captured[0])
            wait_for(app, lambda: not restored.busy)
            assert restored.has_unsaved_changes()
            assert restored.session_draft()["line_editor"] == captured[0]["line_editor"]

            def resume():
                dialog = restored._active_line_editor[0]
                if kind == "step":
                    seen.append((dialog.minutes.text(), dialog.description.text()))
                    dialog.minutes.setText("12")
                else:
                    seen.append((dialog.cut_in.text(), dialog.part_x.text(), dialog.mode))
                    dialog.cut_in.setText("2")
                dialog.accept()

            QTimer.singleShot(0, resume)
            restored.resume_line_editor()
            wait_for(app, lambda: not restored.busy)
            assert restored._pending_line_editor is None
            if kind == "step":
                assert seen == [("unfinished", "  recovered step  ")]
                assert len(restored.build.operation_lines) == (1 if editing else 2)
                assert any(line.description == "recovered step" and line.total_minutes == 12
                           for line in restored.build.operation_lines)
            else:
                assert seen == [("unfinished", "hidden value", "bar")]
                assert len(restored.build.expense_lines) == (1 if editing else 2)
                assert any(line.name == "recovered expense" and line.cut_length_in == 2
                           for line in restored.build.expense_lines)
        finally:
            page.close()
            restored.close()


def test_recovered_part_line_kept_when_recalculation_fails(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "line-failed.sqlite3"))
    with LocalApiServer() as server:
        page, restored = PartBuilderPage(ApiClient(server.base_url, server.token)), PartBuilderPage(
            ApiClient(server.base_url, server.token),
        )
        try:
            page.part_number.setText("QT-LINE")
            monkeypatch.setattr(page, "with_rates", lambda callback: callback(RateBook()))
            monkeypatch.setattr(restored, "with_rates", lambda callback: callback(RateBook()))
            captured = []

            def capture():
                dialog = page._active_line_editor[0]
                dialog.description.setText("unfinished note")
                captured.append(page.session_draft())
                dialog.reject()

            QTimer.singleShot(0, capture)
            page.edit_step()
            restored.session_restore(captured[0])
            wait_for(app, lambda: not restored.busy)

            def unavailable(*_args):
                raise ValueError("Rates are unavailable")

            monkeypatch.setattr("master_qt.part_builder.calculate_part", unavailable)
            QTimer.singleShot(0, lambda: restored._active_line_editor[0].accept())
            restored.resume_line_editor()
            wait_for(app, lambda: not restored.busy)
            assert "Rates are unavailable" in restored.notice.text()
            assert restored._pending_line_editor["fields"]["description"] == "unfinished note"
            assert restored.session_draft()["line_editor"]["fields"]["description"] == "unfinished note"
        finally:
            page.close()
            restored.close()


def test_part_line_draft_is_kept_when_target_changes(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "line-changed.sqlite3"))
    build = PartBuild(part_number="QT-LINE", operation_lines=[OperationLine("Mill", "Original", 10)])
    PartBuildStore.save(build)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, title, text, *_args: warnings.append((title, text)))
    with LocalApiServer() as server:
        page, restored = PartBuilderPage(ApiClient(server.base_url, server.token)), PartBuilderPage(
            ApiClient(server.base_url, server.token),
        )
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy)
            page.operations.selectRow(0)
            monkeypatch.setattr(page, "with_rates", lambda callback: callback(RateBook(step_names=["Mill"])))
            monkeypatch.setattr(restored, "with_rates", lambda callback: callback(RateBook(step_names=["Mill"])))
            captured = []

            def capture():
                dialog = page._active_line_editor[0]
                dialog.minutes.setText("unfinished")
                captured.append(page.session_draft())
                dialog.reject()

            QTimer.singleShot(0, capture)
            page.edit_step(True)
            invalid = json.loads(json.dumps(captured[0]))
            invalid["line_editor"]["original"]["entity_id"] = ""
            with pytest.raises(ValueError, match="invalid original identity"):
                restored.session_restore(invalid)
            assert not restored.part_number.text()
            restored.session_restore(captured[0])
            wait_for(app, lambda: not restored.busy)
            restored.save()
            assert warnings[-1][0] == "Save Part Build"
            QTimer.singleShot(0, lambda: restored._active_line_editor[0].reject())
            restored.resume_line_editor()
            assert restored._pending_line_editor["fields"]["minutes"] == "unfinished"
            restored.build.operation_lines[0].description = "Changed locally"
            restored.resume_line_editor()
            assert warnings[-1][0] == "Resume Part Line"
            assert restored._pending_line_editor["fields"]["minutes"] == "unfinished"
            assert restored.session_draft()["line_editor"]["fields"]["minutes"] == "unfinished"
        finally:
            page.close()
            restored.close()


def test_unsupported_part_dialog_is_not_silently_omitted_from_draft(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "unsupported-dialog.sqlite3"))
    with LocalApiServer() as server:
        page = PartBuilderPage(ApiClient(server.base_url, server.token))
        dialog = QDialog(page)
        try:
            dialog.show()
            app.processEvents()
            assert page.has_unsaved_changes()
            with pytest.raises(RuntimeError, match="Close the current Part Builder dialog"):
                page.session_draft()
        finally:
            dialog.close()
            page.close()


def test_part_line_draft_opens_from_workspace_drafts(app, tmp_path, monkeypatch):
    from master_front_end.access import FULL_ACCESS
    from master_qt.connection import WorkspaceSession
    from master_qt.drafts import DraftsDialog
    from qms_common.session_core import DraftStore, SessionSaveResult

    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "line-store.sqlite3"))
    monkeypatch.setattr(
        QMessageBox, "warning",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Discard,
    )
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        source = PartBuilderPage(client)
        window = MasterQtShell(
            session=WorkspaceSession(client, FULL_ACCESS, "Shop", local_server=server),
            settings=QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat),
        )
        try:
            source.part_number.setText("QT-DRAFT")
            monkeypatch.setattr(source, "with_rates", lambda callback: callback(RateBook()))
            store = DraftStore()

            def capture():
                editor = source._active_line_editor[0]
                editor.description.setText("draft note")
                store.save("part_builder", SessionSaveResult(
                    source.session_key, "Part", "draft", "Timed out", source.session_draft(),
                ))
                editor.reject()

            QTimer.singleShot(0, capture)
            source.edit_step()
            dialog = DraftsDialog(window, window.restore_draft, window._module_label, store)
            dialog.open_selected()
            restored = window.pages["part_builder"]
            wait_for(app, lambda: not restored.busy)
            assert restored._pending_line_editor["fields"]["description"] == "draft note"
            assert not store.list()
        finally:
            source.close()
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


def test_customer_list_offers_active_registry_customers(app, shop):
    CustomerStore.save(Customer(name="Acme Tooling", customer_code="AT"))
    CustomerStore.save(Customer(name="Zeta Fabrication", customer_code="ZF"))
    CustomerStore.save(Customer(name="Brook Supply", customer_code="BS", is_customer=False, is_supplier=True))
    CustomerStore.save(Customer(name="Old Works", customer_code="OW", inactive=True))
    with LocalApiServer() as server:
        page = PartBuilderPage(ApiClient(server.base_url, server.token))
        page.show()
        try:
            wait_for(app, lambda: not page.busy)
            page.customer.showPopup()
            wait_for(app, lambda: not page.customer.busy and page.customer.count())
            names = sorted(page.customer.itemText(index) for index in range(page.customer.count()))
            assert names == ["Acme Tooling", "Zeta Fabrication"]
            assert not page.dirty
            # Browsing saved parts offers their part numbers but keeps the registry's customers.
            page.remember([{"part_number": "QT-9", "customer": "Not in the registry"}])
            assert page.customer.count() == 2
        finally:
            page.customer.hidePopup()
            page.close()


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
