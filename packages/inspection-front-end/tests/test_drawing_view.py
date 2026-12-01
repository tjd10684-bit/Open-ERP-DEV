"""Drawing highlight: the drawing window follows the current balloon and Plan Setup sets locations."""

import json
import sys
import tkinter as tk
from types import SimpleNamespace

import fitz
import pytest

from inspection_front_end.gui import drawing_view, inspection, plan_setup
from inspection_front_end.gui.drawing_view import DrawingCanvas, balloon_location
from inspection_front_end.modules.asset_traceability import AssetEvidence
from inspection_front_end.modules.excel_storage import Batch, Characteristic, InspectionPlan


def _drawing(path, rotation=0):
    """A two-callout PDF; returns the text boxes as PyMuPDF reports them (unrotated points)."""
    document = fitz.open()
    page = document.new_page(width=792, height=612)
    page.insert_text((100, 100), "2.000 +/-.005", fontsize=12)
    page.insert_text((500, 400), "1.250 +/-.001", fontsize=12)
    page.set_rotation(rotation)
    boxes = [tuple(block[:4]) for block in page.get_text("blocks")]
    document.save(path)
    document.close()
    return boxes


def _characteristic(balloon, box=None, page=1):
    location = {}
    if box is not None:
        x0, y0, x1, y1 = box
        location = dict(pdf_page=page, pdf_x=x0, pdf_y=y0, pdf_width=x1 - x0, pdf_height=y1 - y0)
    return Characteristic(balloon=balloon, description=f"Feature {balloon}", nominal=1, plus_tolerance=.1,
                          minus_tolerance=.1, measurement_type="direct", asset_tag="TEST-1", **location)


@pytest.fixture
def root():
    window = tk.Tk()
    window.geometry("900x700+0+0")
    yield window
    window.destroy()


def test_balloon_location_needs_a_size_and_counts_pages_from_one():
    assert balloon_location({}) is None
    assert balloon_location({"pdf_x": 5, "pdf_y": 5, "pdf_width": 0, "pdf_height": 4}) is None
    assert balloon_location({"pdf_page": 0, "pdf_x": 5, "pdf_y": 6, "pdf_width": 10, "pdf_height": 4}) == (
        1, (5.0, 6.0, 15.0, 10.0))
    assert balloon_location(SimpleNamespace(pdf_page=2, pdf_x=1, pdf_y=2, pdf_width=3, pdf_height=4)) == (
        2, (1.0, 2.0, 4.0, 6.0))


@pytest.mark.parametrize("rotation", [0, 90, 270])
def test_boxes_land_on_the_text_and_hand_drawn_boxes_map_back(root, tmp_path, rotation):
    boxes = _drawing(tmp_path / "drawing.pdf", rotation)
    drawn = []
    view = DrawingCanvas(root, pick=True, on_box_drawn=lambda page, box: drawn.append((page, box)))
    view.pack(fill="both", expand=True)
    root.update()
    view.open(tmp_path / "drawing.pdf")
    view.show(1, boxes[0], "Balloon 1")
    root.update()

    # The outline sits on the rendered text: compare with the text found on the rendered (rotated) page.
    page = view._page()
    shown = page.get_text("blocks")[0]  # rotated-page text is reported unrotated; map it like the viewer
    expected = fitz.Rect(shown[:4]) * page.rotation_matrix
    x, y = view._origin
    outline = view.canvas.coords(view.canvas.find_withtag("highlight")[0])
    assert outline[0] == pytest.approx(x + expected.x0 * view._scale - 4, abs=1)
    assert outline[3] == pytest.approx(y + expected.y1 * view._scale + 4, abs=1)

    # Dragging a box over the second callout returns its unrotated page box.
    x0, y0, x1, y1 = view._to_canvas(boxes[1])
    view._pick_start(SimpleNamespace(x=x0, y=y0))
    view._pick_move(SimpleNamespace(x=x1, y=y1))
    view._pick_end(SimpleNamespace(x=x1, y=y1))
    assert drawn[0][0] == 1
    assert drawn[0][1] == pytest.approx(boxes[1], abs=1.5)


def test_drawing_window_follows_the_current_balloon(root, tmp_path, monkeypatch):
    monkeypatch.setattr(inspection, "asset_evidence",
                        lambda *args, **kwargs: AssetEvidence(name="Test Gauge", asset_id="test-id", current_tag=args[0]))
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    boxes = _drawing(tmp_path / "drawing.pdf")
    plan = InspectionPlan(part_number="TEST", revision="A", inspection_pdf=str(tmp_path / "drawing.pdf"),
                          characteristics=[_characteristic(1, boxes[0]), _characteristic(2, boxes[1]),
                                           _characteristic(3)])
    screen = inspection.InspectionFrame(root)
    screen.pack()
    screen.set_job(plan, Batch(batch_id="TEST", part_number="TEST"))
    assert str(screen.show_drawing_button.cget("state")) == "normal"
    screen.activate_job()
    screen.show_drawing()
    root.update()
    window = screen.drawing_window
    assert window.title() == "Inspection Drawing - TEST rev A"
    assert window.view.box == pytest.approx(boxes[0])
    assert window.view.label == "Balloon 1"

    screen.current_index = 1
    screen.show_current_characteristic()
    assert window.view.box == pytest.approx(boxes[1])

    screen.current_index = 2
    screen.show_current_characteristic()
    assert window.view.box is None
    assert "no location stored" in window.status_var.get()

    screen.clear_job()
    assert window.view.document is None
    assert str(screen.show_drawing_button.cget("state")) == "disabled"

    # Closing the window is fine; the next balloon change just skips it.
    screen.set_job(plan, Batch(batch_id="TEST", part_number="TEST"))
    window.close()
    screen.activate_job()
    assert screen.drawing_window is None


def test_drawing_window_is_owned_by_main_window(root, tmp_path, monkeypatch):
    monkeypatch.setattr(inspection, "asset_evidence",
                        lambda *args, **kwargs: AssetEvidence(name="Test Gauge", asset_id="test-id", current_tag=args[0]))
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    monkeypatch.setattr(inspection, "play_inspection_chime", lambda *args, **kwargs: None)
    _drawing(tmp_path / "drawing.pdf")
    plan = InspectionPlan(part_number="TEST", revision="A", inspection_pdf=str(tmp_path / "drawing.pdf"),
                          characteristics=[_characteristic(1)])
    screen = inspection.InspectionFrame(root)
    screen.pack()
    screen.set_job(plan, Batch(batch_id="TEST", part_number="TEST"))
    screen.activate_job()
    screen.show_drawing()
    window = screen.drawing_window
    # Owned by the main window so returning gauge focus can't bury it; not always-on-top.
    assert str(window.transient()) == str(root)
    assert window.attributes("-topmost") == 0
    # Reopening reuses the same owned window.
    screen.show_drawing()
    assert screen.drawing_window is window


def test_drawing_buttons_are_labeled_by_drawing_kind(root, tmp_path, monkeypatch):
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    screen = inspection.InspectionFrame(root)
    assert screen.open_pdf_button.cget("text") == "Customer Drawing"
    assert screen.show_drawing_button.cget("text") == "Inspection Drawing"


@pytest.fixture
def settings_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    return tmp_path / "appdata" / "Open ERP"


def test_drawing_window_reopens_where_it_was_last_placed(root, settings_dir, monkeypatch):
    monkeypatch.setattr(drawing_view, "_title_bar_visible", lambda *args: True)
    window = drawing_view.DrawingWindow(root)
    window.update()
    assert window.geometry().startswith("900x650")  # first use: default size

    window.geometry("640x480+120+90")
    window.update()
    window.close()
    saved = json.loads((settings_dir / "preferences.json").read_text(encoding="utf-8"))
    assert saved["inspection_drawing_window"] == {"geometry": "640x480+120+90", "zoomed": False}

    # A new window (as after restarting Open ERP) comes back at the same size and place.
    reopened = drawing_view.DrawingWindow(root)
    reopened.update()
    assert reopened.geometry() == "640x480+120+90"
    reopened.close()


def test_moving_the_drawing_window_is_saved_without_closing_it(root, settings_dir, monkeypatch):
    monkeypatch.setattr(drawing_view, "_title_bar_visible", lambda *args: True)
    window = drawing_view.DrawingWindow(root)
    window.update()
    window.geometry("700x500+200+150")
    window.update()
    window.remember_placement()  # what the debounced <Configure> save runs
    assert drawing_view.load_window_placement() == {"geometry": "700x500+200+150", "zoomed": False}
    window.destroy()  # e.g. Open ERP closed with the drawing still open


def test_saved_theme_and_other_preferences_are_kept(settings_dir):
    settings_dir.mkdir(parents=True)
    (settings_dir / "preferences.json").write_text('{"theme": "light"}', encoding="utf-8")
    drawing_view.save_window_placement("800x600+10+20", zoomed=True)
    saved = json.loads((settings_dir / "preferences.json").read_text(encoding="utf-8"))
    assert saved["theme"] == "light"
    assert saved["inspection_drawing_window"] == {"geometry": "800x600+10+20", "zoomed": True}


def test_off_screen_position_keeps_only_the_size(root, monkeypatch):
    placement = {"geometry": "640x480+5000+3000", "zoomed": False}
    monkeypatch.setattr(drawing_view, "_title_bar_visible", lambda *args: False)
    assert drawing_view.restorable_geometry(root, placement) == "640x480"
    monkeypatch.setattr(drawing_view, "_title_bar_visible", lambda *args: True)
    assert drawing_view.restorable_geometry(root, placement) == "640x480+5000+3000"
    # Negative coordinates are valid (monitor left of / above the primary one).
    assert drawing_view.restorable_geometry(root, {"geometry": "640x480+-1500+-20", "zoomed": False}) \
        == "640x480+-1500+-20"


def test_monitor_check_uses_real_screen_bounds(root):
    assert drawing_view._title_bar_visible(root, 0, 0, 640)
    assert not drawing_view._title_bar_visible(root, 100000, 100000, 640)


def test_bad_or_tiny_saved_placement_falls_back_safely(root, settings_dir, monkeypatch):
    monkeypatch.setattr(drawing_view, "_title_bar_visible", lambda *args: True)
    assert drawing_view.restorable_geometry(root, None) == "900x650"
    assert drawing_view.restorable_geometry(root, {"geometry": "10x10+0+0", "zoomed": False}) == "300x200+0+0"
    settings_dir.mkdir(parents=True)
    for content in ("not json", '["list"]', '{"inspection_drawing_window": {"geometry": "huge"}}'):
        (settings_dir / "preferences.json").write_text(content, encoding="utf-8")
        assert drawing_view.load_window_placement() is None
    drawing_view.save_window_placement("nonsense")
    assert drawing_view.load_window_placement() is None


def test_maximized_drawing_window_reopens_maximized(root, settings_dir, monkeypatch):
    monkeypatch.setattr(drawing_view, "_title_bar_visible", lambda *args: True)
    drawing_view.save_window_placement("640x480+120+90", zoomed=True)
    window = drawing_view.DrawingWindow(root)
    window.update()
    assert window.state() == "zoomed"
    window.close()
    # The normal size is kept so un-maximizing later still lands sensibly.
    assert drawing_view.load_window_placement() == {"geometry": "640x480+120+90", "zoomed": True}


@pytest.mark.skipif(sys.platform != "win32", reason="the maximize box is a Windows title-bar style")
def test_drawing_window_has_a_working_maximize_button(root, settings_dir, monkeypatch):
    import ctypes

    monkeypatch.setattr(drawing_view, "_title_bar_visible", lambda *args: True)
    window = drawing_view.DrawingWindow(root)
    window.update()
    hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
    assert ctypes.windll.user32.GetWindowLongW(hwnd, -16) & 0x00010000  # WS_MAXIMIZEBOX

    # Clicking the native maximize box reports "zoomed", and restore returns to normal.
    ctypes.windll.user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
    window.update()
    assert window.state() == "zoomed"
    ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    window.update()
    assert window.state() == "normal"
    window.close()


def test_set_location_saves_the_drawn_box_with_the_balloon(root, tmp_path, monkeypatch):
    from qms_common import database
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "plan.sqlite3"))
    monkeypatch.setattr(plan_setup, "load_inspection_method_options", lambda: [])
    _drawing(tmp_path / "drawing.pdf")
    frame = plan_setup.PlanSetupFrame(root)
    frame.pack(fill="both", expand=True)
    frame.pdf_var.set(str(tmp_path / "drawing.pdf"))
    item = frame.tree.insert("", "end", values=(1, 2.0, 0.005, 0.005, "direct", "Length", "in", "", ""))
    frame._session_saved = frame._session_snapshot()
    seen = {}

    def run(picker):
        seen["balloon"], seen["box"] = picker.balloon, picker.view.box
        picker.destroy()
        return {"pdf_page": 1, "pdf_x": 10.0, "pdf_y": 20.0, "pdf_width": 30.0, "pdf_height": 8.0}

    monkeypatch.setattr(drawing_view.LocationPicker, "run", run)
    frame.tree.selection_set(item)
    frame.set_balloon_location()
    characteristic = frame.get_current_plan().characteristics[0]
    assert (characteristic.pdf_page, characteristic.pdf_x, characteristic.pdf_width) == (1, 10.0, 30.0)
    assert frame.has_unsaved_changes()
    assert seen["balloon"] == "1"

    # Clear Location removes it again.
    monkeypatch.setattr(drawing_view.LocationPicker, "run", lambda picker: (picker.destroy(), {})[1])
    frame.set_balloon_location()
    assert balloon_location(frame.get_current_plan().characteristics[0]) is None
