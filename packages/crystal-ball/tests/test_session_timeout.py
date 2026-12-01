import json
import tkinter as tk

import pytest

from crystal_ball import gui
from crystal_ball.persistence import CrystalBallStore
from qms_common import database, session
from qms_common.database import create_database_file


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", create_database_file(tmp_path / "crystal.sqlite3"))
    CrystalBallStore.save_part_info("Acme", "CB-100", "A", "Paint", "Original")
    root = tk.Tk()
    root.withdraw()
    screen = gui.CrystalBallFrame(root)
    yield screen
    root.destroy()


def _part(screen):
    return next(part for part in screen._parts if part.part_number == "CB-100")


def _open_info_editor(screen):
    part = _part(screen)
    return screen._open_editor(
        "info",
        "Edit Part Info",
        f"{part.customer} - {part.part_number}",
        (("Treatment", part.treatment), ("Notes", part.notes)),
        key=part.key,
        wait=False,
    )


def _close_editor(screen):
    if screen._active_editor is not None:
        screen._close_active_editor()


def test_untouched_screen_has_no_session_autosave(frame):
    assert session.autosave(frame) is None


def test_loaded_existing_editor_has_no_session_autosave(frame):
    _open_info_editor(frame)
    try:
        assert session.autosave(frame) is None
    finally:
        _close_editor(frame)


def test_valid_session_edit_saves_and_persists(frame):
    dialog = _open_info_editor(frame)
    dialog._vars["Treatment"].set("Anodize")

    result = session.autosave(frame)

    assert result is not None
    assert result.status == "saved"
    part = next(part for part in CrystalBallStore.load_parts() if part.part_number == "CB-100")
    assert part.treatment == "Anodize"
    assert not frame.has_unsaved_changes()


def test_invalid_session_add_keeps_json_draft_and_restores(frame):
    dialog = frame._open_editor(
        "add",
        "Add Part",
        "Add a part with no PO Builder orders yet.",
        (("Customer", "Acme"), ("Part #", ""), ("Rev", ""), ("Treatment", ""), ("Notes", "")),
        wait=False,
    )
    dialog._vars["Treatment"].set("Raw draft")

    result = session.autosave(frame)

    assert result is not None
    assert result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame.session_restore(draft)
    restored = frame._active_editor["dialog"]
    assert restored._vars["Customer"].get() == "Acme"
    assert restored._vars["Treatment"].get() == "Raw draft"
    assert frame.has_unsaved_changes()
    _close_editor(frame)
