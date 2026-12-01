import tkinter as tk
from tkinter import ttk

import pytest

from qms_common import theme


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "get_config_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def tk_root():
    try:
        root = tk.Tk()
    except tk.TclError as error:
        pytest.skip(f"Tk display not available: {error}")
    root.withdraw()
    yield root
    theme.apply_theme(root, theme.LIGHT)
    root.destroy()


def test_preference_defaults_to_dark_and_round_trips(config_dir):
    assert theme.load_theme_preference() == theme.DARK
    theme.save_theme_preference(theme.LIGHT)
    assert theme.load_theme_preference() == theme.LIGHT


def test_preference_ignores_garbage(config_dir):
    (config_dir / "preferences.json").write_text("not json", encoding="utf-8")
    assert theme.load_theme_preference() == theme.DARK
    (config_dir / "preferences.json").write_text('{"theme": "purple"}', encoding="utf-8")
    assert theme.load_theme_preference() == theme.DARK


def test_save_preserves_other_preferences(config_dir):
    (config_dir / "preferences.json").write_text('{"other": 1}', encoding="utf-8")
    theme.save_theme_preference(theme.DARK)
    assert '"other": 1' in (config_dir / "preferences.json").read_text(encoding="utf-8")


def test_toggle_recolors_existing_widgets_and_listeners(tk_root):
    listbox = tk.Listbox(tk_root)
    text = tk.Text(tk_root)
    status = tk.Label(tk_root, bg="#39b54a")
    seen = []
    theme.add_theme_listener(listbox, lambda colors: seen.append(colors["bg"]))

    theme.apply_theme(tk_root, theme.DARK)
    dark = theme.PALETTES[theme.DARK]
    assert listbox.cget("background") == dark["field"]
    assert text.cget("insertbackground") == dark["fg"]
    assert status.cget("bg") == "#39b54a"  # status banners keep their meaning-colors
    assert ttk.Style(tk_root).lookup("TFrame", "background") == dark["bg"]
    assert ttk.Style(tk_root).lookup("Hint.TLabel", "foreground") == dark["hint"]
    assert seen[-1] == dark["bg"]

    theme.apply_theme(tk_root, theme.LIGHT)
    assert listbox.cget("background") == theme.PALETTES[theme.LIGHT]["field"]
    assert seen[-1] == theme.PALETTES[theme.LIGHT]["bg"]


def test_destroyed_listener_widgets_are_dropped(tk_root):
    listbox = tk.Listbox(tk_root)
    theme.add_theme_listener(listbox, lambda colors: None)
    listbox.destroy()
    theme.apply_theme(tk_root, theme.DARK)
    assert all(widget is not listbox for widget, _ in theme._listeners)
