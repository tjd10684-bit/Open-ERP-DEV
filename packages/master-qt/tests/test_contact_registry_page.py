import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from PySide6.QtWidgets import QMessageBox

from customer_registry.customer_model import Contact, Customer
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_qt import contact_registry
from master_qt.contact_registry import ContactRegistryPage
from qms_common import database, document_store
from qms_common.record_folders import CUSTOMER


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "contacts.sqlite3"))
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


def wait_for(app, page):
    deadline = time.monotonic() + 10
    while page.busy:
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Contact Registry API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_contact_registry_saves_company_people_and_deactivation_via_api(app, workspace):
    page = ContactRegistryPage(workspace)
    try:
        wait_for(app, page)
        assert page._saved_id is None
        page.fields["name"].setText("Example Machine")
        page.fields["customer_code"].setText("EXM")
        page.fields["default_terms"].setText("net45")
        page.customer.contacts.append(Contact(
            name="Casey Buyer", title="Purchasing", role="Buyer", email="buyer@example.test",
            is_primary=True, invoice_attn=True,
        ))
        page.save()
        wait_for(app, page)

        saved = workspace.customer(page.customer.entity_id)
        assert saved is not None
        assert saved.customer_code == "EXM"
        assert saved.default_terms == "NET45"
        assert len(saved.contacts) == 1
        assert saved.contacts[0].name == "Casey Buyer"
        assert saved.contacts[0].is_primary and saved.contacts[0].invoice_attn
        assert page._saved_id == saved.entity_id

        page.inactive.setChecked(True)
        saved.contacts[0].inactive = True
        page.customer.contacts[0].inactive = True
        page.save()
        wait_for(app, page)
        updated = workspace.customer(saved.entity_id)
        assert updated.inactive
        assert updated.contacts[0].inactive
    finally:
        page.close()


def test_contact_folder_move_is_optional_and_uses_the_saved_workspace_name(app, workspace, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    root = document_store.setup_document_root(tmp_path / "Documents")
    saved = workspace.save_customer(Customer(name="Original", customer_code="EX"), as_new=True)
    old = workspace.record_folder(CUSTOMER, saved.entity_id, create=True)
    (root / old / "note.txt").write_text("keep", encoding="utf-8")
    answers = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: next(answers))
    page = ContactRegistryPage(workspace)
    try:
        wait_for(app, page)
        page.records.setCurrentItem(page.records.topLevelItem(0))
        page.open_selected()
        wait_for(app, page)
        page.fields["name"].setText("Renamed")
        with monkeypatch.context() as patch:
            patch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
            page.save()
            wait_for(app, page)
        assert workspace.customer(saved.entity_id).name == "Renamed"
        assert workspace.record_folder(CUSTOMER, saved.entity_id) == old
        opened = []
        monkeypatch.setattr(contact_registry, "open_local", lambda path: opened.append(path) or True)
        page.open_documents()
        wait_for(app, page)
        assert opened == [root / old] and not (root / "100 CUSTOMERS/EX - Renamed").exists()
        monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
        page.fields["customer_code"].setText("NEW")
        page.save()
        wait_for(app, page)
        new = workspace.record_folder(CUSTOMER, saved.entity_id)
        assert new == "100 CUSTOMERS/NEW - Renamed" and not (root / old).exists()
        assert (root / new / "note.txt").read_text(encoding="utf-8") == "keep"
    finally:
        page.close()


def test_contact_registry_restores_unsaved_company_and_contact_draft(app, workspace):
    page = ContactRegistryPage(workspace)
    try:
        wait_for(app, page)
        page.fields["name"].setText("Unfinished Company")
        page.customer.contacts.append(Contact(name="Unfinished Buyer"))
        draft = page.session_draft()
        page.session_restore(draft)
        assert page.fields["name"].text() == "Unfinished Company"
        assert page.customer.contacts[0].name == "Unfinished Buyer"
        assert page._saved_id is None
        assert page.has_unsaved_changes()
    finally:
        page.close()


def test_contact_draft_rejects_stale_save_without_explicit_replacement(app, workspace, monkeypatch):
    customer = workspace.save_customer(Customer(name="Draft Contact", customer_code="DRAFT"), as_new=True)
    page = ContactRegistryPage(workspace)
    prompts = []
    monkeypatch.setattr(QMessageBox, "exec", lambda dialog: prompts.append(dialog.text()) or 0)
    try:
        wait_for(app, page)
        page.records.setCurrentItem(page.records.topLevelItem(0))
        page.open_selected()
        wait_for(app, page)
        page.fields["name"].setText("Unfinished edit")
        draft = page.session_draft()
        updated = workspace.customer(customer.entity_id)
        updated.phone = "Changed elsewhere"
        workspace.save_customer(updated)
        page.session_restore(draft)
        page.save()
        wait_for(app, page)
        assert prompts and "Cancel" in prompts[0]
        assert workspace.customer(customer.entity_id).phone == "Changed elsewhere"
        assert page.fields["name"].text() == "Unfinished edit" and page.has_unsaved_changes()
    finally:
        page.close()


def test_contact_registry_keeps_api_linked_delete_protection(app, tmp_path, monkeypatch):
    database_path = database.create_database_file(tmp_path / "linked-contacts.sqlite3")
    monkeypatch.setattr(database, "_database_path", database_path)
    with database.open_connection() as connection:
        connection.execute(
            "CREATE TABLE purchase_orders (id TEXT PRIMARY KEY, customer TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO purchase_orders VALUES ('po-linked', 'Linked Company')")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        customer = client.save_customer(Customer(name="Linked Company", customer_code="LINK"), as_new=True)
        page = ContactRegistryPage(client)
        try:
            wait_for(app, page)
            row = next(
                page.records.topLevelItem(index)
                for index in range(page.records.topLevelItemCount())
                if page.records.topLevelItem(index).data(0, Qt.ItemDataRole.UserRole) == customer.entity_id
            )
            page.records.setCurrentItem(row)
            page.open_selected()
            wait_for(app, page)
            monkeypatch.setattr(QMessageBox, "question", lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
            page.delete_contact()
            wait_for(app, page)
            assert "used by" in page.notice.text()
            assert client.customer(customer.entity_id) is not None
        finally:
            page.close()


def test_contact_registry_stale_edit_can_reload_the_saved_version(app, workspace, monkeypatch):
    saved = workspace.save_customer(Customer(name="Stale Contact", customer_code="STALE"), as_new=True)
    page = ContactRegistryPage(workspace)
    try:
        wait_for(app, page)
        row = page.records.topLevelItem(0)
        page.records.setCurrentItem(row)
        page.open_selected()
        wait_for(app, page)

        updated_elsewhere = workspace.customer(saved.entity_id)
        updated_elsewhere.phone = "555-0123"
        workspace.save_customer(updated_elsewhere)
        page.fields["name"].setText("My stale edit")

        def choose_reload(dialog):
            next(button for button in dialog.buttons() if button.text() == "Load Their Version").click()
            return 0

        monkeypatch.setattr(QMessageBox, "exec", choose_reload)
        page.save()
        wait_for(app, page)
        current = workspace.customer(saved.entity_id)
        assert page.fields["name"].text() == "Stale Contact"
        assert page.fields["phone"].text() == "555-0123"
        assert current.phone == "555-0123"
        assert not page.has_unsaved_changes()
    finally:
        page.close()
