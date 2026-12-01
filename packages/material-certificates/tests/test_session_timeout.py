"""Session timeout: unattended save and draft recovery for certificates."""

import json
import tkinter as tk

import pytest

from material_certificates import gui
from material_certificates.persistence import CertificateStore
from qms_common import database, document_store
from qms_common.session import autosave


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    db = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", db)
    document_store.setup_document_root(tmp_path / "ERP", database_path=db)
    root = tk.Tk()
    root.withdraw()
    screen = gui.CertificateRegistryFrame(root)
    yield screen, [], []
    root.destroy()


def test_new_certificate_without_pdf_becomes_draft_and_restores(frame):
    screen, _errors, _infos = frame
    assert autosave(screen) is None
    screen.variables["cert_number"].set("C-9")
    screen.variables["notes"].set("waiting on PDF")

    result = autosave(screen)

    assert result.status == "draft" and "Select a PDF certificate." in result.reason
    assert CertificateStore.list_records() == []
    screen.display(None)
    screen.session_restore(json.loads(json.dumps(result.draft)))
    assert screen.variables["cert_number"].get() == "C-9"
    assert screen.variables["notes"].get() == "waiting on PDF"
    assert screen.has_unsaved_changes()


def test_existing_certificate_edits_save_unattended(frame, tmp_path):
    screen, _errors, _infos = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    screen.variables["cert_number"].set("C-1")
    screen.file.set_path(source)
    screen.save()
    entity_id = screen.current.entity_id
    screen.variables["material"].set("6061")
    screen.is_finished.set(True)

    result = autosave(screen)

    assert result.status == "saved"
    stored = CertificateStore.load(entity_id)
    assert (stored.material, stored.is_finished) == ("6061", True)


def test_draft_for_existing_certificate_reloads_record(frame, tmp_path):
    screen, _errors, _infos = frame
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    screen.variables["cert_number"].set("C-2")
    screen.file.set_path(source)
    screen.save()
    entity_id = screen.current.entity_id
    screen.variables["supplier"].set("Draft Supplier")
    draft = json.loads(json.dumps(screen.session_draft()))
    screen.display(None)

    screen.session_restore(draft)

    assert screen.current.entity_id == entity_id
    assert screen.variables["supplier"].get() == "Draft Supplier"
    assert screen.path.get() == str(CertificateStore.pdf(screen.current))
    assert screen.has_unsaved_changes()
