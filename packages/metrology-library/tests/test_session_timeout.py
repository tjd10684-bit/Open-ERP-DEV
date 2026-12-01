import json
import tkinter as tk

import pytest

from inspection_tools import db
from inspection_tools.gui import InspectionToolsTab
from qms_common import session


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr("inspection_tools.reference_data.get_app_root", lambda: tmp_path)
    database_path = db.create_database_file(tmp_path / "tools.db")
    db.configure_database(database_path)
    root = tk.Tk()
    root.withdraw()
    screen = InspectionToolsTab(root)
    yield screen
    if screen._active_editor is not None:
        screen._close_active_editor()
    root.destroy()


def _add_tool(name="Caliper"):
    with db.open_connection() as connection:
        return db.add_tool(
            connection,
            {
                "name": name,
                "category": "Measuring",
                "manufacturer": None,
                "model": None,
                "serial_number": "SN-1",
                "asset_tag": None,
                "description": None,
                "calibration_interval_days": None,
                "last_calibrated_on": None,
                "next_calibration_due_on": None,
                "status": "serviceable",
                "range_min": None,
                "range_max": None,
                "range_unit": None,
            },
        )


def test_untouched_screen_has_no_session_autosave(frame):
    assert session.autosave(frame) is None


def test_loaded_existing_tool_editor_has_no_session_autosave(frame):
    tool = _add_tool()
    frame.refresh_tools()
    frame.open_edit_dialog(tool, wait=False)

    assert session.autosave(frame) is None


def test_valid_session_edit_saves_and_persists(frame):
    tool = _add_tool()
    frame.refresh_tools()
    frame.open_edit_dialog(tool, wait=False)
    frame._write_tool_editor_values(frame._active_editor, {"name": "Digital Caliper"})

    result = session.autosave(frame)

    assert result is not None
    assert result.status == "saved"
    with db.open_connection() as connection:
        updated = db.get_tool(connection, tool.id)
    assert updated.name == "Digital Caliper"
    assert not frame.has_unsaved_changes()


def test_invalid_session_add_keeps_json_draft_and_restores(frame):
    frame.open_add_dialog(wait=False)
    frame._write_tool_editor_values(
        frame._active_editor,
        {"name": "Draft Tool", "category": "Measuring", "calibration_interval_days": "abc"},
    )

    result = session.autosave(frame)

    assert result is not None
    assert result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame.session_restore(draft)
    values = frame._tool_editor_values()
    assert values["name"] == "Draft Tool"
    assert values["calibration_interval_days"] == "abc"
    assert frame.has_unsaved_changes()
