import json
import os
import time
import tkinter as tk
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QMimeData, Qt, QUrl
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QGroupBox, QInputDialog, QMenu, QMessageBox, QPushButton, QTextBrowser,
    QTreeWidget, QWidget,
)

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient, RemoteCrystalBallStore, RemoteJobReviewStore
from erp_api.local import LocalApiServer
from job_traveler import po_review
from job_traveler.persistence import JobStore
from erp_api.access import FULL_ACCESS
from master_qt import batch_travelers, generated_files, job_builder
from master_qt.connection import WorkspaceSession
from master_qt.drafts import DraftsDialog
from master_qt.job_builder import JobBuilderPage
from master_qt.part_search import PartPicker
from master_qt.shell import MasterQtShell
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.folders import ensure_purchase_order_folder_by_id
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.part_stock import part_key as stock_key
from qms_common.record_folders import JOB
from qms_common.session_core import DraftStore


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def reset_module_registry_api_client():
    from master_front_end import module_registry

    module_registry.set_api_client(None)
    yield
    module_registry.set_api_client(None)


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    build = PartBuild(
        customer="Example", part_number="P-1", revision="A",
        operation_lines=[OperationLine(op_type="Mill", description="Mill the profile", total_minutes=5)],
    )
    PartBuildStore.save(build)
    po = PurchaseOrder(po_number="PO-1", customer=build.customer)
    po.add_line_item(build.part_number, build.revision, 5, "2026-11-20", build.entity_id)
    po.add_line_item(build.part_number, build.revision, 9, "2026-11-21", build.entity_id)
    PurchaseOrderStore.save(po)
    first = po.line_items[0].entity_id
    po_review.save_reviewed(
        po.entity_id, first, reviewed_version=po_review.source_version(po.entity_id, first),
    )
    return po


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Job Builder request did not finish")
        time.sleep(0.01)
    app.processEvents()


def row(table, index):
    return [table.item(index, column).text() for column in range(table.columnCount())]


def add_assembly_components(shop):
    line = shop.line_items[0]
    assembly = PartBuildStore.load(line.part_build_id)
    part = PartBuild(customer=shop.customer, part_number="CAP-2", revision="B", operation_lines=[
        OperationLine(op_type="Turn", description="Turn the cap", total_minutes=2),
    ])
    PartBuildStore.save(part)
    step = OperationLine(op_type="Sub Component", description="Install caps")
    assembly.operation_lines.append(step)
    assembly.expense_lines.extend([
        ExpenseLine(name="Cap", component_build_id=part.entity_id, component_quantity=2,
                    linked_operation_id=step.entity_id),
        ExpenseLine(name="Fasteners", package_quantity=20, assembly_quantity=3, cost_per_package=5),
    ])
    PartBuildStore.save(assembly)
    existing = po_review.review_line(shop.entity_id, line.entity_id)
    po_review.save_reviewed(
        shop.entity_id, line.entity_id, existing.traveler.entity_id, reviewed_version=po_review.source_version(
            shop.entity_id, line.entity_id,
        ),
    )
    return line


def tree_items(tree):
    items = []

    def visit(parent):
        for index in range(parent.childCount()):
            item = parent.child(index)
            items.append(item)
            visit(item)

    visit(tree.invisibleRootItem())
    return items


@pytest.fixture
def documents(shop, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "open_file", lambda _path: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.No)
    return document_store.setup_document_root(tmp_path / "ERP")


def test_job_builder_reviews_newest_order_through_api(app, shop):
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test API"))
        window.show()
        try:
            assert window.open_module("job_traveler")
            page = window.stack.currentWidget()
            assert isinstance(page, JobBuilderPage)
            wait_for(app, lambda: not page.busy and page.line_review is not None)
            assert {group.title() for group in page.findChildren(QGroupBox)} >= {
                "PO Lines - select a line to review", "Operation Review",
            }
            assert page.job_info.summary.text() == "PO PO-1  |  Example  |  P-1 Rev A  |  Qty 5  |  Due 2026-11-20"
            assert not page.job_info.expanded and not page.fields["po_number"].isVisible()
            page.job_info.toggle.click()
            assert page.job_info.expanded
            wait_for(app, lambda: page.job_info.drawer.animation.state() == page.job_info.drawer.animation.State.Stopped)
            assert page.fields["po_number"].isVisible()
            assert page.order.entity_id == shop.entity_id
            assert row(page.po_lines, 0) == ["P-1", "A", "5", "2026-11-20", "No count", "Saved traveler"]
            assert row(page.po_lines, 1)[-1] == "Not created"
            assert page.fields["po_number"].text() == "PO-1"
            assert page.fields["customer"].text() == "Example"
            assert page.fields["quantity"].text() == "5"
            assert page.actions["Create Traveler"].text() == "Update Traveler"
            assert page.review_status.text() == "Saved traveler matches the PO."
            assert page.file_label.text().startswith("Saved traveler [")
            assert row(page.steps, 0) == ["1", "Mill", "Mill the profile", "Yes"]
            assert page.actions["Create Traveler"].isEnabled()
            assert page.actions["Generate PDF"].isEnabled() and page.actions["Traveler Packet..."].isEnabled()
            assert page.component_group.isHidden()

            page.po_lines.selectRow(1)
            wait_for(app, lambda: not page.busy and page.line_review is not None)
            assert page.fields["quantity"].text() == "9"
            assert page.actions["Create Traveler"].text() == "Create Traveler"
            assert not page.actions["Generate PDF"].isEnabled() and not page.actions["Traveler Packet..."].isEnabled()
            assert page.file_label.text() == "Preview only - traveler not created"
            assert page.part_build_label.text() == "Preview from the linked part build; browsing does not save it."
            assert page.steps.rowCount() == 1
            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy)
            assert page.line_review.job.purchase_order_line_item_id == shop.line_items[1].entity_id
            assert row(page.po_lines, 1)[-1] == "Saved traveler"
            assert page.ribbon_menu().actions()[-1].text() == "(No additional settings yet)"
        finally:
            window.close()


def test_part_menu_opens_clicked_revision_and_component_without_losing_job_edits(app, shop):
    first = add_assembly_components(shop)
    revised = PartBuild(customer=shop.customer, part_number=first.part_number, revision="B")
    PartBuildStore.save(revised)
    second = shop.line_items[1]
    second.revision, second.part_build_id = revised.revision, revised.entity_id
    PurchaseOrderStore.save(shop)

    def right_click(view, item):
        viewport = view.viewport()
        pos = view.visualItemRect(item).intersected(viewport.rect()).center()
        QTest.mouseClick(viewport, Qt.MouseButton.RightButton, pos=pos)
        app.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, viewport.mapToGlobal(pos)))
        return app.activePopupWidget()

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test API"))
        window.show()
        window.open_module("job_traveler")
        page = window.stack.currentWidget()
        try:
            wait_for(app, lambda: not page.busy and not page.documents.busy and page.line_review is not None)
            page.component_group.set_expanded(True, animate=False)
            purchased = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            assert right_click(page.components, purchased) is None
            page.edit_component(purchased, 5)
            made = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            for view, item, build_id in (
                (page.po_lines, page.po_lines.item(1, 1), revised.entity_id),
                (page.components, made, page.job_tree.children[0].job.part_build_id),
            ):
                menu = right_click(view, item)
                assert isinstance(menu, QMenu)
                action = next(a for a in menu.actions() if a.text() == "Open in Part Builder...")
                QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
                assert window.active_module_id == "part_builder"
                parts = window.stack.currentWidget()
                wait_for(app, lambda: not parts.busy and not parts.drawing_panel.busy)
                assert parts.build.entity_id == build_id and not parts.is_new
                window.go_back()
                assert window.stack.currentWidget() is page
                assert page._selected_line_id() == first.entity_id and page.has_unsaved_changes()
        finally:
            page._clear_component_edits()
            window.close()


def test_job_documents_accept_dropped_files(app, shop, documents, tmp_path):
    line = shop.line_items[0]
    source = tmp_path / "traveler-attachment.pdf"
    source.write_bytes(b"job document")
    with LocalApiServer() as server:
        page = JobBuilderPage(
            ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id),
        )
        try:
            wait_for(app, lambda: not page.busy)
            page.show()
            app.processEvents()
            assert page.widget().acceptDrops()
            assert not page.find_po.acceptDrops()
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(source))])

            class FileDropEvent(QEvent):
                def __init__(self, event_type):
                    super().__init__(event_type)

                def mimeData(self):
                    return mime

                def acceptProposedAction(self):
                    self.accept()

            drag = FileDropEvent(QEvent.Type.DragEnter)
            QApplication.sendEvent(page.widget(), drag)
            assert drag.isAccepted()
            drop = FileDropEvent(QEvent.Type.Drop)
            QApplication.sendEvent(page.widget(), drop)
            assert drop.isAccepted()
            wait_for(app, lambda: not page.documents.busy)
            assert [entry.name for entry in page.documents.entries] == [source.name]
            stored = documents.joinpath(*page.documents.entries[0].path.split("/"))
            assert stored.read_bytes() == source.read_bytes()
        finally:
            page.close()


def test_update_stock_accepts_blank_to_clear_count(app, shop, monkeypatch):
    line = shop.line_items[0]
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        stock = RemoteCrystalBallStore(client)
        stock.set_stock(shop.customer, line.part_number, line.revision, 4)
        page = JobBuilderPage(
            client, stock_allowed=True, initial_line=(shop.entity_id, line.entity_id),
        )
        try:
            wait_for(app, lambda: not page.busy)
            monkeypatch.setattr(QInputDialog, "getText", lambda *_args: ("", True))
            page.update_stock()
            wait_for(app, lambda: not page.busy)
            assert stock_key(shop.customer, line.part_number, line.revision) not in stock.stock_counts()
        finally:
            page.close()


def test_assembly_and_selected_component_print_their_own_saved_travelers(app, shop, documents, tmp_path):
    import fitz

    line = shop.line_items[1]
    assembly = PartBuildStore.load(line.part_build_id)
    part = PartBuild(customer=shop.customer, part_number="CAP-2", revision="B", operation_lines=[
        OperationLine(op_type="Turn", description="Turn the cap", total_minutes=2),
    ])
    PartBuildStore.save(part)
    step = OperationLine(op_type="Sub Component", description="Install caps")
    assembly.operation_lines.append(step)
    assembly.expense_lines.extend([
        ExpenseLine(name="Cap", component_build_id=part.entity_id, component_quantity=2,
                    linked_operation_id=step.entity_id),
        ExpenseLine(name="Fasteners", package_quantity=20, assembly_quantity=3, cost_per_package=5),
    ])
    PartBuildStore.save(assembly)
    job, traveler = po_review.save_reviewed(
        shop.entity_id, line.entity_id, reviewed_version=po_review.source_version(shop.entity_id, line.entity_id),
    )
    child = po_review.review_line(shop.entity_id, line.entity_id).tree.children[0]
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, child.job.entity_id))
        page.resize(726, 600)
        page.show()
        try:
            wait_for(app, lambda: not page.busy)
            assert page.line_id == line.entity_id, page.review_status.text()
            assert page.horizontalScrollBar().maximum() == 0
            component = page.actions["Component PDF..."]
            assert component.isEnabled() and page.components.currentItem().text(1) == "CAP-2"
            page.components.setCurrentItem(page.components.topLevelItem(1))
            assert not component.isEnabled()
            page.components.setCurrentItem(page.components.topLevelItem(0))
            for button, saved_job, saved_traveler, expected in (
                (page.actions["Generate PDF"], job, traveler, ["Mill the profile", "CAP-2", "Fasteners", "Needed"]),
                (component, child.job, child.traveler, ["Turn the cap", "Assembly:", "P-1 Rev A"]),
            ):
                button.click()
                wait_for(app, lambda: not page.busy)
                paths = list(documents.rglob(f"*{saved_job.entity_id}.pdf"))
                assert len(paths) == 1, page.review_status.text()
                copy = tmp_path / "Downloads" / "Open ERP - Travelers" / paths[0].name
                assert paths[0].read_bytes() == copy.read_bytes()
                with fitz.open(copy) as pdf:
                    text = pdf[0].get_text()
                    for value in [*expected, saved_traveler.entity_id[:8], shop.display_number]:
                        assert value in text
        finally:
            page.close()


def test_component_edits_are_staged_until_traveler_update(app, shop, monkeypatch):
    line = add_assembly_components(shop)
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            component, purchased = (
                next(item for item in tree_items(page.components) if item.text(0) == "Manufactured"),
                next(item for item in tree_items(page.components) if item.text(0) == "Purchased"),
            )
            component_path = tuple(component.data(0, Qt.ItemDataRole.UserRole)[1])
            old_due_date = component.data(0, job_builder.COMPONENT_BASE_ROLE)
            page.edit_component(component, 4)
            purchased = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            page.edit_component(purchased, 5)

            assert page.has_unsaved_changes()
            assert component_path in page._due_date_overrides
            assert "Unsaved component changes" in page.review_status.text()
            assert not page.actions["Generate PDF"].isEnabled()
            assert not page.actions["Traveler Packet..."].isEnabled()
            saved_tree = po_review.review_line(shop.entity_id, line.entity_id).tree
            assert saved_tree.children[0].job.due_date == old_due_date
            assert not saved_tree.purchased_requirements[0].received

            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy and not page.has_unsaved_changes())
            saved_tree = po_review.review_line(shop.entity_id, line.entity_id).tree
            assert saved_tree.children[0].job.due_date == "2026-12-24"
            assert saved_tree.purchased_requirements[0].received
            assert page.actions["Generate PDF"].isEnabled()
        finally:
            page.close()


def test_changing_po_line_keeps_staged_edits_when_discard_is_declined(app, shop, monkeypatch):
    line = add_assembly_components(shop)
    answers = [QMessageBox.StandardButton.No]
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: answers[-1])
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            component = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            page.edit_component(component, 4)
            page.po_lines.selectRow(1)
            app.processEvents()
            assert page.line_id == line.entity_id
            assert page._selected_line_id() == line.entity_id
            assert page.has_unsaved_changes()

            answers.append(QMessageBox.StandardButton.Yes)
            page.po_lines.selectRow(1)
            wait_for(app, lambda: not page.busy and page.line_id == shop.line_items[1].entity_id)
            assert not page.has_unsaved_changes()
        finally:
            page.close()


def test_job_builder_draft_resumes_staged_component_edits(app, shop, tmp_path, monkeypatch):
    line = add_assembly_components(shop)

    class LocalDraftStore(DraftStore):
        def __init__(self):
            super().__init__(tmp_path / "drafts.sqlite3")

    monkeypatch.setattr(job_builder, "DraftStore", LocalDraftStore)
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            component = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            purchased = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            page.edit_component(component, 4)
            purchased = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            page.edit_component(purchased, 5)
            saved_path = page.save_session_draft()
            assert saved_path is not None
            record, = LocalDraftStore().list()
            assert Path(record.path) == saved_path

            monkeypatch.setattr(
                QInputDialog, "getItem", lambda *_args: (f"1. {record.label}", True),
            )
            page.resume_draft()
            wait_for(app, lambda: not page.busy and page.has_unsaved_changes())
            restored_component, restored_purchase = (
                next(item for item in tree_items(page.components) if item.text(0) == "Manufactured"),
                next(item for item in tree_items(page.components) if item.text(0) == "Purchased"),
            )
            assert restored_component.text(4) == "2026-12-24"
            assert restored_purchase.text(5) == "Received"
            assert not page.actions["Generate PDF"].isEnabled()
            assert LocalDraftStore().list() == []
        finally:
            page._clear_component_edits()
            page.close()


def test_stale_component_draft_is_retained_and_not_applied(app, shop, tmp_path, monkeypatch):
    line = add_assembly_components(shop)

    class LocalDraftStore(DraftStore):
        def __init__(self):
            super().__init__(tmp_path / "drafts.sqlite3")

    monkeypatch.setattr(job_builder, "DraftStore", LocalDraftStore)
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            component = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            page.edit_component(component, 4)
            page.save_session_draft()
            build = PartBuildStore.load(line.part_build_id)
            build.operation_lines[0].description = "Changed after draft"
            PartBuildStore.save(build)
            record, = LocalDraftStore().list()
            monkeypatch.setattr(
                QInputDialog, "getItem", lambda *_args: (f"1. {record.label}", True),
            )

            page.resume_draft()
            wait_for(app, lambda: not page.busy and page._pending_draft_restore is None)

            assert warnings and "Records changed since this component draft" in warnings[0]
            assert not page.has_unsaved_changes()
            assert LocalDraftStore().list()
        finally:
            page.close()


@pytest.mark.parametrize("outcome", ["success", "stale", "load_failure"])
def test_draft_dialog_waits_for_job_restore_and_preserves_cancelled_or_stale_draft(
    app, shop, tmp_path, monkeypatch, outcome,
):
    line = add_assembly_components(shop)
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")
    answer = [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: answer[0])
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    with LocalApiServer() as server:
        window = MasterQtShell(session=WorkspaceSession(ApiClient(server.base_url, server.token), FULL_ACCESS, "Test"))
        try:
            window.open_module("job_traveler")
            page = window.pages["job_traveler"]
            wait_for(app, lambda: not page.busy)
            page.load_order(shop.entity_id, line.entity_id)
            wait_for(app, lambda: not page.busy)
            component = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            page.edit_component(component, 4)
            page.save_session_draft()
            store = DraftStore()
            dialog = DraftsDialog(window, window.restore_draft, window._module_label, store)

            dialog.open_selected()
            assert page.has_unsaved_changes() and len(store.list()) == 1
            assert dialog.result() != QDialog.DialogCode.Accepted

            if outcome == "stale":
                build = PartBuildStore.load(line.part_build_id)
                build.operation_lines[0].description = "Changed after draft"
                PartBuildStore.save(build)
            elif outcome == "load_failure":
                def unavailable(*_args):
                    raise OSError("Connection lost")

                monkeypatch.setattr(job_builder, "read_order", unavailable)
            answer[0] = QMessageBox.StandardButton.Yes
            dialog.open_selected()
            assert dialog.result() == QDialog.DialogCode.Accepted
            assert len(store.list()) == 1
            wait_for(app, lambda: not page.busy and page._pending_draft_restore is None)
            if outcome == "stale":
                assert len(store.list()) == 1 and not page.has_unsaved_changes()
                assert warnings and "Records changed since this component draft" in warnings[0]
            elif outcome == "load_failure":
                assert len(store.list()) == 1 and not page.has_unsaved_changes()
                assert "Connection lost" in page.review_status.text()
            else:
                assert store.list() == [] and page.has_unsaved_changes()
                restored = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
                assert restored.text(4) == "2026-12-24"
                monkeypatch.setattr(QMessageBox, "exec", lambda _prompt: QMessageBox.StandardButton.Cancel)
                assert not page.confirm_close()
        finally:
            page._clear_component_edits()
            window.close()


def test_job_component_drafts_round_trip_between_qt_and_tk_with_stale_checks(app, shop, monkeypatch):
    from tkinter import messagebox

    from job_traveler.review_screen import POReviewFrame

    line = add_assembly_components(shop)
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(messagebox, "askyesno", lambda *_args, **_kwargs: True)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk, "_default_root", root)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        frame = POReviewFrame(root)
        try:
            wait_for(app, lambda: not page.busy)
            component = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            page.components.setCurrentItem(component)
            page.edit_component(component, 4)
            purchased = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            page.edit_component(purchased, 5)
            qt_draft = json.loads(json.dumps(page.session_draft()))
            frame.session_restore(qt_draft)
            assert frame.has_unsaved_changes()
            assert frame._due_date_overrides == {tuple(qt_draft["component_edits"]["dates"][0]["path"]): "2026-12-24"}
            assert frame._received_overrides == {tuple(qt_draft["component_edits"]["receipts"][0]["path"]): True}
            assert frame.component_tree.selection() == (qt_draft["component_selection"],)

            frame._due_date_overrides[next(iter(frame._due_date_overrides))] = "2026-12-25"
            frame._refresh_job_tree()
            tk_draft = json.loads(json.dumps(frame.session_draft()))
            page.session_restore(tk_draft)
            wait_for(app, lambda: not page.busy and page._pending_draft_restore is None)
            restored = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            assert restored.text(4) == "2026-12-25"
            restored_purchase = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            assert restored_purchase.text(5) == "Received"
            assert page.components.currentItem() is restored

            build = PartBuildStore.load(line.part_build_id)
            build.operation_lines[0].description = "Changed after draft"
            PartBuildStore.save(build)
            with pytest.raises(ValueError, match="Records changed"):
                frame.session_restore(qt_draft)
            page.session_restore(tk_draft)
            wait_for(app, lambda: not page.busy and page._pending_draft_restore is None)
            assert warnings and "Records changed since this component draft" in warnings[-1]
            assert not page.has_unsaved_changes()
        finally:
            frame.destroy()
            root.destroy()
            page.close()


def test_session_timeout_saves_component_draft_before_closing_qt_shell(app, shop, tmp_path, monkeypatch):
    line = add_assembly_components(shop)

    class LocalDraftStore(DraftStore):
        def __init__(self):
            super().__init__(tmp_path / "drafts.sqlite3")

    monkeypatch.setattr(job_builder, "DraftStore", LocalDraftStore)
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: None)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test API"))
        window.show()
        try:
            assert window.open_module("job_traveler")
            page = window.stack.currentWidget()
            wait_for(app, lambda: not page.busy)
            component = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            page.edit_component(component, 4)

            window.lock_session(RuntimeError("Server session expired."))

            records = LocalDraftStore().list()
            assert len(records) == 1
            assert records[0].session_key == JobBuilderPage.session_key
            assert window.locked and not window.isEnabled()
            # The document panel can still be loading when the session locks.
            wait_for(app, lambda: not window.isVisible())
        finally:
            window.close()


def test_confirm_close_saves_staged_edits_when_user_keeps_a_draft(app, shop, tmp_path, monkeypatch):
    line = add_assembly_components(shop)

    class LocalDraftStore(DraftStore):
        def __init__(self):
            super().__init__(tmp_path / "drafts.sqlite3")

    monkeypatch.setattr(job_builder, "DraftStore", LocalDraftStore)
    monkeypatch.setattr(job_builder, "date_input_dialog", lambda *_args: "2026-12-24")

    def choose_save(prompt):
        next(button for button in prompt.buttons() if button.text() == "Save Draft").click()
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "exec", choose_save)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            component = next(item for item in tree_items(page.components) if item.text(0) == "Manufactured")
            page.edit_component(component, 4)

            assert page.confirm_close()
            assert len(LocalDraftStore().list()) == 1
            assert page.has_unsaved_changes()
        finally:
            page.close()


def test_update_prompts_before_using_an_obsolete_part_build(app, shop, monkeypatch):
    line = shop.line_items[0]
    original = PartBuildStore.load(line.part_build_id)
    obsolete = PartBuild(
        customer=shop.customer, part_number=original.part_number, revision=original.revision,
        operation_lines=[OperationLine(op_type="Mill", description="Updated operation", total_minutes=2)],
        status="Obsolete", status_changed_at="2026-12-20T12:00:00+00:00", status_reason="Superseded",
    )
    PartBuildStore.save(obsolete)
    line.part_build_id = obsolete.entity_id
    PurchaseOrderStore.save(shop)
    prompts = []
    answers = {"Obsolete Part": [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes],
               "Update Traveler": [QMessageBox.StandardButton.Yes]}

    def answer(_parent, title, *_args):
        prompts.append(title)
        return answers[title].pop(0)

    monkeypatch.setattr(QMessageBox, "question", answer)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy)
            assert prompts == ["Obsolete Part"]
            assert po_review.review_line(shop.entity_id, line.entity_id).job.part_build_id == original.entity_id

            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy and page.line_review.job.part_build_id == obsolete.entity_id)
            assert prompts == ["Obsolete Part", "Obsolete Part", "Update Traveler"]
            assert po_review.review_line(shop.entity_id, line.entity_id).job.part_build_id == obsolete.entity_id
        finally:
            page.close()


def test_update_confirms_component_job_removal_before_saving(app, shop, monkeypatch):
    line = add_assembly_components(shop)
    old_tree = po_review.review_line(shop.entity_id, line.entity_id).tree
    removed_job_id = old_tree.children[0].job.entity_id
    assembly = PartBuildStore.load(line.part_build_id)
    assembly.operation_lines = [step for step in assembly.operation_lines if not step.is_sub_component]
    assembly.expense_lines = [expense for expense in assembly.expense_lines if not expense.is_sub_component]
    PartBuildStore.save(assembly)
    prompts = []
    removal_answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]

    def answer(_parent, title, *_args):
        prompts.append(title)
        return removal_answers.pop(0) if title == "Remove Obsolete Component Jobs" else QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", answer)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy)
            assert prompts == ["Update Traveler", "Remove Obsolete Component Jobs"]
            assert JobStore.load(removed_job_id) is not None

            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy and not page.line_review.tree.children)
            assert prompts[-2:] == ["Update Traveler", "Remove Obsolete Component Jobs"]
            assert JobStore.load(removed_job_id) is None
            assert not po_review.review_line(shop.entity_id, line.entity_id).tree.children
        finally:
            page.close()


def test_update_offers_to_move_job_folder_when_po_details_change(app, shop, documents, monkeypatch):
    line = shop.line_items[0]
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
    prompts = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda _parent, title, *_args: prompts.append(title) or QMessageBox.StandardButton.Yes,
    )
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        saved_job = po_review.review_line(shop.entity_id, line.entity_id).job
        old_folder = documents / client.record_folder(JOB, saved_job.entity_id, create=True)
        shop.po_number = "PO-1-REVISED"
        PurchaseOrderStore.save(shop)
        page = JobBuilderPage(client, initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy and page.line_review is not None)
            assert prompts == ["Update Traveler", "Update Traveler"]
            new_folder = documents / client.record_folder(JOB, saved_job.entity_id)
            assert new_folder != old_folder and new_folder.is_dir()
            assert not old_folder.exists()
        finally:
            page.close()


def test_pdf_rechecks_after_replacement_prompt_and_blocks_out_of_sync_output(app, shop, documents, monkeypatch):
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy)
            generate = page.actions["Generate PDF"]
            generate.click()
            wait_for(app, lambda: not page.busy)
            original, = documents.rglob("TRAVELER *.pdf")
            before = original.read_bytes()

            def replace(*_args):
                shop.line_items[0].quantity += 1
                PurchaseOrderStore.save(shop)
                return QMessageBox.StandardButton.Yes

            monkeypatch.setattr(QMessageBox, "question", replace)
            generate.click()
            wait_for(app, lambda: not page.busy)
            assert "OUT OF SYNC" in page.review_status.text()
            assert original.read_bytes() == before
            page.refresh()
            wait_for(app, lambda: not page.busy)
            assert not generate.isEnabled() and not page.actions["Traveler Packet..."].isEnabled()
        finally:
            page.close()


def test_packet_warns_for_missing_traveler_and_revalidates_after_selection(app, shop, documents, monkeypatch):
    import fitz

    attachment = ensure_purchase_order_folder_by_id(documents, shop.entity_id) / "customer.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Customer instructions")
        pdf.save(attachment)
    prompts, warnings_shown, changed = [], [], []

    def choose(dialog):
        warnings = dialog.findChild(QTextBrowser)
        files = [item for item in tree_items(dialog.findChild(QTreeWidget)) if item.parent() is not None]
        prompts.append(warnings.toPlainText() if warnings else "")
        for item in files:
            if item.text(0) == "customer.pdf" and len(files) > 1:
                item.setCheckState(0, Qt.CheckState.Unchecked)
        return QDialog.DialogCode.Accepted

    def replace(*_args):
        # The part build changes while the first replacement is confirmed.
        if not changed:
            build = PartBuildStore.load(shop.line_items[0].part_build_id)
            build.operation_lines[0].description = "Changed after review"
            PartBuildStore.save(build)
            changed.append(build)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QDialog, "exec", choose)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings_shown.append(args[2]))
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy)
            packet = page.actions["Traveler Packet..."]
            packet.click()
            wait_for(app, lambda: not page.busy)
            assert prompts and "No saved PDF for this traveler" in prompts[0], page.review_status.text()
            output, = documents.rglob("* TRAVELER PACKET.pdf")
            assert output.parent.name == document_store.DOCUMENT_PACKETS_FOLDER
            assert not list(documents.rglob("TRAVELER *.pdf"))
            with fitz.open(output) as pdf:
                assert "Customer instructions" in pdf[0].get_text()
            before = output.read_bytes()
            page.actions["Generate PDF"].click()
            wait_for(app, lambda: not page.busy)
            monkeypatch.setattr(QMessageBox, "question", replace)
            packet.click()
            wait_for(app, lambda: not page.busy)
            assert changed and not warnings_shown
            assert "changed since review" in page.review_status.text()
            assert output.read_bytes() == before
            page.refresh()
            wait_for(app, lambda: not page.busy)
            packet.click()
            wait_for(app, lambda: not page.busy)
            assert "No saved PDF" not in prompts[-1]
            with fitz.open(output) as pdf:
                assert len(pdf) == 1 and "Mill the profile" in pdf[0].get_text()
            assert attachment.exists() and "Saved traveler packet" in page.review_status.text()
        finally:
            page.close()


def test_packet_groups_toggle_files_but_only_highlighted_documents_are_deleted(app, monkeypatch):
    from erp_api.client import PacketSource, PacketSources
    from master_qt.pdf_packet import choose_documents

    def source(name, sha, category, include=True, copies=()):
        path = f"100 CUSTOMERS/EX - Example/{name}"
        return PacketSource(path, sha * 64, category, include, (path, *copies))

    first = source("first.pdf", "a", "Travelers", copies=("100 CUSTOMERS/EX - Example/duplicate.pdf",))
    second = source("second.pdf", "b", "Travelers")
    other = source("other.pdf", "c", "Other PO Documents - B", include=False)

    class Client:
        deleted = []

        def file_info(self, path):
            return next(document for document in (first, second, other) if path in document.copies)

        def delete_file(self, path):
            self.deleted.append(path)

    def run_dialog(dialog):
        listing = dialog.findChild(QTreeWidget)
        travelers, excluded = listing.topLevelItem(0), listing.topLevelItem(1)
        assert travelers.text(0) == "Travelers  (2)" and excluded.text(0) == "Other PO Documents - B  (1)"
        assert not travelers.flags() & Qt.ItemFlag.ItemIsSelectable
        assert excluded.checkState(0) == Qt.CheckState.Unchecked
        assert travelers.child(0).text(0) == "first.pdf" and travelers.child(0).toolTip(0) == first.path
        travelers.child(0).setCheckState(0, Qt.CheckState.Unchecked)
        assert travelers.checkState(0) == Qt.CheckState.PartiallyChecked
        controls = {b.text(): b for b in dialog.findChildren(QPushButton)}
        delete = dialog.findChild(QPushButton, "deleteSelectedDocuments")
        assert not delete.isEnabled()
        dialog.findChild(QPushButton, "selectNone").click()
        assert not controls["Combine and Open"].isEnabled()
        dialog.findChild(QPushButton, "selectAll").click()
        assert excluded.child(0).checkState(0) == Qt.CheckState.Checked
        excluded.setCheckState(0, Qt.CheckState.Unchecked)
        assert excluded.child(0).checkState(0) == Qt.CheckState.Unchecked
        controls["Expand All"].click()
        assert travelers.isExpanded() and excluded.isExpanded()
        travelers.child(0).setCheckState(0, Qt.CheckState.Unchecked)
        travelers.child(0).setSelected(True)
        assert delete.isEnabled()
        controls["Collapse All"].click()
        assert not travelers.isExpanded() and not delete.isEnabled()
        controls["Expand All"].click()
        delete.click()
        groups = {item.text(0): item for item in tree_items(listing) if item.parent() is None}
        assert groups["Travelers  (2)"].isExpanded() and not delete.isEnabled()
        # The identical copy takes the deleted file's place and stays unchecked.
        promoted = groups["Travelers  (2)"].child(0)
        assert promoted.text(0) == "duplicate.pdf" and promoted.checkState(0) == Qt.CheckState.Unchecked
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", run_dialog)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    client = Client()
    selected = choose_documents(QWidget(), "Traveler Packet", client, PacketSources([first, second, other], []))
    assert client.deleted == [first.path]
    assert [document.path for document in selected] == [second.path]


def test_relink_search_keeps_only_active_exact_candidates_and_defaults_to_po_customer(app, shop, monkeypatch):
    line = shop.line_items[1]
    expected = line.part_build_id
    line.part_build_id = ""
    PurchaseOrderStore.save(shop)
    PartBuildStore.save(PartBuild(customer="Other", part_number="P-1", revision="A"))
    PartBuildStore.save(PartBuild(customer="Example", part_number="P-1", revision="B"))
    PartBuildStore.save(PartBuild(customer="Old", part_number="P-1", revision="A", status="Obsolete"))

    def choose(picker):
        assert picker.include_obsolete is None and picker.customer_filter.currentData() == "example"
        assert picker.proxy.rowCount() == 1
        picker.customer_filter.setCurrentIndex(0)
        assert picker.proxy.rowCount() == 2
        picker.search.setText("p-1 exampel")
        assert picker.proxy.rowCount() == 1 and "suggestions" in picker.match_hint.text()
        picker.table.selectRow(0)
        picker.open_selected()
        return picker.result()

    monkeypatch.setattr(PartPicker, "exec", choose)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            assert not page.relink.isHidden()
            page.relink.click()
            wait_for(app, lambda: not page.busy)
            repaired = PurchaseOrderStore.load(shop.entity_id).line_items[1]
            assert repaired.part_build_id == expected
            assert (repaired.quantity, repaired.due_date) == (line.quantity, line.due_date)
        finally:
            page.close()


def test_choose_po_opens_picked_order(app, shop, monkeypatch):
    other = PurchaseOrder(po_number="PO-2", customer="Example")
    other.add_line_item("P-1", "A", 3, "2026-12-01", shop.line_items[0].part_build_id)
    PurchaseOrderStore.save(other)
    shown = []

    def choose(picker):
        shown.extend(picker.summaries)
        picker.selected_id = shop.entity_id
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(job_builder.RecordPicker, "exec", choose)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and page.order is not None)
            assert page.order.entity_id == other.entity_id
            page.choose_po()
            wait_for(app, lambda: not page.busy and page.order.entity_id == shop.entity_id)
            assert {summary["display_number"] for summary in shown} == {"PO-1", "PO-2"}
            assert page.po_lines.rowCount() == 2
            assert not page.findChildren(job_builder.RecordPicker)
        finally:
            page.close()


def test_choose_po_filters_by_customer_and_opens_picked_order(app, shop, monkeypatch):
    for number, customer in (("PO-2", "EXAMPLE"), ("PO-3", "Other Co")):
        order = PurchaseOrder(po_number=number, customer=customer)
        order.add_line_item("P-1", "A", 3, "2026-12-01", shop.line_items[0].part_build_id)
        PurchaseOrderStore.save(order)
    listed, starts = [], []

    def choose(picker):
        def shown():
            return {picker.proxy.index(row, 0).data() for row in range(picker.proxy.rowCount())}

        customers = picker.customer_filter
        starts.append(customers.currentData())
        if len(starts) == 1:
            # Example and EXAMPLE are one customer; the list starts on All customers.
            assert customers.count() == 3 and customers.currentText() == "All customers"
            listed.append(shown())
            customers.setCurrentIndex(customers.findData("example"))
        listed.append(shown())
        picker.search.setText("PO-1")
        picker.table.selectRow(0)
        picker.open_selected()
        return QDialog.DialogCode.Accepted if picker.selected_id else QDialog.DialogCode.Rejected

    monkeypatch.setattr(job_builder.RecordPicker, "exec", choose)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and page.order is not None)
            page.choose_po()
            wait_for(app, lambda: not page.busy and page.order.entity_id == shop.entity_id)
            assert listed == [{"PO-1", "PO-2", "PO-3"}, {"PO-1", "PO-2"}]
            assert page.po_lines.rowCount() == 2
            # The next chooser starts on the customer picked last time.
            page.choose_po()
            wait_for(app, lambda: not page.busy and len(starts) == 2)
            assert starts == [None, "example"] and listed[2] == {"PO-1", "PO-2"}
        finally:
            page.close()


def test_job_builder_layout_fits_minimum_shell_width(app, tmp_path):
    from PySide6.QtCore import QSettings

    window = MasterQtShell(settings=QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat))
    window.resize(1000, 600)
    window.show()
    try:
        assert window.open_module("job_traveler")
        app.processEvents()
        page = window.stack.currentWidget()
        assert isinstance(page, JobBuilderPage)
        assert page.horizontalScrollBar().maximum() == 0
        assert not page.find_po.isEnabled()
    finally:
        window.close()

def test_batch_creates_updates_and_prints_every_ready_line_then_replaces_pdfs(app, shop, documents, monkeypatch):
    import fitz

    monkeypatch.setattr(QMessageBox, "question", lambda *_args: pytest.fail("The batch must not stop to ask"))
    plans = []
    previews = []

    def run_all(dialog):
        previews.append((dialog.windowTitle(), dialog.lines.item(0, 0).text()))
        plans.append([(dialog.lines.item(row, 1).text(), dialog.lines.item(row, 2).text())
                      for row in range(dialog.lines.rowCount())])
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(batch_travelers.BatchPlanDialog, "exec", run_all)
    reports = []
    report = job_builder.complete_generated_files
    monkeypatch.setattr(job_builder, "complete_generated_files",
                        lambda *args, **kwargs: reports.append(kwargs["details"]) or report(*args, **kwargs))
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, ""))
        try:
            wait_for(app, lambda: not page.busy)
            # Another station edits the PO after this page was loaded.
            shop.po_number = "PO-NEW"
            shop.line_items[0].quantity = 6
            shop.add_line_item("LOOSE-1", "A", 3, "2026-11-22")
            PurchaseOrderStore.save(shop)
            page.batch_button.click()
            wait_for(app, lambda: not page.busy)
            assert "PO-NEW" in previews[0][0] and "x6 " in previews[0][1]
            assert [action for action, _reason in plans[0]] == [
                batch_travelers.UPDATE, batch_travelers.CREATE, batch_travelers.SKIP,
            ]
            assert "Relink Part Build" in plans[0][2][1]
            assert page.notice.text() == (
                "Created 1, updated 1, already up to date 0, skipped 1, failed 0. PDFs written: 2."
            )
            assert reports[0].count("Inspection plan needed") == 2
            first, second = (po_review.review_line(shop.entity_id, line.entity_id) for line in shop.line_items[:2])
            assert first.traveler.quantity == 6 and not first.changes
            assert second.job is not None and not second.changes
            pdfs = sorted(documents.rglob("*.pdf"))
            assert len(pdfs) == 2
            assert all("PO-NEW" in pdf.name for pdf in pdfs)
            assert len(list((documents.parent / "Downloads" / "Open ERP - Travelers").glob("*.pdf"))) == 2
            assert [row(page.po_lines, index)[-1] for index in range(2)] == ["Saved traveler"] * 2

            for pdf in pdfs:
                pdf.write_bytes(b"old copy")
            page.batch_button.click()
            wait_for(app, lambda: not page.busy)
            assert [action for action, _reason in plans[1]][:2] == [batch_travelers.PDF_ONLY] * 2
            assert page.notice.text().startswith("Created 0, updated 0, already up to date 2, skipped 1")
            for pdf in pdfs:
                with fitz.open(pdf) as document:
                    text = document[0].get_text()
                    assert "Mill the profile" in text and "PO-NEW" in text
        finally:
            page.close()


def test_batch_skips_lines_whose_part_changed_or_use_obsolete_builds(app, shop):
    first, second = shop.line_items
    revised = PartBuild(customer=shop.customer, part_number="P-1", revision="B", operation_lines=[
        OperationLine(op_type="Mill", description="Mill rev B", total_minutes=5),
    ])
    obsolete = PartBuild(customer=shop.customer, part_number="P-1", revision="A", status="Obsolete",
                         status_changed_at="2026-12-20T12:00:00+00:00", status_reason="Superseded")
    PartBuildStore.save(revised)
    PartBuildStore.save(obsolete)
    first.revision, first.part_build_id = "B", revised.entity_id
    second.part_build_id = obsolete.entity_id
    PurchaseOrderStore.save(shop)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        plan = RemoteJobReviewStore(client).review_batch(shop.entity_id).lines
    assert [item.action for item in plan] == [batch_travelers.SKIP] * 2
    assert plan[0].reason.startswith("Part, revision or part build changed")
    assert plan[1].reason == "Uses obsolete P-1 Rev A - create it by hand."


def test_batch_preview_uses_one_request_and_one_sync_scan(shop, monkeypatch):
    template = shop.line_items[0]
    for quantity in (3, 4):
        shop.add_line_item(template.part_number, template.revision, quantity, "2026-11-22", template.part_build_id)
    PurchaseOrderStore.save(shop)
    second = shop.line_items[1].entity_id
    _, traveler = po_review.save_reviewed(
        shop.entity_id, second, reviewed_version=po_review.source_version(shop.entity_id, second),
    )
    with database.open_connection() as connection:
        connection.execute("DELETE FROM job_travelers WHERE id=?", (traveler.entity_id,))
    scans = []
    sync = po_review._sync_issues
    job_scans = []
    list_jobs = po_review.JobStore.list_for_purchase_order

    def count_jobs(po_id):
        job_scans.append(po_id)
        return list_jobs(po_id)

    def count_scan(connection, po_id):
        scans.append(po_id)
        return sync(connection, po_id)

    monkeypatch.setattr(po_review, "_sync_issues", count_scan)
    monkeypatch.setattr(po_review.JobStore, "list_for_purchase_order", count_jobs)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        calls = []
        request = client._request

        def count_request(*args, **kwargs):
            response = request(*args, **kwargs)
            calls.append(response)
            return response

        monkeypatch.setattr(client, "_request", count_request)
        plan = RemoteJobReviewStore(client).review_batch(shop.entity_id)
        assert [item.action for item in plan.lines] == [
            batch_travelers.PDF_ONLY, batch_travelers.SKIP, batch_travelers.CREATE, batch_travelers.CREATE,
        ]
        assert "no traveler" in plan.lines[1].reason
        assert scans == job_scans == [shop.entity_id] and len(calls) == 1
        assert len(calls[0]["order"]["line_items"]) == 4
        assert all("order" not in item and "tree" not in item for item in calls[0]["lines"])


def test_batch_rejects_po_changes_during_preview_and_before_pdf_only(shop, documents, monkeypatch):
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        store = RemoteJobReviewStore(client)
        plan = store.review_batch(shop.entity_id)
        assert plan.lines[0].action == batch_travelers.PDF_ONLY
        shop.po_number = "PO-REVISED"
        PurchaseOrderStore.save(shop)
        result = batch_travelers.run_line(store, client, plan, 0)
        assert "changed since preview" in result.error and not list(documents.rglob("*.pdf"))

        original = po_review.load_production_order

        def change_during_preview(order_id):
            order = original(order_id)
            shop.po_number = "PO-CHANGED-AGAIN"
            PurchaseOrderStore.save(shop)
            return order

        monkeypatch.setattr(po_review, "load_production_order", change_during_preview)
        mixed = store.review_batch(shop.entity_id)
        assert len(mixed.lines) == 2
        assert all(item.action == batch_travelers.SKIP and "PO changed" in item.reason for item in mixed.lines)


def test_batch_allows_inherited_changes_but_not_removal_of_received_parts(shop):
    line = add_assembly_components(shop)
    review = po_review.review_line(shop.entity_id, line.entity_id)
    item = review.tree.purchased_requirements[0]
    po_review.save_reviewed(
        shop.entity_id, line.entity_id, review.traveler.entity_id, reviewed_version=review.version,
        received_overrides={(item.source_expense_id,): True},
    )
    line.quantity, line.due_date = 8, "2026-12-21"
    PurchaseOrderStore.save(shop)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        store = RemoteJobReviewStore(client)
        plan = store.review_batch(shop.entity_id).lines
        assert plan[0].action == batch_travelers.UPDATE
        assembly = PartBuildStore.load(line.part_build_id)
        assembly.expense_lines = [expense for expense in assembly.expense_lines if expense.is_sub_component]
        PartBuildStore.save(assembly)
        plan = store.review_batch(shop.entity_id).lines
        assert plan[0].action == batch_travelers.SKIP and "components changed" in plan[0].reason
        assert JobStore.purchased_requirements(review.job.entity_id)[0].received


def test_batch_skips_new_obsolete_child_in_nested_assembly(shop):
    line = add_assembly_components(shop)
    child = po_review.review_line(shop.entity_id, line.entity_id).tree.children[0].job
    build = PartBuildStore.load(child.part_build_id)
    leaf = PartBuild(customer=shop.customer, part_number="PLUG", revision="A")
    PartBuildStore.save(leaf)
    step = OperationLine(op_type="Sub Component", description="Fit plug")
    build.operation_lines.append(step)
    build.expense_lines.append(ExpenseLine(
        name="Plug", component_build_id=leaf.entity_id, component_quantity=1, linked_operation_id=step.entity_id,
    ))
    PartBuildStore.save(build)
    PartBuildStore.set_status(leaf.entity_id, "Obsolete", "Replaced")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        plan = RemoteJobReviewStore(client).review_batch(shop.entity_id).lines
    assert plan[0].action == batch_travelers.SKIP and "components changed" in plan[0].reason


def test_cancel_batch_after_discard_restores_component_readiness(app, shop, monkeypatch):
    line = add_assembly_components(shop)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(batch_travelers.BatchPlanDialog, "exec", lambda _: QDialog.DialogCode.Rejected)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, line.entity_id))
        try:
            wait_for(app, lambda: not page.busy)
            purchased = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            page.edit_component(purchased, 5)
            assert "Ready: 1 of 2" in page.component_readiness.text()
            page.batch_button.click()
            wait_for(app, lambda: not page.busy)
            purchased = next(item for item in tree_items(page.components) if item.text(0) == "Purchased")
            assert purchased.text(5) == "Needed" and "Ready: 0 of 2" in page.component_readiness.text()
            assert not page.has_unsaved_changes() and page.actions["Generate PDF"].isEnabled()
        finally:
            page.close()


def test_batch_continues_after_layout_error_and_reports_problems_when_downloads_fail(
    app, shop, documents, monkeypatch,
):
    from reportlab.platypus import LayoutError, SimpleDocTemplate

    build = SimpleDocTemplate.build
    calls = []

    def fail_first(document, *args, **kwargs):
        calls.append(document.filename)
        if len(calls) == 1:
            raise LayoutError("Oversized instruction")
        return build(document, *args, **kwargs)

    def unavailable(*args):
        raise OSError("Downloads offline")

    reports, errors = [], []
    monkeypatch.setattr(SimpleDocTemplate, "build", fail_first)
    monkeypatch.setattr(generated_files, "copy_into_folder", unavailable)
    monkeypatch.setattr(batch_travelers.BatchPlanDialog, "exec", lambda _: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: reports.append(text))
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token), initial_line=(shop.entity_id, ""))
        try:
            wait_for(app, lambda: not page.busy)
            page.batch_button.click()
            wait_for(app, lambda: not page.busy)
            assert len(calls) == 2 and len(list(documents.rglob("TRAVELER *.pdf"))) == 1
            assert "Downloads offline" in errors[0]
            assert "PDFs written: 1" in reports[0] and "could not fit" in reports[0]
            assert "Inspection plan needed" in reports[0]
        finally:
            page.close()


def test_job_builder_drawers_remember_whether_they_are_open(app):
    page = JobBuilderPage()
    assert not page.job_info.expanded and not page.component_group.expanded
    page.job_info.toggle.click()
    page.close()
    again = JobBuilderPage()
    assert again.job_info.expanded and not again.component_group.expanded
    again.close()
