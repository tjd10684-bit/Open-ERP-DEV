import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from master_front_end.access import FULL_ACCESS
from master_qt import opening
from master_qt.connection import WorkspaceSession
from master_qt.document_folder import DocumentFolderDialog
from master_qt.document_inbox import DocumentInboxDialog
from master_qt.folder_cleanup import FolderCleanupDialog, scan
from master_qt.shell import MasterQtShell
from part_builder.folder_cleanup import CleanupCandidate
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


def test_document_folder_sets_up_finds_and_relocates_the_root(app, workspace, tmp_path, opened, answers, monkeypatch):
    _server, client = workspace
    registry = DocumentRootRegistry(tmp_path / "roots.json")
    dialog = DocumentFolderDialog(None, client, "workspace.sqlite3", tmp_path / "workspace.sqlite3", registry)
    try:
        wait_for(app, lambda: dialog.loaded)
        assert dialog.status.text().startswith("Not set up.")
        assert dialog.setup_button.isVisibleTo(dialog) and not dialog.locate_button.isVisibleTo(dialog)
        folder = tmp_path / "ERP Documents"
        dialog.folder.setText(str(folder))
        answers.append(True)
        dialog.set_up()
        wait_for(app, lambda: dialog.root_path is not None)
        assert dialog.status.text() == f"Found on this computer at:\n{folder.resolve()}"
        assert read_root_marker(folder) is not None and (folder / "900 INBOX").is_dir()
        dialog.open_folder()
        assert opened == [folder.resolve()]

        # Moved on this computer: the root is not found until it is located again.
        moved = folder.rename(tmp_path / "Moved Documents")
        dialog.refresh()
        wait_for(app, lambda: not dialog.busy)
        assert "'ERP Documents' was not found" in dialog.status.text() and dialog.search_button.isVisibleTo(dialog)
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(moved))
        dialog.locate()
        wait_for(app, lambda: dialog.root_path is not None)
        assert dialog.root_path == moved.resolve() and client.document_root_setting().name == "Moved Documents"

        # An unmarked folder is only adopted after the user confirms it is the document folder.
        unmarked = tmp_path / "Restored Copy"
        unmarked.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(unmarked))
        answers.append(False)
        dialog.locate()
        wait_for(app, lambda: not dialog.busy and not answers)
        assert read_root_marker(unmarked) is None and dialog.root_path == moved.resolve()
    finally:
        dialog.close()


def test_server_document_folder_only_finds_the_folder_the_server_pc_set_up(app, workspace, tmp_path, monkeypatch):
    _server, client = workspace
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
    this_computer = DocumentRootRegistry(tmp_path / "pc2" / "roots.json")
    dialog = DocumentFolderDialog(None, client, "operator | https://shop.example", None, this_computer, server=True)
    try:
        wait_for(app, lambda: dialog.loaded)
        assert dialog.status.text() == (
            "Not set up. The document folder is set up on the server PC "
            "(python -m erp_api.server_pilot --document-folder)."
        )
        for control in (dialog.folder, dialog.browse_button, dialog.setup_button, dialog.locate_button):
            assert not control.isVisibleTo(dialog)

        root = document_store.setup_document_root(tmp_path / "Batch D Server Documents")
        mapped = root.rename(tmp_path / "Mapped Drive Z")
        dialog.refresh()
        wait_for(app, lambda: not dialog.busy)
        assert "'Batch D Server Documents' was not found" in dialog.status.text()
        assert dialog.locate_button.isVisibleTo(dialog) and not dialog.setup_button.isVisibleTo(dialog)

        # An unmarked folder is refused outright; a server PC's folder is never marked from a desktop.
        unmarked = tmp_path / "Some Other Folder"
        unmarked.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(unmarked))
        dialog.locate()
        wait_for(app, lambda: errors)
        assert "the server PC set up" in errors[0] and read_root_marker(unmarked) is None

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(mapped))
        dialog.locate()
        wait_for(app, lambda: dialog.root_path is not None)
        assert dialog.root_path == mapped.resolve()
        assert client.document_root_setting().name == "Batch D Server Documents"
    finally:
        dialog.close()


def test_open_document_folder_offers_setup_until_one_exists(app, workspace, tmp_path, opened, answers, monkeypatch):
    server, client = workspace
    shown = []
    window = shell(tmp_path, server, client)
    try:
        monkeypatch.setattr(window, "show_document_folder", lambda: shown.append(True))
        answers.append(True)
        window.open_document_folder()
        wait_for(app, lambda: shown)
        assert opened == []
        root = document_store.setup_document_root(tmp_path / "ERP")
        window.open_document_folder()
        wait_for(app, lambda: opened)
        assert opened == [root]
    finally:
        window.close()


def test_document_inbox_collects_and_files_into_a_part_folder(app, workspace, tmp_path, answers, monkeypatch):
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
    dialog = DocumentInboxDialog(None, client, root)
    try:
        dialog.collect([drawing, tmp_path])
        assert warnings == [f"{tmp_path.name} is a folder; add the files inside it."]
        assert dialog.files.topLevelItemCount() == 1 and drawing.exists()
        wait_for(app, lambda: dialog.records.count() == 1)
        dialog.search.setText("missing")
        assert dialog.records.count() == 0
        dialog.search.clear()
        dialog.records.setCurrentRow(0)
        dialog.files.topLevelItem(0).setSelected(True)
        answers.append(True)
        dialog.file_selected()
        wait_for(app, lambda: dialog.status.text().startswith("Filed 1 file(s)") or errors)
        assert errors == [] and dialog.files.topLevelItemCount() == 0
        filed = list(root.rglob("EX-200 drawing.pdf"))
        assert len(filed) == 1 and "EX-200" in str(filed[0].relative_to(root))
    finally:
        dialog.close()


def test_folder_cleanup_renames_orphans_and_settles_the_monthly_reminder(app, workspace, tmp_path, answers, monkeypatch):
    server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    orphan = root / "100 CUSTOMERS" / "Example Co" / "PARTS" / "EX-9" / "REV A"
    orphan.mkdir(parents=True)
    window = shell(tmp_path, server, client)
    try:
        window.check_folder_cleanup()
        wait_for(app, lambda: window.cleanup_notice is not None)

        def review(self):
            assert [candidate.status for candidate in self.candidates] == ["ORPHANED / review only"]
            infos = []
            monkeypatch.setattr(QMessageBox, "information", lambda _parent, _title, text: infos.append(text))
            self.delete_all()
            assert infos == ["No eligible folders selected."]
            self.table.topLevelItem(0).setSelected(True)
            answers.append(True)
            self.rename_selected()
            wait_for(app, lambda: infos[1:])
            assert infos[1] == "Renamed/flagged 1 of 1 folders."
            return 0

        monkeypatch.setattr(FolderCleanupDialog, "exec", review)
        window.show_folder_cleanup()
        wait_for(app, lambda: window.cleanup_notice is None and not window.busy)
        assert (orphan.parent / "ORPHANED - REV A").is_dir() and not orphan.exists()
        assert not reminder_due(read_root_marker(root).root_id)
    finally:
        window.close()


def test_folder_cleanup_deletes_only_after_typing_delete(app, workspace, tmp_path, monkeypatch):
    _server, client = workspace
    root = document_store.setup_document_root(tmp_path / "ERP")
    dialog = FolderCleanupDialog(None, client, root, scan(client, root))
    eligible = [CleanupCandidate(root / "100 CUSTOMERS" / "Old", read_root_marker(root).root_id, "part", True)]
    applied = []
    monkeypatch.setattr(dialog, "_apply", lambda chosen, rename: applied.append((chosen, rename)))
    try:
        monkeypatch.setattr(QInputDialog, "getText", lambda *_args: ("delete", True))
        dialog._delete(eligible)
        assert applied == []
        monkeypatch.setattr(QInputDialog, "getText", lambda *_args: ("DELETE", True))
        dialog._delete(eligible)
        assert applied == [(eligible, False)]
    finally:
        dialog.close()
