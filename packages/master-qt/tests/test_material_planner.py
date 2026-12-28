import json
import os
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from erp_api.access import Access, FULL_ACCESS
from inspection_front_end.modules.excel_storage import Batch, Document, InspectionPlan, InspectionWorkbook, create_workbook
from master_qt import generated_files, material_recall
from master_qt.connection import WorkspaceSession
from master_qt.material_certificates import MaterialPicker
from master_qt.material_planner import LineDialog, MaterialPlannerPage
from master_qt.shell import MasterQtShell
from master_qt.widgets import RecordPicker
from material_certificates import labels
from material_certificates.persistence import Certificate, CertificateStore
from material_planner.model import MaterialPlan, PlanLine
from material_planner.persistence import MaterialPlanStore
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
        assert dialog.result is None and "whole number" in dialog.error.text()
        dialog.quantity.setText("8")
        dialog.cut.setText("bad")
        dialog.accept()
        assert dialog.result is None and "Max cut" in dialog.error.text()
        dialog.cut.setText("12")
        dialog.accept()
        assert dialog.result.quantity == 8 and dialog.result.stock_note == "Six foot square bar"

        page.add_orders([standard.entity_id])
        wait_for(app, page)
        page.lines.setCurrentItem(page.lines.topLevelItem(1))
        missing_id = page.plan.lines[1].entity_id

        def supply_lengths(editor):
            editor.cut.setText("2.25")
            editor.bar.setText("48")
            editor.accept()
            return editor.result is not None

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


def test_material_plan_draft_preserves_stale_write_protection(app, shop):
    server, *_ = shop
    client = ApiClient(server.base_url, server.token)
    plan = MaterialPlan(name="Recovered plan", lines=[PlanLine(part_number="A100", quantity=2)])
    client.save_material_plan(plan)
    page = MaterialPlannerPage(client)
    try:
        wait_for(app, page)
        page.load_plan(plan.entity_id)
        wait_for(app, page)
        page.notes.setText("Local unfinished edit")
        draft = json.loads(json.dumps(page.session_draft()))
        plan.notes = "Changed elsewhere"
        client.save_material_plan(plan)
        page.session_restore(draft)
        assert page.notes.text() == "Local unfinished edit"
        assert page.plan.lines[0].part_number == "A100"
        assert page.has_unsaved_changes()
        page.save()
        wait_for(app, page)
        assert "changed" in page.notice.text().lower()
        assert client.material_plan(plan.entity_id).notes == "Changed elsewhere"
    finally:
        page.close()


@pytest.mark.parametrize("editing", [False, True])
def test_material_line_dialog_draft_recovers_incomplete_fields(app, shop, monkeypatch, editing):
    server, *_ = shop
    client = ApiClient(server.base_url, server.token)
    page, restored = MaterialPlannerPage(client), MaterialPlannerPage(client)
    try:
        wait_for(app, page)
        wait_for(app, restored)
        page.display(MaterialPlan(name="Plan", lines=[PlanLine(part_number="A100", quantity=2)]), new=True)
        if editing:
            page.lines.setCurrentItem(page.lines.topLevelItem(0))
        monkeypatch.setattr(page, "run", lambda action, finished: finished(action()))
        monkeypatch.setattr(restored, "run", lambda action, finished: finished(action()))
        captured, seen = [], []

        def capture():
            dialog = page._active_line_editor[0]
            dialog.part.setText("A100")
            dialog.quantity.setText("unfinished")
            dialog.cut.setText("1/")
            dialog.material.setCurrentText("  custom alloy  ")
            dialog.line = replace(dialog.line, part_number="A100", stock_note="Filled stock", part_build_id="build-id")
            captured.append(json.loads(json.dumps(page.session_draft())))
            dialog.reject()

        QTimer.singleShot(0, capture)
        page.edit_line(new=not editing)
        restored.session_restore(captured[0])
        assert restored.has_unsaved_changes()
        assert restored.session_draft()["line_editor"] == captured[0]["line_editor"]

        def resume():
            dialog = restored._active_line_editor[0]
            seen.append((dialog.quantity.text(), dialog.cut.text(), dialog.material.currentText(),
                         dialog.line.stock_note, dialog.line.part_build_id))
            dialog.quantity.setText("3")
            dialog.cut.setText("2")
            dialog.accept()

        QTimer.singleShot(0, resume)
        restored.resume_line_editor()
        assert seen == [("unfinished", "1/", "  custom alloy  ", "Filled stock", "build-id")]
        assert restored._pending_line_editor is None
        assert len(restored.plan.lines) == (1 if editing else 2)
        line = next(line for line in restored.plan.lines if line.quantity == 3)
        assert line.max_cut_in == 2 and line.material == "custom alloy"
        assert line.stock_note == "Filled stock" and line.part_build_id == "build-id"
    finally:
        page.close()
        restored.close()


def test_material_line_draft_kept_when_original_changes(app, shop, monkeypatch):
    server, *_ = shop
    client = ApiClient(server.base_url, server.token)
    page, restored = MaterialPlannerPage(client), MaterialPlannerPage(client)
    warnings = []
    try:
        wait_for(app, page)
        wait_for(app, restored)
        page.display(MaterialPlan(name="Plan", lines=[PlanLine(part_number="A100")]), new=True)
        page.lines.setCurrentItem(page.lines.topLevelItem(0))
        monkeypatch.setattr(page, "run", lambda action, finished: finished(action()))
        monkeypatch.setattr(restored, "run", lambda action, finished: finished(action()))
        monkeypatch.setattr(QMessageBox, "warning", lambda _parent, title, text, *_args: warnings.append(title))
        captured = []

        def capture():
            dialog = page._active_line_editor[0]
            dialog.quantity.setText("unfinished")
            captured.append(page.session_draft())
            dialog.reject()

        QTimer.singleShot(0, capture)
        page.edit_line()
        restored.session_restore(captured[0])
        restored.save()
        assert warnings[-1] == "Save Material Plan"
        QTimer.singleShot(0, lambda: restored._active_line_editor[0].reject())
        restored.resume_line_editor()
        assert restored._pending_line_editor["editor"]["fields"]["quantity"] == "unfinished"
        restored.plan.lines[0].quantity = 4
        restored.resume_line_editor()
        assert warnings[-1] == "Resume Material Line"
        assert restored.session_draft()["line_editor"]["editor"]["fields"]["quantity"] == "unfinished"
    finally:
        page.close()
        restored.close()


def test_material_line_draft_waits_for_part_lookup(app, shop):
    server, *_ = shop
    page = MaterialPlannerPage(ApiClient(server.base_url, server.token))
    try:
        wait_for(app, page)
        dialog = LineDialog(page, PlanLine(), [])
        dialog.request = SimpleNamespace(running=True)
        with pytest.raises(RuntimeError, match="lookup to finish"):
            dialog.session_draft()
        dialog.request = None
        dialog.deleteLater()
    finally:
        page.close()


def test_material_line_draft_opens_from_workspace_drafts(app, shop, tmp_path, monkeypatch):
    from master_qt.drafts import DraftsDialog
    from qms_common.session_core import DraftStore, SessionSaveResult

    server, *_ = shop
    client = ApiClient(server.base_url, server.token)
    page = MaterialPlannerPage(client)
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Training", local_server=server),
        settings=QSettings(str(tmp_path / "draft-settings.ini"), QSettings.Format.IniFormat),
    )
    try:
        wait_for(app, page)
        errors = []
        monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
        monkeypatch.setattr(page, "run", lambda action, finished: finished(action()))
        store = DraftStore()

        def capture():
            dialog = page._active_line_editor[0]
            dialog.part.setText("unfinished part")
            store.save("material_planner", SessionSaveResult(
                page.session_key, "Material plan", "draft", "Timed out", page.session_draft(),
            ))
            dialog.reject()

        QTimer.singleShot(0, capture)
        page.edit_line(new=True)
        dialog = DraftsDialog(window, window.restore_draft, window._module_label, store)
        dialog.open_selected()
        restored = window.pages["material_planner"]
        wait_for(app, restored)
        assert not errors
        assert restored._pending_line_editor["editor"]["fields"]["part"] == "unfinished part"
        assert not store.list()
    finally:
        page.close()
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
        assert not page.name.isEnabled() and not page.busy and not page.recall.isEnabled()
        assert not any(action.isEnabled() for action in window.module_menus["material_planner"].actions())
    finally:
        window.close()


def recall_rows(recall):
    items = (recall.uses.topLevelItem(index) for index in range(recall.uses.topLevelItemCount()))
    return sorted((item.text(0), item.text(1), item.text(3)) for item in items)


def test_material_recall_finds_jobs_by_tag_or_library_and_opens_them(app, shop, tmp_path, monkeypatch):
    server, _, _, standard = shop
    heat, spare = tmp_path / "heat.pdf", tmp_path / "spare.pdf"
    heat.write_bytes(b"%PDF heat")
    spare.write_bytes(b"%PDF spare")
    cert, _ = CertificateStore.register(Certificate(cert_number="C-7", material="316L", heat_number="H-1"), heat)
    CertificateStore.register(Certificate(cert_number="C-8", material="304", is_finished=True), spare)
    MaterialPlanStore.save(MaterialPlan(name="Week 1", lines=[PlanLine(
        part_number="A100", revision="B", customer="Shop", quantity=3, certificate_id=cert.entity_id,
        source="PO 200", source_order_id=standard.entity_id, source_line_id=standard.line_items[0].entity_id,
    )]))
    # A job saved before Material Recall: only Rebuild Index knows it.
    job = document_store.current_document_root() / "100 CUSTOMERS" / "Shop" / "JOBS" / "A100 INSPECTION PO 200.xlsx"
    job.parent.mkdir(parents=True)
    create_workbook(job, InspectionWorkbook(
        InspectionPlan(part_number="A100", revision="B", customer="Shop"),
        Batch("B-1", part_number="A100", revision="B", po_number="200", expected_quantity=3),
        documents=[Document(cert.entity_id, "B-1", "Material Certificate", "heat.pdf")],
    ))
    shown, opened = [], []
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, title, *_args: shown.append(title))
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(material_recall, "open_document", lambda _parent, _title, path, _what: opened.append(path))

    def pick(picker):
        table = picker.browser.table
        assert not table.isColumnHidden(6)
        table.selectRow(next(row for row in range(table.rowCount()) if table.item(row, 0).text() == "C-8"))
        picker.open_selected()
        return picker.result()

    monkeypatch.setattr(MaterialPicker, "exec", pick)
    window = MasterQtShell(session=WorkspaceSession(
        ApiClient(server.base_url, server.token), FULL_ACCESS, "Training", local_server=server,
    ))
    window.resize(1000, 600)
    window.show()
    try:
        assert window.open_module("material_planner")
        page = window.stack.currentWidget()
        wait_for(app, page)
        recall = page.recall
        page.tabs.setCurrentWidget(recall)
        app.processEvents()
        assert page.horizontalScrollBar().maximum() == 0
        recall.scan.setText("C-7")
        QTest.keyClick(recall.scan, Qt.Key.Key_Return)
        assert "material tag" in recall.status.text() and recall.record is None
        recall.scan.setText(labels.scan_payload(cert))
        QTest.keyClick(recall.scan, Qt.Key.Key_Return)
        wait_for(app, recall)
        assert "C-7" in recall.certificate.text() and "H-1" in recall.certificate.text(), recall.status.text()
        assert recall_rows(recall) == [("Planned", "200", "A100")]
        assert recall.status.text() == "1 job used this material." and not recall.scan.text()

        recall.rebuild_button.click()
        wait_for(app, recall)
        assert recall.status.text().startswith("Rebuild read 1 job workbooks: 1 named"), recall.status.text()
        assert recall_rows(recall) == [("Inspection", "200", "A100"), ("Planned", "200", "A100")]
        planned, inspection = (recall.uses.findItems(source, Qt.MatchFlag.MatchExactly)[0]
                               for source in ("Planned", "Inspection"))
        recall.uses.setCurrentItem(planned)
        assert not recall.open_job_button.isEnabled()
        recall.uses.setCurrentItem(inspection)
        recall.open_job_button.click()
        wait_for(app, recall)
        quality = window.pages["inspection_front_end"]
        deadline = time.monotonic() + 12
        while quality.job_info.busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()
        current = quality.job_info.current_job_path
        assert window.stack.currentWidget() is quality and current, recall.status.text()
        assert (document_store.current_document_root() / current).samefile(job)
        assert shown == ["Job Loaded"]

        window.open_module("material_planner")
        recall.open_pdf_button.click()
        wait_for(app, recall)
        assert len(opened) == 1 and opened[0].is_relative_to(tmp_path / "opened-files")
        assert opened[0].read_bytes() == b"%PDF heat"
        recall.choose()
        wait_for(app, recall)
        wait_for(app, recall)
        assert "C-8" in recall.certificate.text() and "Used / Finished" in recall.certificate.text()
        assert not recall_rows(recall) and recall.status.text().startswith("No jobs have used this material")
    finally:
        window.close()
