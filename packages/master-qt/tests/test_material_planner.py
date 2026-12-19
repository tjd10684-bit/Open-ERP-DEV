import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QMessageBox

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_front_end.access import Access, FULL_ACCESS
from master_qt import generated_files
from master_qt.connection import WorkspaceSession
from master_qt.material_planner import LineDialog, MaterialPlannerPage
from master_qt.shell import MasterQtShell
from master_qt.widgets import RecordPicker
from material_certificates.persistence import Certificate, CertificateStore
from material_planner.model import MaterialPlan, PlanLine
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import OrderAction, PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    document_store.setup_document_root(tmp_path / "ERP")
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Discard)
    build = PartBuild(
        customer="Shop", part_number="A100", revision="B",
        operation_lines=[OperationLine("Purchase Stock", "316L"), OperationLine(description="Six foot square bar")],
        expense_lines=[ExpenseLine(name="Bar", stock_kind="bar", bar_length_ft=6, cut_length_in=12)],
    )
    PartBuildStore.save(build)
    blanket = PurchaseOrder(po_number="100", customer="Shop", order_type="Blanket")
    blanket.add_line_item("A100", "B", 7, "2027-01-01", build.entity_id)
    blanket.add_line_item("Closed", "", 100, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    PurchaseOrderStore.set_line_closed(blanket.line_items[1].entity_id, True)
    release = PurchaseOrder(po_number="R1", customer="Shop", order_type="Release", blanket_order_id=blanket.entity_id)
    release.add_line_item("A100", "B", 2, "2027-01-01", build.entity_id)
    PurchaseOrderStore.save(release)
    standard = PurchaseOrder(po_number="200", customer="Shop")
    standard.add_line_item("A100", "B", 3, "2027-01-01", build.entity_id)
    standard.add_line_item("Missing", "", 4, "2027-01-01")
    PurchaseOrderStore.save(standard)
    with LocalApiServer() as server:
        yield server, blanket, release, standard


def wait_for(app, page):
    deadline = time.monotonic() + 12
    while page.request is not None and page.request.running:
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Material Planner request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_import_plan_pack_save_print_and_delete(app, shop, tmp_path, monkeypatch):
    import fitz

    server, _, release, standard = shop
    pdf = tmp_path / "cert.pdf"
    pdf.write_bytes(b"%PDF certificate")
    cert, _ = CertificateStore.register(Certificate(cert_number="C-19", material="316L"), pdf)
    client = ApiClient(server.base_url, server.token)
    window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Training", local_server=server))
    window.resize(1000, 600)
    window.show()
    opened = []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "open_file", opened.append)

    def pick(picker):
        if picker.windowTitle() == "Add Parts from PO":
            picker.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
            picker.table.selectAll()
        else:
            picker.table.selectRow(0)
        picker.open_selected()
        return picker.result()

    monkeypatch.setattr(RecordPicker, "exec", pick)
    try:
        assert window.open_module("material_planner")
        page = window.stack.currentWidget()
        assert isinstance(page, MaterialPlannerPage)
        wait_for(app, page)
        assert page.horizontalScrollBar().maximum() == 0
        page.po_button.click()
        wait_for(app, page)
        assert [line.quantity for line in page.plan.lines] == [7, 3, 4], page.notice.text()
        assert "twice" in page.notice.text()
        assert page.plan.lines[0].stock_note == "Six foot square bar"
        assert "missing" in page.lines.topLevelItem(2).text(10).lower()
        page.add_orders([standard.entity_id])
        wait_for(app, page)
        assert "already in this plan" in page.notice.text()
        assert not client.material_plan_summaries()

        page.lines.topLevelItem(0).setSelected(True)
        page.lines.topLevelItem(1).setSelected(True)
        monkeypatch.setattr(QInputDialog, "getItem", lambda *args: (" 316L   square ", True))
        page.set_material()
        wait_for(app, page)
        page.choose_certificate()
        wait_for(app, page)
        assert page.lines.topLevelItem(1).text(8) == "C-19"
        total = page.totals.topLevelItem(0)
        assert total.text(0) == "316L square" and total.text(2) == "2"
        assert total.background(0) == page.lines.topLevelItem(1).background(0)
        assert page.totals.topLevelItem(1).text(2) == "-"
        total.setSelected(True)
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("12 ft", True))
        page.set_bar_length()
        total = page.totals.topLevelItem(0)
        assert [total.text(i) for i in (1, 2, 3, 4, 7)] == ["144 (override)", "1", "12.00", "10.00", "24.00"]
        page.lines.setFocus()
        QTest.keyClick(page.lines, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        assert [line.quantity for line in page.plan.lines] == [4, 7, 3]
        page.name.setText("Shop Cut List")
        page.notes.setText("Saw first")
        page.save_button.click()
        wait_for(app, page)
        key = page.plan.entity_id
        saved = client.material_plan(key)
        assert saved == page.plan and not page.dirty
        assert saved.lines[1].certificate_id == cert.entity_id
        assert saved.lines[1].bar_length_in == 72 and saved.bar_overrides == {"316l square": 144}
        assert client.remembered_material("A100", "B") == "316L square"
        page.new_plan()
        page.add_orders([release.entity_id])
        wait_for(app, page)
        assert page.plan.lines[0].material == "316L square"
        assert release.display_number in page.plan.lines[0].source
        page.plans.setCurrentItem(page.plans.topLevelItem(0))
        wait_for(app, page)
        assert page.plan == saved and page.notes.text() == "Saw first"
        assert page.lines.topLevelItem(1).text(8) == "C-19"
        page.totals.topLevelItem(0).setSelected(True)
        page.set_bar_length(clear=True)
        assert page.totals.topLevelItem(0).text(1) == "72" and page.dirty
        page.lines.selectAll()
        page.assign_certificate("", "")
        page.save_button.click()
        wait_for(app, page)
        updated = client.material_plan(key)
        assert not updated.bar_overrides and not any(line.certificate_id for line in updated.lines)
        assert client.part_build(updated.lines[1].part_build_id).expense_lines[0].bar_length_ft == 6
        page.lines.topLevelItem(0).setSelected(False)
        page.choose_certificate()
        wait_for(app, page)
        page.pdf_button.click()
        wait_for(app, page)
        assert len(opened) == 1, page.notice.text()
        assert opened[0].is_relative_to(tmp_path / "Downloads" / "Open ERP - Material Plans")
        assert opened[0].read_bytes() == next((tmp_path / "ERP").rglob("Material Plan *.pdf")).read_bytes()
        with fitz.open(opened[0]) as output:
            text = "".join(page.get_text() for page in output)
            assert "Shop Cut List" in text and "C-19" in text and "Six foot square bar" in text
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        page.delete_button.click()
        wait_for(app, page)
        assert not client.material_plan_summaries() and not page.plan.lines
        assert client.material_plan_suggestions() == ["316L square"]
    finally:
        window.close()


def test_manual_line_fill_and_return_from_part_builder(app, shop, monkeypatch):
    server, _, _, standard = shop
    client = ApiClient(server.base_url, server.token)
    client.save_material_plan(MaterialPlan(name="Earlier", lines=[PlanLine("A100", "B", material="316L")]))
    window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Training", local_server=server))
    window.show()
    try:
        window.open_module("material_planner")
        page = window.stack.currentWidget()
        wait_for(app, page)
        dialog = LineDialog(page, PlanLine("A100", "B", "Shop"), [])
        dialog.fill_stock()
        wait_for(app, dialog)
        assert dialog.cut.text() == "12" and dialog.bar.text() == "72"
        assert dialog.material.currentText() == "316L"
        dialog.quantity.setText("2.5")
        dialog.accept()
        assert not dialog.result() and "whole number" in dialog.message.text()
        dialog.quantity.setText("8")
        dialog.cut.setText("bad")
        dialog.accept()
        assert not dialog.result() and "Max cut" in dialog.message.text()
        dialog.cut.setText("12")
        dialog.accept()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.line.quantity == 8 and dialog.line.stock_note == "Six foot square bar"

        page.add_orders([standard.entity_id])
        wait_for(app, page)
        page.lines.setCurrentItem(page.lines.topLevelItem(1))
        missing_id = page.plan.lines[1].entity_id

        def supply_lengths(editor):
            editor.cut.setText("2.25")
            editor.bar.setText("48")
            editor.accept()
            return editor.result()

        monkeypatch.setattr(LineDialog, "exec", supply_lengths)
        page.edit_line()
        wait_for(app, page)
        assert page.selected_lines()[0].entity_id == missing_id
        page.save_button.click()
        wait_for(app, page)
        assert not page.dirty
        page.lines.setCurrentItem(page.lines.topLevelItem(0))
        page.open_build()
        parts = window.stack.currentWidget()
        wait_for(app, parts)
        assert parts.build.entity_id == page.plan.lines[0].part_build_id
        build = client.part_build(parts.build.entity_id)
        build.expense_lines[0].cut_length_in = 14
        client.save_part_build(build)
        window.go_back()
        wait_for(app, page)
        assert page.plan.lines[0].max_cut_in == 14 and page.dirty
        assert (page.plan.lines[1].max_cut_in, page.plan.lines[1].bar_length_in) == (2.25, 48)
        assert client.material_plan(page.plan.entity_id).lines[0].max_cut_in == 12
        parts.description.setText("Unsaved changes to A100")
        page.lines.setCurrentItem(page.lines.topLevelItem(1))
        with monkeypatch.context() as patch:
            patch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel)
            page.open_build()
            wait_for(app, parts)
            assert parts.description.text() == "Unsaved changes to A100" and parts.dirty
        window.go_back()
        wait_for(app, page)
        page.open_build()
        wait_for(app, parts)
        assert parts.is_new and parts.part_number.text() == "Missing" and parts.customer.currentText() == "Shop"
    finally:
        window.close()


def test_stale_and_unsaved_plan_protection_and_restricted_navigation(app, shop, monkeypatch):
    server, *_ = shop
    client = ApiClient(server.base_url, server.token)
    access = Access(permissions=frozenset({"material_planner"}))
    plan = MaterialPlan(name="Existing")
    client.save_material_plan(plan)
    window = MasterQtShell(session=WorkspaceSession(client, access, "Training", local_server=server))
    try:
        page = window.stack.currentWidget()
        wait_for(app, page)
        assert page.open_part is None and not window.open_module("part_builder")
        page.plans.setCurrentItem(page.plans.topLevelItem(0))
        wait_for(app, page)
        page.notes.setText("Local edits")
        with monkeypatch.context() as patch:
            patch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel)
            page.new_plan()
            assert page.plan.notes == "Local edits" and not page.confirm_close()
        plan.notes = "Saved elsewhere"
        client.save_material_plan(plan)
        page.save_button.click()
        wait_for(app, page)
        assert "changed" in page.notice.text() and page.dirty
        assert client.material_plan(plan.entity_id).notes == "Saved elsewhere"
        with monkeypatch.context() as patch:
            patch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel)
            page.reload_button.click()
            assert page.plan.notes == "Local edits" and not page.busy
        page.reload_button.click()
        wait_for(app, page)
        assert page.notes.text() == "Saved elsewhere" and not page.dirty
        page.notes.setText("Keep on failed reload")
        client.delete_material_plan(plan.entity_id)
        page.reload_button.click()
        wait_for(app, page)
        assert "no longer saved" in page.notice.text() and page.dirty
        assert page.notes.text() == "Keep on failed reload"
    finally:
        window.close()


def test_cancelled_po_line_and_finished_certificate_cannot_be_added(app, shop, tmp_path):
    server, _, _, standard = shop
    client = ApiClient(server.base_url, server.token)
    page = MaterialPlannerPage(client)
    wait_for(app, page)
    page.add_orders([standard.entity_id])
    wait_for(app, page)
    cancelled = standard.line_items[1].entity_id
    version = next(row["updated_at"] for row in PurchaseOrderStore.list_summaries() if row["id"] == standard.entity_id)
    PurchaseOrderStore.cancel_line(
        standard.entity_id, cancelled, version, OrderAction("E1", "Planner", "Cancelled by customer", "CANCEL"),
    )
    page.save_button.click()
    wait_for(app, page)
    assert "cancel" in page.notice.text().lower() and page.dirty
    assert not client.material_plan_summaries()
    page.new_plan()
    page.add_orders([standard.entity_id])
    wait_for(app, page)
    assert [line.source_line_id for line in page.plan.lines] == [standard.line_items[0].entity_id]

    pdf = tmp_path / "stock.pdf"
    pdf.write_bytes(b"%PDF material")
    cert, _ = CertificateStore.register(Certificate(cert_number="Late", material="316L"), pdf)
    page.lines.selectAll()
    page.assign_certificate(cert.entity_id, cert.cert_number)
    cert.is_finished = True
    client.save_material_certificate(cert)
    page.save_button.click()
    wait_for(app, page)
    assert "Used / Finished" in page.notice.text() and page.dirty
    assert not client.material_plan_summaries()
    page.assign_certificate("", "")
    page.save_button.click()
    wait_for(app, page)
    assert not page.dirty and client.material_plan(page.plan.entity_id) == page.plan
    page.close()


def test_layout_cannot_write_without_workspace(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat))
    try:
        window.open_module("material_planner")
        page = window.stack.currentWidget()
        assert not page.save_button.isEnabled() and not page.po_button.isEnabled()
        assert not page.name.isEnabled() and not page.busy
        assert not any(action.isEnabled() for action in window.module_menus["material_planner"].actions())
    finally:
        window.close()
