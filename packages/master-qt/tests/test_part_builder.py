import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QGroupBox

from master_qt.part_builder import PartBuilderPage
from master_qt.shell import MasterQtShell
from qms_common.theme import LIGHT
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from qms_common import database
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
        assert {group.title() for group in page.findChildren(QGroupBox)} == {
            "Part Info", "Ordered Build Steps", "Additional Expenses",
        }
        assert page.part_number.completer() is not None
        assert page.save_button.menu().actions()[0].text() == "Save As..."
        assert all(not button.isEnabled() for button in page.actions.values())
        assert not page.part_number.isEnabled()
        assert page.operations.rowCount() == page.expenses.rowCount() == 0
        assert page.operations.horizontalHeaderItem(6).text() == "Op Total"
        assert "--" in page.build_summary.text()
        assert page.splitter.count() == 2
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
        page.show()
        try:
            page.load_part(build.entity_id)
            wait_for(app, lambda: not page.busy)
            assert page.part_number.text() == "QT-100"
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
