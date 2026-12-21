import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from employee_registry.persistence import Employee, EmployeeStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_qt.employee_registry import EmployeeRegistryPage
from qms_common import database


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
