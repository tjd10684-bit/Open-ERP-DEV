import base64
import io
import json
import os
import runpy
import tomllib
from pathlib import Path

import pytest
from PIL import Image, ImageStat
import tkinter as tk
from tkinter import ttk

from master_front_end import user_guide as guided_tour
from qms_common import user_guide


def test_tour_isolates_inherited_data_settings_and_module_paths(tmp_path, monkeypatch):
    variables = ("APPDATA", "LOCALAPPDATA", "OPEN_ERP_DATABASE_PATH", "OPEN_ERP_MODULES_HOME")
    for name in variables:
        monkeypatch.setenv(name, str(tmp_path.parent / "outside-tour"))
    builder = Path(__file__).resolve().parents[1] / "tour" / "build_tour.py"
    runpy.run_path(str(builder))["_isolate_settings"](tmp_path)
    for name in variables:
        assert Path(os.environ[name]).is_relative_to(tmp_path), name


def test_guided_tour_matches_content_and_has_valid_screenshots():
    content_path = Path(__file__).resolve().parents[1] / "tour" / "content.toml"
    content = tomllib.loads(content_path.read_text(encoding="utf-8"))
    html = guided_tour.TOUR_PATH.read_text(encoding="utf-8")
    data, _ = json.JSONDecoder().raw_decode(html.split("const TOUR = ", 1)[1])
    assert [p["title"] for p in data["pages"]] == [p["title"] for p in content["page"]]
    assert "Sales: Customer Documents" in [p["title"] for p in data["pages"]]
    for page, source in zip(data["pages"], content["page"]):
        assert len(page["hotspots"]) == len(source["items"]), page["title"]
        assert page["intro"].split() == source.get("intro", "").split(), page["title"]
        assert sorted((h["what"].split(), h["links"].split()) for h in page["hotspots"]) == sorted(
            (item["what"].split(), item.get("links", "").split()) for item in source["items"].values()
        ), page["title"]
        with Image.open(io.BytesIO(base64.b64decode(page["image"], validate=True))) as image:
            assert image.format == "PNG"
            assert image.size == (page["width"], page["height"])
            assert min(image.size) >= 800
            assert max(ImageStat.Stat(image.convert("RGB")).stddev) > 10, page["title"]
        for hotspot in page["hotspots"]:
            assert 0 <= hotspot["x"] < page["width"]
            assert 0 <= hotspot["y"] < page["height"]
            assert 0 < hotspot["w"] <= page["width"] - hotspot["x"]
            assert 0 < hotspot["h"] <= page["height"] - hotspot["y"]
    assert [(item["title"], item["steps"].split()) for item in data["checklist"]] == [
        (item["title"], item["steps"].split()) for item in content["checklist"]
    ]


def test_guide_readonly_copy_and_module_sections():
    root = tk.Tk()
    try:
        window = user_guide.show_user_guide(root)
        root.update()
        frame = next(child for child in window.winfo_children() if isinstance(child, ttk.Frame))
        text = next(child for child in frame.winfo_children() if isinstance(child, tk.Text))
        before = text.get("1.0", "end-1c")
        for heading in ("PART BUILDER", "QUOTE BUILDER", "PO BUILDER", "JOB TRAVELER",
                        "QUALITY BUILDER", "INVOICE BUILDER", "MASTER SCHEDULE",
                        "CRYSTAL BALL", "MATERIAL PLANNER", "CONTACT REGISTRY", "SALES",
                        "EXPENSE TRACKER", "FINANCE", "METROLOGY LIBRARY",
                        "MATERIAL CERTIFICATES", "TOOLING LIBRARY"):
            assert heading in before
        text.insert("1.0", "unwanted edit")
        text.delete("1.0", "2.0")
        assert text.get("1.0", "end-1c") == before
        actions = next(child for child in frame.winfo_children() if isinstance(child, ttk.Frame))
        button = next(child for child in actions.winfo_children()
                      if isinstance(child, ttk.Button) and child.cget("text") == "Copy All")
        button.invoke()
        assert root.clipboard_get() == before
    finally:
        root.destroy()


def guide_search_widgets(window):
    frame = next(child for child in window.winfo_children() if isinstance(child, ttk.Frame))
    text = next(child for child in frame.winfo_children() if isinstance(child, tk.Text))
    search_row = next(child for child in frame.winfo_children()
                      if isinstance(child, ttk.Frame) and any(
                          isinstance(grandchild, ttk.Entry) for grandchild in child.winfo_children()))
    entry = next(child for child in search_row.winfo_children() if isinstance(child, ttk.Entry))
    label = next(child for child in search_row.winfo_children()
                 if isinstance(child, ttk.Label) and child.cget("text") != "Search:")
    buttons = {child.cget("text"): child for child in search_row.winfo_children()
               if isinstance(child, ttk.Button)}
    return text, entry, label, buttons


def test_guide_search_highlights_steps_and_reports_matches():
    root = tk.Tk()
    try:
        window = user_guide.show_user_guide(root)
        root.update()
        text, entry, label, buttons = guide_search_widgets(window)

        entry.insert(0, "supplier credit")
        root.update()
        count = len(text.tag_ranges("guide_match")) // 2
        assert count >= 2
        assert label.cget("text") == f"1 of {count}"
        first = text.tag_ranges("guide_current")
        assert first
        assert text.get(first[0], first[1]).lower() == "supplier credit"

        buttons["Next"].invoke()
        root.update()
        assert label.cget("text") == f"2 of {count}"
        second = text.tag_ranges("guide_current")
        assert second and second[0] != first[0]

        buttons["Previous"].invoke()
        root.update()
        assert label.cget("text") == f"1 of {count}"
        assert text.tag_ranges("guide_current") == first

        entry.delete(0, tk.END)
        entry.insert(0, "no such phrase anywhere")
        root.update()
        assert label.cget("text") == "No matches"
        assert not text.tag_ranges("guide_match")

        entry.delete(0, tk.END)
        root.update()
        assert label.cget("text") == ""
        assert not text.tag_ranges("guide_match")
    finally:
        root.destroy()


def test_guide_search_is_case_insensitive_and_enter_advances():
    root = tk.Tk()
    try:
        window = user_guide.show_user_guide(root)
        root.update()
        text, entry, label, _buttons = guide_search_widgets(window)
        entry.insert(0, "QUOTE BUILDER")
        root.update()
        assert text.tag_ranges("guide_match")
        entry.focus_force()
        entry.event_generate("<Return>", when="tail")
        root.update()
        assert "2 of" in label.cget("text")
    finally:
        root.destroy()


def test_guide_search_focus_and_readonly_text_unchanged():
    root = tk.Tk()
    try:
        window = user_guide.show_user_guide(root)
        root.update()
        text, entry, _label, _buttons = guide_search_widgets(window)
        assert str(text.cget("state")) == "disabled"
        # Focus lands in the search box once the window is shown (focus needs a visible window).
        window.deiconify()
        root.update()
        entry.focus_force()
        assert window.focus_get() == entry
    finally:
        root.destroy()


def test_missing_guide_reports_error_without_opening_blank_help(tmp_path, monkeypatch):
    monkeypatch.setattr(user_guide, "GUIDE_PATH", tmp_path / "missing.txt")
    errors = []
    monkeypatch.setattr(user_guide.messagebox, "showerror", lambda *a, **kw: errors.append(a))
    root = tk.Tk()
    try:
        assert user_guide.show_user_guide(root) is None
        assert errors and "Could not open" in errors[0][1]
    finally:
        root.destroy()

def test_guided_tour_is_bundled_and_opens_in_the_browser(monkeypatch):
    html = guided_tour.TOUR_PATH.read_text(encoding="utf-8")
    assert "/*TOUR_DATA*/null" not in html and '"checklist"' in html
    opened = []
    monkeypatch.setattr(guided_tour.webbrowser, "open", lambda url: opened.append(url) or True)
    root = tk.Tk()
    try:
        assert guided_tour.open_guided_tour(root)
        assert opened == [guided_tour.TOUR_PATH.as_uri()]
    finally:
        root.destroy()


def test_missing_guided_tour_reports_error(tmp_path, monkeypatch):
    monkeypatch.setattr(guided_tour, "TOUR_PATH", tmp_path / "missing.html")
    monkeypatch.setattr(guided_tour.webbrowser, "open", lambda url: pytest.fail("browser should not open"))
    errors = []
    monkeypatch.setattr(guided_tour.messagebox, "showerror", lambda *a, **kw: errors.append(a))
    root = tk.Tk()
    try:
        assert not guided_tour.open_guided_tour(root)
        assert errors and "Could not open the guided tour" in errors[0][1]
    finally:
        root.destroy()
