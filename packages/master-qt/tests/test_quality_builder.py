import os
import time
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QFormLayout, QMessageBox, QPushButton

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from inspection_front_end.modules.excel_storage import (
    TWO_GAUGE_MEASUREMENT_TYPE, Batch, Characteristic, Document, InspectionPlan, InspectionWorkbook,
    Measurement, Part, create_plan_workbook, create_workbook, load_plan_workbook, load_workbook_data,
    save_workbook_data,
)
from inspection_front_end.modules.general_inspection import get_inspection_filename
from inspection_front_end.traveler_jobs import sync_traveler_inspection
from job_traveler import po_review
from job_traveler.scanning import scan_payload
from master_front_end import module_registry
from master_front_end.access import FULL_ACCESS
from master_qt import quality_builder, quality_inspection, quality_plan, shell
from master_qt.connection import WorkspaceSession
from master_qt.quality_builder import NO_WORKSPACE, NOT_PREPARED, OPENED, QualityBuilderPage
from master_qt.quality_drawing import DrawingWindow, PdfDocument
from master_qt.quality_equipment import EquipmentSetupDialog
from master_qt.quality_results import NO_JOB
from master_qt.shell import MasterQtShell
from master_qt.widgets import RecordPicker
from material_certificates import labels
from material_certificates.persistence import Certificate, CertificateStore
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store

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
    yield SimpleNamespace(build=build, folder=folder, started=started, tmp=tmp_path)
    module_registry.set_api_client(None)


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
        if time.monotonic() > deadline:
            pytest.fail("Quality Builder did not finish")
        time.sleep(0.01)
    app.processEvents()


def linked_inspection(build, quantity=8, number="78051"):
    order = PurchaseOrder(customer="Example", po_number=number)
    order.add_line_item("P-1", "A", quantity, "2026-11-01", build.entity_id)
    PurchaseOrderStore.save(order)
    line = order.line_items[0].entity_id
    _job, traveler = po_review.save_reviewed(
        order.entity_id, line, reviewed_version=po_review.source_version(order.entity_id, line),
    )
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


def load(page, path: Path, monkeypatch) -> None:
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(path), ""))
    page.job_info.load_job()


def plan_rows(page) -> list[list[str]]:
    view = page.plan_view.view
    return [
        [view.topLevelItem(row).text(column) for column in range(view.columnCount())]
        for row in range(view.topLevelItemCount())
    ]


def test_load_job_fills_job_info_plan_inspection_and_results(app, shop, messages, monkeypatch):
    (shop.tmp / "jobs").mkdir()
    (shop.tmp / "jobs" / "b2.png").write_bytes(b"not checked here")
    path = job_workbook(
        shop.tmp / "jobs",
        Characteristic(2, "Height", TWO_GAUGE_MEASUREMENT_TYPE, nominal=5, plus_tolerance=.02, minus_tolerance=.02,
                       inspection_method="Height Gauge", indicator_method="Indicator", indicator_reversed=True,
                       image="b2.png"),
        Characteristic(1, "Length", nominal=1.25, plus_tolerance=.01, minus_tolerance=.01),
    )
    page = QualityBuilderPage(None, "Pat Inspector")
    try:
        assert shop.started == ["0.3.0"]
        assert page.notice.text() == NO_WORKSPACE
        assert not page.job_info.choose_po.isEnabled() and not page.job_info.use_traveler.isEnabled()
        load(page, path, monkeypatch)
        info = page.job_info
        assert messages.shown[-1][:2] == ("information", "Job Loaded")
        assert [field.text() for field in (
            info.po_number, info.quantity, info.inspector, info.inspection_date, info.cert_number, info.cert_path,
        )] == ["PO-9", "3", "Pat Inspector", "2026-05-01", "MC-7", os.path.normpath(path.parent / "certs/cert.pdf")]
        assert info.open_cert.isEnabled()
        assert page.plan_view.fields["part_number"].text() == "P-1"
        assert plan_rows(page) == [
            ["1", "1.25", "0.01", "0.01", "direct", "Length", "", "", "", "", "None"],
            ["2", "5", "0.02", "0.02", TWO_GAUGE_MEASUREMENT_TYPE, "Height", "", "Height Gauge", "Indicator", "Yes",
             "b2.png"],
        ]
        assert not page.plan_view.view.isColumnHidden(8)
        assert not page.plan_view.show_drawing_action.isEnabled()
        assert page.inspection.job_path == path and page.inspection.batch.inspector == "Pat Inspector"
        assert page.results.source.text() == str(path)
        assert page.results.summary.topLevelItemCount() == 2

        messages.answers.append(QMessageBox.StandardButton.No)
        info.new_job()
        assert info.current_job_path == path
        info.new_job()
        assert messages.shown[-1][1:] == ("New Job", "Clear the current job information and start a new job?")
        assert info.current_job_path is None and info.po_number.text() == ""
        assert info.inspector.text() == "Pat Inspector"
        assert page.inspection.job_path is None and page.results.source.text() == NO_JOB
        assert page.plan_view.plan is not None  # New Job keeps the plan on view, as in Tk.
    finally:
        page.close()


def test_in_process_uses_temporary_copies_and_never_writes_job_workbook(app, shop, monkeypatch):
    source = job_workbook(
        shop.tmp,
        Characteristic(1, "Length", nominal=1, plus_tolerance=.01, minus_tolerance=.01, asset_tag="CAL-1"),
    )
    workbook = load_workbook_data(source)
    page = QualityBuilderPage(None)
    try:
        page.in_process.set_job(workbook.plan, workbook.batch, source)
        inspection = page.in_process.inspection
        assert inspection.plan is not workbook.plan
        assert inspection.plan.characteristics[0] is not workbook.plan.characteristics[0]

        monkeypatch.setattr(
            quality_inspection, "load_workbook_data",
            lambda *_args, **_kwargs: pytest.fail("temporary checks must not reload the job workbook"),
        )
        monkeypatch.setattr(
            quality_inspection, "save_workbook_data",
            lambda *_args, **_kwargs: pytest.fail("temporary checks must not save the job workbook"),
        )
        monkeypatch.setattr(
            quality_inspection, "save_workbook_in_background",
            lambda *_args, **_kwargs: pytest.fail("temporary checks must not queue a workbook save"),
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
        assert [(item.balloon, item.description, item.nominal) for item in plan.characteristics] == [
            (2, "Height", 2.5),
        ]
    finally:
        page.close()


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


def test_inspection_plan_select_part_loads_existing_plan(app, shop, monkeypatch):
    def select_build(self):
        self.selected_id = shop.build.entity_id
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(quality_builder.RecordPicker, "exec", select_build)
    page = QualityBuilderPage(None)
    try:
        page.plan_view.select_part()
        assert not page.plan_view.isEnabled()
        wait_for(app, lambda: page.plan_view.view.topLevelItemCount() == 1)
        assert page.plan_view.fields["part_number"].text() == "P-1"
        assert page.plan_view.fields["revision"].text() == "A"
        assert page.plan_view.current_plan_file == shop.folder / get_inspection_filename("A")
        assert page.plan_view.view.topLevelItemCount() == 1
        wait_for(app, lambda: page.plan_view.isEnabled())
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
            "Plan": ["New Plan", "Load Plan", "Save Plan"],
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


def test_stock_image_manager_uploads_without_deleting_source(app, shop, tmp_path, monkeypatch):
    source = tmp_path / "stock.png"
    with fitz.open() as document:
        page = document.new_page(width=200, height=100)
        page.draw_rect((20, 20, 180, 80), color=(0, 0, 1))
        page.get_pixmap().save(source)
    folder = tmp_path / "shared-images"
    folder.mkdir()
    monkeypatch.setattr(quality_plan.QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(source), ""))
    monkeypatch.setattr(
        quality_plan.QFileDialog, "getExistingDirectory", lambda *_args, **_kwargs: str(folder),
    )
    page = QualityBuilderPage(None)
    try:
        manager = quality_plan.StockImageManager(page, folder)
        manager.upload_button.click()
        copied = folder / source.name
        assert copied.is_file() and source.is_file()
        assert manager.files.count() == 1
        assert manager._selected_path() == copied
        manager.close()
    finally:
        page.close()


def test_stock_image_manager_clears_the_preview_without_errors(app, tmp_path, monkeypatch):
    folder = tmp_path / "shared-images"
    folder.mkdir()
    with fitz.open() as document:
        document.new_page(width=200, height=100).draw_rect((20, 20, 180, 80), color=(0, 0, 1))
        document[0].get_pixmap().save(folder / "stock.png")
    errors = []
    monkeypatch.setattr("sys.excepthook", lambda *args: errors.append(args))
    manager = quality_plan.StockImageManager(None, folder)
    manager.files.setCurrentRow(0)
    assert not manager.preview.pixmap().isNull()
    manager.refresh()
    assert manager.preview.pixmap().isNull()
    assert manager.preview.text() == "Select a stock image to preview."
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
            wait_for(app, lambda: info.current_job_path == path and not info.busy)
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
            assert info.current_job_path == path
            pickers_choice.append(open_order.line_items[0].entity_id)
            info.create_button.click()
            wait_for(app, lambda: not info.busy)
            assert info.current_job_path != path and info.po_number.text() == "OPEN", messages.shown
            info.save_details("New Inspector", "2026-12-16", "4")
            wait_for(app, lambda: not info.busy)
            saved = load_workbook_data(info.current_job_path)
            assert saved.batch.inspector == "New Inspector"
            assert saved.batch.inspection_date == "2026-12-16"
            assert saved.plan.characteristics[0].description == "Length"
            assert quality_builder.inspection_line_id(info.current_job_path) == open_order.line_items[0].entity_id
        finally:
            page.close()


def test_material_tag_preserves_queued_measurements_and_rejects_stale_headers(app, shop, messages, monkeypatch):
    order, _, path = linked_inspection(shop.build)
    pdf = shop.tmp / "heat.pdf"
    pdf.write_bytes(b"%PDF certificate")
    record, _ = CertificateStore.register(Certificate(cert_number="MC-42", heat_number="123"), pdf)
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
            assert Path(info.cert_path.text()).samefile(CertificateStore.pdf(record))
            assert page.inspection.batch.material_certificate == "MC-42"
            assert quality_builder.inspection_line_id(path) == order.line_items[0].entity_id
            saved.batch.inspector = "Other Inspector"
            save_workbook_data(path, saved)
            info.save_details("Pat Inspector", "", "8")
            wait_for(app, lambda: not info.busy)
            assert "Reload" in messages.shown[-1][2]
            assert load_workbook_data(path).batch.inspector == "Other Inspector"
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
            wait_for(app, lambda: info.current_job_path == path and not info.busy)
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
            wait_for(app, lambda: info.current_job_path == path and not info.busy)
        finally:
            page.close()


def test_inspection_records_pass_remeasure_and_fail_then_results_show_them(app, shop, messages, monkeypatch):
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
        shop.tmp,
        Characteristic(1, "Length", nominal=1, plus_tolerance=.01, minus_tolerance=.01, inspection_method="Caliper"),
        Characteristic(2, "Width", nominal=2, plus_tolerance=.01, minus_tolerance=.01, inspection_method="Caliper"),
    )
    page = QualityBuilderPage(None, "Pat Inspector")
    page.resize(1100, 800)
    page.show()
    inspection = page.inspection
    try:
        load(page, path, monkeypatch)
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


def test_plan_drawing_outlines_the_selected_balloon(app, shop, messages, monkeypatch):
    import fitz

    document = fitz.open()
    document.new_page(width=400, height=300)
    document.save(shop.tmp / "drawing.pdf")
    document.close()
    settings = QSettings(str(shop.tmp / "drawing.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(
        quality_plan, "DrawingWindow", lambda parent, title: DrawingWindow(parent, title, settings),
    )
    path = job_workbook(
        shop.tmp,
        Characteristic(1, "Length", nominal=1, pdf_page=1, pdf_x=100, pdf_y=50, pdf_width=20, pdf_height=10),
        inspection_pdf="drawing.pdf",
    )
    page = QualityBuilderPage(None)
    try:
        load(page, path, monkeypatch)
        plan = page.plan_view
        assert plan.pdf_path() == shop.tmp / "drawing.pdf" and plan.show_drawing_action.isEnabled()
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
