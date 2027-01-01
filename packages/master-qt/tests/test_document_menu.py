import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox, QPushButton

from erp_api.client import ApiClient, ApiError, CleanupFolder
from erp_api.local import LocalApiServer
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.access import PRICES_PERMISSION, FULL_ACCESS, Access, role_template
from master_qt import document_folder, opening
from master_qt.connection import WorkspaceSession
from master_qt.document_folder import DocumentFolderBar
from master_qt.document_inbox import DocumentInbox
from master_qt.document_management import DocumentManagementPage
from master_qt.document_panel import list_record_files
from master_qt.folder_cleanup import FolderCleanup, RebuildPartDialog
from master_qt.part_files import DRAWINGS
from master_qt.requests import Request
from master_qt.shell import MasterQtShell
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from qms_common import database, document_store
from qms_common.document_cleanup import reminder_due
from qms_common.document_store import DocumentRootRegistry, read_root_marker


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "workspace.sqlite3"))
    with LocalApiServer() as server:
        yield server, ApiClient(server.base_url, server.token)


@pytest.fixture
def opened(monkeypatch):
    paths = []
    monkeypatch.setattr(opening, "open_local", lambda path: paths.append(Path(path)) or True)
    return paths


@pytest.fixture
def answers(monkeypatch):
    replies = []
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: (
        QMessageBox.StandardButton.Yes if replies.pop(0) else QMessageBox.StandardButton.No
    ))
    return replies


def shell(tmp_path, server, client) -> MasterQtShell:
    return MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Test", local_server=server),
        settings=QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat),
    )


def wait_for(app, condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        # processEvents can run slow timers left by earlier tests, so look again before giving up.
        if time.monotonic() > deadline and not condition():
            pytest.fail("The workspace request did not finish")
        time.sleep(0.01)
    app.processEvents()


def close_when_idle(app, window):
    wait_for(app, lambda: not any(request.running for request in window.findChildren(Request)))
    assert window.close()


def test_document_folder_sets_up_finds_and_relocates_the_root(app, workspace, tmp_path, opened, answers, monkeypatch):
    _server, client = workspace
    registry = DocumentRootRegistry(tmp_path / "roots.json")
    bar = DocumentFolderBar(client, "workspace.sqlite3", tmp_path / "workspace.sqlite3", registry)
    bar.refresh()
    try:
        wait_for(app, lambda: bar.loaded)
        assert bar.badge.text() == "Not set up"
        assert bar.setup_button.isVisibleTo(bar) and not bar.locate_button.isVisibleTo(bar)
        folder = tmp_path / "ERP Documents"
        bar.folder.setText(str(folder))
        answers.append(True)
        bar.set_up()
        wait_for(app, lambda: bar.root_path is not None)
        assert bar.badge.text() == "Connected" and bar.status.text() == str(folder.resolve())
        assert read_root_marker(folder) is not None and (folder / "900 INBOX").is_dir()
        bar.open_folder()
        assert opened == [folder.resolve()]

        # Moved on this computer: the root is not found until it is located again.
        moved = folder.rename(tmp_path / "Moved Documents")
        bar.refresh()
        wait_for(app, lambda: not bar.busy)
        assert "'ERP Documents' was not found" in bar.status.text() and bar.search_button.isVisibleTo(bar)
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(moved))
        bar.locate()
        wait_for(app, lambda: bar.root_path is not None)
        assert bar.root_path == moved.resolve() and client.document_root_setting().name == "Moved Documents"

        # An unmarked folder is only adopted after the user confirms it is the document folder.
        unmarked = tmp_path / "Restored Copy"
        unmarked.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(unmarked))
        answers.append(False)
        bar.locate()
        wait_for(app, lambda: not bar.busy and not answers)
        assert read_root_marker(unmarked) is None and bar.root_path == moved.resolve()
    finally:
        bar.close()


def test_server_document_folder_only_finds_the_folder_the_server_pc_set_up(app, workspace, tmp_path, monkeypatch):
    _server, client = workspace
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
    this_computer = DocumentRootRegistry(tmp_path / "pc2" / "roots.json")
    bar = DocumentFolderBar(client, "operator | https://shop.example", None, this_computer, server=True)
    bar.refresh()
    try:
        wait_for(app, lambda: bar.loaded)
        assert bar.badge.text() == "Not set up" and "on the server PC" in bar.status.text()
        for control in (bar.folder, bar.browse_button, bar.setup_button, bar.locate_button):
            assert not control.isVisibleTo(bar)

        root = document_store.setup_document_root(tmp_path / "Batch D Server Documents")
        mapped = root.rename(tmp_path / "Mapped Drive Z")
        bar.refresh()
        wait_for(app, lambda: not bar.busy)
        assert "'Batch D Server Documents' was not found" in bar.status.text()
        assert bar.locate_button.isVisibleTo(bar) and not bar.setup_button.isVisibleTo(bar)

        # An unmarked folder is refused outright; a server PC's folder is never marked from a desktop.
        unmarked = tmp_path / "Some Other Folder"
        unmarked.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(unmarked))
        bar.locate()
        wait_for(app, lambda: errors)
        assert "the server PC set up" in errors[0] and read_root_marker(unmarked) is None

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(mapped))
        bar.locate()
        wait_for(app, lambda: bar.root_path is not None)
        assert bar.root_path == mapped.resolve()
        assert client.document_root_setting().name == "Batch D Server Documents"
    finally:
        bar.close()


def test_open_document_folder_offers_setup_until_one_exists(app, workspace, tmp_path, opened, answers):
    server, client = workspace
    window = shell(tmp_path, server, client)
    try:
        answers.append(True)
        window.open_document_folder()
        wait_for(app, lambda: window.active_module_id == "document_management")
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        assert opened == [] and not page.tabs.isEnabled()
        root = tmp_path / "ERP"
        page.folder.folder.setText(str(root))
        answers.append(True)
        page.folder.setup_button.click()
        wait_for(app, lambda: not page.busy)
        assert page.tabs.isEnabled() and page.tabs.tabText(0) == "Document Inbox (0)"
        window.go_back()
        window.open_document_folder()
        wait_for(app, lambda: opened)
        assert opened == [root.resolve()] and window.active_module_id == "part_builder"
        window.go_forward()
        assert window.stack.currentWidget() is page
    finally:
        close_when_idle(app, window)


def test_document_inbox_collects_and_files_into_a_part_folder(app, workspace, tmp_path, answers, opened, monkeypatch):
    _server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    CustomerStore.save(Customer(name="Example Co", customer_code="EX"))
    build = PartBuild(customer="Example Co", part_number="EX-200", revision="A")
    PartBuildStore.save(build)
    drawing = tmp_path / "EX-200 drawing.pdf"
    drawing.write_bytes(b"%PDF drawing")
    warnings, errors = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
    inbox = DocumentInbox(client)
    inbox.refresh()
    try:
        wait_for(app, lambda: not inbox.busy)
        inbox.collect([drawing, tmp_path])
        wait_for(app, lambda: not inbox.busy)
        assert warnings == [f"{tmp_path.name} is a folder; add the files inside it."]
        assert inbox.files.topLevelItemCount() == 1 and drawing.exists()
        inbox.search.setText("missing")
        assert inbox.records.count() == 0
        inbox.search.setText("example 200")
        assert inbox.records.count() == 1
        inbox.records.setCurrentRow(0)
        inbox.files.topLevelItem(0).setSelected(True)
        inbox.open_selected()
        wait_for(app, lambda: not inbox.busy)
        assert opened[0].is_relative_to(tmp_path / "opened-files")
        assert opened[0].read_bytes() == drawing.read_bytes()
        answers.append(False)
        inbox.file_selected()
        wait_for(app, lambda: not inbox.busy)
        assert (root / "900 INBOX" / drawing.name).read_bytes() == drawing.read_bytes()
        assert inbox.files.topLevelItemCount() == 1
        inbox.files.topLevelItem(0).setSelected(True)
        answers.append(True)
        inbox.file_selected()
        wait_for(app, lambda: not inbox.busy)
        assert inbox.status.text().startswith("Filed 1 file(s)")
        assert errors == [] and inbox.files.topLevelItemCount() == 0
        filed, = (root / "100 CUSTOMERS").rglob("*.pdf")
        assert filed.parent.name == "DRAWINGS" and filed.name == drawing.name
        recycled, = (root / document_store.RECYCLE_FOLDER_NAME).rglob("*.pdf")
        assert recycled.read_bytes() == filed.read_bytes() == drawing.read_bytes()
    finally:
        inbox.close()


def test_inbox_from_shell_keeps_failed_and_changed_scans_during_confirmation(app, workspace, tmp_path, monkeypatch):
    _server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    CustomerStore.save(Customer(name="Former Supplier", customer_code="OLD", inactive=True))
    nested = root / "900 INBOX" / "Scans"
    nested.mkdir()
    for name in ("stable.pdf", "changed.pdf", "stale.pdf"):
        (nested / name).write_bytes(b"original")
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))

    def no_drive(*_args, **_kwargs):
        raise document_store.DocumentRootUnavailable("Not mapped")

    monkeypatch.setattr(document_folder, "locate_document_root", no_drive)

    def confirm(_parent, _title, text, *_args):
        assert "Not added: 900 INBOX/Scans/stale.pdf" in text
        (nested / "changed.pdf").write_bytes(b"new during confirmation")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    window = shell(tmp_path, None, client)
    try:
        monkeypatch.setattr(window, "with_document_root", lambda *_: pytest.fail("Inbox should not need a mapped root"))
        window.navigation.buttons["document_management"].click()
        page = window.stack.currentWidget()
        assert isinstance(page, DocumentManagementPage)
        wait_for(app, lambda: not page.busy)
        assert page.folder.root_path is None and not page.folder.open_button.isVisibleTo(page)
        assert page.tabs.tabText(0) == "Document Inbox (3)"
        inbox = page.inbox
        assert page.tabs.currentWidget() is inbox and inbox.isEnabled()
        inbox.kind.setCurrentText("Purchase Order")
        inbox.kind.setCurrentText("Contact")
        wait_for(app, lambda: not inbox.busy)
        assert inbox.records.count() == 1 and "(inactive)" in inbox.records.item(0).text()
        inbox.records.setCurrentRow(0)
        inbox.files.selectAll()
        (nested / "stale.pdf").write_bytes(b"new before filing")
        inbox.file_button.click()
        wait_for(app, lambda: not inbox.busy)
        assert inbox.status.text().startswith("Filed 2 file(s)") and page.tabs.tabText(0) == "Document Inbox (2)"
        assert {inbox.files.topLevelItem(i).text(0) for i in range(inbox.files.topLevelItemCount())} == {
            "Scans/stale.pdf", "Scans/changed.pdf",
        }
        assert len(warnings) == 2 and "Not added" in warnings[0] and "Could not remove" in warnings[1]
        assert (nested / "stale.pdf").read_bytes() == b"new before filing"
        assert (nested / "changed.pdf").read_bytes() == b"new during confirmation"
        destination = root / "100 CUSTOMERS" / "OLD - Former Supplier"
        assert {p.name: p.read_bytes() for p in destination.glob("*.pdf")} == {
            "changed.pdf": b"original", "stable.pdf": b"original",
        }
    finally:
        close_when_idle(app, window)


def test_document_management_only_reviews_on_request_and_keeps_a_failed_review_due(
    app, workspace, tmp_path, monkeypatch,
):
    server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    root_id = read_root_marker(root).root_id
    scans = []
    scan = client.cleanup_folders

    def unavailable():
        scans.append(True)
        raise ApiError("Cannot check folders")

    monkeypatch.setattr(client, "cleanup_folders", unavailable)
    window = shell(tmp_path, server, client)
    window.resize(1000, 600)
    window.show()
    try:
        window.navigation.buttons["document_management"].click()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        assert page.folder.isVisible() and page.inbox.isVisible() and not page.cleanup.isVisible()
        assert not scans and reminder_due(root_id)
        assert page.minimumSizeHint().width() <= page.width()
        window.show_cleanup_notice()
        page.tabs.setCurrentWidget(page.cleanup)
        wait_for(app, lambda: not page.busy)
        assert scans == [True] and "Cannot check folders" in page.cleanup.status.text()
        assert reminder_due(root_id) and window.cleanup_notice is not None
        assert page.folder.isVisible() and page.cleanup.contents.isVisible() and not page.inbox.isVisible()
        monkeypatch.setattr(client, "cleanup_folders", scan)
        page.cleanup.refresh()
        wait_for(app, lambda: not page.busy)
        assert window.cleanup_notice is None and not reminder_due(root_id)
    finally:
        close_when_idle(app, window)


def test_view_only_inbox_cannot_file_or_upload(app, workspace, tmp_path):
    _server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    (root / "900 INBOX" / "scan.pdf").write_bytes(b"scan")
    access = Access(permissions=role_template("auditor").permissions)
    page = DocumentManagementPage(client, access, "Server", None, server=True)
    try:
        wait_for(app, lambda: not page.busy)
        assert page.inbox.files.topLevelItemCount() == 1
        assert not page.inbox.acceptDrops() and not page.inbox.file_button.isEnabled()
        assert page.cleanup is None
    finally:
        page.close()


def test_cleanup_only_role_must_request_a_review_even_when_cleanup_is_the_first_tab(app, workspace, tmp_path):
    _server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    root_id = read_root_marker(root).root_id
    access = Access(permissions=role_template("admin").permissions - {PRICES_PERMISSION})
    page = DocumentManagementPage(client, access, "Server", None, server=True)
    try:
        wait_for(app, lambda: not page.busy)
        assert page.inbox is None and page.tabs.currentWidget() is page.cleanup
        assert reminder_due(root_id)
        page.review_cleanup()
        wait_for(app, lambda: not page.busy)
        assert not reminder_due(root_id)
    finally:
        page.close()


def test_folder_cleanup_renames_orphans_and_settles_the_monthly_reminder(app, workspace, tmp_path, answers, monkeypatch):
    server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    orphan = root / "100 CUSTOMERS" / "Example Co" / "PARTS" / "EX-9" / "REV A"
    orphan.mkdir(parents=True)
    (orphan / "drawing.pdf").write_bytes(b"%PDF")
    window = shell(tmp_path, server, client)
    try:
        window.check_folder_cleanup()
        wait_for(app, lambda: window.cleanup_notice is not None)

        review = next(b for b in window.cleanup_notice.findChildren(QPushButton) if b.text() == "Review Folders...")
        review.click()
        page = window.stack.currentWidget()
        wait_for(app, lambda: not page.busy)
        cleanup = page.cleanup
        assert page.tabs.currentWidget() is cleanup and window.cleanup_notice is None
        assert [candidate.status for candidate in cleanup.candidates] == ["ORPHANED / review only"]
        infos = []
        monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: infos.append(text))
        cleanup.delete_all()
        assert infos == ["No eligible folders selected."]
        cleanup.table.topLevelItem(0).setSelected(True)
        details = cleanup.contents.toPlainText().splitlines()
        assert details[:2] == ["100 CUSTOMERS/Example Co/PARTS/EX-9/REV A", "1 file, 4 B"]
        assert details[-1] == "drawing.pdf" and cleanup.contents.isReadOnly()
        answers.append(True)
        cleanup.rename_selected()
        wait_for(app, lambda: not cleanup.busy)
        assert infos[1:] == ["Renamed/flagged 1 of 1 folders."]
        assert not cleanup.contents.toPlainText()
        assert (orphan.parent / "ORPHANED - REV A").is_dir() and not orphan.exists()
        assert not reminder_due(read_root_marker(root).root_id)
    finally:
        close_when_idle(app, window)


def test_folder_cleanup_deletes_only_after_typing_delete(app, workspace, monkeypatch):
    _server, client = workspace
    cleanup = FolderCleanup(client)
    eligible = [CleanupFolder("100 CUSTOMERS/Old", "part", True, "Deleted part", "", "2026-01-01", 0, 0, (), "a" * 64)]
    blocked = CleanupFolder("Archive", "", False, "Blocked / review only", "In use", "2026-02-01", 0, 0, (), "")
    applied = []
    monkeypatch.setattr(cleanup, "_apply", lambda chosen, rename: applied.append((chosen, rename)))
    try:
        cleanup.show_candidates([*eligible, blocked])
        cleanup.table.selectAll()
        assert "2 folders selected" in cleanup.contents.toPlainText()
        monkeypatch.setattr(QInputDialog, "getText", lambda *_args: ("delete", True))
        cleanup.delete_all()
        assert applied == []
        monkeypatch.setattr(QInputDialog, "getText", lambda *_args: ("DELETE", True))
        cleanup.delete_all()
        assert applied == [(eligible, False)]
    finally:
        cleanup.close()


def test_folder_cleanup_rebuilds_one_orphan_as_a_blank_part(app, workspace, tmp_path, monkeypatch):
    _server, client = workspace
    CustomerStore.save(Customer(name="Example Co", customer_code="EX"), as_new=True)
    root = document_store.setup_document_root(tmp_path / "ERP")
    flagged = root / "100 CUSTOMERS" / "EX - Example Co" / "PARTS" / "EX-9" / "ORPHANED - REV A"
    (flagged / "DRAWINGS").mkdir(parents=True)
    (flagged / "DRAWINGS" / "drawing.pdf").write_bytes(b"%PDF")
    page = DocumentManagementPage(client, FULL_ACCESS, "Test", None, server=True)
    infos = []
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: infos.append(text))
    shown = []

    def accept(rebuild):
        shown.append((rebuild.part_number.text(), rebuild.revision.text()))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(RebuildPartDialog, "exec", accept)
    try:
        wait_for(app, lambda: not page.busy)
        cleanup = page.cleanup
        page.tabs.setCurrentWidget(cleanup)
        wait_for(app, lambda: not page.busy)
        cleanup.rebuild_selected()
        assert infos == ["Select one row marked ORPHANED / review only to rebuild as a part."] and shown == []
        cleanup.table.topLevelItem(0).setSelected(True)
        cleanup.rebuild_selected()
        wait_for(app, lambda: infos[1:])
        assert shown == [("EX-9", "A")]
        assert infos[1] == "Rebuilt part EX-9 rev A. Open it in Part Builder to fill in its details."
        assert cleanup.candidates == [] and not flagged.exists()
        part_id = PartBuildStore.find_id("Example Co", "EX-9", "A")
        assert part_id
        drawing, = list_record_files(client, DRAWINGS, part_id).files
        assert drawing.path == "100 CUSTOMERS/EX - Example Co/PARTS/EX-9/REV A/DRAWINGS/drawing.pdf"
        page.tabs.setCurrentWidget(page.inbox)
        wait_for(app, lambda: not page.busy)
        assert page.inbox.records.count() == 1 and "EX-9" in page.inbox.records.item(0).text()
    finally:
        page.close()
