import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QScrollArea

from employee_registry.folders import ensure_employee_folder
from employee_registry.persistence import Employee, EmployeeStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_qt.employee_registry import EmployeeRegistryPage
from qms_common import database, document_store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "employee.sqlite3"))
    employee = Employee(name="Morgan Lee", employee_number="EMP-17", work_email="morgan@example.test")
    EmployeeStore.save(employee)
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token), employee


def wait_for(app, page):
    deadline = time.monotonic() + 10
    while page.busy:
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Employee Registry API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def wait_until(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline and not condition():
            pytest.fail("Employee Registry did not reach the expected state")
        time.sleep(0.01)
    app.processEvents()


def open_first(app, page):
    wait_for(app, page)
    page.records.setCurrentItem(page.records.topLevelItem(0))
    page.open_selected()
    wait_for(app, page)


def test_toolbar_is_usable_again_after_opening_an_employee(app, workspace):
    client, _employee = workspace
    page = EmployeeRegistryPage(client)
    try:
        open_first(app, page)
        assert page.save_button.isEnabled() and page.new_button.isEnabled()
    finally:
        page.close()


def test_files_drawer_lists_the_employees_files_and_keeps_them_after_a_rename(app, workspace, tmp_path):
    client, employee = workspace
    root = document_store.setup_document_root(tmp_path / "Documents")
    (ensure_employee_folder(root, employee) / "Offer letter.pdf").write_bytes(b"%PDF-1.4")
    page = EmployeeRegistryPage(client)
    try:
        assert page.files.panel.key == "" and page.files.tab.count is None
        open_first(app, page)
        wait_until(app, lambda: not page.files.panel.busy and page.files.tab.count == 1)
        assert [entry.name for entry in page.files.panel.entries] == ["Offer letter.pdf"]
        page.fields["name"].setText("Morgan Renamed")
        page.save()
        wait_until(app, lambda: not page.busy and not page.files.panel.busy and page.employee.name == "Morgan Renamed")
        wait_until(app, lambda: not page.files.panel.busy and page.files.tab.count == 1)
        assert [entry.name for entry in page.files.panel.entries] == ["Offer letter.pdf"]
    finally:
        page.close()


def test_files_drawer_slides_over_the_page_and_takes_files_dropped_on_the_form(app, workspace, tmp_path):
    client, employee = workspace
    document_store.setup_document_root(tmp_path / "Documents")
    source = tmp_path / "W-4.pdf"
    source.write_bytes(b"%PDF-1.4")
    page = EmployeeRegistryPage(client)
    page.resize(1100, 650)
    page.show()
    try:
        open_first(app, page)
        drawer, tab, host = page.files, page.files.tab, page.files.parentWidget()
        assert not drawer.isVisible() and tab.geometry().right() == host.width() - 1
        drawer.set_expanded(True, animate=False)
        app.processEvents()
        assert drawer.isVisible() and tab.isChecked()
        assert drawer.geometry().right() == host.width() - 1 and tab.geometry().right() == drawer.x() - 1
        drawer.set_expanded(False, animate=False)
        app.processEvents()
        assert not drawer.isVisible() and not tab.isChecked()

        form = page.findChild(QScrollArea).widget()
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(source))])
        copy, left, none = Qt.DropAction.CopyAction, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        for event in (QDragEnterEvent(QPointF(5, 5), copy, data, left, none), QDropEvent(QPointF(5, 5), copy, data, left, none)):
            QApplication.sendEvent(form, event)
            assert event.isAccepted()
        assert drawer.expanded
        wait_until(app, lambda: not drawer.panel.busy and drawer.tab.count == 1)
        assert [entry.name for entry in drawer.panel.entries] == ["W-4.pdf"]
        assert drawer.panel.entries[0].path.split("/")[-2].endswith(employee.entity_id)
        assert source.is_file()
    finally:
        page.close()


def test_employee_registry_reads_and_saves_full_profile_through_api(app, workspace):
    client, employee = workspace
    page = EmployeeRegistryPage(client)
    try:
        wait_for(app, page)
        assert page.records.topLevelItemCount() == 1
        row = page.records.topLevelItem(0)
        page.records.setCurrentItem(row)
        page.open_selected()
        wait_for(app, page)
        assert page.employee.entity_id == employee.entity_id
        page.fields["name"].setText("Morgan Lee-Smith")
        page.fields["hire_date"].setText("2026-03-04")
        page.fields["notes"].setPlainText("Updated through Qt")
        page.save()
        wait_for(app, page)

        saved = client.employee(employee.entity_id)
        assert saved.name == "Morgan Lee-Smith"
        assert saved.hire_date == "2026-03-04"
        assert saved.notes == "Updated through Qt"
        assert saved.work_email == "morgan@example.test"
        assert not page.has_unsaved_changes()
    finally:
        page.close()


def test_employee_registry_retains_invalid_draft_and_requires_saved_identity_for_documents(app, workspace):
    client, _employee = workspace
    page = EmployeeRegistryPage(client)
    try:
        wait_for(app, page)
        page.fields["name"].setText("Draft employee")
        page.fields["pay_rate"].setText("not-a-number")
        draft = page.session_draft()
        page.session_restore(draft)
        assert page.fields["name"].text() == "Draft employee"
        assert page.fields["pay_rate"].text() == "not-a-number"
        assert page.has_unsaved_changes()
    finally:
        page.close()


def test_employee_draft_rejects_stale_save_without_explicit_replacement(app, workspace, monkeypatch):
    client, employee = workspace
    page = EmployeeRegistryPage(client)
    prompts = []
    monkeypatch.setattr(QMessageBox, "exec", lambda dialog: prompts.append(dialog.text()) or 0)
    try:
        wait_for(app, page)
        page.records.setCurrentItem(page.records.topLevelItem(0))
        page.open_selected()
        wait_for(app, page)
        page.fields["name"].setText("Unfinished edit")
        draft = page.session_draft()
        updated = client.employee(employee.entity_id)
        updated.job_title = "Changed elsewhere"
        client.save_employee(updated)
        page.session_restore(draft)
        page.save()
        wait_for(app, page)
        assert prompts and "Cancel" in prompts[0]
        assert client.employee(employee.entity_id).job_title == "Changed elsewhere"
        assert page.fields["name"].text() == "Unfinished edit" and page.has_unsaved_changes()
    finally:
        page.close()


def test_employee_registry_surfaces_stale_edit_and_allows_explicit_replace(app, workspace, monkeypatch):
    client, employee = workspace
    page = EmployeeRegistryPage(client)
    try:
        wait_for(app, page)
        row = page.records.topLevelItem(0)
        page.records.setCurrentItem(row)
        page.open_selected()
        wait_for(app, page)

        updated_elsewhere = client.employee(employee.entity_id)
        updated_elsewhere.job_title = "Updated elsewhere"
        client.save_employee(updated_elsewhere)
        page.fields["name"].setText("My replacement")

        def choose_replace(dialog):
            next(button for button in dialog.buttons() if button.text() == "Replace").click()
            return 0

        monkeypatch.setattr(QMessageBox, "exec", choose_replace)
        page.save()
        wait_for(app, page)
        saved = client.employee(employee.entity_id)
        assert saved.name == "My replacement"
        assert saved.job_title != "Updated elsewhere"
    finally:
        page.close()
