import tkinter as tk

import pytest

from qms_common.record_picker import RecordPicker


@pytest.mark.parametrize("module", ["quote_builder", "po_builder", "invoicing"])
def test_builders_use_shared_picker(module, monkeypatch):
    from importlib import import_module

    gui = import_module(f"{module}.gui")
    assert gui._RecordPicker is RecordPicker
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    root = tk.Tk()
    try:
        picker = gui._RecordPicker(
            root, "Load Record",
            [dict(id="1", part="P-1", description="Bracket"), dict(id="2", part="P-2", description="Plate")],
            (("part", "Part #", 120), ("description", "Description", 240)),
        )
        picker.search_var.set("plate")
        assert picker.tree.get_children() == ("2",)
        picker.tree.selection_set("2")
        picker._select()
        assert picker.result == "2"
    finally:
        root.destroy()


def test_part_picker_searches_description_and_revision(monkeypatch):
    from part_builder.gui import _PartBuildPicker
    from part_builder.persistence import PartBuildStore

    monkeypatch.setattr(PartBuildStore, "list_summaries", lambda: [
        dict(id="p", customer="Acme", part_number="P-1", revision="B", description="Bracket", updated_at="2026-10-14"),
    ])
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    root = tk.Tk()
    try:
        picker = _PartBuildPicker(root)
        assert isinstance(picker, RecordPicker)
        picker.search_var.set("bracket B")
        assert picker.tree.get_children() == ("p",)
        picker.tree.selection_set("p")
        picker._select()
        assert picker.result == "p"
    finally:
        root.destroy()
