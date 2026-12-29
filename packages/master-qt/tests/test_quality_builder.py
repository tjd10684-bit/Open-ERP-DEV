import json
import os
import time
import tkinter as tk
from concurrent.futures import Future
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDate, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFormLayout, QGroupBox, QInputDialog, QMessageBox, QPushButton, QToolButton,
)

from crystal_ball.persistence import CrystalBallStore
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer
from inspection_front_end.modules import characteristic_images
from inspection_front_end.modules.excel_storage import (
    TWO_GAUGE_MEASUREMENT_TYPE, Batch, Characteristic, Document, InspectionPlan, InspectionWorkbook,
    Measurement, Part, create_plan_workbook, create_workbook, load_plan_workbook, load_workbook_data,
    file_signature, save_workbook_data,
)
from inspection_front_end.document_folders import inspection_line_id
from inspection_front_end.modules.general_inspection import get_inspection_filename
from inspection_front_end.modules.pdf_scanner import PdfScanError, scan_callout
from inspection_front_end.traveler_jobs import sync_traveler_inspection
from inspection_tools import db as metrology_db
from inspection_tools.reference_data import ReferenceData
from job_traveler import po_review
from job_traveler.scanning import scan_payload
from master_front_end import __version__, module_registry
from erp_api.access import FULL_ACCESS
from master_qt import generated_files, quality_builder, quality_inspection, quality_plan, shell
from master_qt.connection import WorkspaceSession
from master_qt.date_field import DateField
from master_qt.production_counts import CountDialog
from master_qt.quality_builder import NO_WORKSPACE, NOT_PREPARED, OPENED, WAITING_FOR_PLAN, QualityBuilderPage
from master_qt.quality_drawing import DrawingWindow, PdfDocument
from master_qt.quality_equipment import EquipmentSetupDialog
from master_qt.quality_results import NO_JOB
from master_qt.shell import MasterQtShell
from master_qt.widgets import RecordPicker
from material_certificates import labels
from material_certificates.inspection_links import InspectionLinkStore
from material_certificates.job_links import JobCertificateStore
from material_certificates.persistence import Certificate, CertificateStore
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.inspection_documents import ProductionCounts, tolerance_text
from qms_common.part_stock import part_key

CALIPER = {"id": "A-1", "tag": "CAL-1", "name": "Caliper", "display": "CAL-1 - Caliper", "category": "Caliper"}


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    root = document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    build = PartBuild(
        customer="Example", part_number="P-1", revision="A", operation_lines=[OperationLine(op_type="Inspect")],
    )
    PartBuildStore.save(build)
    folder = ensure_part_build_folder(root, build)
    create_plan_workbook(folder / get_inspection_filename("A"), InspectionPlan(
        part_number="P-1", revision="A", customer="Example",
        characteristics=[Characteristic(1, "Length", nominal=1, plus_tolerance=.01, minus_tolerance=.01)],
    ))
    started = []
    monkeypatch.setattr(quality_builder, "start_measurement_modules", started.append)
    monkeypatch.setattr(quality_inspection, "play_inspection_chime", lambda *_args, **_kwargs: None)
    yield SimpleNamespace(build=build, folder=folder, started=started, tmp=tmp_path, root=root)
    module_registry.set_api_client(None)


@pytest.fixture
def api(app, shop):
    """A client of a test server: Quality Builder opens and saves jobs through the server."""
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)
        # A restored or loaded page queues its tab start-up; let it reach this server before it stops.
        app.processEvents()


@pytest.fixture
def no_shared_drive(monkeypatch):
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))


@pytest.fixture
def messages(monkeypatch):
    """Record message boxes; questions answer from ``answers`` (Yes once it is empty)."""
    shown, answers = [], []

    def recorder(kind):
        def show(_parent, title, text, *_args, **_kwargs):
            shown.append((kind, title, text))
            if kind == "question":
                return answers.pop(0) if answers else QMessageBox.StandardButton.Yes
            return QMessageBox.StandardButton.Ok
        return show

    for kind in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, kind, recorder(kind))
    return SimpleNamespace(shown=shown, answers=answers)


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline and not condition():
            pytest.fail("Quality Builder did not finish")
        time.sleep(0.01)
    app.processEvents()


def saved_traveler(build, quantity, number):
    order = PurchaseOrder(customer="Example", po_number=number)
    order.add_line_item("P-1", "A", quantity, "2026-11-01", build.entity_id)
    PurchaseOrderStore.save(order)
    line = order.line_items[0].entity_id
    _job, traveler = po_review.save_reviewed(
        order.entity_id, line, reviewed_version=po_review.source_version(order.entity_id, line),
    )
    return order, traveler


def linked_inspection(build, quantity=8, number="78051"):
    order, traveler = saved_traveler(build, quantity, number)
    job, _ = po_review.require_current(traveler.entity_id)
    path, _note = sync_traveler_inspection(job, traveler)
    return order, traveler, path


def job_workbook(folder: Path, *characteristics: Characteristic, inspection_pdf: str = "") -> Path:
    path = folder / "P-1 INSPECTION PO 9.xlsx"
    create_workbook(path, InspectionWorkbook(
        InspectionPlan(
            part_number="P-1", revision="A", customer="Example", inspection_pdf=inspection_pdf,
            characteristics=list(characteristics),
        ),
        Batch(
            "B-1", part_number="P-1", revision="A", po_number="PO-9", expected_quantity=3,
            inspection_date="2026-05-01", material_certificate="MC-7",
        ),
        documents=[Document("D-1", "B-1", "Material Certificate", "cert.pdf", relative_path="certs/cert.pdf")],
    ))
    return path


def job_key(path: Path) -> str:
    """The job's name on the server: its path in the document folder."""
    return document_store.to_relative(document_store.current_document_root(), path)


def load(page, path: Path, monkeypatch) -> None:
    """Load Job, picking ``path`` in the server's folder list."""
    key = job_key(path)

    class Browser:
        def __init__(self, _parent, _client, _folder=""):
            self.selected = key

        def exec(self):
            return QDialog.DialogCode.Accepted

        def deleteLater(self):
            pass

    monkeypatch.setattr(quality_builder, "JobBrowser", Browser)
    page.job_info.load_job()
    wait_for(QApplication.instance(), lambda: not page.job_info.busy)


def plan_rows(page) -> list[list[str]]:
    view = page.plan_view.view
    return [
        [view.topLevelItem(row).text(column) for column in range(view.columnCount())]
        for row in range(view.topLevelItemCount())
    ]


def activate_for_recovery(panel, plan, batch, path=None):
    if path is None:
        panel.set_job(plan, batch)
    else:
        panel.set_job(plan, batch, job_key(path), local_path=path, version=document_store.file_sha256(path))
    panel.active = True
    panel.equipment_reviewed = True
    panel.state = "In Progress"
    panel.characteristics = sorted(plan.characteristics, key=lambda item: item.balloon)
    panel.show_current_characteristic()


def test_inspection_draft_restores_incomplete_input_and_job(app, shop, api, messages, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Width", "indirect", nominal=1))
    workbook = load_workbook_data(path)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, workbook.plan, workbook.batch, path)
        inspection.part_id.setText("PART-07")
        inspection.input_a_entry.setText("1.2")
        inspection.input_b_entry.setText("incomplete")
        draft = json.loads(json.dumps(inspection.session_draft()))

        restored = restored_page.inspection
        restored.session_restore(draft)
        app.processEvents()
        assert restored_page.job_info.current_job_path == job_key(path)
        assert restored_page.tabs.currentWidget() is restored_page.inspection_scroll
        assert restored.part_id.text() == "PART-07"
        assert (restored.input_a_entry.text(), restored.input_b_entry.text()) == ("1.2", "incomplete")
        restored_page.tabs.setCurrentWidget(restored_page.job_info)
        restored_page.tabs.setCurrentWidget(restored_page.inspection_scroll)
        app.processEvents()
        assert restored.input_b_entry.text() == "incomplete"
        messages.answers.append(QMessageBox.StandardButton.No)
        assert not restored.confirm_close()
    finally:
        page.close()
        restored_page.close()


def test_local_timeout_keeps_unfinished_inspection_as_draft(app, shop, messages, monkeypatch):
    from erp_api.maintenance_client import RemoteBackups
    from qms_common.session_core import DraftStore

    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    monkeypatch.setattr(RemoteBackups, "snapshot", lambda _self, *, automatic: "test-snapshot")
    path = job_workbook(shop.root, Characteristic(1, "Width", "indirect", nominal=1))
    workbook = load_workbook_data(path)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test", local_server=server))
        window.show()
        try:
            wait_for(app, lambda: window.local_timeout.minutes is not None and not window.pages["part_builder"].busy)
            assert window.open_module("inspection_front_end")
            page = window.pages["inspection_front_end"]
            panel = page.inspection
            activate_for_recovery(panel, workbook.plan, workbook.batch, path)
            panel.input_a_entry.setText("1.2")
            panel.input_b_entry.setText("unfinished")
            window.local_timeout.last_activity -= window.local_timeout.minutes * 60
            window.local_timeout.check()
            wait_for(app, lambda: not window.isVisible())
            drafts = [record for record in DraftStore().list() if record.session_key == panel.session_key]
            assert len(drafts) == 1
            assert drafts[0].draft["inputs"]["input_b"] == "unfinished"
        finally:
            window.close()


def test_tk_draft_dialog_retains_actual_qt_inspection_draft(app, shop, monkeypatch):
    from master_front_end.session_timeout import DraftsDialog
    from master_front_end.shell import MasterShell
    from qms_common.session_core import DraftStore, SessionSaveResult

    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    page = QualityBuilderPage(None)
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk, "_default_root", root)
    errors = []
    monkeypatch.setattr("master_front_end.shell.messagebox.showerror", lambda _title, text, **_kwargs: errors.append(text))
    try:
        panel = page.in_process.inspection
        activate_for_recovery(panel, InspectionPlan(
            part_number="P-1", characteristics=[Characteristic(1, "Width", "indirect", nominal=1)],
        ), Batch("B-1"))
        panel.input_b_entry.setText("unfinished")
        draft = json.loads(json.dumps(panel.session_draft()))
        store = DraftStore()
        path = store.save("inspection_front_end", SessionSaveResult(
            panel.session_key, "In-process inspection", "draft", "", draft,
        ))
        tk_shell = MasterShell.__new__(MasterShell)
        tk_shell.root = root
        dialog = DraftsDialog(root, tk_shell.restore_draft, lambda _module: "Quality Builder", store)
        dialog.open_selected()
        assert path.exists() and dialog.window.winfo_exists()
        assert store.list()[0].draft["inputs"]["input_b"] == "unfinished"
        assert errors and "reopen it in the Qt client" in errors[0]
        dialog.window.destroy()
    finally:
        root.destroy()
        page.close()


def test_inspection_draft_restores_ready_previous_part_controls(app, shop, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(None)
    try:
        plan = InspectionPlan(part_number="P-1", characteristics=[Characteristic(1, "Length", nominal=1)])
        inspection = page.in_process.inspection
        activate_for_recovery(inspection, plan, Batch("B-1"))
        inspection.part_id.setText("B-1-003")
        inspection.pause_inspection()
        inspection.start_previous_part()
        assert inspection.state == "Ready" and inspection.active
        restored = restored_page.in_process.inspection
        restored.session_restore(json.loads(json.dumps(inspection.session_draft())))
        assert restored.active and restored.state == "Ready"
        assert restored.part_id.text() == "B-1-002"
        assert restored.next_part_button.isEnabled() and restored.last_part_button.isEnabled()
    finally:
        page.close()
        restored_page.close()


def test_inactive_recovery_does_not_start_or_overwrite_part_id(app, shop, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(None)
    try:
        plan = InspectionPlan(part_number="P-1", characteristics=[Characteristic(1, "Length", nominal=1)])
        inspection = page.in_process.inspection
        inspection.set_job(plan, Batch("B-1"))
        inspection.part_id.setText("CUSTOM-09")
        restored = restored_page.in_process.inspection
        restored.session_restore(json.loads(json.dumps(inspection.session_draft())))
        restored_page.in_process.start_inspection()
        assert not restored.active and restored.part_id.text() == "CUSTOM-09"
        assert "Assign Equipment" in restored.progress.text()
    finally:
        page.close()
        restored_page.close()


def test_in_process_draft_restores_temporary_results_without_workbook_writes(app, shop, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(None)
    try:
        plan = InspectionPlan(part_number="P-1", characteristics=[
            Characteristic(1, "Length", nominal=1), Characteristic(2, "Width", "indirect", nominal=2),
        ])
        page.plan_view.display_plan(plan, None)
        page.in_process._sync_stock_check()
        inspection = page.in_process.inspection
        activate_for_recovery(inspection, inspection.plan, inspection.batch)
        assert inspection._record_measurements([{
            "characteristic": inspection.characteristics[0], "value": 1.0, "result": "PASS",
            "input_a": None, "input_b": None, "calculation": "",
        }])
        inspection.current_index = 1
        inspection.show_current_characteristic()
        inspection.input_a_entry.setText("1.25")
        draft = json.loads(json.dumps(inspection.session_draft()))
        monkeypatch.setattr(
            quality_inspection.job_store, "save",
            lambda *_args, **_kwargs: pytest.fail("temporary recovery must not write a job workbook"),
        )
        monkeypatch.setattr(
            quality_inspection.job_store, "save_in_background",
            lambda *_args, **_kwargs: pytest.fail("temporary recovery must not queue a job workbook write"),
        )
        restored = restored_page.in_process.inspection
        restored.session_restore(draft)
        app.processEvents()
        assert restored_page.tabs.currentWidget() is restored_page.in_process
        assert restored.input_a_entry.text() == "1.25" and restored.current_index == 1
        assert restored_page.in_process.current_part_results[1]["result"] == "PASS"
        restored_page.in_process.start_inspection()
        assert restored.input_a_entry.text() == "1.25"
        assert restored_page.in_process.current_part_results[1]["value"] == 1.0
    finally:
        page.close()
        restored_page.close()


def test_restored_stock_check_is_not_discarded_when_plan_changes(app, shop, messages, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(None)
    try:
        plan = InspectionPlan(part_number="P-1", characteristics=[Characteristic(1, "Length", nominal=1)])
        inspection = page.in_process.inspection
        activate_for_recovery(inspection, plan, Batch("STOCK"))
        inspection.measurement_entry.setText("unfinished")
        restored = restored_page.in_process.inspection
        restored.session_restore(json.loads(json.dumps(inspection.session_draft())))
        restored_page.plan_view.display_plan(
            InspectionPlan(part_number="P-2", characteristics=[Characteristic(1, "Width", nominal=2)]), None,
        )
        messages.answers.append(QMessageBox.StandardButton.No)
        restored_page.in_process.start_inspection()
        assert restored.plan.part_number == "P-1"
        assert restored.measurement_entry.text() == "unfinished"
    finally:
        restored_page.tabs.setCurrentWidget(restored_page.job_info)
        app.processEvents()
        page.close()
        restored_page.close()


def test_inspection_draft_recovers_open_failed_decision(app, shop, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(None)
    try:
        plan = InspectionPlan(part_number="P-1", characteristics=[Characteristic(1, "Length", nominal=1)])
        inspection = page.in_process.inspection
        activate_for_recovery(inspection, plan, Batch("B-1"))
        inspection._fail_current_part(inspection.characteristics[0], 1.5)
        draft = json.loads(json.dumps(inspection.session_draft()))
        inspection._close_decision_dialog()

        restored = restored_page.in_process.inspection
        restored.session_restore(draft)
        assert restored.decision_open and restored.decision_dialog is not None
        restored.decision_dialog.buttons["Fail"].click()
        assert restored.measurement_records[0]["value"] == 1.5
        assert restored.measurement_records[0]["result"] == "FAIL"
    finally:
        page.in_process.inspection._close_decision_dialog()
        restored_page.in_process.inspection._close_decision_dialog()
        page.close()
        restored_page.close()


def test_incomplete_accessory_capture_requires_a_new_reading(app, shop, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(None)
    try:
        plan = InspectionPlan(part_number="P-1", characteristics=[Characteristic(1, "Width", "indirect", nominal=1)])
        inspection = page.in_process.inspection
        activate_for_recovery(inspection, plan, Batch("B-1"))
        inspection.capture.registration = object()
        inspection.input_a_entry.setText("1.234")
        draft = json.loads(json.dumps(inspection.session_draft()))
        assert draft["capture_cancelled"] and draft["inputs"]["input_a"] == ""

        restored = restored_page.in_process.inspection
        restored.session_restore(draft)
        assert not restored.input_a_entry.text()
        assert "capture a new reading" in restored.progress.text()
    finally:
        page.close()
        restored_page.close()


def test_failed_workbook_write_is_recovered_before_more_inspection(app, shop, api, messages, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    original = load_workbook_data(path)
    original.documents[0].material = "316L round bar"
    original.batch.parts_cut = 40
    save_workbook_data(path, original)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, original.plan, original.batch, path)
        inspection._workbook = load_workbook_data(path)
        inspection._workbook.measurements.append(Measurement("M-1", "B-1", "PART-1", 1, result="PASS"))
        inspection._workbook_path = job_key(path)
        inspection._workbook_signature = document_store.file_sha256(path)
        failed = Future()
        failed.set_exception(OSError("Workbook is locked"))
        inspection._save_future = failed
        draft = json.loads(json.dumps(inspection.session_draft()))

        restored = restored_page.inspection
        restored.session_restore(draft)
        assert restored_page.job_info.material_spec.toPlainText() == "316L round bar"
        assert restored_page.job_info.production.parts_cut.text() == "40"
        assert restored._recovery_pending and restored.recover_button.isVisibleTo(restored)
        assert not restored.equipment_button.isEnabled() and not restored.asset_combo.isEnabled()
        assert not restored.confirm_close()
        assert not restored.record_measurement(restored.characteristics[0], 1.0, "PASS")
        assert load_workbook_data(path).measurements == []

        def offline(*_args, **_kwargs):
            raise ApiError("Connection lost during recovery")

        with monkeypatch.context() as disconnected:
            disconnected.setattr(api, "save_inspection_job", offline)
            restored.save_recovered_results()
            wait_for(app, lambda: restored._save_future is None)
            assert messages.shown[-1] == ("critical", "Recover Inspection Results", "Connection lost during recovery")
            assert restored._recovery_pending and restored.recover_button.isEnabled()
            assert load_workbook_data(path).measurements == []

        restored.save_recovered_results()
        wait_for(app, lambda: not restored._recovery_pending)
        recovered = load_workbook_data(path)
        assert [item.measurement_id for item in recovered.measurements] == ["M-1"]
        assert recovered.documents[0].material == "316L round bar"
        assert recovered.batch.counts == (40, None)
        assert restored._save_error is None
        assert restored.equipment_button.isEnabled() and restored.asset_combo.isEnabled()
    finally:
        page.close()
        restored_page.close()


def test_pending_workbook_and_failed_decision_recover_in_order(app, shop, api, messages, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    workbook = load_workbook_data(path)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, workbook.plan, workbook.batch, path)
        inspection._workbook = load_workbook_data(path)
        inspection._workbook.measurements.append(Measurement("M-1", "B-1", "OLD", 1, result="PASS"))
        inspection._workbook_path = job_key(path)
        inspection._workbook_signature = document_store.file_sha256(path)
        inspection._save_future = Future()
        inspection._save_future.set_exception(OSError("Workbook is locked"))
        inspection._fail_current_part(inspection.characteristics[0], 1.5)
        draft = json.loads(json.dumps(inspection.session_draft()))
        inspection._close_decision_dialog()

        restored = restored_page.inspection
        restored.session_restore(draft)
        assert restored._recovery_pending and restored.decision_open and restored.decision_dialog is None
        restored.save_recovered_results()
        wait_for(app, lambda: not restored._recovery_pending)
        assert restored.decision_dialog is not None
        assert restored._pending_decision["value"] == 1.5
    finally:
        page.inspection._close_decision_dialog()
        restored_page.inspection._close_decision_dialog()
        page.close()
        restored_page.close()


def test_recovered_results_can_be_kept_as_draft_if_workbook_changes(app, shop, api, messages, monkeypatch):
    from qms_common.session_core import DraftStore

    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    workbook = load_workbook_data(path)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, workbook.plan, workbook.batch, path)
        inspection._workbook = load_workbook_data(path)
        inspection._workbook.measurements.append(Measurement("M-1", "B-1", "PART-1", 1, result="PASS"))
        inspection._workbook_path = job_key(path)
        inspection._workbook_signature = document_store.file_sha256(path)
        inspection._save_future = Future()
        inspection._save_future.set_exception(OSError("Workbook is locked"))
        restored = restored_page.inspection
        restored.session_restore(json.loads(json.dumps(inspection.session_draft())))
        newer = load_workbook_data(path)
        newer.batch.notes = "Changed after recovery"
        save_workbook_data(path, newer)
        restored.save_recovered_results()
        assert restored._recovery_pending
        assert "changed" in messages.shown[-1][2]

        restored.keep_recovered_draft()
        records = DraftStore().list()
        assert len(records) == 1
        assert records[0].draft["pending_workbook"]["measurements"][0]["measurement_id"] == "M-1"
        assert not restored._recovery_pending and not restored.isEnabled()
        assert restored.confirm_close()
        assert load_workbook_data(path).batch.notes == "Changed after recovery"
    finally:
        page.close()
        restored_page.close()


def test_failed_keep_recovery_draft_preserves_window_state(app, shop, api, messages, monkeypatch):
    from qms_common.session_core import DraftStore

    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    workbook = load_workbook_data(path)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, workbook.plan, workbook.batch, path)
        inspection._workbook = load_workbook_data(path)
        inspection._workbook.measurements.append(Measurement("M-1", "B-1", "PART-1", 1, result="PASS"))
        inspection._workbook_path = job_key(path)
        inspection._workbook_signature = document_store.file_sha256(path)
        inspection._save_future = Future()
        inspection._save_future.set_exception(OSError("Workbook is locked"))
        restored = restored_page.inspection
        restored.session_restore(json.loads(json.dumps(inspection.session_draft())))

        def fail_save(*_args, **_kwargs):
            raise OSError("Draft folder is unavailable")

        monkeypatch.setattr(DraftStore, "save", fail_save)
        restored.keep_recovered_draft()
        assert restored._recovery_pending and restored.isEnabled()
        assert restored._workbook.measurements[0].measurement_id == "M-1"
        assert "Draft folder is unavailable" in messages.shown[-1][2]
        assert not restored.confirm_close()
    finally:
        page.close()
        restored_page.close()


def test_queued_workbook_draft_recognizes_a_save_that_completed_later(app, shop, api, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    workbook = load_workbook_data(path)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, workbook.plan, workbook.batch, path)
        inspection._workbook = load_workbook_data(path)
        inspection._workbook.measurements.append(Measurement("M-1", "B-1", "PART-1", 1, result="PASS"))
        inspection._workbook_path = job_key(path)
        inspection._workbook_signature = document_store.file_sha256(path)
        inspection._save_future = Future()
        draft = json.loads(json.dumps(inspection.session_draft()))
        save_workbook_data(path, inspection._workbook)
        inspection._save_future.set_result(document_store.file_sha256(path))

        restored = restored_page.inspection
        restored.session_restore(draft)
        assert not restored._recovery_pending
        assert [item.measurement_id for item in load_workbook_data(path).measurements] == ["M-1"]
    finally:
        page.close()
        restored_page.close()


def test_recovered_last_measurement_finishes_part_only_on_next_part(app, shop, api, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    workbook = load_workbook_data(path)
    workbook.parts.append(Part("B-1-001", "B-1", status="In Progress"))
    workbook.measurements.append(Measurement("M-1", "B-1", "B-1-001", 1, result="PASS"))
    save_workbook_data(path, workbook)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, workbook.plan, workbook.batch, path)
        inspection.current_index = 1
        inspection.measurement_entry.setText("already recorded")
        inspection.advance_timer.start(60_000)
        draft = json.loads(json.dumps(inspection.session_draft()))
        inspection.advance_timer.stop()

        restored = restored_page.inspection
        restored.session_restore(draft)
        assert restored._recovered_completion_pending
        assert restored.measurement_entry.text() == ""
        assert load_workbook_data(path).parts[0].status == "In Progress"
        assert restored.session_draft()["completion_pending"]
        restored.start_next_part()
        wait_for(app, lambda: restored._save_future is None)
        assert load_workbook_data(path).parts[0].status == "PASS"
        assert restored.part_id.text() == "B-1-002"
    finally:
        page.close()
        restored_page.close()


def test_recovery_refuses_a_workbook_changed_since_pending_save(app, shop, api, messages, monkeypatch):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    original = load_workbook_data(path)
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(api)
    try:
        inspection = page.inspection
        activate_for_recovery(inspection, original.plan, original.batch, path)
        inspection._workbook = load_workbook_data(path)
        inspection._workbook.measurements.append(Measurement("M-1", "B-1", "PART-1", 1, result="PASS"))
        inspection._workbook_path = job_key(path)
        inspection._workbook_signature = document_store.file_sha256(path)
        inspection._save_future = Future()
        inspection._save_future.set_exception(OSError("Workbook is locked"))
        draft = json.loads(json.dumps(inspection.session_draft()))
        newer = load_workbook_data(path)
        newer.measurements.append(Measurement("OTHER", "B-1", "PART-2", 1, result="FAIL"))
        save_workbook_data(path, newer)
        with pytest.raises(ValueError, match="draft was kept"):
            restored_page.inspection.session_restore(draft)
        assert [item.measurement_id for item in load_workbook_data(path).measurements] == ["OTHER"]
        assert restored_page.job_info.current_job_path is None
    finally:
        page.close()
        restored_page.close()


@pytest.mark.parametrize("problem", ["changed", "missing", "corrupt_workbook", "corrupt_draft", "legacy_draft"])
def test_inspection_draft_stays_in_store_on_recovery_error(app, shop, messages, monkeypatch, problem):
    from master_qt.drafts import DraftsDialog
    from qms_common.session_core import DraftStore, SessionSaveResult

    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [])
    path = job_workbook(shop.root, Characteristic(1, "Length", nominal=1))
    workbook = load_workbook_data(path)
    source = QualityBuilderPage(None)
    try:
        activate_for_recovery(source.inspection, workbook.plan, workbook.batch, path)
        source.inspection.measurement_entry.setText("1.234")
        store = DraftStore()
        draft = source.inspection.session_draft()
        if problem == "corrupt_draft":
            draft["current_index"] = "invalid"
        elif problem == "legacy_draft":
            draft["job_path"] = str(path)
            draft["source_signature"] = list(file_signature(path))
        store.save("inspection_front_end", SessionSaveResult(
            source.inspection.session_key, "Inspection", "draft", "Timed out", draft,
        ))
        if problem == "changed":
            workbook.batch.notes = "Changed elsewhere"
            save_workbook_data(path, workbook)
        elif problem == "missing":
            path.unlink()
        elif problem == "corrupt_workbook":
            path.write_bytes(b"not an Excel workbook")
        with LocalApiServer() as server:
            window = MasterQtShell(session=WorkspaceSession(
                ApiClient(server.base_url, server.token), FULL_ACCESS, "Shop", local_server=server,
            ))
            try:
                dialog = DraftsDialog(window, window.restore_draft, window._module_label, store)
                dialog.open_selected()
                assert len(store.list()) == 1
                assert any(kind == "critical" for kind, _title, _text in messages.shown)
                if problem == "changed":
                    assert load_workbook_data(path).batch.notes == "Changed elsewhere"
                elif problem == "corrupt_workbook":
                    assert path.read_bytes() == b"not an Excel workbook"
                elif problem == "legacy_draft":
                    assert "before inspection jobs moved" in messages.shown[-1][2]
                    assert store.list()[0].draft["inputs"]["measurement"] == "1.234"
            finally:
                window.close()
    finally:
        source.close()


def test_load_job_browses_server_folders_and_opens_the_selected_workbook(app, shop, api, messages, monkeypatch):
    folder = shop.root / "Inspection jobs"
    folder.mkdir()
    path = job_workbook(folder, Characteristic(1, "Length", nominal=1))
    (folder / "drawing.pdf").touch()
    (folder / "~$locked.xlsx").touch()

    def choose(browser):
        def open_entry(name):
            wait_for(app, lambda: not browser.busy)
            [entry] = browser.entries.findItems(name, Qt.MatchFlag.MatchExactly)
            browser.entries.setCurrentItem(entry)
            browser.open_button.click()

        browser.show()
        open_entry(folder.name)
        wait_for(app, lambda: not browser.busy)
        assert browser.entries.count() == 1 and browser.entries.item(0).text() == path.name
        browser.up_button.click()
        open_entry(folder.name)
        open_entry(path.name)
        return browser.result()

    monkeypatch.setattr(quality_builder.JobBrowser, "exec", choose)
    page = QualityBuilderPage(api)
    try:
        page.job_info.load_job()
        wait_for(app, lambda: not page.job_info.busy)
        assert page.job_info.current_job_path == f"{folder.name}/{path.name}", messages.shown
        assert page.job_info.po_number.text() == "PO-9"
    finally:
        page.close()


def test_load_job_fills_job_info_plan_inspection_and_results(app, shop, api, messages, monkeypatch):
    from master_qt import job_store, quality_results

    reads = []

    def read_results(client, key):
        reads.append(key)
        return job_store.read(client, key)

    monkeypatch.setattr(quality_results, "job_store", SimpleNamespace(read=read_results))
    (shop.root / "jobs").mkdir()
    (shop.root / "jobs" / "b2.png").write_bytes(b"not checked here")
    path = job_workbook(
        shop.root / "jobs",
        Characteristic(2, "Height", TWO_GAUGE_MEASUREMENT_TYPE, nominal=5, plus_tolerance=.02, minus_tolerance=.02,
                       inspection_method="Height Gauge", indicator_method="Indicator", indicator_reversed=True,
                       image="b2.png"),
        Characteristic(1, "Length", nominal=1.25, plus_tolerance=.01, minus_tolerance=.01),
    )
    key = job_key(path)
    offline = QualityBuilderPage(None)
    try:
        assert offline.notice.text() == NO_WORKSPACE
        assert not any(button.isEnabled() for button in (
            offline.job_info.choose_po, offline.job_info.use_traveler, offline.job_info.load_button,
        ))
    finally:
        offline.close()
    page = QualityBuilderPage(api, "Pat Inspector")
    try:
        assert shop.started[-1] == __version__
        load(page, path, monkeypatch)
        info = page.job_info
        assert messages.shown[-1][:2] == ("information", "Job Loaded")
        assert [field.text() for field in (
            info.po_number, info.quantity, info.inspector, info.inspection_date, info.cert_number, info.cert_path,
        )] == ["PO-9", "3", "Pat Inspector", "2026-05-01", "MC-7", "jobs/certs/cert.pdf"]
        assert info.open_cert.isEnabled()
        assert not info.material_snapshot.isHidden()
        assert not any(field.text() for field in info.material_values.values())
        assert not info.material_spec.toPlainText()
        assert page.plan_view.fields["part_number"].text() == "P-1"
        assert plan_rows(page) == [
            ["1", "1.25", "0.01", "0.01", "direct", "Length", "", "", "", "", "None"],
            ["2", "5", "0.02", "0.02", TWO_GAUGE_MEASUREMENT_TYPE, "Height", "", "Height Gauge", "Indicator", "Yes",
             "b2.png"],
        ]
        assert not page.plan_view.view.isColumnHidden(8)
        assert not page.plan_view.show_drawing_action.isEnabled()
        wait_for(app, lambda: not page.plan_view.copies.busy)
        assert page.plan_view.copies.path("jobs/b2.png").read_bytes() == b"not checked here"
        assert page.inspection.job_path == key and page.inspection.batch.inspector == "Pat Inspector"
        assert page.results.source.text() == key
        assert page.results.summary.topLevelItemCount() == 2
        assert reads == []
        page.tabs.setCurrentWidget(page.results)
        wait_for(app, lambda: reads == [key])
        page.tabs.setCurrentIndex(0)

        messages.answers.append(QMessageBox.StandardButton.No)
        info.new_job()
        assert info.current_job_path == job_key(path)
        info.new_job()
        assert messages.shown[-1][1:] == ("New Job", "Clear the current job information and start a new job?")
        assert info.current_job_path is None and info.po_number.text() == ""
        assert info.inspector.text() == "Pat Inspector"
        assert page.inspection.job_path is None and page.results.source.text() == NO_JOB
        assert page.results.summary.topLevelItemCount() == 0
        assert page.plan_view.plan is not None  # New Job keeps the plan on view, as in Tk.
    finally:
        page.close()


@pytest.fixture
def report_page(app, shop, api, messages, no_shared_drive, monkeypatch):
    path = job_workbook(shop.folder, Characteristic(1, "Length", nominal=1))
    workbook = load_workbook_data(path)
    workbook.measurements.append(Measurement(
        "M-1", workbook.batch.batch_id, "piece-1", 1, final_measurement=1, result="PASS", gauge_equipment="CAL-1",
    ))
    save_workbook_data(path, workbook)
    downloads = shop.tmp / "Downloads"
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: downloads)
    dialogs = []
    monkeypatch.setattr(generated_files.GeneratedFilesDialog, "show", lambda dialog: dialogs.append(dialog.windowTitle()))
    page = QualityBuilderPage(api)
    try:
        load(page, path, monkeypatch)
        page.tabs.setCurrentWidget(page.results)
        wait_for(app, lambda: not page.job_info.production.busy)
        messages.shown.clear()
        yield SimpleNamespace(
            page=page, results=page.results, path=path, key=job_key(path), dialogs=dialogs,
            copies=downloads / "Open ERP - Inspection Reports",
        )
    finally:
        page.close()


def test_workspace_results_require_review_and_copy_the_three_server_pdfs(app, api, report_page, messages):
    panel = report_page.results
    current = api.inspection_job(report_page.key)
    current.workbook.batch.inspector = "Second inspector"
    api.save_inspection_job(current.path, current.workbook, current.sha256)
    panel.report_button.click()
    assert not panel.asset_button.isEnabled()
    wait_for(app, lambda: not panel.busy)
    assert messages.shown[-1][0] == "critical" and "Refresh Results" in messages.shown[-1][2]
    assert not report_page.copies.exists()

    panel.refresh_button.click()
    panel.report_button.click()
    wait_for(app, lambda: not panel.busy)
    assert messages.shown[-1][:2] == ("warning", "Report Generated") and "CAL-1" in messages.shown[-1][2]
    panel.asset_button.click()
    wait_for(app, lambda: not panel.busy)
    assert report_page.dialogs == ["Inspection Reports Generated", "Asset List Generated"]
    names = {f"P-1 {kind} PO 9.pdf" for kind in ("INSPECTION REPORT", "INSPECTION SUMMARY REPORT", "ASSET LIST")}
    assert {path.name for path in report_page.copies.iterdir()} == names
    for name in names:
        copy = report_page.copies / name
        assert copy.read_bytes() == report_page.path.with_name(name).read_bytes()
        with fitz.open(copy) as pdf:
            assert "Second inspector" in pdf[0].get_text()

    messages.answers.append(QMessageBox.StandardButton.No)
    panel.report_button.click()
    wait_for(app, lambda: not panel.busy)
    questions = [text for kind, _title, text in messages.shown if kind == "question"]
    assert len(questions) == 1 and "INSPECTION REPORT" in questions[0] and "INSPECTION SUMMARY REPORT" in questions[0]
    assert len(report_page.dialogs) == 2 and panel.refresh_button.isEnabled()


def test_workspace_reports_save_as_confirms_and_copies_both_pdfs(app, shop, report_page, messages, monkeypatch):
    panel = report_page.results
    full = shop.tmp / "Selected name.pdf"
    summary = shop.tmp / "P-1 INSPECTION SUMMARY REPORT PO 9.pdf"
    report_page.path.with_name(summary.name).mkdir()  # The job can be read, but this report cannot be filed.
    summary.write_bytes(b"previous summary")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(full), ""))
    messages.answers.extend([QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No])
    panel.report_button.click()
    wait_for(app, lambda: not panel.busy)
    assert summary.name in messages.shown[-1][2] and summary.read_bytes() == b"previous summary"
    assert not full.exists() and not report_page.copies.exists()

    panel.report_button.click()
    wait_for(app, lambda: not panel.busy)
    assert report_page.dialogs == ["Inspection Reports Generated"] and "CAL-1" in messages.shown[-1][2]
    for original in (full, summary):
        assert original.read_bytes().startswith(b"%PDF")
        assert (report_page.copies / original.name).read_bytes() == original.read_bytes()
    assert not report_page.path.with_name("P-1 INSPECTION REPORT PO 9.pdf").exists()


def test_workspace_reports_stop_on_unsaved_results_old_servers_or_changed_downloads(
    app, shop, api, report_page, messages, monkeypatch,
):
    panel = report_page.results
    report_page.page.inspection._save_error = ApiError("Save did not finish")
    panel.report_button.click()
    assert not panel.busy and "Save did not finish" in messages.shown[-1][2]
    assert "Save the inspection results" in panel.status.text()
    report_page.page.inspection._save_error = None
    panel.refresh_button.click()
    with monkeypatch.context() as patch:
        patch.setattr(api, "_features", frozenset({"generated-documents", "inspection-jobs"}))
        panel.asset_button.click()
        wait_for(app, lambda: not panel.busy)
        assert "administrator to update" in messages.shown[-1][2]
    assert not list(report_page.path.parent.glob("*.pdf"))

    download = api.download_file

    def changed(path, target):
        (shop.root / path).write_bytes(b"another version")
        return download(path, target)

    monkeypatch.setattr(api, "download_file", changed)
    panel.asset_button.click()
    wait_for(app, lambda: not panel.busy)
    kind, title, text = messages.shown[-1]
    assert kind == "critical" and "Downloads Copy Failed" in title
    assert "P-1 ASSET LIST PO 9.pdf" in text and "changed before it could be copied" in text
    assert not report_page.copies.exists() and not report_page.dialogs


def test_in_process_uses_temporary_copies_and_never_writes_job_workbook(app, shop, monkeypatch):
    source = job_workbook(
        shop.root,
        Characteristic(1, "Length", nominal=1, plus_tolerance=.01, minus_tolerance=.01, asset_tag="CAL-1"),
    )
    workbook = load_workbook_data(source)
    page = QualityBuilderPage(None)
    try:
        page.in_process.set_job(
            workbook.plan, workbook.batch, job_key(source), local_path=source,
            version=document_store.file_sha256(source),
        )
        inspection = page.in_process.inspection
        assert inspection.plan is not workbook.plan
        assert inspection.plan.characteristics[0] is not workbook.plan.characteristics[0]

        for name in ("read", "current_version", "save", "save_in_background"):
            monkeypatch.setattr(
                quality_inspection.job_store, name,
                lambda *_args, **_kwargs: pytest.fail("temporary checks must not read or save the job workbook"),
            )

        characteristic = inspection.plan.characteristics[0]
        characteristic.asset_tag = "TEMP-2"
        assert inspection._persist_asset_tags([characteristic], wait_for_save=True)
        assert inspection._complete_current_part("PASS")
        assert inspection._record_measurements([{
            "characteristic": characteristic,
            "value": 1.005,
            "result": "PASS",
            "input_a": None,
            "input_b": None,
        }])
        assert page.in_process.current_part_results[1]["value"] == 1.005
        assert workbook.plan.characteristics[0].asset_tag == "CAL-1"
        assert load_workbook_data(source).measurements == []
        assert page.in_process.results.topLevelItem(0).text(9) == "PASS"
    finally:
        page.close()


def test_in_process_filters_assignment_and_live_dropdowns_by_equipment_category(app, shop, messages):
    ReferenceData().set_categories(["Caliper", "Height Gauge", "Indicator", "Depth Micrometer"])
    with database.open_connection() as connection:
        metrology_db.initialize_schema(connection)
        for tag, category in (
            ("CAL-1", "Caliper"), ("CAL-2", "Caliper"), ("HG", "Height Gauge"), ("IND", "Indicator"),
        ):
            connection.execute(
                "INSERT INTO inspection_tools (id,name,category,asset_tag,status,created_at,updated_at) "
                "VALUES (?,?,?,?,'serviceable','2026-01-01','2026-01-01')",
                (tag, category, category, tag),
            )
    plan = InspectionPlan(characteristics=[
        Characteristic(1, inspection_method=" caliper ", asset_tag="IND"),
        Characteristic(2, inspection_method="CALIPER"),
        Characteristic(3, measurement_type=TWO_GAUGE_MEASUREMENT_TYPE,
                       inspection_method="Height Gauge", indicator_method="Indicator"),
        Characteristic(4, inspection_method="Depth Micrometer"),
        Characteristic(5, inspection_method="Custom check"),
        Characteristic(6),
    ])
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        panel = page.in_process.inspection
        page.in_process.set_job(plan, Batch("TEMP"))
        dialog = EquipmentSetupDialog(
            panel, panel.plan.characteristics, requires_category=panel.requires_asset_category,
            starting=True, save=lambda _: True, configure_devices=panel.configure_devices,
        )
        try:
            def tags(combo):
                return [combo.itemText(i).split(" - ")[0] for i in range(combo.count())]

            assert tags(dialog.asset_combo) == ["CAL-1", "CAL-2"]
            assert dialog.tree.topLevelItem(0).text(4) == "Asset not eligible"
            dialog.tree.topLevelItem(1).setSelected(True)
            assert tags(dialog.asset_combo) == ["CAL-1", "CAL-2"]
            dialog.asset_combo.activated.emit(1)
            assert [item.asset_tag for item in dialog.characteristics[:2]] == ["CAL-2", "CAL-2"]
            dialog.tree.topLevelItem(2).setSelected(True)
            assert not dialog.asset_combo.isEnabled() and not tags(dialog.asset_combo)
            dialog.tree.setCurrentItem(dialog.tree.topLevelItem(3))
            assert tags(dialog.asset_combo) == ["IND"]
            dialog.tree.setCurrentItem(dialog.tree.topLevelItem(4))
            assert not tags(dialog.asset_combo)  # registered category with no eligible tools
            dialog.reject()
            panel.activate_job()
            assert [title for _, title, _ in messages.shown] == ["Zero the Two-Gauge Setup"]
            assert tags(panel.asset_combo) == ["CAL-1", "CAL-2"]
            assert "not eligible" in panel.category_hint.text()
            panel.current_index = 2
            panel.show_current_characteristic()
            assert tags(panel.asset_combo) == ["HG"] and tags(panel.indicator_combo) == ["IND"]
            panel.current_index = 3
            panel.show_current_characteristic()
            assert not tags(panel.asset_combo) and "no eligible assets" in panel.category_hint.text()
            for index in (4, 5):
                panel.current_index = index
                panel.show_current_characteristic()
                assert tags(panel.asset_combo) == ["CAL-1", "CAL-2", "HG", "IND"]
            assert plan.characteristics[0].asset_tag == "IND"
        finally:
            dialog.close()
            page.close()


def test_in_process_stock_check_tracks_selected_plan_without_job_path(app, shop):
    page = QualityBuilderPage(None)
    try:
        plan = InspectionPlan(
            part_number="P-1",
            revision="A",
            characteristics=[Characteristic(1, "Length", nominal=1, plus_tolerance=.01, minus_tolerance=.01)],
        )
        page.plan_view.display_plan(plan, None)
        page.in_process._sync_stock_check()
        inspection = page.in_process.inspection
        assert inspection.batch.batch_id == "STOCK"
        assert inspection.job_path is None

        page.in_process._update_part_results([{
            "balloon": 1, "value": 1.0, "result": "PASS", "input_a": None, "input_b": None,
        }])
        page.plan_view.plan.characteristics[0].nominal = 2
        page.in_process._sync_stock_check()
        assert page.in_process.current_part_results == {}
        assert inspection.plan.characteristics[0].nominal == 2
    finally:
        page.close()


def test_inspection_method_cells_offer_current_metrology_choices_and_save(app, shop, messages, monkeypatch):
    methods = ReferenceData(shop.tmp / "shop.sqlite3")
    methods.set_categories(["Caliper", "OD Micrometer"])
    dialogs = []
    monkeypatch.setattr(quality_plan.CharacteristicDialog, "exec", lambda dialog: dialogs.append(dialog))
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        try:
            panel = page.plan_view
            (shop.folder / get_inspection_filename("A")).unlink()
            panel.display_plan(InspectionPlan(
                customer="Example", part_number="P-1", revision="A", characteristics=[
                    Characteristic(1, "Width", inspection_method="Legacy gauge"),
                    Characteristic(2, "Height", measurement_type=TWO_GAUGE_MEASUREMENT_TYPE),
                ],
            ), None)
            page.resize(1200, 700)
            page.tabs.setCurrentWidget(panel)
            page.show()
            app.processEvents()
            tree = panel.view

            def double_click(row, key):
                column = next(i for i, (name, _, _) in enumerate(quality_plan.PLAN_COLUMNS) if name == key)
                item = tree.topLevelItem(row)
                index = tree.indexFromItem(item, column)
                tree.scrollTo(index)
                pos = tree.visualRect(index).center()
                QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
                QTest.mouseDClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
                return tree.itemWidget(item, column)

            def choose(row, key, expected, original):
                combo = double_click(row, key)
                assert combo is not None and not dialogs
                wait_for(app, lambda: not combo.busy)
                assert combo.view().isVisible() and combo.currentText() == original
                assert [combo.itemText(i) for i in range(combo.count())] == expected
                QTest.keyClick(combo.view(), Qt.Key.Key_End)
                QTest.keyClick(combo.view(), Qt.Key.Key_Return)
                app.processEvents()
                assert getattr(panel.get_current_plan().characteristics[row], key) == expected[-1]

            combo = double_click(0, "inspection_method")
            wait_for(app, lambda: not combo.busy)
            combo.hidePopup()
            combo.lineEdit().selectAll()
            QTest.keyClicks(combo.lineEdit(), "Custom")
            assert panel.has_unsaved_changes()
            assert panel.session_draft()["plan"]["characteristics"][0]["inspection_method"] == "Custom"
            QTest.keyClick(combo.lineEdit(), Qt.Key.Key_Escape)
            assert not panel.has_unsaved_changes()
            choose(0, "inspection_method", ["Caliper", "OD Micrometer"], "Legacy gauge")
            assert panel.has_unsaved_changes()
            methods.set_categories(["Height Gauge", "Dial Indicator"])
            choose(1, "indicator_method", ["Height Gauge", "Dial Indicator"], "")
            double_click(0, "description")
            assert len(dialogs) == 1
            panel.save_plan()
            wait_for(app, lambda: not panel.busy)
            saved = load_plan_workbook(shop.folder / get_inspection_filename("A"))
            assert [(c.inspection_method, c.indicator_method) for c in saved.characteristics] == [
                ("OD Micrometer", ""), ("", "Dial Indicator"),
            ]
        finally:
            page.close()


def test_balloon_method_dropdown_preserves_custom_text_on_refresh_and_failure(app, shop, messages, monkeypatch):
    def lookup():
        if not choices:
            raise RuntimeError("Metrology unavailable")
        return choices

    choices = ["Caliper"]
    monkeypatch.setattr(quality_plan, "load_inspection_method_options", lookup)
    editor = quality_plan.PlanPanel()
    dialog = quality_plan.CharacteristicDialog(editor, Characteristic(1, inspection_method="Old gauge"))
    try:
        dialog.show()
        combo = dialog.fields["inspection_method"].parentWidget()
        combo.setFocus()
        combo.showPopup()
        wait_for(app, lambda: not combo.busy)
        assert combo.itemText(0) == "Caliper" and combo.currentText() == "Old gauge"
        combo.hidePopup()
        combo.setEditText("Custom gauge")
        choices.clear()
        combo.showPopup()
        wait_for(app, lambda: not combo.busy)
        assert messages.shown[-1] == ("critical", "Inspection Methods", "Metrology unavailable")
        assert combo.count() == 0 and dialog.value().inspection_method == "Custom gauge"
    finally:
        dialog.close()
        editor.close()


def test_inspection_plan_editor_saves_reusable_plan(app, shop, messages):
    page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        editor.display_plan(InspectionPlan(part_number="P-1", revision="A", customer="Example"), None)
        editor.current_folder = shop.tmp
        editor._add_characteristics([
            Characteristic(2, "Height", nominal=2, plus_tolerance=.02, minus_tolerance=.01),
        ])
        editor.view.setCurrentItem(editor.view.topLevelItem(0))
        original = editor.selected_characteristic()
        dialog = quality_plan.CharacteristicDialog(editor, original)
        dialog.fields["nominal"].setText("2.5")
        dialog.dimension.callout.setText("2.500 +.020/-.010 in")
        dialog.accept()
        assert dialog.result is not None
        editor._replace_characteristic(original, dialog.result)
        editor.fields["customer"].setText("Example Customer")
        assert editor.has_unsaved_changes()

        editor.save_plan()
        assert not editor.isEnabled()
        wait_for(app, lambda: not editor.busy and not editor.has_unsaved_changes())
        saved = shop.tmp / get_inspection_filename("A")
        plan = load_plan_workbook(saved)
        assert editor.isEnabled() and editor.current_plan_file == saved
        assert messages.shown[-1] == ("information", "Saved", f"Inspection Plan Saved\n\n{saved}")
        assert plan.customer == "Example Customer"
        assert plan.characteristics[0].drawing_callout == "2.500 +.020/-.010 in"
        assert [(item.balloon, item.description, item.nominal) for item in plan.characteristics] == [
            (2, "Height", 2.5),
        ]
    finally:
        page.close()


def test_characteristic_symbols_insert_at_cursor_and_replace_selection(app):
    panel = quality_plan.PlanPanel()
    dialog = quality_plan.CharacteristicDialog(panel)
    try:
        dialog.show()
        field = dialog.dimension.callout
        field.setText("1.250 .005")
        field.setCursorPosition(6)
        field.setFocus()
        wait_for(app, field.hasFocus)
        QTest.keyClick(field, Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
        menu = app.activePopupWidget()
        QTest.keyClick(menu.windowHandle(), Qt.Key.Key_Right)
        QTest.keyClick(menu.windowHandle(), Qt.Key.Key_Return)
        wait_for(app, field.hasFocus)
        assert field.text() == "1.250 ±.005" and field.cursorPosition() == 7
        assert "1.245" in dialog.dimension.limits.text() and "1.255" in dialog.dimension.limits.text()
        reopened = quality_plan.CharacteristicDialog(panel, dialog.value())
        assert reopened.units.isEnabled()
        reopened.units.setCurrentText("in")
        assert reopened.value().units == "in"
        reopened.close()
        description = dialog.fields["description"]
        description.setText("Bore dia12")
        description.setSelection(5, 3)
        button = next(b for b in dialog.findChildren(QToolButton) if b.accessibleName().endswith("in Description"))
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        buttons = app.activePopupWidget().findChildren(QToolButton)
        assert buttons[0].text() == "±"
        QTest.mouseClick(next(b for b in buttons if b.text() == "Ø"), Qt.MouseButton.LeftButton)
        assert description.text() == "Bore Ø12" and dialog.value().description == "Bore Ø12"
    finally:
        dialog.close()
        panel.close()


def test_callout_values_round_trip_with_signed_deviations_and_unknowns_need_review(app, tmp_path):
    panel = quality_plan.PlanPanel()
    dialog = quality_plan.CharacteristicDialog(panel, Characteristic(1, units="in"))
    try:
        dialog.dimension.callout.setText("Ø60 mm H7")
        bore = dialog.value()
        assert (bore.nominal, bore.plus_tolerance, bore.minus_tolerance, bore.units) == (60, .03, 0, "mm")
        assert not dialog.units.isEnabled() and dialog.fields["nominal"].isReadOnly()
        dialog.dimension.callout.setText("60 g6")
        shaft = dialog.value()
        shaft.balloon = 2
        assert tolerance_text(shaft) == "-0.01 / -0.029"
        assert quality_inspection.is_value_within_tolerance(shaft, 59.971)
        assert quality_inspection.is_value_within_tolerance(shaft, 59.990)
        assert not quality_inspection.is_value_within_tolerance(shaft, 60)
        panel.display_plan(InspectionPlan(characteristics=[bore, shaft]), None)
        assert panel.view.headerItem().text(3) == "Lower dev."
        assert panel.view.topLevelItem(1).text(3) == "-0.029"
        assert panel.view.topLevelItem(1).toolTip(1) == "60 g6"
        dialog.dimension.callout.setText("⌖ Ø0.1 Ⓜ")
        assert not dialog.dimension.limits.text() and not dialog.fields["nominal"].text()
        dialog.accept()
        assert not dialog.result and dialog.error.text()
        dialog.dimension.manual.setChecked(True)
        assert dialog.units.currentText() == "in"
        for name, value in (("nominal", "0"), ("plus_tolerance", "0.1"), ("minus_tolerance", "0")):
            dialog.fields[name].setText(value)
        manual = dialog.value()
        manual.balloon = 3
        assert manual.manual_limits and manual.drawing_callout == "⌖ Ø0.1 Ⓜ"
        path = job_workbook(tmp_path, bore, shaft, manual)
        loaded = load_workbook_data(path).plan.characteristics
        assert loaded == [bore, shaft, manual]
        # Preserve an approved limit even if the reference data later changes.
        loaded[0].plus_tolerance = .025
        for item in loaded:
            reopened = quality_plan.CharacteristicDialog(panel, item)
            assert reopened.value() == item
            reopened.dimension.callout.clear()
            assert not reopened.fields["nominal"].text()
            with pytest.raises(ValueError, match="nominal"):
                reopened.value()
            reopened.close()
    finally:
        dialog.close()
        panel.close()


def test_characteristic_methods_drawers_and_cancel_keep_original_unchanged(app, tmp_path, monkeypatch):
    image, drawing = tmp_path / "detail.png", tmp_path / "part.pdf"
    with fitz.open() as document:
        document.new_page().get_pixmap().save(image)
        document.save(drawing)
    original = Characteristic(1, nominal=25, inspection_method="Height Gauge", indicator_method="Indicator")
    panel = quality_plan.PlanPanel()
    panel.display_plan(InspectionPlan(inspection_pdf=str(drawing), characteristics=[original]), None)
    panel.view.setCurrentItem(panel.view.topLevelItem(0))
    selected = panel.selected_characteristic()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(image), ""))
    dialog = quality_plan.CharacteristicDialog(panel, selected)
    try:
        dialog.show()
        assert dialog.method.isVisible() and not dialog.indicator.isVisible()
        dialog.measurement_type.setCurrentText("visual")
        assert not dialog.method.isVisible()
        dialog.measurement_type.setCurrentText("twogauge")
        assert dialog.indicator.isVisible() and dialog.indicator_reversed.isVisible()
        dialog.indicator_reversed.setChecked(True)
        dialog._choose_image(quality_plan.STOCK_IMAGE)
        assert dialog.image.canvas.pixmap is not None
        assert not dialog.pdf_drawer.expanded
        dialog.pdf_drawer.set_expanded(True, animate=False)

        def select_box():
            location = app.activeModalWidget()
            location.canvas.result = dict(pdf_page=1, pdf_x=4, pdf_y=8, pdf_width=10, pdf_height=16)
            location._accept()

        QTimer.singleShot(0, select_box)
        dialog._locate()
        assert "page 1" in dialog.pdf_drawer.summary.text()
        dialog.dimension.callout.setText("25 H7")
        draft = json.loads(json.dumps(dialog.session_draft()))
        dialog.reject()
        assert panel.get_current_plan().characteristics == [original]
        resumed = quality_plan.CharacteristicDialog(panel, selected)
        resumed.session_restore(draft)
        result = resumed.value()
        assert (result.image, result.pdf_x, result.pdf_width, result.drawing_callout) == (str(image), 4, 10, "25 H7")
        assert result.indicator_method == "Indicator" and result.indicator_reversed
        resumed.clear_image.click()
        assert not resumed.value().image and image.is_file()
        resumed.close()
    finally:
        dialog.close()
        panel.close()


def test_inspection_plan_draft_restores_fields_balloons_and_extracted_dimensions(app, shop, messages):
    page = QualityBuilderPage(None)
    restored_page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        editor.display_plan(InspectionPlan(part_number="P-1", revision="A"), None)
        editor.fields["customer"].setText("  unfinished customer  ")
        editor._add_characteristics([
            Characteristic(3, "Length", nominal=1.5, pdf_page=2, pdf_x=24, image="detail.png"),
        ])
        editor.pending_dimensions = [quality_plan.ProposedDimension("2.0", 2.0, page=1, x=42)]
        draft = json.loads(json.dumps(editor.session_draft()))

        restored = restored_page.plan_view
        restored.session_restore(draft)
        assert restored.fields["customer"].text() == "  unfinished customer  "
        characteristic = restored.get_current_plan().characteristics[0]
        assert (characteristic.balloon, characteristic.pdf_page, characteristic.pdf_x, characteristic.image) == (
            3, 2, 24, "detail.png",
        )
        assert restored.pending_dimensions == [quality_plan.ProposedDimension("2.0", 2.0, page=1, x=42)]
        assert restored.has_unsaved_changes()
        messages.answers.append(QMessageBox.StandardButton.No)
        assert not restored_page.confirm_close()
        assert restored_page.confirm_close()
    finally:
        page.close()
        restored_page.close()


@pytest.mark.parametrize("editing", [False, True])
def test_inspection_plan_draft_recovers_open_balloon_editor(app, shop, messages, editing):
    page, restored_page = QualityBuilderPage(None), QualityBuilderPage(None)
    captured, seen = [], []
    try:
        editor = page.plan_view
        job = shop.tmp / "job.xlsx"
        editor.display_plan(InspectionPlan(
            part_number="P-1",
            characteristics=[Characteristic(1, "Original", nominal=1, image="detail.png")],
        ), job)
        if editing:
            editor.view.setCurrentItem(editor.view.topLevelItem(0))

        def capture():
            dialog = editor._balloon_editor[0]
            dialog.fields["nominal"].setText("1.")
            dialog.fields["description"].setText("  unfinished  ")
            dialog.fields["inspection_method"].setText("Custom method")
            dialog.units.setCurrentText("custom")
            captured.append(json.loads(json.dumps(editor.session_draft())))
            dialog.reject()

        QTimer.singleShot(0, capture)
        editor.edit_characteristic() if editing else editor.add_characteristic()
        if editing:
            # A pre-callout draft has no drawing metadata on either copy of the balloon.
            pending = captured[0]["balloon_editor"]
            for record in (pending["original"], pending["editor"], pending["editor"]["characteristic"]):
                del record["drawing_callout"], record["manual_limits"]
        restored = restored_page.plan_view
        restored.session_restore(captured[0])
        assert restored.has_unsaved_changes() and restored._pending_balloon is not None
        assert restored.session_draft()["balloon_editor"] == captured[0]["balloon_editor"]
        restored.save_plan()
        assert messages.shown[-1][0:2] == ("warning", "Save Plan")

        def resume():
            dialog = restored._balloon_editor[0]
            seen.append((dialog.fields["nominal"].text(), dialog.fields["description"].text(),
                         dialog.units.currentText(), dialog.characteristic.image))
            dialog.fields["nominal"].setText("1.2")
            dialog.accept()

        QTimer.singleShot(0, resume)
        restored.resume_characteristic()
        assert seen[0][:3] == ("1.", "  unfinished  ", "custom")
        if editing:
            assert seen[0][3] == str(shop.tmp / "detail.png")
        assert restored._pending_balloon is None
        result = restored.get_current_plan().characteristics
        assert len(result) == (1 if editing else 2)
        edited = next(item for item in result if item.description == "unfinished")
        assert edited.nominal == 1.2 and edited.inspection_method == "Custom method"
    finally:
        page.close()
        restored_page.close()


def test_balloon_draft_is_retained_if_original_changes(app, shop, messages):
    page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        editor.display_plan(InspectionPlan(
            part_number="P-1", characteristics=[Characteristic(1, "Original", nominal=1)],
        ), None)
        editor.view.setCurrentItem(editor.view.topLevelItem(0))
        captured = []

        def capture():
            dialog = editor._balloon_editor[0]
            dialog.fields["nominal"].setText("incomplete")
            captured.append(json.loads(json.dumps(editor.session_draft())))
            dialog.reject()

        QTimer.singleShot(0, capture)
        editor.edit_characteristic()
        editor.session_restore(captured[0])
        editor.plan.characteristics[0].description = "Changed"
        editor._render_characteristics()
        retained = json.loads(json.dumps(editor.session_draft()))
        editor.resume_characteristic()
        assert editor._pending_balloon == retained["balloon_editor"]
        assert messages.shown[-1][0:2] == ("warning", "Resume Balloon Draft")
        editor.session_restore(retained)
        assert editor._pending_balloon["editor"]["fields"]["nominal"] == "incomplete"
        messages.answers.append(QMessageBox.StandardButton.No)
        editor.discard_characteristic_draft()
        assert editor._pending_balloon is not None
        editor.discard_characteristic_draft()
        assert editor._pending_balloon is None
    finally:
        page.close()


def test_open_balloon_editor_reopens_from_drafts_dialog(app, shop, messages):
    from master_qt.drafts import DraftsDialog
    from qms_common.session_core import DraftStore, SessionSaveResult

    page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        editor.display_plan(InspectionPlan(part_number="P-1"), None)
        store = DraftStore()

        def capture():
            dialog = editor._balloon_editor[0]
            dialog.fields["balloon"].setText("unfinished")
            store.save("inspection_front_end", SessionSaveResult(
                editor.session_key, "Plan", "draft", "Timed out", editor.session_draft(),
            ))
            dialog.reject()

        QTimer.singleShot(0, capture)
        editor.add_characteristic()
        with LocalApiServer() as server:
            window = MasterQtShell(session=WorkspaceSession(
                ApiClient(server.base_url, server.token), FULL_ACCESS, "Shop", local_server=server,
            ))
            try:
                dialog = DraftsDialog(window, window.restore_draft, window._module_label, store)
                dialog.open_selected()
                restored = window.pages["inspection_front_end"].plan_view
                assert restored._pending_balloon["editor"]["fields"]["balloon"] == "unfinished"
                assert not store.list()
            finally:
                window.close()
    finally:
        page.close()


def test_recovered_inspection_plan_can_save_if_original_is_unchanged(app, shop, messages, monkeypatch):
    path = shop.tmp / "plan.xlsx"
    create_plan_workbook(path, InspectionPlan(part_number="P-1", revision="A"))
    page = QualityBuilderPage(None)
    restored_page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        editor._plan_loaded(path, load_plan_workbook(path), False)
        editor.fields["customer"].setText("Recovered")
        restored = restored_page.plan_view
        restored.session_restore(json.loads(json.dumps(editor.session_draft())))
        messages.answers.extend([QMessageBox.StandardButton.No, QMessageBox.StandardButton.No])
        restored.refresh_balloon_table()
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(path), ""))
        restored.load_plan()
        assert restored.fields["customer"].text() == "Recovered"
        assert not restored.busy
        restored.save_plan()
        wait_for(app, lambda: not restored.busy)
        assert load_plan_workbook(path).customer == "Recovered"
        assert not restored.has_unsaved_changes()
        assert messages.shown[-1][0:2] == ("information", "Saved")
        restored.refresh_balloon_table()
        wait_for(app, lambda: not restored.busy)
        assert restored.fields["customer"].text() == "Recovered"
        assert restored.session_draft()["original_signature"] is not None
    finally:
        page.close()
        restored_page.close()


def test_inspection_plan_draft_does_not_replace_an_open_job(app, shop):
    page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        editor.fields["part_number"].setText("Draft")
        draft = editor.session_draft()
        editor.display_plan(InspectionPlan(part_number="Open job"), shop.tmp / "job.xlsx")
        with pytest.raises(ValueError, match="Close the current inspection job"):
            editor.session_restore(draft)
        assert editor.fields["part_number"].text() == "Open job"
    finally:
        page.close()


def test_job_plan_draft_retains_source_and_resolves_relative_images(app, shop):
    page = QualityBuilderPage(None)
    restored_page = QualityBuilderPage(None)
    try:
        job = shop.tmp / "jobs" / "job.xlsx"
        editor = page.plan_view
        editor.display_plan(InspectionPlan(
            part_number="P-1", characteristics=[Characteristic(1, image="detail.png")],
        ), job)
        editor.fields["customer"].setText("Draft customer")
        restored = restored_page.plan_view
        restored.session_restore(json.loads(json.dumps(editor.session_draft())))
        assert restored.job_path is None
        assert restored.get_current_plan().characteristics[0].image == str(job.parent / "detail.png")
        assert str(job) in restored.status.text() and "open the job separately" in restored.status.text()
        assert restored.session_draft()["source_job_path"] == str(job)
    finally:
        page.close()
        restored_page.close()


def test_inspection_plan_draft_opens_from_workspace_drafts(app, shop, messages):
    from master_qt.drafts import DraftsDialog
    from qms_common.session_core import DraftStore, SessionSaveResult

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Shop", local_server=server))
        try:
            assert window.open_module("inspection_front_end")
            editor = window.pages["inspection_front_end"].plan_view
            editor.fields["part_number"].setText("Recovered part")
            store = DraftStore()
            store.save("inspection_front_end", SessionSaveResult(
                editor.session_key, editor.session_title(), "draft", "Timed out", editor.session_draft(),
            ))
            editor.display_plan(None, None)
            dialog = DraftsDialog(window, window.restore_draft, window._module_label, store)
            dialog.open_selected()
            assert store.list() == []
            assert editor.fields["part_number"].text() == "Recovered part"
            assert editor.has_unsaved_changes()
        finally:
            window.close()


def test_recovered_inspection_plan_refuses_to_overwrite_changed_file(app, shop, messages, monkeypatch):
    path = shop.tmp / "plan.xlsx"
    create_plan_workbook(path, InspectionPlan(part_number="P-1", revision="A"))
    page = QualityBuilderPage(None)
    restored_page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        editor._plan_loaded(path, load_plan_workbook(path), False)
        editor.fields["customer"].setText("Draft customer")
        draft = json.loads(json.dumps(editor.session_draft()))

        external = InspectionPlan(part_number="P-1", revision="A", customer="Changed elsewhere")
        quality_plan.save_plan_workbook(path, external)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

        restored = restored_page.plan_view
        restored.session_restore(draft)
        restored.save_plan()
        wait_for(app, lambda: not restored.busy)
        assert messages.shown[-1][0:2] == ("critical", "Save Plan Error")
        assert "changed" in messages.shown[-1][2]
        assert restored.fields["customer"].text() == "Draft customer"
        assert load_plan_workbook(path).customer == "Changed elsewhere"

        copy = shop.tmp / "recovered.xlsx"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args, **_kwargs: (str(copy), ""))
        restored.save_plan_as()
        wait_for(app, lambda: not restored.busy)
        assert load_plan_workbook(copy).customer == "Draft customer"
        assert load_plan_workbook(path).customer == "Changed elsewhere"
        assert not restored.has_unsaved_changes()

        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args, **_kwargs: (str(path), ""))
        restored.save_plan_as()
        wait_for(app, lambda: not restored.busy)
        assert messages.shown[-1][0:2] == ("critical", "Save Plan Error")
        assert load_plan_workbook(path).customer == "Changed elsewhere"
    finally:
        page.close()
        restored_page.close()


def test_saving_a_plan_keeps_the_loaded_job(app, shop, messages):
    page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        job = shop.tmp / "job.xlsx"
        editor.display_plan(InspectionPlan(part_number="P-1", revision="A", customer="Example"), job)
        editor.current_folder = shop.tmp
        editor.save_plan()
        wait_for(app, lambda: editor.current_plan_file is not None and not editor.busy)
        assert editor.job_path == job
        assert editor.current_plan_file == shop.tmp / get_inspection_filename("A")
    finally:
        page.close()


def test_failed_plan_load_keeps_the_job_and_edits(app, shop, messages, monkeypatch):
    broken = shop.tmp / "broken.xlsx"
    broken.write_text("not a workbook")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(broken), ""))
    page = QualityBuilderPage(None)
    try:
        editor = page.plan_view
        replaced = []
        editor.plan_replaced = lambda: replaced.append(True)
        editor.display_plan(InspectionPlan(part_number="P-1", revision="A", customer="Example"), None)
        editor.fields["customer"].setText("Edited")
        editor.load_plan()
        assert not editor.isEnabled()
        wait_for(app, lambda: editor.isEnabled() and not editor.busy)
        assert messages.shown[-1][:2] == ("critical", "Load Plan Error")
        assert replaced == [] and editor.fields["customer"].text() == "Edited"
    finally:
        page.close()


def test_inspection_plan_select_part_loads_existing_plan(app, shop, api, monkeypatch):
    PartBuildStore.save(PartBuild(customer="Example", part_number="P-1", revision="B", status="Obsolete"))

    def select_build(self):
        self.search.setText("example p-1")
        assert self.proxy.rowCount() == 1
        self.include_obsolete.click()
        assert self.proxy.rowCount() == 2
        self.include_obsolete.click()
        self.table.selectRow(0)
        self.open_selected()
        return self.result()

    monkeypatch.setattr(quality_builder.RecordPicker, "exec", select_build)
    page = QualityBuilderPage(api)
    try:
        page.plan_view.select_part()
        assert not page.plan_view.isEnabled()
        wait_for(app, lambda: page.plan_view.view.topLevelItemCount() == 1)
        assert page.plan_view.fields["part_number"].text() == "P-1"
        assert page.plan_view.fields["revision"].text() == "A"
        assert page.plan_view.current_plan_file.as_posix() == job_key(shop.folder / get_inspection_filename("A"))
        assert page.plan_view.view.topLevelItemCount() == 1
        wait_for(app, lambda: page.plan_view.isEnabled())
    finally:
        page.close()


def test_workspace_plan_draft_keeps_its_version_and_save_as_survives_a_conflict(app, shop, api, messages, monkeypatch):
    page, recovered = QualityBuilderPage(api), QualityBuilderPage(api)
    try:
        editor = page.plan_view
        original = api.inspection_plan_for_part(shop.build.entity_id)
        editor._part_loaded(original)
        editor._add_characteristics([Characteristic(2, "Draft width", nominal=2)])
        draft = json.loads(json.dumps(editor.session_draft()))
        assert str(shop.root) not in json.dumps(draft)
        original.plan.characteristics[0].description = "Changed elsewhere"
        newer = api.save_inspection_plan(original.plan, original.path, original.sha256)
        restored = recovered.plan_view
        restored.session_restore(draft)
        restored.save_plan()
        wait_for(app, lambda: not restored.busy)
        assert messages.shown[-1][:2] == ("critical", "Save Plan Error")
        assert "changed" in messages.shown[-1][2] and restored.has_unsaved_changes()
        assert api.inspection_plan(original.path).sha256 == newer.sha256

        monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("Recovered", True))
        restored.save_plan_as()
        wait_for(app, lambda: not restored.busy)
        alternate = restored.current_plan_file.as_posix()
        assert alternate.endswith("/Recovered.xlsx") and not restored.has_unsaved_changes()
        assert api.inspection_plan(alternate).plan.characteristics[1].description == "Draft width"
        restored.save_plan_as()
        wait_for(app, lambda: not restored.busy)
        assert messages.shown[-1][:2] == ("critical", "Save Plan Error")

        def choose(browser):
            wait_for(app, lambda: not browser.busy)
            [item] = browser.entries.findItems(get_inspection_filename("A"), Qt.MatchFlag.MatchExactly)
            browser.entries.setCurrentItem(item)
            browser.open_button.click()
            return browser.result()

        monkeypatch.setattr(quality_plan.InspectionBrowser, "exec", choose)
        restored.load_plan()
        wait_for(app, lambda: not restored.busy)
        assert restored.get_current_plan().characteristics[0].description == "Changed elsewhere"
        newer.plan.characteristics[0].description = "Refresh me"
        api.save_inspection_plan(newer.plan, newer.path, newer.sha256)
        restored.refresh_balloon_table()
        wait_for(app, lambda: not restored.busy)
        assert restored.get_current_plan().characteristics[0].description == "Refresh me"
    finally:
        page.close()
        recovered.close()


def test_workspace_balloon_draft_restores_a_stock_image_and_its_link_in_a_new_job(
    app, shop, api, messages,
):
    key = api.inspection_images().images[0]
    editor, page = quality_plan.PlanPanel(api), QualityBuilderPage(api)
    drafts, previews = [], []
    try:
        editor._part_loaded(api.inspection_plan_for_part(shop.build.entity_id))
        editor.view.setCurrentItem(editor.view.topLevelItem(0))

        def capture():
            dialog = editor._balloon_editor[0]
            dialog._show_image(key)
            drafts.append(json.loads(json.dumps(editor.session_draft())))
            dialog.reject()

        QTimer.singleShot(0, capture)
        editor.edit_characteristic()
        assert drafts[0]["balloon_editor"]["editor"]["characteristic"]["image"] == key
        restored = page.plan_view
        restored.session_restore(drafts[0])
        wait_for(app, lambda: not restored.copies.busy)

        def resume():
            dialog = restored._balloon_editor[0]
            previews.append((dialog.image.canvas.pixmap is not None, Path(dialog.image.path)))
            dialog.accept()

        QTimer.singleShot(0, resume)
        restored.resume_characteristic()
        (rendered, preview), = previews
        assert rendered and not preview.is_relative_to(shop.root)
        restored.save_plan()
        wait_for(app, lambda: not restored.busy)
        assert messages.shown[-1][:2] == ("information", "Saved")
        _order, _traveler, path = linked_inspection(shop.build)
        job = api.inspection_job(job_key(path))
        assert job.workbook.plan.characteristics[0].image.startswith("../")
        page._job_loaded(job)
        wait_for(app, lambda: not restored.copies.busy)
        assert restored.get_current_plan().characteristics[0].image == key
        page.inspection.activate_job()
        assert page.inspection.image_panel.canvas.pixmap is not None
    finally:
        editor.close()
        page.close()


def test_late_preview_does_not_replace_a_new_selection_or_hide_a_missing_picture(app, shop, api):
    page = QualityBuilderPage(api)
    try:
        editor = page.plan_view
        missing = job_key(shop.folder / "missing.png")
        editor.display_plan(InspectionPlan(characteristics=[Characteristic(1, image=missing)]), None)
        wait_for(app, lambda: not editor.copies.busy)
        key = job_key(shop.folder / "new.png")
        editor._add_characteristics([Characteristic(2, image=key)])
        editor._fetch_links()
        selected = shop.tmp / "new.png"
        selected.write_bytes(b"newly selected copy")
        editor.copies.remember(key, selected)
        assert plan_rows(page)[0][-1] == "Missing: missing.png"
        wait_for(app, lambda: not editor.copies.busy)
        assert editor.copies.path(key) == selected and plan_rows(page)[1][-1] == "new.png"
    finally:
        page.close()


def test_workspace_drawing_and_custom_image_follow_plan_job_and_stock_without_a_shared_drive(
    app, shop, api, messages, no_shared_drive, monkeypatch,
):
    (shop.folder / get_inspection_filename("A")).unlink()
    drawing = shop.folder / "DRAWINGS" / "clean.pdf"
    image = shop.tmp / "b2.png"
    with fitz.open() as document:
        sheet = document.new_page(width=360, height=120)
        sheet.insert_text((25, 50), "1.250", fontsize=16)
        sheet.get_pixmap().save(image)
        document.save(drawing)
    original = drawing.read_bytes()
    page = QualityBuilderPage(api)
    try:
        editor = page.plan_view
        editor._part_loaded(api.inspection_plan_for_part(shop.build.entity_id))
        wait_for(app, lambda: not editor.busy)
        pdf_key = editor.get_current_plan().inspection_pdf
        assert "BALLOONED" in pdf_key and editor.pdf_path().read_bytes() == original
        assert not editor.pdf_path().is_relative_to(shop.root)
        assert "1.250" in scan_callout(editor.pdf_path(), 1, (15, 20, 135, 72)).text
        assert drawing.read_bytes() == original
        editor._add_characteristics([Characteristic(1, "Bore", nominal=1.25)])
        editor.view.setCurrentItem(editor.view.topLevelItem(0))
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(image), ""))

        def upload(manager):
            manager.show()
            wait_for(app, lambda: not manager.busy)
            return manager.result()

        monkeypatch.setattr(quality_plan.StockImageManager, "exec", upload)
        dialog = quality_plan.CharacteristicDialog(editor, editor.selected_characteristic())
        dialog._choose_image(quality_plan.UPLOAD_IMAGE)
        assert dialog.image.canvas.pixmap is not None
        key = dialog.characteristic.image
        assert key.endswith("/INSPECTION PLAN/b2.png") and image.is_file()
        dialog.accept()
        editor._replace_characteristic(editor.selected_characteristic(), dialog.result)
        editor.save_plan()
        wait_for(app, lambda: not editor.busy)
        assert messages.shown[-1][:2] == ("information", "Saved")
        assert api.inspection_plan_for_part(shop.build.entity_id).plan.characteristics[0].image == key
        assert api.inspection_images(part=editor.get_current_plan()).images == (key,)

        stock = page.in_process
        stock._sync_stock_check()
        stock.inspection.activate_job()
        assert stock.inspection.image_panel.canvas.pixmap is not None
        assert stock.inspection.inspection_pdf_path() == editor.pdf_path()
        stock.clear_job()
        _order, _traveler, path = linked_inspection(shop.build)
        load(page, path, monkeypatch)
        wait_for(app, lambda: not editor.copies.busy)
        assert plan_rows(page)[0][-1] == "b2.png"
        assert page.inspection.inspection_pdf_path() == editor.pdf_path()
        page.inspection.activate_job()
        assert page.inspection.image_panel.canvas.pixmap is not None
        assert not Path(page.inspection.image_panel.path).is_relative_to(shop.root)
        assert editor.session_draft()["plan"]["characteristics"][0]["image"] == key
        assert api.inspection_job(job_key(path)).workbook.plan.characteristics[0].image == "INSPECTION PLAN/b2.png"

        (shop.root / key).unlink()
        page._job_loaded(api.inspection_job(job_key(path)))
        wait_for(app, lambda: not editor.copies.busy)
        assert plan_rows(page)[0][-1] == "Missing: b2.png"
        assert editor.get_current_plan().characteristics[0].image == key
    finally:
        page.close()


def test_inspection_plan_groups_actions_into_menus_and_part_number_button(app, shop, monkeypatch):
    page = QualityBuilderPage(None)
    try:
        plan = page.plan_view
        form = plan.layout().itemAt(0).layout()
        label_item = form.itemAt(0, QFormLayout.ItemRole.LabelRole)
        assert label_item.widget() is plan.part_button and plan.part_button.text() == "Part Number"
        assert form.itemAt(0, QFormLayout.ItemRole.FieldRole).widget() is plan.fields["part_number"]

        menus = {button.text(): [a.text() for a in button.menu().actions() if not a.isSeparator()]
                 for button in plan.findChildren(QPushButton) if button.menu() is not None}
        assert menus == {
            "Plan": ["New Plan", "Load Plan", "Save Plan", "Save Plan As..."],
            "Balloons": ["Add Balloon", "Remove Balloon", "Refresh Balloons",
                         "Set Location...", "Set Image...", "Clear Image"],
            "PDF": ["Browse...", "Show Drawing", "Open PDF", "Scan PDF", "Review Extracted"],
        }

        picked = []
        monkeypatch.setattr(plan, "select_part", lambda: picked.append(True))
        plan.part_button.click()
        assert picked == [True]
    finally:
        page.close()


def test_scan_callout_clips_the_selected_page_and_reads_image_only_dimensions(tmp_path):
    path = tmp_path / "callouts.pdf"
    with fitz.open() as document:
        page = document.new_page(width=420, height=225)
        page.insert_text((25, 50), "60 mm H7", fontsize=14)
        page.insert_text((210, 50), "OUTSIDE 9.999", fontsize=14)
        page.insert_text((27, 100), "1.205 +0.005 / -0.000", fontsize=14)
        image = page.get_pixmap(dpi=350)
        page.set_rotation(90)
        raster = document.new_page(width=420, height=225)
        raster.insert_image(raster.rect, pixmap=image)
        document.save(path)

    native = scan_callout(path, 1, (15, 25, 150, 60))
    assert native.text == "60 mm H7" and not native.used_ocr
    preview = fitz.Pixmap(native.preview)
    assert preview.height > preview.width  # the review shows the displayed rotation
    scanned = scan_callout(path, 2, (15, 78, 194, 114))
    assert scanned.used_ocr and scanned.text == "1.205 +0.005 / -0.000"
    with pytest.raises(PdfScanError, match="No text"):
        scan_callout(path, 2, (10, 150, 90, 195))
    with pytest.raises(PdfScanError, match="outside"):
        scan_callout(path, 1, (500, 10, 600, 20))
    with pytest.raises(PdfScanError, match="Page 3"):
        scan_callout(path, 3, (10, 10, 60, 40))


def test_scan_callout_reviews_unsaved_location_before_changing_the_dimension(app, tmp_path):
    path = tmp_path / "bore.pdf"
    with fitz.open() as document:
        page = document.new_page(width=300, height=140)
        page.insert_text((25, 50), "60 mm H7", fontsize=14)
        page.insert_text((25, 110), "25 g6", fontsize=14)
        document.save(path)
    panel = quality_plan.PlanPanel()
    panel.display_plan(InspectionPlan(inspection_pdf=str(path)), None)
    dialog = quality_plan.CharacteristicDialog(panel)
    try:
        dialog.show()
        dialog.pdf_drawer.set_expanded(True, animate=False)
        dialog.dimension.callout.setText("1.250 +/- .005 in")
        assert not dialog.scan_button.isEnabled()
        dialog._set_location(dict(pdf_page=1, pdf_x=15, pdf_y=25, pdf_width=135, pdf_height=35))
        assert dialog.scan_button.isEnabled()
        seen = []

        def cancel():
            review = app.activeModalWidget()
            seen.append(review.text.text())
            review.reject()

        QTimer.singleShot(0, cancel)
        dialog.scan_button.click()
        assert seen == ["60 mm H7"]
        assert dialog.value().drawing_callout == "1.250 +/- .005 in"

        def correct():
            review = app.activeModalWidget()
            review.text.setText("Ø60 mm H7")
            review.use.click()

        QTimer.singleShot(0, correct)
        dialog.scan_button.click()
        result = dialog.value()
        assert result.drawing_callout == "Ø60 mm H7" and result.pdf_x == 15
        assert (result.nominal, result.plus_tolerance, result.minus_tolerance, result.units) == (60, .03, 0, "mm")
        dialog.fields["pdf_page"].setText("3")
        dialog.scan_button.click()
        assert "Page 3" in dialog.error.text() and dialog.value().drawing_callout == "Ø60 mm H7"
        dialog._set_location({})
        assert not dialog.scan_button.isEnabled()
    finally:
        dialog.close()
        panel.close()


def test_pdf_location_transform_round_trips_rotated_pages(tmp_path):
    path = tmp_path / "rotated.pdf"
    with fitz.open() as document:
        page = document.new_page(width=200, height=100)
        page.set_rotation(90)
        document.save(path)
    document = PdfDocument(path)
    try:
        original = (20.0, 15.0, 80.0, 40.0)
        displayed = document.displayed_box(1, original)
        restored = document.stored_box(1, displayed)
        assert restored == pytest.approx(original)
    finally:
        document.close()


def test_stock_image_manager_uploads_without_deleting_source(app, shop, api, tmp_path, monkeypatch):
    source = tmp_path / "stock.png"
    with fitz.open() as document:
        page = document.new_page(width=200, height=100)
        page.draw_rect((20, 20, 180, 80), color=(0, 0, 1))
        page.get_pixmap().save(source)
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setattr(characteristic_images, "BUNDLED_IMAGES", bundled)
    monkeypatch.setattr(quality_plan.QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(source), ""))
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_args: ("Caliper/Outside", True))
    page = QualityBuilderPage(api)
    try:
        manager = quality_plan.StockImageManager(page, api)
        wait_for(app, lambda: not manager.busy)
        manager.upload_button.click()
        wait_for(app, lambda: not manager.busy)
        copied = shop.root / characteristic_images.STOCK_IMAGE_FOLDER / "Caliper" / "Outside" / source.name
        assert copied.is_file() and source.is_file()
        assert manager.files.count() == 1
        assert manager.selected.path == job_key(copied)
        assert manager.selected.local != copied and manager.selected.local.read_bytes() == source.read_bytes()
        assert api.inspection_images(method="Caliper").suggested == job_key(copied)
        manager.close()
    finally:
        page.close()


def test_stock_image_manager_clears_the_preview_without_errors(app, api, tmp_path, monkeypatch):
    folder = tmp_path / "shared-images"
    folder.mkdir()
    monkeypatch.setattr(characteristic_images, "BUNDLED_IMAGES", folder)
    with fitz.open() as document:
        document.new_page(width=200, height=100).draw_rect((20, 20, 180, 80), color=(0, 0, 1))
        document[0].get_pixmap().save(folder / "stock.png")
    errors = []
    monkeypatch.setattr("sys.excepthook", lambda *args: errors.append(args))
    manager = quality_plan.StockImageManager(None, api)
    wait_for(app, lambda: not manager.busy)
    manager.files.setCurrentRow(0)
    wait_for(app, lambda: not manager.busy)
    assert not manager.preview.pixmap().isNull()
    manager.refresh()
    wait_for(app, lambda: not manager.busy)
    assert manager.preview.pixmap().isNull()
    assert manager.preview.text() == "Select an image to preview."
    assert errors == []
    manager.deleteLater()


def test_choose_po_opens_linked_inspection_and_hides_closed_lines(app, shop, messages, monkeypatch):
    order, _traveler, path = linked_inspection(shop.build)
    closed = order.line_items[0].entity_id
    PurchaseOrderStore.set_line_closed(closed, True)
    open_order = PurchaseOrder(customer="Example", po_number="OPEN")
    open_order.add_line_item("P-1", "A", 4, "2026-12-01", shop.build.entity_id)
    PurchaseOrderStore.save(open_order)
    pickers = []

    class Picker:
        def __init__(self, parent, records, **options):
            self.parent, self.records, self.options = parent, records, options
            self.selected_id = pickers_choice.pop(0)
            pickers.append(self)

        def exec(self):
            return QDialog.DialogCode.Accepted

    pickers_choice = [closed, open_order.line_items[0].entity_id]
    monkeypatch.setattr(quality_builder, "RecordPicker", Picker)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token), "Pat Inspector")
        try:
            info = page.job_info
            info.choose_po_inspection()
            wait_for(app, lambda: info.current_job_path == job_key(path) and not info.busy)
            options = pickers[0].options
            assert (options["title"], options["action"]) == ("Choose PO / Inspection", "Open / Prepare")
            label, keep = options["filter_toggle"]
            records = {record["id"]: record for record in pickers[0].records}
            assert label == "Hide closed lines"
            assert records[closed]["status"] == "Closed" and not keep(records[closed])
            assert keep(records[open_order.line_items[0].entity_id])
            assert info.po_number.text() == order.display_number and info.quantity.text() == "8"
            assert page.plan_view.fields["part_number"].text() == "P-1"
            assert [row[5] for row in plan_rows(page)] == ["Length"]

            real = RecordPicker(page, pickers[0].records, **options)
            assert real.model.rowCount() == 1
            real.filter_switch.setChecked(False)
            assert real.model.rowCount() == 2
            real.deleteLater()

            messages.answers.append(QMessageBox.StandardButton.No)
            info.choose_po_inspection()
            wait_for(app, lambda: len(pickers) == 2 and not info.busy)
            assert messages.shown[-1] == (
                "question", "Create Job", NOT_PREPARED.format(source="PO line"),
            )
            assert info.current_job_path == job_key(path)
            pickers_choice.append(open_order.line_items[0].entity_id)
            info.choose_po.click()
            wait_for(app, lambda: not info.busy)
            assert info.current_job_path != job_key(path) and info.po_number.text() == "OPEN", messages.shown
            info.save_details("New Inspector", "2026-12-16", "4")
            wait_for(app, lambda: not info.busy)
            current = shop.root / info.current_job_path
            saved = load_workbook_data(current)
            assert saved.batch.inspector == "New Inspector"
            assert saved.batch.inspection_date == "2026-12-16"
            assert saved.plan.characteristics[0].description == "Length"
            assert inspection_line_id(current) == open_order.line_items[0].entity_id

            info.save_button.click()
            wait_for(app, lambda: not info.busy)
            assert info.status.text().startswith("Job saved ") and current.name in info.status.text()
            saved.batch.inspector = "Another Station"
            save_workbook_data(current, saved)
            info.save_button.click()
            wait_for(app, lambda: not info.busy)
            assert messages.shown[-1] == ("critical", "Save Job", "The job changed. Reload it before saving.")
        finally:
            page.close()


def test_material_tag_preserves_queued_measurements_and_rejects_stale_headers(app, shop, messages, monkeypatch):
    order, _, path = linked_inspection(shop.build)
    pdf = shop.tmp / "heat.pdf"
    pdf.write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(Certificate(
        cert_number="MC-42", supplier="Mill A", material_class="STAINLESS STEEL", material_subclass="316L",
        material="1.25 inch round bar, ASTM A276", heat_number="00123", material_tag="316L ROUND",
    ), pdf)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token), "Pat Inspector")
        try:
            load(page, path, monkeypatch)
            info = page.job_info
            workbook = load_workbook_data(path)
            batch_id = workbook.batch.batch_id
            workbook.parts.append(Part("P1", batch_id, status="PASS"))
            workbook.measurements.append(Measurement("M1", batch_id, "P1", 1, final_measurement=1.005, result="PASS"))
            workbook.documents.append(Document("D1", batch_id, "Drawing", "drawing.pdf"))
            page.inspection._queue_workbook_save(workbook)
            info.tag.setText(labels.scan_payload(record))
            info.use_tag_button.click()
            wait_for(app, lambda: not info.busy)
            saved = load_workbook_data(path)
            assert saved.batch.material_certificate == "MC-42", messages.shown
            assert saved.measurements[0].final_measurement == 1.005
            assert [doc.document_id for doc in saved.documents] == ["D1", record.entity_id]
            assert (shop.root / info.cert_path.text()).samefile(CertificateStore.pdf(record))
            assert not info.material_snapshot.isHidden()
            assert {key: value.text() for key, value in info.material_values.items()} == {
                "supplier": "Mill A", "material_class": "STAINLESS STEEL", "material_subclass": "316L",
                "heat_number": "00123", "material_tag": "316L ROUND",
            }
            assert info.material_spec.toPlainText() == "1.25 inch round bar, ASTM A276"
            assert page.inspection.batch.material_certificate == "MC-42"
            assert inspection_line_id(path) == order.line_items[0].entity_id
            # Saving the material tells Material Recall which job used the certificate.
            [link] = InspectionLinkStore.for_certificate(record.entity_id)
            assert (link.record_id, link.customer, link.quantity) == (order.line_items[0].entity_id, "Example", 8)
            assert (document_store.current_document_root() / link.workbook_path).samefile(path)
            assert info.status.text() == "Job saved."

            def offline(*_args, **_kwargs):
                raise ApiError("The server is offline.")

            monkeypatch.setattr(InspectionLinkStore, "record", offline)
            info.save_details("Pat Inspector", "", "9")
            wait_for(app, lambda: not info.busy)
            assert load_workbook_data(path).batch.expected_quantity == 9
            assert info.status.text().startswith("Job saved, but Material Recall could not record"), messages.shown
            saved.batch.inspector = "Other Inspector"
            save_workbook_data(path, saved)
            info.save_details("Pat Inspector", "", "8")
            wait_for(app, lambda: not info.busy)
            assert "Reload" in messages.shown[-1][2]
            assert load_workbook_data(path).batch.inspector == "Other Inspector"
        finally:
            page.close()

    record.heat_number = "Corrected"
    record.is_finished = True
    CertificateStore.save_metadata(record)
    with LocalApiServer() as server:
        later = QualityBuilderPage(ApiClient(server.base_url, server.token))
        try:
            load(later, path, monkeypatch)
            info = later.job_info
            # The job keeps the material as it was saved, not today's corrected library entry.
            assert info.material_values["heat_number"].text() == "00123"
            assert info.material_values["material_subclass"].text() == "316L"
            opened = []
            monkeypatch.setattr(
                quality_builder, "open_document", lambda _parent, _title, pdf, _label: opened.append(pdf),
            )
            info.open_snapshot_cert.click()
            wait_for(app, lambda: opened and not info.busy)
            assert opened[0].read_bytes() == CertificateStore.pdf(record).read_bytes()
            info.new_job()
            assert not info.material_snapshot.isHidden()
            assert not info.open_snapshot_cert.isEnabled() and not info.open_cert.isEnabled()
            assert not info.material_values["heat_number"].text()
        finally:
            later.close()


def test_material_picker_ranks_matches_and_requires_a_new_selection_after_filtering(app):
    dialog = quality_builder.MaterialPicker(None, {"BRASS": [], "STAINLESS STEEL": ["316L"]}, [
        Certificate(cert_number="42", heat_number="A", material_class="BRASS", notes="Alternate 316L"),
        Certificate(cert_number="42", heat_number="B", supplier="Foundry", material="Round bar",
                    material_class="STAINLESS STEEL", material_subclass="316L", notes="Pickled"),
    ])
    try:
        browser = dialog.browser
        table = browser.table
        table.sortByColumn(5, Qt.SortOrder.AscendingOrder)
        browser.search.setText("316l")
        assert [table.item(i, 5).text() for i in range(table.rowCount())] == ["B", "A"]
        browser.search.setText("round pickled")
        assert table.rowCount() == 1 and table.item(0, 5).text() == "B"
        table.selectRow(0)
        assert dialog.open_button.isEnabled()
        browser.search.setText("foundri")
        assert "suggestions" in browser.match_hint.text() and table.rowCount() == 1
        assert not table.selectedItems() and not dialog.open_button.isEnabled()
        browser.class_filter.setCurrentText("BRASS")
        assert table.rowCount() == 0 and "No certificates" in browser.match_hint.text()
        browser.search.clear()
        assert not browser.subclass_filter.isEnabled() and table.item(0, 5).text() == "A"
    finally:
        dialog.close()


def test_material_library_picker_and_rescan_only_replace_confirmed_snapshot(app, shop, messages, monkeypatch):
    _, _, path = linked_inspection(shop.build)
    pdf = shop.tmp / "packet.pdf"
    pdf.write_bytes(b"%PDF multiple heats")
    first, _ = CertificateStore.register(Certificate(
        cert_number="42", material="Brass", heat_number="A", material_class="BRASS",
    ), pdf)
    second, _ = CertificateStore.register(
        Certificate(cert_number="42", material="Round bar", heat_number="B",
                    material_class="STAINLESS STEEL", material_subclass="316L"),
        pdf, separate_material=True,
    )
    CertificateStore.register(
        Certificate(cert_number="42", material="Plate", heat_number="C", material_class="STAINLESS STEEL"),
        pdf, separate_material=True,
    )
    CertificateStore.register(
        Certificate(cert_number="42", material="Finished", heat_number="D", is_finished=True),
        pdf, separate_material=True,
    )

    def pick(dialog):
        assert dialog.windowTitle() == "Material Library"
        browser = dialog.browser
        table = browser.table
        assert table.rowCount() == 3 and not dialog.open_button.isEnabled()
        browser.class_filter.setCurrentText("STAINLESS STEEL")
        assert table.rowCount() == 2
        browser.subclass_filter.setCurrentText("316L")
        assert table.rowCount() == 1 and table.item(0, 5).text() == "B"
        browser.class_filter.setCurrentText("BRASS")
        assert not browser.subclass_filter.isEnabled() and table.item(0, 5).text() == "A"
        browser.class_filter.setCurrentIndex(0)
        table.sortByColumn(5, Qt.SortOrder.DescendingOrder)
        table.selectRow(1)
        dialog.open_button.click()
        return dialog.result()

    monkeypatch.setattr(quality_builder.MaterialPicker, "exec", pick)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        try:
            load(page, path, monkeypatch)
            info = page.job_info
            info.choose_cert.click()
            wait_for(app, lambda: not info.busy)
            assert info.material_spec.toPlainText() == "Round bar", messages.shown
            messages.answers.append(QMessageBox.StandardButton.No)
            info.tag.setText(labels.scan_payload(first))
            info.use_tag()
            wait_for(app, lambda: not info.busy)
            assert info.material_values["heat_number"].text() == "B"
            assert load_workbook_data(path).documents[0].document_id == second.entity_id
            info.use_tag()
            wait_for(app, lambda: not info.busy)
            assert info.material_spec.toPlainText() == "Brass"
            saved = load_workbook_data(path)
            assert saved.documents[0].document_id == first.entity_id
            saved.documents[0].heat_number = "Another operator's correction"
            save_workbook_data(path, saved)
            info.attach_certificate(second.entity_id)
            wait_for(app, lambda: not info.busy)
            assert "Reload" in messages.shown[-1][2]
            assert load_workbook_data(path).documents[0].heat_number == "Another operator's correction"
            load(page, job_workbook(shop.root), monkeypatch)
            assert info.cert_number.text() == "MC-7" and not info.material_snapshot.isHidden()
            assert not info.material_spec.toPlainText() and not any(v.text() for v in info.material_values.values())
        finally:
            page.close()


def test_job_info_fills_the_material_tag_from_a_phone_scan_and_saves_it_like_a_desktop_scan(
    app, shop, messages, monkeypatch,
):
    order, traveler, path = linked_inspection(shop.build)
    pdf = shop.tmp / "saw.pdf"
    pdf.write_bytes(b"%PDF saw")
    sawed, _ = CertificateStore.register(
        Certificate(cert_number="S-1", supplier="Mill", heat_number="H5", material="304 bar"), pdf,
    )
    other, _ = CertificateStore.register(
        Certificate(cert_number="S-2", heat_number="H6", material="316 bar"), pdf, separate_material=True,
    )
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        try:
            info = page.job_info
            phone = info.phone_tag
            assert phone.isHidden() and not info.tag.text()
            load(page, path, monkeypatch)
            wait_for(app, lambda: phone.record_id is not None and not phone.busy)
            assert phone.isHidden() and not info.tag.text() and not info.cert_number.text()
            narrow = info.minimumSizeHint().width()

            link, _created = JobCertificateStore.attach(
                job_id=traveler.job_id, record_id=order.line_items[0].entity_id, traveler_id=traveler.entity_id,
                certificate_id=sawed.entity_id, expected_version=sawed.updated_at, actor_id="a-1",
                actor_name="Pat Sawyer", actor_role="shop_floor", checks_passed=("traveler_current", "pdf_verified"),
            )
            phone.refresh()
            wait_for(app, lambda: info.tag.text() == labels.scan_payload(sawed))
            assert not phone.isHidden() and info.minimumSizeHint().width() == narrow
            assert "Phone scan S-1: press Use Tag to save it (Pat Sawyer, " in phone.summary.text()
            assert not info.cert_number.text()
            details = phone.summary.toolTip()
            assert "Heat / Lot: H5" in details and "Scanned by: Pat Sawyer (shop floor)" in details
            assert "Checked: Traveler up to date, Certificate PDF verified" in details

            info.use_tag()
            wait_for(app, lambda: not info.busy and phone.summary.text().startswith("Phone scan S-1: on this job"))
            assert load_workbook_data(path).documents[0].document_id == sawed.entity_id
            assert info.cert_number.text() == "S-1" and not info.tag.text()

            info.attach_certificate(other.entity_id)
            wait_for(app, lambda: not info.busy and info.tag.text() == labels.scan_payload(sawed))
            assert phone.summary.text().startswith("Phone scan S-1: press Use Tag to replace this job's")
            assert info.cert_number.text() == "S-2"
            messages.answers.append(QMessageBox.StandardButton.No)
            info.use_tag()
            wait_for(app, lambda: not info.busy)
            assert "Replace the saved material" in messages.shown[-1][2]
            assert load_workbook_data(path).documents[0].document_id == other.entity_id
            assert JobCertificateStore.for_job(traveler.job_id) == link

            # A tag the operator is typing is never replaced by a phone scan.
            info.tag.setText("typing")
            info.offer_phone_tag(labels.scan_payload(sawed))
            assert info.tag.text() == "typing"

            info.new_job()
            assert phone.isHidden() and not info.tag.text()
        finally:
            page.close()


def test_phone_scan_is_unavailable_not_an_error_when_the_server_cannot_answer(app, shop, messages, monkeypatch):
    _, _, path = linked_inspection(shop.build)

    def refuse(self, record_id):
        raise RuntimeError("The server has no phone scan service.")

    monkeypatch.setattr(ApiClient, "job_certificate_for_record", refuse)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        try:
            load(page, path, monkeypatch)
            phone = page.job_info.phone_tag
            wait_for(app, lambda: phone.summary.text() == "Phone scan unavailable")
            assert "no phone scan service" in phone.summary.toolTip() and not page.job_info.tag.text()
            assert not [shown for shown in messages.shown if shown[0] in ("warning", "critical")]
        finally:
            page.close()


def test_hand_counts_use_order_not_sample_and_never_adjust_crystal_ball(app, shop, messages, monkeypatch):
    order, _, path = linked_inspection(shop.build, quantity=36)
    workbook = load_workbook_data(path)
    workbook.batch.expected_quantity = 3
    batch_id = workbook.batch.batch_id
    workbook.parts.append(Part("P1", batch_id, status="PASS"))
    workbook.documents.append(Document("cert", batch_id, "Material Certificate", "cert.pdf", material="316L"))
    save_workbook_data(path, workbook)
    CrystalBallStore.set_stock("Example", "P-1", "A", 17, date.today())

    def enter(dialog):
        assert dialog.cut.text() == ("" if not dialog.finish else "40")
        if dialog.finish:
            dialog.finished.setText("41")
            dialog.accept()
            assert "cannot exceed" in dialog.error.text() and dialog.result is None
            dialog.finished.setText(str(totals.pop(0)))
        else:
            dialog.cut.setText("40")
        dialog.accept()
        return QDialog.result(dialog)

    totals = [38, 35, 36, 0]
    monkeypatch.setattr(CountDialog, "exec", enter)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = QualityBuilderPage(client, "Pat Inspector")
        info, production = page.job_info, page.job_info.production
        try:
            assert not production.cut_button.isEnabled() and not production.finish_button.isEnabled()
            load(page, path, monkeypatch)
            wait_for(app, lambda: not production.busy)
            assert production.stock.text() == "17" and production.order.text() == "36 ordered"
            assert not production.finished_pieces.text() and not production.change.text()
            page.plan_view.fields["customer"].setText("Unfinished plan edit")
            page.inspection.state = "In Progress"
            page.inspection.measurement_entry.setText("1.00")
            workbook.measurements.append(Measurement("M1", batch_id, "P1", 1, final_measurement=1, result="PASS"))
            page.inspection._queue_workbook_save(workbook)
            production.cut_button.click()
            wait_for(app, lambda: not info.busy and not production.busy)
            assert production.parts_cut.text() == "40" and not production.scrap.text()
            assert load_workbook_data(path).batch.counts == (40, None)
            for good, change, tone, scrap in (
                (38, "+2", "positive", "2 (5%)"), (35, "-1", "negative", "5 (12.5%)"),
                (36, "0", "", "4 (10%)"), (0, "-36", "negative", "40 (100%)"),
            ):
                production.finish_button.click()
                wait_for(app, lambda: not info.busy and not production.busy)
                assert production.finished_pieces.text() == str(good), messages.shown
                assert production.change.text() == change and production.change.property("stockChange") == tone
                assert production.scrap.text() == scrap and production.stock.text() == "17"
            saved = load_workbook_data(path)
            assert saved.batch.counts == (40, 0) and saved.batch.expected_quantity == 3
            assert saved.documents == workbook.documents and saved.measurements == workbook.measurements
            assert page.plan_view.fields["customer"].text() == "Unfinished plan edit"
            assert page.inspection.measurement_entry.text() == "1.00"
            assert not any(kind == "question" for kind, _, _ in messages.shown)
            assert page.inspection.batch.counts == (40, 0)
            assert page.inspection.session_draft()["source_signature"] == document_store.file_sha256(path)
            assert inspection_line_id(path) == order.line_items[0].entity_id
            assert client.crystal_ball_stock_counts()[part_key("Example", "P-1", "A")] == (17, date.today().isoformat())
            production.refresh()
            info.new_job()
            wait_for(app, lambda: not production.busy)
            assert not any(label.text() for label in (
                production.stock, production.parts_cut, production.finished_pieces, production.change, production.scrap,
            ))
        finally:
            page.close()


def test_finish_count_with_unknown_or_zero_cut_and_invalid_cut_correction(app):
    info = quality_builder.JobInfoPanel()
    try:
        finish = CountDialog(info, "Order", ProductionCounts(), finish=True)
        finish.finished.setText("0")
        job = InspectionWorkbook(InspectionPlan(), Batch("job"))
        job.batch.parts_cut, job.batch.finished_pieces = finish.value()
        info.production.set_job("inspection.xlsx", job)
        assert info.production.finished_pieces.text() == "0" and not info.production.scrap.text()
        finish.cut.setText("0")
        info.production.update_counts(finish.value())
        assert info.production.parts_cut.text() == info.production.scrap.text() == "0"

        cut = CountDialog(info, "Order", ProductionCounts(8, 7), finish=False)
        cut.cut.setText("6")
        cut.accept()
        assert cut.result is None and "cannot exceed" in cut.error.text()
        cut.cut.setText("9")
        assert cut.value() == (9, 7)
    finally:
        info.close()


def test_job_info_guards_external_counts_refreshes_on_return_and_requires_link_for_delta(
    app, shop, messages, monkeypatch,
):
    path = job_workbook(shop.root)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        page.show()
        try:
            load(page, path, monkeypatch)
            info, production = page.job_info, page.job_info.production
            wait_for(app, lambda: not production.busy)
            assert production.stock.text() == "Not counted"
            saved = load_workbook_data(path)
            saved.batch.parts_cut, saved.batch.finished_pieces = 8, 7
            save_workbook_data(path, saved)
            info.save_details("Pat", "", "3")
            wait_for(app, lambda: not info.busy)
            assert "Reload" in messages.shown[-1][2]
            assert load_workbook_data(path).batch.counts == (8, 7)
            CrystalBallStore.set_stock("Example", "P-1", "A", 0, date.today())
            page.tabs.setCurrentWidget(page.plan_view)
            page.tabs.setCurrentWidget(info)
            wait_for(app, lambda: not production.busy)
            assert production.stock.text() == "0" and production.finished_pieces.text() == "7"
            assert production.scrap.text() == "1 (12.5%)"
            assert not production.change.text() and production.order.text() == "No order link"
            info.save_details("Pat", "", "2")
            wait_for(app, lambda: not info.busy and not production.busy)
            assert load_workbook_data(path).batch.counts == (8, 7)
        finally:
            page.close()


def test_inspection_date_picker_saves_to_the_loaded_job(app, shop, messages, monkeypatch):
    _order, _traveler, path = linked_inspection(shop.build)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token), "Pat Inspector")
        try:
            info = page.job_info
            assert isinstance(info.inspection_date, DateField) and not info.inspection_date.isEnabled()
            load(page, path, monkeypatch)
            assert info.inspection_date.isEnabled()
            info.inspection_date.open_calendar()
            info.inspection_date._popup.calendar.clicked.emit(QDate(2027, 1, 5))
            wait_for(app, lambda: not info.busy)
            assert load_workbook_data(path).batch.inspection_date == "2027-01-05", messages.shown
            assert info.inspection_date.text() == "2027-01-05"

            info.inspection_date.setText("not a date")
            info.inspection_date.editingFinished.emit()
            assert info.inspection_date.text() == "2027-01-05" and not info.busy
            assert "YYYY-MM-DD" in info.status.text()

            saved = load_workbook_data(path)
            saved.batch.inspector = "Other Inspector"
            save_workbook_data(path, saved)
            info.inspection_date.setText("2027-02-01")
            info.inspection_date.editingFinished.emit()
            wait_for(app, lambda: not info.busy)
            assert "Reload" in messages.shown[-1][2]
            assert info.inspection_date.text() == "2027-01-05"
            assert load_workbook_data(path).batch.inspection_date == "2027-01-05"
        finally:
            page.close()


def test_an_overrun_job_saves_details_and_only_a_changed_quantity_is_checked(app, shop, messages, monkeypatch):
    _order, _traveler, path = linked_inspection(shop.build)
    workbook = load_workbook_data(path)
    workbook.batch.expected_quantity = 2
    workbook.parts = [Part(f"P{n}", workbook.batch.batch_id, status="PASS") for n in range(3)]
    save_workbook_data(path, workbook)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token), "Pat Inspector")
        try:
            load(page, path, monkeypatch)
            info = page.job_info
            info.save_details("Pat", "2027-01-05", "2")
            wait_for(app, lambda: not info.busy)
            saved = load_workbook_data(path)
            assert (saved.batch.inspection_date, saved.batch.expected_quantity) == ("2027-01-05", 2), messages.shown

            info.save_details("Pat", "2027-01-05", "1")
            wait_for(app, lambda: not info.busy)
            assert "below the number of recorded parts" in messages.shown[-1][2]
            assert load_workbook_data(path).batch.expected_quantity == 2
        finally:
            page.close()


def test_job_info_shows_job_and_material_side_by_side_and_stacks_when_narrow(app):
    info = quality_builder.JobInfoPanel(None, "Pat Inspector")
    try:
        groups = {box.title(): box for box in info.findChildren(QGroupBox)}
        assert set(groups) == {"Job", "Material", "Material Snapshot", "Stock and Scrap"}
        job, material = groups["Job"], groups["Material"]
        stock = groups["Stock and Scrap"]
        assert all(job.isAncestorOf(field) for field in (
            info.po_number, info.choose_po, info.quantity, info.inspector, info.inspection_date,
        ))
        assert all(material.isAncestorOf(field) for field in (
            info.tag, info.use_tag_button, info.cert_number, info.cert_path, info.open_cert, info.choose_cert,
        ))
        def bounds(widget):
            return widget.rect().translated(widget.mapTo(info, widget.rect().topLeft()))

        def check_snapshot():
            snapshot = bounds(info.material_snapshot)
            assert snapshot.left() == bounds(material).left() and snapshot.width() == material.width()
            assert bounds(stock).left() == bounds(job).left() and stock.width() == job.width()
            assert bounds(stock).top() > bounds(material).bottom()
            assert bounds(info.new_button).top() > max(snapshot.bottom(), bounds(stock).bottom())
            tag = bounds(info.material_values["material_tag"])
            pdf = bounds(info.open_snapshot_cert)
            assert pdf.left() > tag.right() and pdf.top() <= tag.center().y() <= pdf.bottom()
            assert snapshot.contains(pdf) and snapshot.contains(bounds(info.material_spec))

        narrow = info.minimumSizeHint().width()
        info.resize(2 * narrow + 100, 1100)
        info.show()
        app.processEvents()
        assert bounds(job).top() == bounds(material).top() and bounds(job).right() < bounds(material).left()
        assert job.width() == material.width()
        assert bounds(stock).top() == bounds(info.material_snapshot).top()
        assert info.material_snapshot.isVisible() and not info.material_spec.toPlainText()
        check_snapshot()

        info._show_material(Document("D1", "B1", "Material Certificate", "test.pdf", material_tag="316L ROUND"))
        info.resize(narrow, 1100)
        app.processEvents()
        assert bounds(job).left() == bounds(material).left() and bounds(material).top() > bounds(job).bottom()
        assert job.width() == material.width() == narrow
        assert bounds(info.material_snapshot).top() > bounds(stock).bottom()
        check_snapshot()
        assert not info.open_snapshot_cert.isEnabled()
    finally:
        info.close()


def test_scan_creates_linked_inspection_even_if_new_file_timestamp_settles_late(app, shop, messages, monkeypatch):
    from qms_common import inspection_documents

    order, traveler = saved_traveler(shop.build, 6, "123")
    plan = shop.folder / get_inspection_filename("A")
    original = plan.read_bytes()
    path = shop.folder / "P-1 INSPECTION PO 123.xlsx"
    read = inspection_documents.load_workbook_data
    first_links = []

    def read_while_syncing(file, **kwargs):
        workbook = read(file, **kwargs)
        # A sync client can adjust a new file's timestamp without changing its contents.
        if file == path and not first_links:
            first_links.append(inspection_line_id(path))
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        return workbook

    monkeypatch.setattr(inspection_documents, "load_workbook_data", read_while_syncing)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        try:
            page.plan_view.display_plan(load_plan_workbook(plan), None)
            info = page.job_info
            info.scan.setText(scan_payload(traveler.entity_id))
            info.scan.returnPressed.emit()
            wait_for(app, lambda: not info.busy)
            assert [title for kind, title, _ in messages.shown if kind == "question"] == [
                "Create Job", "Change Inspection Plan",
            ]
            assert info.current_job_path == job_key(path), messages.shown
            assert info.quantity.text() == "6" and info.po_number.text() == order.display_number
            assert first_links == [order.line_items[0].entity_id]
            assert set(shop.folder.glob("*.xlsx")) == {path, plan} and plan.read_bytes() == original
            assert not info.scan.text() and "No saved inspection" not in info.scan_status.text()
            assert page.tabs.isEnabled() and info.use_traveler.isEnabled()
        finally:
            page.close()


def test_scan_refuses_inspection_moved_to_another_folder_and_allows_retry(app, shop, messages):
    _order, traveler, path = linked_inspection(shop.build)
    other = shop.folder.parent / "Old revision" / "renamed.xlsx"
    other.parent.mkdir()
    path.rename(other)
    before = other.read_bytes()
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token))
        try:
            info = page.job_info
            info.scan.setText(scan_payload(traveler.entity_id))
            info.use_traveler.click()
            wait_for(app, lambda: not info.busy)
            assert messages.shown[-1][:2] == ("critical", "Create Job")
            assert "different part/revision" in messages.shown[-1][2]
            assert info.current_job_path is None and not path.exists() and other.read_bytes() == before
            assert page.tabs.isEnabled() and info.use_traveler.isEnabled()
            other.rename(path)
            info.use_traveler.click()
            wait_for(app, lambda: not info.busy)
            assert info.current_job_path == job_key(path) and path.read_bytes() == before
        finally:
            page.close()


def test_scan_traveler_opens_inspection_and_needs_new_job_before_another(app, shop, messages):
    order, traveler, path = linked_inspection(shop.build)
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token), "Pat Inspector")
        try:
            info = page.job_info
            info.scan.setText(scan_payload(traveler.entity_id))
            info.scan_traveler()
            wait_for(app, lambda: info.current_job_path == job_key(path) and not info.busy)
            assert info.scan.text() == "" and info.scan_status.text() == OPENED
            assert info.po_number.text() == order.display_number

            info.scan.setText(scan_payload(traveler.entity_id))
            info.scan_traveler()
            assert "Use New Job before scanning another traveler" in info.scan_status.text()
            assert messages.shown[-1][:2] == ("critical", "Scan Traveler")

            info.new_job()
            info.scan.setText(scan_payload(traveler.entity_id))
            messages.answers.append(QMessageBox.StandardButton.No)
            info.scan_traveler()
            wait_for(app, lambda: not info.busy)
            assert messages.shown[-1][1] == "Change Inspection Plan"
            assert info.current_job_path is None

            info.scan_traveler()
            wait_for(app, lambda: info.current_job_path == job_key(path) and not info.busy)
        finally:
            page.close()


def test_inspection_records_pass_remeasure_and_fail_then_results_show_them(
    app, shop, api, messages, no_shared_drive, monkeypatch,
):
    monkeypatch.setattr(quality_inspection, "load_asset_tag_options", lambda: [CALIPER])
    monkeypatch.setattr("master_qt.quality_equipment.load_asset_tag_options", lambda: [CALIPER])
    monkeypatch.setattr(quality_inspection, "asset_evidence", lambda tag, _when, _method, asset_id="": SimpleNamespace(
        current_tag=tag, asset_id=asset_id, name="Caliper", event_id="E-1", certificate_number="C-1",
        certificate_path="",
    ))

    def run(dialog):
        dialog.tree.selectAll()
        dialog._assign_selected(0)
        dialog.save()
        return dialog.saved

    monkeypatch.setattr(EquipmentSetupDialog, "run", run)
    path = job_workbook(
        shop.root,
        Characteristic(1, "Length", nominal=1, plus_tolerance=.01, minus_tolerance=.01, inspection_method="Caliper"),
        Characteristic(2, "Width", nominal=2, plus_tolerance=.01, minus_tolerance=.01, inspection_method="Caliper"),
    )
    page = QualityBuilderPage(api, "Pat Inspector")
    page.resize(1100, 800)
    page.show()
    inspection = page.inspection
    try:
        load(page, path, monkeypatch)
        assert inspection.job_path == job_key(path) and inspection.local_job_path is None
        page.tabs.setCurrentWidget(page.inspection_scroll)
        wait_for(app, lambda: inspection.active)
        assert [item.asset_tag for item in page.plan_view.plan.characteristics] == ["CAL-1", "CAL-1"]

        def measure(value: str) -> None:
            wait_for(app, lambda: not inspection.advance_pending)
            # Offscreen windows lose focus when dialogs close; clicking the field resumes.
            inspection.resume_inspection()
            inspection.measurement_entry.setText(value)
            inspection.evaluate_measurement()

        measure("1.005")
        measure("2.5")
        assert inspection.decision_open
        inspection.decision_dialog.buttons["Remeasure (Ctrl+R)"].click()
        assert not inspection.decision_open and inspection.measurement_entry.text() == ""
        measure("2.004")
        wait_for(app, lambda: inspection.state == "Complete")
        inspection.start_next_part()
        assert inspection.part_id.text() == "B-1-002"
        measure("1.5")
        inspection.decision_dialog.buttons["Fail"].click()
        assert inspection.part_id.text() == "B-1-003"

        page.tabs.setCurrentWidget(page.results)
        results = page.results
        assert results.summary.topLevelItem(0).text(4) == "1.2525"
        assert results.summary.topLevelItem(1).text(4) == "2.004"
        assert results.part_label.text() == "Part Number: B-1-001 (1 of 2)"
        assert [results.detail.topLevelItem(row).text(7) for row in range(2)] == ["PASS", "PASS"]
        assert results.detail.topLevelItem(0).text(8) == "CAL-1"
        results.show_next_part()
        assert [results.detail.topLevelItem(row).text(7) for row in range(2)] == ["FAIL", "SKIP"]
        assert page.confirm_close()
        saved = load_workbook_data(path)
        assert {part.part_id: part.status for part in saved.parts} == {"B-1-001": "PASS", "B-1-002": "FAIL"}
    finally:
        page.close()


def test_plan_drawing_outlines_the_selected_balloon(app, shop, api, messages, monkeypatch):
    import fitz

    document = fitz.open()
    document.new_page(width=400, height=300)
    document.save(shop.root / "drawing.pdf")
    document.close()
    settings = QSettings(str(shop.tmp / "drawing.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(
        quality_plan, "DrawingWindow", lambda parent, title: DrawingWindow(parent, title, settings),
    )
    path = job_workbook(
        shop.root,
        Characteristic(1, "Length", nominal=1, pdf_page=1, pdf_x=100, pdf_y=50, pdf_width=20, pdf_height=10),
        inspection_pdf="drawing.pdf",
    )
    page = QualityBuilderPage(api)
    try:
        load(page, path, monkeypatch)
        plan = page.plan_view
        wait_for(app, lambda: not plan.copies.busy)
        assert plan.pdf_path() != shop.root / "drawing.pdf" and plan.show_drawing_action.isEnabled()
        assert plan.pdf_path().read_bytes() == (shop.root / "drawing.pdf").read_bytes()
        plan.show_drawing()
        window = plan.drawing_window
        assert window.windowTitle() == "Inspection Plan Drawing - P-1 rev A"
        plan.view.setCurrentItem(plan.view.topLevelItem(0))
        assert window.view.box == (100, 50, 120, 60)
        assert window.status.text() == "Balloon 1: Length"
        window.close()
        app.processEvents()
        assert plan.drawing_window is None
    finally:
        page.close()


def test_quality_builder_opens_in_shell_fits_and_guards_close(app, shop, tmp_path, monkeypatch):
    stopped = []
    monkeypatch.setattr(shell, "stop_measurement_modules", lambda: stopped.append(True))
    with LocalApiServer() as server:
        session = WorkspaceSession(ApiClient(server.base_url, server.token), FULL_ACCESS, "Test API")
        window = MasterQtShell(
            session=session, settings=QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat),
        )
        window.resize(1000, 600)
        window.show()
        try:
            assert window.open_module("inspection_front_end")
            page = window.stack.currentWidget()
            assert isinstance(page, QualityBuilderPage)
            for index in range(page.tabs.count()):
                page.tabs.setCurrentIndex(index)
                app.processEvents()
                assert page.horizontalScrollBar().maximum() == 0, page.tabs.tabText(index)
                assert page.widget().height() >= page.widget().minimumSizeHint().height()
            assert [page.tabs.tabText(index) for index in range(page.tabs.count())] == [
                "Job Info", "Inspection Plan", "In Process", "Inspection", "Results",
            ]
            menu = window.module_menus["inspection_front_end"]
            assert menu.title() == "Settings"
            assert [(action.text(), action.isEnabled()) for action in menu.actions()] == [
                ("Stock Inspection Images...", True), ("Measurement Devices...", True),
            ]
            monkeypatch.setattr(page, "confirm_close", lambda: False)
            window.close()
            assert window.isVisible() and not stopped
            monkeypatch.setattr(page, "confirm_close", lambda: True)
        finally:
            window.close()
    assert stopped == [True]

def test_job_without_a_plan_opens_for_production_and_takes_the_plan_when_qc_saves_it(app, shop, messages, no_shared_drive):
    plan_file = shop.folder / get_inspection_filename("A")
    plan = load_plan_workbook(plan_file)
    plan_file.unlink()
    _order, _traveler, path = linked_inspection(shop.build)
    assert not load_workbook_data(path).plan.characteristics
    with LocalApiServer() as server:
        page = QualityBuilderPage(ApiClient(server.base_url, server.token), "Pat Inspector")
        try:
            info = page.job_info
            info._open(quality_builder.job_store.open_job(page.client, job_key(path)))
            assert messages.shown[-1] == ("information", "Job Loaded", f"Loaded:\n{path.name}\n\n{WAITING_FOR_PLAN}")
            assert info.status.text() == WAITING_FOR_PLAN
            assert info.save_button.isEnabled() and info.use_tag_button.isEnabled()

            editor = page.plan_view
            editor._add_characteristics(plan.characteristics)
            editor.save_plan()
            wait_for(app, lambda: not editor.busy and not info.production.busy and messages.shown[-1][1] == "Saved")
            assert f"Added to 1 job(s) that were waiting for it:\n{path.name}" in messages.shown[-1][2]
            assert [item.balloon for item in load_workbook_data(path).plan.characteristics] == [1]
            assert [item.balloon for item in page.inspection.plan.characteristics] == [1]
            assert info.status.text() == "The saved inspection plan was added to this job. Parts can now be measured."
            assert editor.session_draft()["plan_version"] == document_store.file_sha256(plan_file)
        finally:
            page.close()
