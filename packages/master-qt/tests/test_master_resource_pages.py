import json
import os
import time
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QItemSelectionModel, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox, QPushButton, QTableWidget

from customer_registry.customer_model import Customer
from erp_api.client import (
    ApiClient, RemoteCertificateStore, RemoteCustomerStore, RemoteMachineCapacityStore, RemoteMetrologyStore,
    RemoteToolingStore,
)
from erp_api.local import LocalApiServer
from inspection_tools.models import InspectionTool
from erp_api.access import ADMIN_PERMISSION, FULL_ACCESS, Access
from master_qt import generated_files, material_certificates, metrology_library, tooling_library
from master_qt.connection import WorkspaceSession
from master_qt.material_certificates import MaterialCertificatesPage
from master_qt.metrology_library import CalibrationDialog, MetrologyLibraryPage, ToolDialog
from master_qt.shell import MasterQtShell
from master_qt.tooling_assemblies import AssemblyDialog, ComponentDialog, FusionImportDialog
from master_qt.tooling_catalog import SupplierDialog, ToolItemDialog
from master_qt.tooling_churn import ChurnProfileDialog, WearLineDialog
from master_qt.tooling_library import ToolingLibraryPage
from master_qt.tooling_types import ManageTypesDialog
from master_schedule.capacity import Machine
from material_certificates.persistence import Certificate
from qms_common import database, document_store
from tooling_library.churn import ChurnProfile, WearLine
from tooling_library.fusion import read_library
from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "workspace.sqlite3"))
    root = document_store.setup_document_root(tmp_path / "ERP Documents")
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token), root


def wait_for(app, page):
    deadline = time.monotonic() + 12
    while page.busy:
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Workspace request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_metrology_inventory_calibration_history_and_admin_guard(app, workspace, tmp_path, monkeypatch):
    client, root = workspace
    store = RemoteMetrologyStore(client)
    page = MetrologyLibraryPage(client, access=Access(permissions=frozenset({"metrology_library"})))
    try:
        wait_for(app, page)
        assert page.table.rowCount() == 0
        assert not page.tag_settings_button.isEnabled()
        invalid = ToolDialog(page, categories=page.categories)
        invalid.fields["name"].setText("Bad range")
        invalid.category.setCurrentText(page.categories[0])
        invalid.fields["range_min"].setText("1")
        with pytest.raises(ValueError, match="both a Range Min and Range Max"):
            invalid.value()
        invalid.close()

        class FilledDialog:
            def __init__(self, _parent, **kwargs):
                self.inner = ToolDialog(page, categories=kwargs.get("categories"))
                self.inner.fields["name"].setText("Digital Caliper")
                self.inner.category.setCurrentText(page.categories[0])
                self.inner.fields["calibration_interval_days"].setText("365")

            def exec(self):
                self.inner.accept()
                return QDialog.DialogCode.Accepted

            @property
            def result(self):
                return self.inner.result

        monkeypatch.setattr(metrology_library, "ToolDialog", FilledDialog)
        page.add_tool()
        wait_for(app, page)
        saved = store.list_tools()[0]
        assert saved.name == "Digital Caliper" and saved.asset_tag
        assert page.table.rowCount() == 1
        due_dialog = CalibrationDialog(page, saved)
        assert due_dialog.fields["next_due_on"].text() == (date.today() + timedelta(days=365)).isoformat()
        due_dialog.fields["performed_on"].setText("2026-06-01")
        assert due_dialog.fields["next_due_on"].text() == "2027-06-01"
        due_dialog.close()

        tool_id = saved.id
        event = store.record_calibration_event(
            tool_id,
            {
                "performed_on": "2026-12-01", "next_due_on": "2027-12-01",
                "performed_by": "Lab", "certificate_number": "CAL-9", "notes": "Within tolerance",
            },
        )
        assert event in store.list_calibration_events(tool_id)
        assert saved.id == InspectionTool.from_record(store.get_tool(tool_id).to_dict()).id
        import fitz
        pdf = tmp_path / "calibration.pdf"
        with fitz.open() as document:
            document.new_page().insert_text((40, 40), "Calibration")
            document.save(pdf)
        attached = store.attach_calibration_certificate(event.id, pdf)
        assert attached.certificate_path.startswith("400 QUALITY/CALIBRATION CERTIFICATES/")
        assert (root / attached.certificate_path).is_file()

        def view_certificate(dialog):
            dialog.findChild(QTableWidget).selectRow(0)
            next(button for button in dialog.findChildren(QPushButton) if button.text() == "View PDF").click()
            return QDialog.DialogCode.Accepted

        opened = []
        monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
        monkeypatch.setattr(metrology_library, "open_document", lambda _parent, _title, path, _what: opened.append(path))
        monkeypatch.setattr(QDialog, "exec", view_certificate)
        page._show_history([attached])
        wait_for(app, page)
        assert len(opened) == 1 and root not in opened[0].parents
        assert opened[0].read_bytes() == pdf.read_bytes()

        admin = MetrologyLibraryPage(client, access=Access(permissions=frozenset({ADMIN_PERMISSION})))
        try:
            wait_for(app, admin)
            assert admin.tag_settings_button.isEnabled()
        finally:
            admin.close()
        assert not root.exists() or root.is_dir()
    finally:
        page.close()


def test_metrology_search_and_category_preserve_only_visible_selections(app, workspace):
    client, _ = workspace
    store = RemoteMetrologyStore(client)
    caliper = store.add_tool({
        "name": "Digital Caliper", "category": "Caliper", "serial_number": "QC-17",
        "manufacturer": "Mitutoyo", "model": "D42", "description": "Receiving bench",
        "range_min": 0, "range_max": 150, "range_unit": "mm", "next_calibration_due_on": "2027-03-12",
    })
    gauge = store.add_tool({"name": "Digital", "category": "Custom Gauge", "status": "maintenance"})
    page = MetrologyLibraryPage(client)
    try:
        wait_for(app, page)
        page.search.setText("digital")
        assert [page.table.item(i, 0).text() for i in range(2)] == ["Digital", "Digital Caliper"]
        page.table.selectRow(0)
        page.category_filter.setCurrentText("Caliper")
        assert page.table.rowCount() == 1 and page.table.item(0, 0).text() == caliper.name
        assert not page.selected_id and not page.edit_button.isEnabled() and not page.calibration_button.isEnabled()
        page.search.setText("mitutoyo d42 bench 0-150 qc-17 2027-03")
        assert page.table.rowCount() == 1
        page.table.selectRow(0)
        page.refresh_button.click()
        wait_for(app, page)
        assert page.category_filter.currentText() == "Caliper" and page.search.text().endswith("2027-03")
        assert page.selected_id == str(caliper.id)
        page.search.setText("maintenance")
        assert not page.table.rowCount() and not page.history_button.isEnabled()
        page.category_filter.setCurrentText("Custom Gauge")
        assert page.table.rowCount() == 1 and page.table.item(0, 0).text() == gauge.name
        page.category_filter.setCurrentIndex(0)
        page.search.setText("calipr")
        assert "suggestions" in page.match_hint.text() and page.table.rowCount() == 1
        assert not page.selected_id
        page.search.setText(caliper.asset_tag)
        assert page.table.rowCount() == 1 and page.match_hint.isHidden()
    finally:
        page.close()


def test_metrology_exact_tag_reveals_hidden_tool_instead_of_editing_selected_tool(app, workspace, monkeypatch):
    client, _ = workspace
    store = RemoteMetrologyStore(client)
    store.add_tool({"name": "Caliper", "category": "Caliper"})
    gauge = store.add_tool({"name": "Gauge", "category": "Height Gauge"})
    opened = []

    def inspect_tool(dialog):
        opened.append(dialog.tool.id)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(ToolDialog, "exec", inspect_tool)
    page = MetrologyLibraryPage(client)
    try:
        wait_for(app, page)
        page.search.setText("Caliper")
        page.category_filter.setCurrentText("Caliper")
        page.table.selectRow(0)
        page.tag_find.setText(gauge.asset_tag)
        page.find_button.click()
        wait_for(app, page)
        assert opened == [gauge.id] and page.selected_id == str(gauge.id)
        assert not page.search.text() and page.category_filter.currentIndex() == 0
    finally:
        page.close()


def test_certificate_ribbon_class_management_and_draft(app, workspace, tmp_path, monkeypatch):
    client, _ = workspace
    session = WorkspaceSession(client, Access(permissions=frozenset({"material_certificates"})), "Test API")
    settings = QSettings(str(tmp_path / "classes.ini"), QSettings.Format.IniFormat)
    window = MasterQtShell(session=session, settings=settings)
    page = window.pages["material_certificates"]
    names = iter(["Nickel", "Alloy 625", "625"])
    monkeypatch.setattr(QInputDialog, "getText", lambda *_, **kwargs: (next(names), True))

    def manage(dialog):
        dialog.add_class.click()
        wait_for(app, dialog)
        dialog.add_subclass.click()
        wait_for(app, dialog)
        dialog.rename.click()
        wait_for(app, dialog)
        assert dialog.view.currentItem().text(0) == "625"

    monkeypatch.setattr(material_certificates.MaterialClassesDialog, "exec", manage)
    try:
        wait_for(app, page)
        menu = window.module_menus["material_certificates"]
        assert menu.title() == window.modules["material_certificates"].label == "Material Library"
        action = next(action for action in menu.actions() if action.text() == "Manage Classes...")
        action.trigger()
        wait_for(app, page)
        assert not page.dirty and not page.material_subclass.isEnabled()
        page.material_class.setCurrentText("STAINLESS STEEL")
        page.material_subclass.setCurrentText("316L")
        assert page.material_subclass.currentText() == "316L" and page.dirty
        page.material_class.setCurrentText("Nickel")
        assert page.material_subclass.currentText() == "" and page.material_subclass.findText("316L") == -1
        page.material_subclass.setCurrentText("625")
        draft = json.loads(json.dumps(page.session_draft()))
        page.display(None)
        page.session_restore(draft)
        pdf = tmp_path / "mill.pdf"
        pdf.write_bytes(b"%PDF-1.4\nnickel\n%%EOF")
        page.fields["cert_number"].setText("NI-1")
        page.source = str(pdf)
        page.save_button.click()
        wait_for(app, page)
        saved, = client.material_certificates()
        assert (saved.material_class, saved.material_subclass) == ("Nickel", "625")
        assert not page.dirty
        page.material_class.setCurrentText("BRASS")
        assert not page.material_subclass.isEnabled() and page.dirty
        page.save_button.click()
        wait_for(app, page)
        updated = client.material_certificate(saved.entity_id)
        assert (updated.material_class, updated.material_subclass) == ("BRASS", "")
    finally:
        page.display(None)
        window.close()


def test_certificate_filter_ranking_sorting_and_hidden_draft(app, workspace, tmp_path):
    client, _ = workspace
    store = RemoteCertificateStore(client)
    for record in (
        Certificate(cert_number="A-316L", supplier="Foundry", material_class="BRASS", heat_number="H-53"),
        Certificate(cert_number="B", supplier="Mill", material_class="STAINLESS STEEL",
                    material_subclass="316L", material="Round bar", notes="Pickled"),
        Certificate(cert_number="C", material_class="STAINLESS STEEL", material="Plate", is_finished=True),
    ):
        pdf = tmp_path / f"{record.cert_number}.pdf"
        pdf.write_bytes(b"%PDF-1.4\n" + record.cert_number.encode() + b"\n%%EOF")
        store.register(record, pdf)
    page = MaterialCertificatesPage(client)

    def numbers():
        return [page.table.item(row, 0).text() for row in range(page.table.rowCount())]

    try:
        wait_for(app, page)
        assert page.table.isSortingEnabled()
        page.table.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        assert numbers()[-1] == "A-316L"
        page.search.setText("316l")
        assert numbers() == ["B", "A-316L"]
        page.search.setText("mill pickled round")
        assert numbers() == ["B"]
        page.search.setText("finished")
        assert numbers() == ["C"]
        page.search.setText("foundri")
        assert numbers() == ["A-316L"] and "suggestions" in page.match_hint.text()
        assert page.current is None
        page.class_filter.setCurrentText("STAINLESS STEEL")
        assert not numbers()
        page.search.clear()
        assert numbers() == ["B", "C"]
        page.subclass_filter.setCurrentText("316L")
        assert numbers() == ["B"]
        page.table.selectRow(0)
        page.notes.setPlainText("Unfinished edit")
        draft = page.session_draft()
        page.class_filter.setCurrentText("BRASS")
        assert numbers() == ["A-316L"] and not page.subclass_filter.isEnabled()
        assert page.session_draft() == draft and not page.table.selectedItems()
        page.refresh_button.click()
        wait_for(app, page)
        assert page.session_draft() == draft and numbers() == ["A-316L"]
        page.search.setText("h-53")
        assert numbers() == ["A-316L"] and "suggestions" not in page.match_hint.text()
        page.class_filter.setCurrentIndex(0)
        page.search.clear()
        assert page.table.item(page.table.currentRow(), 0).text() == "B"
        assert page.session_draft() == draft
    finally:
        page.close()


def test_certificate_save_and_shortcut_keep_typed_and_historical_suppliers(app, workspace, tmp_path, monkeypatch):
    client, _ = workspace
    contacts = RemoteCustomerStore(client)
    supplier = Customer(name="Acme Metals", customer_code="ZX7", is_supplier=True, is_customer=False)
    contacts.save(supplier)
    contacts.save(Customer(name="Customer only", customer_code="BUY"))
    contacts.save(Customer(name="Former", customer_code="OLD", is_supplier=True, inactive=True))
    pdf = tmp_path / "mill.pdf"
    pdf.write_bytes(b"%PDF-1.4\nmill\n%%EOF")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(pdf), ""))
    page = MaterialCertificatesPage(client)
    page.show()
    try:
        wait_for(app, page)
        page.new_button.click()
        page.save_button.click()
        assert "Choose an existing PDF" in page.status.text()
        page.choose_pdf_button.click()
        page.save_button.click()
        assert "certificate number" in page.status.text()
        assert not client.material_certificates()
        wait_for(app, page.supplier)
        assert page.supplier.count() == 1 and page.supplier.itemText(0) == "Acme Metals"
        assert page.supplier.currentText() == ""
        completion = page.supplier.lineEdit().completer()
        completion.setCompletionPrefix("zx7")
        assert completion.currentCompletion() == "Acme Metals"
        page.supplier.setCurrentIndex(0)
        number = page.fields["cert_number"]
        number.setText("M-1")
        number.setFocus()
        QTest.keyClick(number, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        assert not page.save_button.isEnabled() and not page.supplier.isEnabled()
        wait_for(app, page)
        record, = client.material_certificates()
        assert record.supplier == "Acme Metals" and not page.dirty
        supplier.inactive = True
        contacts.save(supplier)
        page.supplier.showPopup()
        wait_for(app, page.supplier)
        page.supplier.hidePopup()
        assert page.supplier.count() == 0 and page.supplier.currentText() == "Acme Metals"
        assert not page.dirty
        page.supplier.setEditText("One-off mill")
        page.session_restore(page.session_draft())
        page.save_button.click()
        wait_for(app, page)
        updated, = client.material_certificates()
        assert updated.supplier == "One-off mill"
        assert (updated.entity_id, updated.file_path) == (record.entity_id, record.file_path)
    finally:
        page.close()


def test_certificate_row_switch_protects_new_entries_and_shared_pdf_lines(app, workspace, tmp_path, monkeypatch):
    client, _ = workspace
    pdf = tmp_path / "packet.pdf"
    pdf.write_bytes(b"%PDF-1.4\npacket\n%%EOF")
    answers = iter([QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Discard] * 2)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: next(answers))
    page = MaterialCertificatesPage(client)
    page.show()
    try:
        wait_for(app, page)
        page.source = str(pdf)
        page.fields["cert_number"].setText("A")
        page.save_button.click()
        wait_for(app, page)
        original = page.current
        assert original is not None
        for button in (page.new_button, page.new_material_button):
            button.click()
            wait_for(app, page)
            if button is page.new_button:
                page.fields["cert_number"].setText("B")
                page.source = str(pdf)
            page.fields["material"].setText("Unfinished")
            draft = page.session_draft()
            cell = page.table.visualItemRect(page.table.item(0, 0)).center()
            QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=cell)
            assert page.session_draft() == draft and not page.table.selectedItems()
            QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=cell)
            assert page.current == original and not page.dirty
    finally:
        page.close()


def test_certificate_registration_separate_material_line_and_stale_metadata(app, workspace, tmp_path, monkeypatch):
    client, root = workspace
    pdf = tmp_path / "mill-certificate.pdf"
    pdf.write_bytes(b"%PDF-1.4\nmaterial certificate\n%%EOF")
    page = MaterialCertificatesPage(client)
    store = RemoteCertificateStore(client)
    try:
        wait_for(app, page)
        page.new_certificate()
        page.fields["cert_number"].setText("CERT-100")
        page.fields["supplier"].setText("Supplier")
        page.fields["material"].setText("316L")
        page.source = str(pdf)
        page.save_button.click()
        wait_for(app, page)
        records = store.list_records()
        assert len(records) == 1 and page.table.rowCount() == 1
        first = records[0]
        assert first.cert_number == "CERT-100" and not first.is_finished
        assert store.pdf(first).is_relative_to(root)
        finished = store.load(first.entity_id)
        finished.is_finished = True
        store.save_metadata(finished)
        with pytest.raises(ValueError, match="Used / Finished"):
            store.require_available(store.load(first.entity_id))

        # The same PDF returns the existing record unless an explicit new material line is chosen.
        page.new_certificate()
        page.fields["cert_number"].setText("ignored on duplicate")
        page.fields["material"].setText("316L")
        page.source = str(pdf)
        page.save_button.click()
        wait_for(app, page)
        assert len(store.list_records()) == 1

        page.new_material_line()
        wait_for(app, page)
        assert page.fields["cert_number"].text() == "CERT-100"
        assert page.shared.entity_id == first.entity_id and not page.source
        page.save_button.click()
        assert "Enter the Material / Spec" in page.status.text()
        page.fields["material"].setText("17-4 PH")
        page.fields["heat_number"].setText("H-2")
        page.save_button.click()
        wait_for(app, page)
        records = store.list_records()
        assert len(records) == 2
        assert {record.material for record in records} == {"316L", "17-4 PH"}

        current = page.current
        assert current is not None
        external = store.load(current.entity_id)
        external.notes = "Saved elsewhere"
        store.save_metadata(external)
        page.notes.setPlainText("My stale edit")
        row = page.table.currentRow()
        page.table.clearSelection()
        page.table.selectRow(row)
        assert page.notes.toPlainText() == "My stale edit"
        monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.StandardButton.Cancel)
        page.table.selectRow(1 - row)
        assert page.table.currentRow() == row and page.notes.toPlainText() == "My stale edit"
        page.save_button.click()
        wait_for(app, page)
        assert "changed by someone else" in page.status.text()
        assert page.dirty
        assert store.load(current.entity_id).notes == "Saved elsewhere"
    finally:
        page.close()


def test_certificate_draft_preserves_pdf_and_stale_metadata_protection(app, workspace, tmp_path):
    client, _root = workspace
    pdf = tmp_path / "certificate.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF")
    page = MaterialCertificatesPage(client)
    store = RemoteCertificateStore(client)
    try:
        wait_for(app, page)
        page.fields["cert_number"].setText("CERT-DRAFT")
        page.fields["material"].setText("316L")
        page.source = str(pdf)
        draft = json.loads(json.dumps(page.session_draft()))
        page.display(None)
        page.session_restore(draft)
        assert page.source == str(pdf)
        assert page.fields["material"].text() == "316L"
        page.save_button.click()
        wait_for(app, page)

        page.notes.setPlainText("Local edit")
        draft = json.loads(json.dumps(page.session_draft()))
        external = store.load(page.current.entity_id)
        external.notes = "Changed elsewhere"
        store.save_metadata(external)
        page.session_restore(draft)
        page.save_button.click()
        wait_for(app, page)
        assert "changed by someone else" in page.status.text()
        assert page.notes.toPlainText() == "Local edit"
        assert store.load(external.entity_id).notes == "Changed elsewhere"
    finally:
        page.close()


def test_tooling_catalog_fusion_import_and_churn_profile_use_remote_store(app, workspace, tmp_path, monkeypatch):
    client, _root = workspace
    store = RemoteToolingStore(client)
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        page.add_item()
        editor = page.dialog
        assert isinstance(editor, ToolItemDialog)
        editor.description.setText("Quarter-inch end mill")
        editor.store_supplier(SupplierPrice(supplier="Toolmaker", supplier_part="EM-025", price=24.50))
        editor.save_button.click()
        wait_for(app, page)
        items = store.items()
        assert len(items) == 1
        item = next(iter(items.values()))
        assert item.description == "Quarter-inch end mill" and item.unit_price() == 24.5

        fusion = tmp_path / "Shop - Test Mill.json"
        fusion.write_text(json.dumps({"data": [{
            "guid": "fusion-guid-1", "description": "Fusion cutter", "type": "flat end mill",
            "unit": "inches", "geometry": {"DC": 0.25, "NOF": 3, "OAL": 2.0},
            "post-process": {"number": 7}, "vendor": "Maker", "product-id": "FM-1",
        }]}), encoding="utf-8")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args, **kwargs: (str(fusion), ""))
        page.import_fusion()
        wait_for(app, page)
        preview = page.dialog
        assert isinstance(preview, FusionImportDialog)
        assert preview.machine.currentText() == "Test Mill" and "New machine" in preview.summary.text()
        assert not store.machines() and preview.rows.rowCount() > 0
        preview.machine.setEditText("Other Mill")
        assert not preview.save_button.isEnabled() and not preview.rows.rowCount()
        preview.accept()
        assert not store.assemblies()

        def unavailable(*_):
            raise OSError("Preview service unavailable")

        with monkeypatch.context() as failures:
            failures.setattr(page.store, "preview_import", unavailable)
            preview.refresh_button.click()
            wait_for(app, page)
        assert "Preview service unavailable" in preview.error.text()
        assert "Loading" not in preview.summary.text() and not preview.save_button.isEnabled()
        capacity = RemoteMachineCapacityStore(client)
        machine = Machine("Test Mill", "Mill")
        capacity.save(machine)
        capacity.save(replace(machine, name="Renamed Mill"))
        preview.machine.setEditText("Test Mill")
        preview.refresh_button.click()
        wait_for(app, page)
        assert "Shared machine: Renamed Mill" in preview.summary.text()
        assert preview.machine.currentText() == "Renamed Mill"
        preview.save_button.click()
        wait_for(app, page)
        assert "Imported for Renamed Mill" in page.status.text()
        assert [a.machine_id for a in store.assemblies()] == [machine.entity_id]
        assert not any(row.action == "New" for row in store.preview_import(read_library(fusion), "Test Mill").rows)

        page.add_profile()
        profile = page.dialog
        assert isinstance(profile, ChurnProfileDialog)
        profile.name.setText("Mill profile")
        profile.profile.lines.append(replace(WearLine.from_item(item), life_minutes=60, usage_percent=50))
        profile.save_button.click()
        wait_for(app, page)
        assert store.profiles()[0].name == "Mill profile"
        assert item.entity_id in store.items()
    finally:
        page.close()


def test_material_label_uses_workspace_root_and_close_guard(app, workspace, tmp_path, monkeypatch):
    client, root = workspace
    downloads = tmp_path / "Downloads"
    monkeypatch.setattr("material_certificates.labels.downloads_folder", lambda: downloads)
    monkeypatch.setattr(material_certificates.GeneratedFilesDialog, "show", lambda self: None)
    page = MaterialCertificatesPage(client)
    store = RemoteCertificateStore(client)
    pdf = tmp_path / "material.pdf"
    pdf.write_bytes(b"%PDF-1.4\nlabel source\n%%EOF")
    try:
        wait_for(app, page)
        page.new_certificate()
        page.fields["cert_number"].setText("LABEL-1")
        page.fields["supplier"].setText("Supplier")
        page.fields["material"].setText("316 Stainless")
        page.fields["material_tag"].setText("316L bar")
        page.source = str(pdf)
        page.save_button.click()
        wait_for(app, page)
        record = page.current
        assert record is not None

        external = store.load(record.entity_id)
        external.notes = "Changed remotely"
        store.save_metadata(external)
        page.material_label()
        wait_for(app, page)
        assert "changed on another computer" in page.status.text()
        assert not list(root.rglob("Material Tag *.png"))
        assert not list(downloads.rglob("*.png"))

        page.refresh()
        wait_for(app, page)
        page.display(store.load(record.entity_id))
        page.material_label()
        wait_for(app, page)
        erp_labels = list(root.rglob("Material Tag *.png"))
        download_labels = list(downloads.rglob("*.png"))
        assert len(erp_labels) == len(download_labels) == 1
        assert erp_labels[0].is_relative_to(root)
        assert download_labels[0].is_relative_to(downloads)

        page.fields["material"].setText("Unsaved material")
        page.material_label()
        assert "Save your changes" in page.status.text()
        monkeypatch.setattr(
            QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel,
        )
        assert not page.confirm_close()
        monkeypatch.setattr(
            QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Discard,
        )
        assert page.confirm_close()
        page.request = SimpleNamespace(running=True)
        page._set_controls()
        assert not page.confirm_close()
        assert not page.label_button.isEnabled()
    finally:
        page.close()


def test_certificates_work_on_a_pc_that_cannot_see_the_document_folder(app, workspace, tmp_path, monkeypatch):
    client, root = workspace

    def unavailable():
        raise document_store.DocumentRootUnavailable("This PC cannot see the ERP document folder.")

    # Only this PC's side loses the folder; the API in this process still uses it.
    monkeypatch.setattr("erp_api.client.current_document_root", unavailable)
    monkeypatch.setattr(RemoteCertificateStore, "pdf", staticmethod(lambda record: pytest.fail("Read the folder")))
    downloads, opened = tmp_path / "Downloads", []
    monkeypatch.setattr("material_certificates.labels.downloads_folder", lambda: downloads)
    monkeypatch.setattr(material_certificates.GeneratedFilesDialog, "show", lambda self: None)
    monkeypatch.setattr(material_certificates, "open_file", opened.append)
    pdf = tmp_path / "mill.pdf"
    pdf.write_bytes(b"%PDF-1.4\nsent from a remote PC\n%%EOF")
    page = MaterialCertificatesPage(client)
    store = RemoteCertificateStore(client)
    try:
        wait_for(app, page)
        page.new_certificate()
        page.fields["cert_number"].setText("REMOTE-1")
        page.fields["material"].setText("316L")
        page.source = str(pdf)
        page.save_button.click()
        wait_for(app, page)
        first = page.current
        assert first is not None and (root / first.file_path).read_bytes() == pdf.read_bytes(), page.status.text()

        page.open_pdf()
        wait_for(app, page)
        assert len(opened) == 1 and opened[0].is_relative_to(tmp_path / "opened-files"), page.status.text()
        assert opened[0].read_bytes() == pdf.read_bytes()

        page.new_material_line()
        wait_for(app, page)
        page.fields["material"].setText("17-4 PH")
        page.fields["material_tag"].setText("17-4 bar")
        page.save_button.click()
        wait_for(app, page)
        records = store.list_records()
        assert len(records) == 2 and {record.file_path for record in records} == {first.file_path}

        for _ in range(2):
            page.material_label()
            wait_for(app, page)
        assert "Material label saved" in page.status.text(), page.status.text()
        assert len(list(root.rglob("Material Tag *.png"))) == len(list(downloads.rglob("*.png"))) == 1
    finally:
        page.close()


def test_tooling_where_used_navigation_and_build_sheet_paths(app, workspace, tmp_path, monkeypatch):
    import fitz

    client, root = workspace
    store = RemoteToolingStore(client)
    item = ToolItem(
        description="Quarter-inch cutter", suppliers=[
            SupplierPrice(supplier="Toolmaker", supplier_part="C-25", price=24),
        ],
    )
    store.save_item(item)
    assembly = ToolAssembly(
        name="Roughing Tool", machine="Test Mill", tool_number=7,
        components=[Component(item.entity_id, quantity=2, role="Cutter")],
    )
    store.save_assembly(assembly)
    store.save_assembly(ToolAssembly(
        name="Finishing Tool", machine="Test Mill", tool_number=8, components=[Component(item.entity_id)],
    ))
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        page.catalog_tab.select(item.entity_id)
        page.assembly_search.setText("different assembly")

        def choose_assembly(dialog):
            dialog.selected_id = assembly.entity_id
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(tooling_library.WhereUsedDialog, "exec", choose_assembly)
        page.where_used()
        assert page.tabs.currentWidget() is page.assemblies_table.parentWidget()
        selected_row = next(
            row for row in range(page.assemblies_table.rowCount())
            if page.assemblies_table.item(row, 0).data(Qt.ItemDataRole.UserRole) == assembly.entity_id
        )
        assert page.assemblies_table.currentRow() == selected_row

        # A used catalog item cannot be deleted; the same navigation is offered instead.
        page.catalog_tab.select(item.entity_id)
        page.delete_item()
        assert item.entity_id in store.items()

        downloads = tmp_path / "Downloads"
        monkeypatch.setattr(generated_files, "downloads_folder", lambda: downloads)
        monkeypatch.setattr(generated_files.GeneratedFilesDialog, "show", lambda self: None)
        opened = []
        monkeypatch.setattr(generated_files, "open_file", opened.append)
        page.assemblies_table.selectRow(selected_row)
        page.include_cost.setChecked(True)
        page.build_sheets()
        wait_for(app, page)
        erp_sheets = list(root.rglob("Tool Build Sheet *.pdf"))
        downloads_sheets = list(downloads.rglob("Tool Build Sheet *.pdf"))
        assert len(erp_sheets) == len(downloads_sheets) == 1
        assert erp_sheets[0].is_relative_to(root)
        assert downloads_sheets[0].is_relative_to(downloads)
        assert opened == downloads_sheets
        page.assemblies_table.selectAll()
        page.build_sheets()
        wait_for(app, page)
        with fitz.open(opened[-1]) as document:
            assert document.page_count == 2
            text = "".join(sheet.get_text() for sheet in document)
            assert "Roughing Tool" in text and "Finishing Tool" in text and "$48.00" in text

        # A connected server's private document root is never bypassed. Offer a safe local
        # Save As destination and make clear that it is not an ERP-managed copy.
        local_sheet = tmp_path / "local-only-tool-sheet.pdf"

        def unavailable_root():
            raise document_store.DocumentRootUnavailable("The server document folder is not mounted here.")

        monkeypatch.setattr("erp_api.files.current_document_root", unavailable_root)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
        )
        suggested = []
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName",
            lambda *args, **kwargs: suggested.append(Path(args[2]).name) or (str(local_sheet), "PDF files (*.pdf)"),
        )
        page.assemblies_table.selectRow(selected_row)
        page.edit_assembly()
        editor = page.dialog
        editor.name.setText("Unsaved bench/setup")
        editor.include_cost.setChecked(False)
        editor._print()
        wait_for(app, page)
        assert suggested == ["Tool Build Sheet T7 Unsaved bench-setup.pdf"]
        assert local_sheet.is_file()
        assert "not an ERP copy" in page.status.text()
        assert opened[-1].is_relative_to(downloads)
        with fitz.open(opened[-1]) as document:
            assert document.page_count == 1
            assert "Unsaved bench/setup" in document[0].get_text() and "$" not in document[0].get_text()
        assert page.dialog is editor and all(a.name != "Unsaved bench/setup" for a in store.assemblies())
        editor.keep_draft()
    finally:
        page.close()


def test_tooling_catalog_filters_sort_within_groups_and_keep_expanded_groups(app):
    page = ToolingLibraryPage()
    try:
        browser = page.catalog_tab
        priced = ToolItem(item_type="Drill", series="HSS", description="Drill #7", diameter_in=.201, suppliers=[
            SupplierPrice(supplier="First", supplier_part="J-1", price=36, pack_qty=12, is_preferred=True),
            SupplierPrice(supplier="Second", supplier_part="ALT-223", price=5),
        ])
        nearby = ToolItem(item_type="Drill", series="HSS", description="Drill #10", diameter_in=.206)
        smaller = ToolItem(item_type="Drill", series="HSS", description="Drill #2", diameter_in=.1969)
        blank = ToolItem(item_type="Drill", series="HSS", description="No diameter", notes="clamps .201-.25")
        retired = ToolItem(item_type="Drill", description="Retired", is_active=False)
        items = {item.entity_id: item for item in (priced, nearby, smaller, blank, retired)}
        browser.load(items, {priced.entity_id: 2}, {})
        parent = browser.view.topLevelItem(0)
        assert parent.text(0) == "Drill  (4)" and not parent.isExpanded()
        assert parent.child(0).text(0) == "HSS  (4)"
        assert list(browser.rows) == [smaller.entity_id, priced.entity_id, nearby.entity_id, blank.entity_id]
        assert browser.rows[priced.entity_id].text(4) == "$36.00 / 12"
        assert browser.rows[priced.entity_id].text(5) == "2"
        browser.expand_all(True)
        browser.sort_by(1)
        assert list(browser.rows) == [nearby.entity_id, priced.entity_id, smaller.entity_id, blank.entity_id]
        browser.load(items, {}, {})
        assert all(row.isExpanded() for row in browser.groups.values())
        browser.expand_all(False)
        browser.search.setText(".201")
        assert set(browser.rows) == {smaller.entity_id, priced.entity_id, nearby.entity_id}
        assert 'nearest to 0.201": Drill #7' in browser.info.text()
        assert all(row.isExpanded() for row in browser.groups.values())
        browser.search.setText("second 223")
        assert list(browser.rows) == [priced.entity_id]
        browser.needs_info.setChecked(True)
        assert not browser.rows
        browser.search.clear()
        browser.show_discontinued.setChecked(True)
        browser.series_filter.setCurrentText("(no series)")
        assert list(browser.rows) == [retired.entity_id]
        browser.type_filter.setCurrentText("Drill")
        assert browser.series_filter.currentText() == "All series"
    finally:
        page.close()


def test_tooling_open_editor_can_be_captured_and_restored(app, workspace):
    client, _root = workspace
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        page.add_item()
        editor = page.dialog
        editor.description.setText("Unfinished cutter")
        editor.pack_qty.setText("incomplete")
        assert page.has_unsaved_changes()
        draft = json.loads(json.dumps(page.session_draft()))
        with pytest.raises(RuntimeError, match="Close the current"):
            page.session_restore(draft)
        editor.keep_draft()
        page.drafts.clear()
        page.session_restore(draft)
        page.resume_item.click()
        assert page.dialog.description.text() == "Unfinished cutter"
        assert page.dialog.pack_qty.text() == "incomplete"
        page.dialog.keep_draft()
    finally:
        page.close()


def test_tooling_supplier_registry_geometry_drafts_and_copy_identity(app, workspace, monkeypatch):
    client, _ = workspace
    contacts = RemoteCustomerStore(client)
    old = Customer(name="Former", customer_code="OLD", inactive=True, is_supplier=True)
    contacts.save(old)
    contacts.save(Customer(name="Supply House", customer_code="XYZ", is_supplier=True, is_customer=False))
    contacts.save(Customer(name="Buyer only"))
    store = RemoteToolingStore(client)
    store.add_series("Drill", "Jobber")
    saved = ToolItem(item_type="Drill", description="Spotter", manufacturer="Maker", manufacturer_part="Source",
                     shank_in=.20123456,
                     fusion_type="drill", suppliers=[SupplierPrice(supplier="Former", supplier_part="SP", price=4)])
    store.save_item(saved)
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        page.show_item(saved.entity_id)
        page.edit_item()
        editor = page.dialog
        assert isinstance(editor, ToolItemDialog)
        assert editor.series.findText("Jobber") >= 0 and editor.series.currentText() == ""
        editor.series.setEditText("Typed family")
        editor.geometry_fields["diameter_in"].setText("13/64")
        editor.geometry_fields["overall_length_in"].setText("1-1/2")
        editor.geometry_fields["corner_radius_in"].setText("0.5mm")
        editor.geometry_fields["grade"].setText("TiN")
        editor.pack_qty.clear()
        editor.save_button.click()
        assert "Pack qty" in editor.error.text() and not page.busy
        editor.pack_qty.setText("2")
        assert not editor.error.text()
        supplier = SupplierDialog(editor, editor.supplier_store, saved.suppliers[0])
        wait_for(app, supplier.supplier)
        assert supplier.supplier.count() == 1 and supplier.supplier.itemText(0) == "Supply House"
        assert supplier.value() == saved.suppliers[0]
        completion = supplier.supplier.lineEdit().completer()
        completion.setCompletionPrefix("xyz")
        assert completion.currentCompletion() == "Supply House"
        old.inactive = False
        contacts.save(old)
        supplier.supplier.showPopup()
        wait_for(app, supplier.supplier)
        assert supplier.supplier.findText("Former") >= 0 and supplier.value() == saved.suppliers[0]
        supplier.supplier.setEditText("Typed supplier")
        supplier.price.setText("$1,200")
        supplier.pack_qty.setText("12")
        editor.store_supplier(supplier.value())
        supplier.close()
        editor.store_supplier(SupplierPrice(supplier="Supply House", supplier_part="S-2", price=36, pack_qty=12))
        editor.set_preferred()
        editor.keep_draft()
        assert not page.import_button.isEnabled()
        monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.StandardButton.Cancel)
        assert not page.confirm_close()
        page.session_restore(json.loads(json.dumps(page.session_draft())))
        page.resume_item.click()
        assert page.dialog.geometry_fields["diameter_in"].text() == "13/64"
        page.dialog.save_button.click()
        wait_for(app, page)
        item = store.items()[saved.entity_id]
        assert (item.diameter_in, item.overall_length_in, item.corner_radius_in) == (.20312, 1.5, .01969)
        assert item.shank_in == saved.shank_in
        assert (item.manufacturer, item.manufacturer_part, item.fusion_type) == ("Maker", "Source", "drill")
        assert item.series == "Typed family" and item.grade == "TiN"
        assert item.suppliers[0].entity_id == saved.suppliers[0].entity_id
        assert item.suppliers[0].supplier == "Typed supplier" and item.suppliers[0].price == 1200
        assert item.unit_price() == 3 and [s.is_preferred for s in item.suppliers] == [False, True]
        page.duplicate_item()
        copy = page.dialog.value()
        assert copy.entity_id != item.entity_id and not (copy.manufacturer or copy.manufacturer_part or copy.fusion_type)
        assert not {s.entity_id for s in copy.suppliers}.intersection(s.entity_id for s in item.suppliers)
        monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.StandardButton.Discard)
        page.dialog.reject()
        assert len(store.items()) == 1
    finally:
        page.close()


def test_tooling_keeps_unlisted_types_and_blocks_stale_edits_after_save(app, workspace, monkeypatch):
    client, _ = workspace
    store = RemoteToolingStore(client)
    item = ToolItem(item_type="Legacy type", description="Special cutter")
    store.save_item(item)
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        page.custom_types.clear()
        page.show_item(item.entity_id)
        page.edit_item()
        page.dialog.description.setText("Special cutter - updated")
        page.dialog.keep_draft()
        page.resume_item.click()

        def unavailable():
            raise OSError("Catalog unavailable")

        with monkeypatch.context() as failures:
            failures.setattr(page.store, "items", unavailable)
            page.dialog.save_button.click()
            wait_for(app, page)
        assert page.dialog is None and not page.tabs.isEnabled()
        assert "Saved." in page.status.text() and "Catalog unavailable" in page.status.text()
        assert store.items()[item.entity_id] == replace(item, description="Special cutter - updated")
        page.refresh_button.click()
        wait_for(app, page)
        assert page.tabs.isEnabled() and page.items == store.items()
    finally:
        page.close()


def test_tooling_assembly_machine_identity_reorder_and_resume_preserve_repeated_parts(app, workspace):
    client, _ = workspace
    machines = RemoteMachineCapacityStore(client)
    first, second = Machine("CNC 1", "Mill"), Machine("CNC 2", "Mill")
    machines.save(first)
    machines.save(second)
    store = RemoteToolingStore(client)
    item = ToolItem(description="Cutter", overall_length_in=2, suppliers=[
        SupplierPrice(supplier="Tools", supplier_part="ALT-2", price=12),
    ])
    store.save_item(item)
    store.save_item(ToolItem(description="Retired", is_active=False))
    parts = [Component(item.entity_id, quantity=n, notes=str(n), from_fusion=n == 1) for n in (1, 2, 3)]
    assembly = ToolAssembly(name="Rougher", machine=first.name, tool_number=7, stick_out_in=.75,
                            fusion_guid="source-guid", components=parts)
    store.save_assembly(assembly)
    store.save_assembly(ToolAssembly(name="Occupied", machine=second.name, tool_number=7))
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        page.machine_filter.setCurrentText(first.name)
        page.assembly_search.setText("ALT-2")
        machines.save(replace(first, name="Renamed CNC"))
        page.machine_filter.refresh()
        wait_for(app, page.machine_filter)
        assert page.machine_filter.currentText() == "Renamed CNC" and page.assemblies_table.rowCount() == 1
        page.show_assembly(assembly.entity_id)
        page.edit_assembly()
        editor = page.dialog
        assert isinstance(editor, AssemblyDialog)
        editor.override.setText("2-1/2")
        assert "not less than OAL" in editor.totals.text() and "$72.00" in editor.totals.text()
        editor.machine.setEditText("New name")
        assert editor.value().machine_id == ""
        editor.machine.setCurrentText(second.name)
        assert editor.value().machine_id == second.entity_id
        picker = ComponentDialog(editor, page.items, {})
        assert picker.picker.view.topLevelItemCount() == 1
        picker.picker.view.setCurrentItem(picker.picker.view.topLevelItem(0))
        picker.role.setEditText("Custom role")
        picker.picker.search.setText("tools alt-2")
        assert picker.value().role == "Custom role"
        picker.close()
        editor.component_table.selectRow(1)
        flags = QItemSelectionModel.SelectionFlag
        editor.component_table.selectionModel().select(
            editor.component_table.model().index(2, 0), flags.Select | flags.Rows,
        )
        editor.component_table.setFocus()
        QTest.qWait(30)
        QTest.keyClick(editor.component_table, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert editor.components == [parts[1], parts[2], parts[0]]
        assert len(editor.component_table.selectionModel().selectedRows()) == 2
        editor.component_table.selectRow(0)
        editor.open_item.click()
        assert page.tabs.currentWidget() is page.catalog_tab and page.catalog_tab.selected_id == item.entity_id
        page.tabs.setCurrentIndex(1)
        page.resume_assembly.click()
        editor = page.dialog
        editor.save_button.click()
        wait_for(app, page)
        assert page.dialog is editor and "already used" in editor.error.text()
        editor.number.setText("T8")
        editor.save_button.click()
        wait_for(app, page)
        saved = next(row for row in store.assemblies() if row.entity_id == assembly.entity_id)
        assert (saved.machine_id, saved.machine, saved.tool_number) == (second.entity_id, second.name, 8)
        assert saved.components == [parts[1], parts[2], parts[0]] and saved.fusion_guid == "source-guid"
        assert saved.stick_out_in == .75 and saved.stick_out() == 2.5
        page.duplicate_assembly()
        copy = page.dialog.value()
        assert copy.entity_id != saved.entity_id and not copy.fusion_guid and copy.tool_number is None
        assert all(not c.from_fusion and c not in saved.components for c in copy.components)
        page.dialog.components.clear()
        assert not page.dialog.value().components
        page.dialog.keep_draft()
    finally:
        page.close()


def test_tooling_churn_snapshots_calculations_and_cancel_are_isolated(app, workspace, monkeypatch):
    client, _ = workspace
    store = RemoteToolingStore(client)
    insert = ToolItem(item_type="Insert", description="Twin", pack_qty=10,
                      suppliers=[SupplierPrice(supplier="Shop", supplier_part="IN-1", price=80)])
    other = ToolItem(item_type="Gun Drill", description="Twin")
    items = [insert, other, ToolItem(item_type="Holder"), ToolItem(item_type="Probe"),
             ToolItem(item_type="Sleeve"), ToolItem(is_active=False)]
    store.save_item(insert)
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        wear = WearLineDialog(page, {i.entity_id: i for i in items}, component_types={"Sleeve"})
        assert wear.picker.view.topLevelItemCount() == 2
        wear.picker.search.setText("IN-1")
        wear.picker.view.setCurrentItem(wear.picker.view.topLevelItem(0))
        assert float(wear.price.text()) == 8
        wear.life.setText("10")
        wear.life_unit.setCurrentText("Hours")
        wear.fusion.setText("0.5")
        wear.fusion_unit.setCurrentText("Hours")
        wear.usage.setText("80")
        wear.quantity.setText("4")
        wear.edges.setText("4")
        assert wear.value().cost(15) == pytest.approx(.16)
        wear.price.setText("7")
        wear.picker.view.sortByColumn(5, Qt.SortOrder.AscendingOrder)
        line = wear.value()
        assert line.item_id == insert.entity_id and line.unit_cost == 7 and line.fusion_minutes == 30
        wear.close()
        wear = WearLineDialog(page, {})
        wear.manual()
        wear.description.setText("Manual")
        wear.price.setText("0")
        wear.life.setText("120")
        wear.usage.setText("10")
        manual = wear.value()
        wear.close()
        assert not manual.item_id and manual.unit_cost == 0
        profile = ChurnProfile(name="Reusable", lines=[line, manual], fusion_total_minutes=60)
        store.save_profile(profile)
        page.refresh()
        wait_for(app, page)
        page.churn_table.selectRow(0)
        page.edit_profile()
        editor = page.dialog
        assert editor.line_list.item(0, 7).text() == "80.00 *"
        unchanged = WearLineDialog(editor, store.items(), editor.profile.lines[0])
        unchanged.notes.setText("New note")
        assert unchanged.value().unit_cost == 7
        unchanged.close()
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.No)
        editor.calculate_usage()
        assert editor.profile.lines[0].usage_percent == 80
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
        editor.calculate_usage()
        assert editor.line_list.item(0, 7).text() == "50.00"
        assert "Assigned: 60.00%" in editor.summary.text() and "40.00%" in editor.summary.text()
        editor.update_prices()
        wait_for(app, page)
        assert "Manual" in editor.error.text() and editor.profile.lines[0].unit_cost == 7
        editor.line_list.selectRow(1)
        editor.remove_line()
        insert.suppliers[0].price = 90
        store.save_item(insert)
        editor.update_prices()
        wait_for(app, page)
        assert editor.profile.lines[0].unit_cost == 9
        monkeypatch.setattr(QMessageBox, "warning", lambda *_: QMessageBox.StandardButton.Discard)
        editor.reject()
        assert page.profiles == store.profiles() == [profile]
        page.duplicate_profile()
        copy = page.dialog.value()
        assert copy.entity_id != profile.entity_id and copy.lines[0].entity_id != line.entity_id
        page.dialog.total.setText("1")
        page.dialog.total_unit.setCurrentText("Hours")
        page.dialog.keep_draft()
        page.resume_profile.click()
        assert page.dialog.total_unit.currentText() == "Hours" and page.dialog.value() == copy
        page.dialog.save_button.click()
        wait_for(app, page)
        assert len(store.profiles()) == 2
    finally:
        page.close()


def test_tooling_managing_types_and_in_use_series_protects_merges(app, workspace, monkeypatch):
    client, _ = workspace
    store = RemoteToolingStore(client)
    store.add_type("Gun Drill", False)
    store.add_series("Gun Drill", "Jobber")
    item = ToolItem(description="Deep hole", item_type="Gun Drill", series="Typed family")
    store.save_item(item)
    page = ToolingLibraryPage(client)
    try:
        wait_for(app, page)
        page.manage_types_and_series()
        wait_for(app, page)
        manager = page.dialog
        assert isinstance(manager, ManageTypesDialog)
        assert not manager.edit_button.isEnabled() and not manager.remove_type_button.isEnabled()
        manager.save_type("Gun Drill", "Gun Drill", True)
        wait_for(app, page)
        assert store.custom_types()["Gun Drill"]
        assert manager.series_names == ["Jobber", "Typed family"]
        manager.remove_type()
        assert "1 catalog item" in manager.error.text() and "Gun Drill" in store.custom_types()
        questions = []
        monkeypatch.setattr(QMessageBox, "question",
                            lambda _parent, _title, message, *_: questions.append(message) or QMessageBox.StandardButton.No)
        manager.save_series("Typed family", " jobber ")
        manager.save_type("Gun Drill", " drill ", False)
        assert "Merge Typed family into Jobber" in questions[0] and "1 catalog item" in questions[0]
        assert "Merge Gun Drill into Drill" in questions[1] and "can't be undone" in questions[1]
        assert store.items()[item.entity_id] == item
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
        manager.save_series("Typed family", " jobber ")
        wait_for(app, page)
        assert store.items()[item.entity_id].series == "Jobber"
        manager.remove_series()
        wait_for(app, page)
        assert store.items()[item.entity_id].series == ""
        manager.save_type("Gun Drill", " drill ", False)
        wait_for(app, page)
        manager.reject()
        wait_for(app, page)
        assert page.items[item.entity_id].item_type == "Drill" and "Gun Drill" not in page.custom_types
    finally:
        page.close()


def test_tooling_controls_fit_small_shell(app, workspace, tmp_path):
    client, _ = workspace
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Tooling layout"),
        settings=QSettings(str(tmp_path / "tooling.ini"), QSettings.Format.IniFormat),
    )
    window.resize(1000, 600)
    window.show()
    try:
        assert window.open_module("tooling_library")
        page = window.stack.currentWidget()
        wait_for(app, page)
        for index, view in enumerate((page.catalog, page.assemblies_table, page.churn_table)):
            page.tabs.setCurrentIndex(index)
            QTest.qWait(40)
            tab = page.tabs.currentWidget()
            assert page.horizontalScrollBar().maximum() == 0 and view.height() >= 100
            for control in tab.findChildren(QPushButton):
                if control.isVisibleTo(tab):
                    assert control.mapTo(tab, control.rect().bottomRight()).y() < view.y()
    finally:
        window.close()
