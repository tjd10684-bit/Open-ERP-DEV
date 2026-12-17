import tkinter as tk
from tkinter import ttk

import pytest

from qms_common import window_geometry as gui_helpers
from qms_common.gui_helpers import bind_within, center_window, input_grabbed
from qms_common.theme import DARK, apply_theme


@pytest.fixture
def root():
    try:
        window = tk.Tk()
    except tk.TclError:
        pytest.skip("no display available")
    window.geometry("1000x700+200+150")
    window.update()
    yield window
    window.destroy()


def _center(widget: tk.Misc) -> tuple[int, int]:
    return (
        widget.winfo_x() + widget.winfo_width() // 2,
        widget.winfo_y() + widget.winfo_height() // 2,
    )


def test_bind_within_ignores_keys_from_elsewhere_in_the_window(root):
    errors = []
    root.report_callback_exception = lambda _type, error, _traceback: errors.append(error)
    area, other = tk.Frame(root), tk.Frame(root)
    area.pack()
    other.pack()
    inside, outside = tk.Entry(area), tk.Entry(other)
    inside.pack()
    outside.pack()
    # Tk-only widgets, like an open combobox list, reach Python as path strings, not widgets.
    tk_only_inside, tk_only_outside = f"{area}.tkonly", f"{other}.tkonly"
    for path in (tk_only_inside, tk_only_outside):
        root.tk.call("entry", path)
        root.tk.call("pack", path)
    calls = []
    bind_within(area, "<Control-m>", lambda event: calls.append(str(event.widget)))

    for path in (str(inside), str(outside), tk_only_inside, tk_only_outside):
        root.tk.call("focus", "-force", path)
        root.update()
        root.tk.call("event", "generate", path, "<Control-m>")

    assert calls == [str(inside), tk_only_inside]
    assert errors == []


def test_input_grabbed_reports_an_open_combobox_list_and_dialogs(root):
    combo = ttk.Combobox(root, values=("A", "B"), state="readonly")
    combo.pack()
    root.update()
    assert not input_grabbed(root)

    combo.tk.call("ttk::combobox::Post", str(combo))
    root.update()
    try:
        with pytest.raises(KeyError):
            root.grab_current()
        assert input_grabbed(root)
    finally:
        combo.tk.call("ttk::combobox::Unpost", str(combo))
    root.update()
    assert not input_grabbed(root)

    dialog = tk.Toplevel(root)
    try:
        dialog.grab_set()
        assert input_grabbed(root)
    finally:
        dialog.destroy()
    assert not input_grabbed(root)


def test_dialog_from_embedded_frame_centers_on_its_window(root):
    # Modules embedded in the master front end open popups from a frame, not the window.
    frame = tk.Frame(root, width=400, height=300)
    frame.place(x=500, y=350)
    root.update()

    dialog = tk.Toplevel(frame)
    dialog.geometry("300x200")
    center_window(dialog, frame)
    dialog.update()

    dialog_x, dialog_y = _center(dialog)
    root_x, root_y = _center(root)
    assert abs(dialog_x - root_x) <= 2
    assert abs(dialog_y - root_y) <= 2
    assert float(dialog.wm_attributes("-alpha")) == 1.0


def test_content_sized_dialog_centers_on_parent(root):
    dialog = tk.Toplevel(root)
    tk.Label(dialog, text="x" * 60).pack(padx=20, pady=20)
    center_window(dialog, root)
    dialog.update()

    dialog_x, dialog_y = _center(dialog)
    root_x, root_y = _center(root)
    assert abs(dialog_x - root_x) <= 2
    assert abs(dialog_y - root_y) <= 2


def test_centering_survives_themed_title_bar(root):
    # The real app always applies the theme, whose title-bar redraw used to undo the move.
    apply_theme(root, DARK)
    dialog = tk.Toplevel(root)
    dialog.geometry("300x200")
    center_window(dialog, root)
    dialog.update()

    dialog_x, dialog_y = _center(dialog)
    root_x, root_y = _center(root)
    assert abs(dialog_x - root_x) <= 2
    assert abs(dialog_y - root_y) <= 2


@pytest.mark.parametrize("area,origin", [
    ((0, 1440, 1707, 2352), (200, 1500)),
    ((-1920, 356, 0, 1388), (-1600, 500)),
])
def test_dialog_centers_on_secondary_monitor_not_primary_bounds(root, monkeypatch, area, origin):
    monkeypatch.setattr(gui_helpers, "_work_area", lambda parent: area)
    root.geometry(f"1000x700+{origin[0]}+{origin[1]}")
    root.update()
    dialog = tk.Toplevel(root)
    try:
        dialog.geometry("300x200")
        center_window(dialog, root)
        root.update()
        assert abs(_center(dialog)[0] - _center(root)[0]) <= 2
        assert abs(_center(dialog)[1] - _center(root)[1]) <= 2
    finally:
        dialog.destroy()


def test_dialog_clamps_to_own_monitor_work_area(root, monkeypatch):
    monkeypatch.setattr(gui_helpers, "_work_area", lambda parent: (0, 1440, 1707, 2352))
    root.geometry("1000x700+1000+1820")
    root.update()
    dialog = tk.Toplevel(root)
    try:
        dialog.geometry("600x400")
        center_window(dialog, root)
        root.update()
        assert dialog.winfo_x() == 1707 - 600
        assert dialog.winfo_y() == 2352 - 400
    finally:
        dialog.destroy()


def test_explicit_dialog_size_is_used_not_larger_requested_content(root):
    dialog = tk.Toplevel(root)
    try:
        tk.Frame(dialog, width=800, height=900).pack()
        dialog.geometry("300x200")
        center_window(dialog, root)
        root.update()
        assert abs(_center(dialog)[0] - _center(root)[0]) <= 2
        assert abs(_center(dialog)[1] - _center(root)[1]) <= 2
    finally:
        dialog.destroy()


def test_standard_input_prompt_centers_on_owning_toplevel(root, monkeypatch):
    from tkinter import simpledialog
    apply_theme(root, DARK)
    monkeypatch.setattr(gui_helpers, "_work_area", lambda parent: (0, 1440, 1707, 2352))
    root.geometry("1000x700+200+1500")
    frame = tk.Frame(root)
    frame.place(x=0, y=0, width=1000, height=40)
    root.update()
    positions = []

    def inspect_and_close():
        dialog = next(child for child in frame.winfo_children() if isinstance(child, simpledialog.Dialog))
        positions.append((_center(dialog), _center(root)))
        dialog.cancel()

    root.after(200, inspect_and_close)
    assert simpledialog.askstring("Test", "Centered input", parent=frame) is None
    assert positions
    assert abs(positions[0][0][0] - positions[0][1][0]) <= 2
    assert abs(positions[0][0][1] - positions[0][1][1]) <= 2


def test_standard_input_prompt_follows_dark_theme(root):
    from tkinter import simpledialog
    from qms_common.theme import PALETTES
    apply_theme(root, DARK)
    colors = PALETTES[DARK]
    seen = {}

    def walk(widget):
        yield widget
        for child in widget.winfo_children():
            yield from walk(child)

    def inspect_and_close():
        dialog = next(child for child in root.winfo_children() if isinstance(child, simpledialog.Dialog))
        for widget in walk(dialog):
            seen.setdefault(widget.winfo_class(), widget.cget("background"))
        dialog.cancel()

    root.after(200, inspect_and_close)
    assert simpledialog.askfloat("Test", "Price", initialvalue=24, parent=root) is None
    assert seen["Frame"] == colors["bg"]
    assert seen["Label"] == colors["bg"]
    assert seen["Entry"] == colors["field"]
    assert seen["Button"] == colors["button"]
