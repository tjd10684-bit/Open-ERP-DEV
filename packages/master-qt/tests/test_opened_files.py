"""Opened copies of stored files: Open downloads a private copy, changes are offered back, and copies are
tidied once nothing in them needs sending."""

import json
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_qt import document_panel, opened_files
from master_qt.document_panel import DocumentPanel, file_documents
from master_qt.po_builder import CUSTOMER_DOCUMENTS
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import create_database_file
from qms_common.document_store import file_sha256


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if condition():
            break
        if time.monotonic() > deadline:
            pytest.fail("The opened copies did not settle")
        time.sleep(0.01)


@pytest.fixture
def stored(app, tmp_path, monkeypatch):
    """A PO with notice.pdf on file, its documents panel and the document folder, served locally."""
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "files.sqlite3"))
    root = document_store.setup_document_root(tmp_path / "Documents")
    CustomerStore.save(Customer(name="PO Customer", customer_code="PC"))
    order = PurchaseOrder(po_number="PO-950", customer="PO Customer", date_received="2027-01-05")
    PurchaseOrderStore.save(order)
    source = tmp_path / "notice.pdf"
    source.write_bytes(b"first version")
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        assert file_documents(client, CUSTOMER_DOCUMENTS, order.entity_id, [source]) == ([], "")
        panel = DocumentPanel(client, CUSTOMER_DOCUMENTS)
        panel.set_record(order.entity_id)
        wait_for(app, lambda: not panel.busy and panel.list.rowCount() == 1)
        try:
            yield client, panel, root
        finally:
            panel.deleteLater()


def open_first(app, panel, monkeypatch):
    opened = []
    monkeypatch.setattr(document_panel, "open_document", lambda _parent, _title, path: opened.append(path))
    panel.list.selectRow(0)
    panel.open_selected()
    wait_for(app, lambda: opened and not panel.busy)
    return opened[0]


def test_open_makes_a_private_copy_and_send_back_updates_the_stored_file(app, stored, tmp_path, monkeypatch):
    client, panel, root = stored
    entry = panel.entries[0]
    local = open_first(app, panel, monkeypatch)
    assert local.parent.parent == tmp_path / "opened-files" and local.read_bytes() == b"first version"
    local.write_bytes(b"edited on this computer")
    asked = []
    monkeypatch.setattr(
        opened_files, "choose_button",
        lambda _parent, _title, text, _choices, *, escape: asked.append(text) or opened_files.SEND,
    )
    copies = opened_files.tracker()

    copies.check(panel)
    wait_for(app, lambda: asked and not copies._offering and not panel.busy)

    assert root.joinpath(*entry.path.split("/")).read_bytes() == b"edited on this computer"
    assert "notice.pdf was changed on this computer" in asked[0]
    # Sent and unchanged since: nothing more to offer, and Open reuses the same copy.
    copies.check(panel)
    wait_for(app, lambda: not copies._offering)
    assert len(asked) == 1
    assert open_first(app, panel, monkeypatch) == local


def test_send_back_adds_a_new_file_when_someone_else_changed_the_stored_one(app, stored, tmp_path, monkeypatch):
    client, panel, root = stored
    entry = panel.entries[0]
    local = open_first(app, panel, monkeypatch)
    theirs = tmp_path / "theirs.pdf"
    theirs.write_bytes(b"someone else's version")
    client.replace_file(entry.path, theirs, client.file_info(entry.path).sha256)
    local.write_bytes(b"my version")
    asked, told = [], []
    monkeypatch.setattr(
        opened_files, "choose_button",
        lambda _parent, _title, text, _choices, *, escape: asked.append(text) or opened_files.ADD_NEW,
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *args: told.append(args[2]))

    panel.buttons["Send Back Changes"].click()
    wait_for(app, lambda: told and not panel.busy)

    # Send Back Changes sends without asking first; only the conflict needs an answer.
    assert len(asked) == 1 and "changed in Open ERP by someone else" in asked[0]
    assert told == ["Sent back:\n\nnotice-02.pdf (added as a new file)"]
    assert sorted(item.name for item in panel.entries) == ["notice-02.pdf", "notice.pdf"]
    folder = root.joinpath(*entry.path.split("/")[:-1])
    assert (folder / "notice.pdf").read_bytes() == b"someone else's version"
    assert (folder / "notice-02.pdf").read_bytes() == b"my version"


def test_tidy_removes_only_old_copies_with_nothing_to_send(tmp_path):
    home = tmp_path / "opened"
    original = tmp_path / "original.pdf"
    original.write_bytes(b"stored")
    stored_sha = file_sha256(original)

    def copy(name, content=b"stored", discarded=False):
        folder = home / name
        folder.mkdir(parents=True)
        (folder / "part.pdf").write_bytes(content)
        marker = {"path": "ORDERS/part.pdf", "name": "part.pdf", "sha256": stored_sha, "discarded": discarded}
        (folder / opened_files.MARKER).write_text(json.dumps(marker), encoding="utf-8")
        return folder

    copy("unchanged")
    copy("changed", b"edited")
    copy("discarded", b"edited", discarded=True)
    tracked = copy("tracked")
    recent = copy("recent")
    (home / "unfinished").mkdir()
    later = time.time() + opened_files.TIDY_AFTER + 60
    os.utime(recent / opened_files.MARKER, (later, later))

    removed = opened_files.tidy(home, {tracked}, now=later)

    assert sorted(folder.name for folder in removed) == ["discarded", "unchanged", "unfinished"]
    assert sorted(folder.name for folder in home.iterdir()) == ["changed", "recent", "tracked"]


def test_closing_lists_the_workspaces_unsent_copies(app, tmp_path, monkeypatch):
    client, other_client = object(), object()
    copies = opened_files.OpenedFiles(tmp_path / "opened")
    wait_for(app, lambda: not copies.busy)
    for name, owner in (("mine.pdf", client), ("theirs.pdf", other_client)):
        local = tmp_path / name
        local.write_bytes(b"stored")
        copies.track(opened_files.OpenedCopy(owner, f"ORDERS/{name}", local, file_sha256(local), opened_files.stamp_of(local)))
        local.write_bytes(b"edited here")
    answers = iter([opened_files.CANCEL, opened_files.CLOSE_ANYWAY])
    asked = []
    monkeypatch.setattr(
        opened_files, "choose_button",
        lambda _parent, title, text, _choices, *, escape: asked.append((title, text, escape)) or next(answers),
    )

    assert not copies.confirm_close(None, client)
    assert copies.confirm_close(None, client)

    title, text, escape = asked[0]
    assert (title, escape) == ("Unsent Changes", opened_files.CANCEL)
    assert "mine.pdf" in text and "theirs.pdf" not in text
    copies.forget(client)
    assert copies.confirm_close(None, client) and len(asked) == 2
    copies.deleteLater()
