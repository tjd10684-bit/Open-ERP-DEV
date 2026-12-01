import json
import tkinter as tk

import pytest

from customer_registry import gui
from customer_registry.persistence import CustomerStore
from qms_common import database, session
from qms_common.database import create_database_file


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "contacts.sqlite3"))
    root = tk.Tk()
    root.withdraw()
    screen = gui.CustomerRegistryFrame(root)
    yield screen
    root.destroy()


def test_untouched_screen_has_no_session_autosave(frame):
    assert session.autosave(frame) is None


def test_loaded_existing_record_has_no_session_autosave(frame):
    frame.name_var.set("Existing Co")
    assert frame._save_customer()
    saved_id = frame.customer.entity_id

    frame._new_customer()
    frame.tree.selection_set(saved_id)
    frame._on_select()

    assert session.autosave(frame) is None


def test_valid_session_edit_saves_and_persists(frame):
    frame.name_var.set("Session Co")
    assert frame._save_customer()
    saved_id = frame.customer.entity_id

    frame.phone_var.set("555-0100")
    result = session.autosave(frame)

    assert result is not None
    assert result.status == "saved"
    assert CustomerStore.load(saved_id).phone == "555-0100"
    assert not frame.has_unsaved_changes()


def test_invalid_session_edit_keeps_json_draft_and_restores(frame):
    frame.name_var.set("Draft Co")
    frame.is_customer_var.set(False)
    frame.is_supplier_var.set(False)

    result = session.autosave(frame)

    assert result is not None
    assert result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame.session_restore(draft)
    assert frame.name_var.get() == "Draft Co"
    assert not frame.is_customer_var.get()
    assert not frame.is_supplier_var.get()
    assert frame.has_unsaved_changes()
