import tkinter as tk
from datetime import date

import pytest

from inspection_tools import db
from inspection_tools.gui import InspectionToolsTab, sort_tools


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr("inspection_tools.reference_data.get_app_root", lambda: tmp_path)
    database_path = db.create_database_file(tmp_path / "tools.db")
    db.configure_database(database_path)
    root = tk.Tk()
    root.withdraw()
    screen = InspectionToolsTab(root)
    yield screen
    root.destroy()


def _add_tool(name, category, asset_tag=None, due=None, range_min=None):
    with db.open_connection() as connection:
        return db.add_tool(
            connection,
            {
                "name": name,
                "category": category,
                "manufacturer": None,
                "model": None,
                "serial_number": None,
                "asset_tag": asset_tag,
                "description": None,
                "calibration_interval_days": None,
                "last_calibrated_on": None,
                "next_calibration_due_on": due,
                "status": "serviceable",
                "range_min": range_min,
                "range_max": None if range_min is None else range_min + 1,
                "range_unit": None if range_min is None else "in",
            },
        )


def _names(frame):
    return [frame.tree.set(iid, "name") for iid in frame.tree.get_children()]


def test_asset_tags_sort_naturally_with_blanks_last(frame):
    _add_tool("A", "Caliper", "IT-10")
    _add_tool("B", "Micrometer", "IT-2")
    _add_tool("C", "Caliper", None)
    _add_tool("D", "Gauge", "it-1")
    frame.refresh_tools()

    assert _names(frame) == ["A", "B", "C", "D"]
    frame.sort_by("asset_tag")
    assert _names(frame) == ["D", "B", "A", "C"]
    assert frame.tree.heading("asset_tag", "text") == "Asset Tag \u25b2"
    assert frame.tree.heading("name", "text") == "Name"
    frame.sort_by("asset_tag")
    assert _names(frame) == ["A", "B", "D", "C"]
    assert frame.tree.heading("asset_tag", "text") == "Asset Tag \u25bc"


def test_category_sort_survives_refresh_and_keeps_selection(frame):
    _add_tool("Zeta", "Caliper")
    beta = _add_tool("Beta", "Micrometer")
    _add_tool("Alpha", "Caliper")
    frame.refresh_tools()
    frame.tree.selection_set(str(beta.id))

    frame.sort_by("category")
    assert _names(frame) == ["Alpha", "Zeta", "Beta"]
    frame.refresh_tools()
    assert _names(frame) == ["Alpha", "Zeta", "Beta"]
    assert frame.tree.selection() == (str(beta.id),)


def test_dates_and_ranges_sort_by_value(frame):
    _add_tool("Late", "Gauge", due=date(2027, 1, 5), range_min=10.0)
    _add_tool("None", "Gauge")
    _add_tool("Early", "Gauge", due=date(2026, 3, 1), range_min=2.0)
    frame.refresh_tools()
    tools = list(frame.tools_by_id.values())

    assert [t.name for t in sort_tools(tools, "calibration_due")] == ["Early", "Late", "None"]
    assert [t.name for t in sort_tools(tools, "calibration_due", True)] == ["Late", "Early", "None"]
    assert [t.name for t in sort_tools(tools, "range")] == ["Early", "Late", "None"]
