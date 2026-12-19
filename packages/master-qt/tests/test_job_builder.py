import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QGroupBox

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from job_traveler import po_review
from master_front_end.access import FULL_ACCESS
from master_qt import job_builder
from master_qt.connection import WorkspaceSession
from master_qt.job_builder import JobBuilderPage
from master_qt.shell import MasterQtShell
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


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
                "PO Lines - select a line to review", "Job Info - from selected PO line (read-only)",
                "Operation Review",
            }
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
            assert page.component_group.isHidden()

            page.po_lines.selectRow(1)
            wait_for(app, lambda: not page.busy and page.line_review is not None)
            assert page.fields["quantity"].text() == "9"
            assert page.actions["Create Traveler"].text() == "Create Traveler"
            assert page.file_label.text() == "Preview only - traveler not created"
            assert page.part_build_label.text() == "Preview from the linked part build; browsing does not save it."
            assert page.steps.rowCount() == 1
            page.actions["Create Traveler"].click()
            wait_for(app, lambda: not page.busy)
            assert page.line_review.job.purchase_order_line_item_id == shop.line_items[1].entity_id
            assert row(page.po_lines, 1)[-1] == "Saved traveler"
            assert [action.text() for action in page.ribbon_menu().actions()] == ["(No additional settings yet)"]
        finally:
            window.close()


def test_choose_po_opens_picked_order(app, shop, monkeypatch):
    other = PurchaseOrder(po_number="PO-2", customer="Example")
    other.add_line_item("P-1", "A", 3, "2026-12-01", shop.line_items[0].part_build_id)
    PurchaseOrderStore.save(other)
    shown = []

    class Picker:
        def __init__(self, _parent, summaries, **_options):
            shown.extend(summaries)
            self.selected_id = shop.entity_id

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(job_builder, "RecordPicker", Picker)
    with LocalApiServer() as server:
        page = JobBuilderPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and page.order is not None)
            assert page.order.entity_id == other.entity_id
            page.choose_po()
            wait_for(app, lambda: not page.busy and page.order.entity_id == shop.entity_id)
            assert {summary["display_number"] for summary in shown} == {"PO-1", "PO-2"}
            assert page.po_lines.rowCount() == 2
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
