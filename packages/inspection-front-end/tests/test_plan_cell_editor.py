"""The Inspection Plan's in-cell editors: a list must open on the first click and stay open."""

import tkinter as tk

import pytest

from inspection_front_end.gui import plan_setup
from qms_common import database


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "plan.sqlite3"))
    monkeypatch.setattr(plan_setup, "load_inspection_method_options", lambda: ["Caliper", "OD Micrometer"])
    root = tk.Tk()
    root.geometry("1200x500+0+0")
    frame = plan_setup.PlanSetupFrame(root)
    frame.pack(fill="both", expand=True)
    item = frame.tree.insert("", "end", values=(1, 0.75, 0.002, 0.0, "direct", "Bore", "in", "", ""))
    root.update()
    yield frame, item
    root.destroy()


def _popdown_shown(combo):
    popdown = combo.tk.call("ttk::combobox::PopdownWindow", str(combo))
    return bool(int(combo.tk.call("winfo", "ismapped", popdown)))


def _settle(frame):
    for _ in range(3):
        frame.update()


def test_readonly_list_opens_at_once_and_survives_the_focus_move(frame):
    frame, item = frame
    frame.open_cell_editor(item, "units")
    _settle(frame)
    combo = frame._cell_editor[0]

    # The popdown list holds the focus while it is open; the editor must not close under it.
    assert _popdown_shown(combo)
    assert str(frame.tk.call("focus")).startswith(str(combo))
    assert combo.winfo_exists() and frame._cell_editor is not None

    combo.set("mm")
    combo.event_generate("<<ComboboxSelected>>")
    _settle(frame)
    assert frame._cell_editor is None and not combo.winfo_exists()
    assert frame.tree.set(item, "units") == "mm"


def test_method_list_posts_without_closing_and_saves_the_choice(frame):
    frame, item = frame
    frame.open_cell_editor(item, "inspection_method")
    _settle(frame)
    combo = frame._cell_editor[0]
    assert list(combo["values"]) == ["Caliper", "OD Micrometer"]

    combo.tk.call("ttk::combobox::Post", str(combo))
    _settle(frame)
    assert _popdown_shown(combo) and frame._cell_editor is not None

    combo.set("OD Micrometer")
    combo.event_generate("<<ComboboxSelected>>")
    _settle(frame)
    assert frame.tree.set(item, "inspection_method") == "OD Micrometer"


def test_escape_discards_and_a_new_cell_replaces_the_old_editor(frame):
    frame, item = frame
    frame.open_cell_editor(item, "description")
    _settle(frame)
    entry = frame._cell_editor[0]
    entry.delete(0, "end")
    entry.insert(0, "Typo")
    entry.focus_force()
    _settle(frame)
    entry.event_generate("<Escape>")
    _settle(frame)
    assert frame.tree.set(item, "description") == "Bore" and not entry.winfo_exists()

    frame.open_cell_editor(item, "nominal")
    first = frame._cell_editor[0]
    frame.open_cell_editor(item, "description")
    assert not first.winfo_exists()
    assert len([child for child in frame.tree.winfo_children() if child.winfo_exists()]) == 1


def test_saving_the_plan_keeps_a_value_still_being_typed(frame):
    frame, item = frame
    frame.open_cell_editor(item, "description")
    entry = frame._cell_editor[0]
    entry.delete(0, "end")
    entry.insert(0, "Through bore")
    assert frame.get_balloons_from_tree()[0]["description"] == "Through bore"
    assert frame._cell_editor is None


def test_legacy_plan_editor_preserves_callouts_and_offset_limits(frame):
    from inspection_front_end.modules.excel_storage import Characteristic

    editor, _ = frame
    original = Characteristic(1, nominal=25, plus_tolerance=-.007, minus_tolerance=.020,
                              drawing_callout="Ø25 g6", units="mm")
    editor._show_characteristics([original])
    assert editor.get_current_plan().characteristics == [original]


def test_only_attribute_checks_may_leave_nominal_and_tolerances_blank(frame):
    frame, item = frame
    frame.tree.insert("", "end", values=(2, "", "", "", "visual", "Marked GO", "", "", ""))
    frame.tree.insert("", "end", values=(3, "", "", "", "gonogo", "Thread", "", "Thread Gauge", "TG-1"))
    limits = [(row["nominal"], row["plus_tol"], row["minus_tol"]) for row in frame.get_balloons_from_tree()]
    assert limits == [(0.75, 0.002, 0.0), (None, None, None), (None, None, None)]
    frame.tree.set(item, "nominal", "")
    with pytest.raises(ValueError, match="Balloon 1: enter a number for Nominal"):
        frame.get_balloons_from_tree()


def test_indicator_columns_show_only_for_two_gauge_balloons_and_are_read_back(frame):
    frame, item = frame
    indicator_columns = {"indicator_method", "indicator_reversed"}
    assert not indicator_columns & set(frame.tree["displaycolumns"])
    frame.open_cell_editor(item, "type")
    _settle(frame)
    combo = frame._cell_editor[0]
    combo.set("twogauge")
    combo.event_generate("<<ComboboxSelected>>")
    _settle(frame)
    display = list(frame.tree["displaycolumns"])
    assert display[-3:] == ["indicator_method", "indicator_reversed", "image_label"]
    frame.open_cell_editor(item, "indicator_reversed")
    _settle(frame)
    combo = frame._cell_editor[0]
    combo.set("Yes")
    combo.event_generate("<<ComboboxSelected>>")
    _settle(frame)
    frame.tree.set(item, "nominal", "1.25")
    frame.tree.set(item, "indicator_method", "Dial Indicator")
    row = frame.get_balloons_from_tree()[0]
    assert (row["type"], row["indicator_method"], row["indicator_reversed"]) == ("twogauge", "Dial Indicator", True)
    frame.tree.set(item, "type", "direct")
    frame._update_indicator_columns()
    assert not indicator_columns & set(frame.tree["displaycolumns"])


def test_method_lookup_failure_is_visible_and_does_not_change_the_saved_cell(frame, monkeypatch):
    screen, item = frame
    screen.tree.set(item, "inspection_method", "Historical method")
    errors = []
    monkeypatch.setattr(plan_setup.messagebox, "showerror", lambda *a, **k: errors.append(a))

    def fail():
        raise RuntimeError("Shared lookup unavailable")

    monkeypatch.setattr(plan_setup, "load_inspection_method_options", fail)
    screen.open_cell_editor(item, "inspection_method")
    assert errors == [("Inspection Methods", "Shared lookup unavailable")]
    assert getattr(screen, "_cell_editor", None) is None
    assert screen.tree.set(item, "inspection_method") == "Historical method"


def test_method_choices_refresh_and_report_failures_without_losing_typed_text(frame, monkeypatch):
    screen, item = frame
    screen.open_cell_editor(item, "inspection_method")
    combo = screen._cell_editor[0]
    combo.set("Saved method")
    monkeypatch.setattr(plan_setup, "load_inspection_method_options", lambda: ["Shared update"])
    combo.tk.call(combo.cget("postcommand"))
    assert list(combo.cget("values")) == ["Shared update"]
    assert combo.get() == "Saved method"
    errors = []
    monkeypatch.setattr(plan_setup.messagebox, "showerror", lambda *a, **k: errors.append(a))

    def fail():
        raise RuntimeError("Lookup read failed")

    monkeypatch.setattr(plan_setup, "load_inspection_method_options", fail)
    combo.tk.call(combo.cget("postcommand"))
    assert combo.cget("values") in ("", ())
    assert combo.get() == "Saved method"
    assert errors == [("Inspection Methods", "Lookup read failed")]
