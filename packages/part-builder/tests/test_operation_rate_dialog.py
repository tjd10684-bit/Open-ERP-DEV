import tkinter as tk

import pytest

from part_builder import gui
from part_builder.operation_rates import OperationRate, OperationRates
from qms_common import database


@pytest.fixture
def editor(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "test.sqlite3"))
    rates = OperationRates()
    rates.save(100, [OperationRate("Mill", 1, standard_minutes=4, work_center="Mill", routing_minutes=2)])
    root = tk.Tk()
    root.withdraw()
    screen = gui._OperationRateEditor(root, rates)
    yield screen
    root.destroy()


def set_field(dialog, name, value):
    dialog.fields[name].delete(0, tk.END)
    dialog.fields[name].insert(0, value)


def open_dialog(editor, monkeypatch, initial=None):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self, *args: None)
    return gui._OperationRateDialog(
        editor, initial, ["Existing"], lambda operation: editor._rates_store.save(100, [operation]),
    )


@pytest.mark.parametrize("classification", ["Yes", "No", "Service"])
def test_add_and_edit_use_one_dialog_and_save_all_fields(editor, classification):
    def accept_add():
        dialog = next(c for c in editor.winfo_children() if isinstance(c, gui._OperationRateDialog))
        assert len(dialog.fields) == 8
        for key, value in {
            "name": "Custom", "shop_rate_ratio": "0.5", "min_charge": "100", "min_cost": "2",
            "markup": "1.2", "standard_minutes": "3", "standard_line_charge": "4", "routing_minutes": "1.5",
        }.items():
            set_field(dialog, key, value)
        dialog.classification.set(classification)
        dialog.work_center.set("Inspection")
        dialog.ok()

    editor.after(30, accept_add)
    editor._add()
    saved = editor._rates_store.get_rate("Custom")
    assert saved == OperationRate(
        "Custom", 0.5, min_charge=100, min_cost=2, markup=1.2,
        value_add=classification == "Yes", is_service=classification == "Service",
        standard_minutes=3, standard_line_charge=4, work_center="Inspection", routing_minutes=1.5,
    )
    editor.tree.selection_set("1")

    def accept_edit():
        dialog = next(c for c in editor.winfo_children() if isinstance(c, gui._OperationRateDialog))
        assert dialog.fields["routing_minutes"].get() == "1.5"
        assert dialog.classification.get() == classification
        set_field(dialog, "markup", "1.4")
        dialog.ok()

    editor.after(30, accept_edit)
    editor._edit()
    assert editor._rates_store.get_rate("Custom").markup == 1.4
    assert editor._operations[1] == editor._rates_store.get_rate("Custom")
    assert editor.tree.set("1", "markup") == "1.40"
    assert editor._rates_store.get_rate("Mill").standard_minutes == 4


@pytest.mark.parametrize("editing", [False, True])
def test_cancel_leaves_store_and_table_unchanged(editor, editing):
    before = editor._rates_store.load()
    if editing:
        editor.tree.selection_set("0")

    def cancel():
        dialog = next(c for c in editor.winfo_children() if isinstance(c, gui._OperationRateDialog))
        set_field(dialog, "name", "Not saved")
        dialog.cancel()

    editor.after(30, cancel)
    editor._edit() if editing else editor._add()
    assert editor._rates_store.load() == before
    assert editor._operations == before[1]
    assert editor.tree.get_children() == ("0",)


@pytest.mark.parametrize("field,value", [
    ("name", ""), ("name", " EXISTING "), ("shop_rate_ratio", "-1"), ("min_charge", "nan"),
    ("min_cost", "inf"), ("markup", "bad"), ("standard_minutes", ""), ("standard_line_charge", "-1"),
    ("routing_minutes", "-1"),
])
def test_invalid_fields_keep_dialog_open_and_do_not_save(editor, monkeypatch, field, value):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    dialog = open_dialog(editor, monkeypatch)
    set_field(dialog, "name", "Valid")
    set_field(dialog, field, value)
    before = editor._rates_store.load()
    dialog.ok()
    assert errors and dialog.winfo_exists() and dialog.result is None
    assert editor._rates_store.load() == before
    assert dialog.fields[field].get() == value
    dialog.cancel()


def test_failed_save_keeps_edits_open_and_allows_retry(editor, monkeypatch):
    initial = editor._operations[0]
    dialog = open_dialog(editor, monkeypatch, initial)
    set_field(dialog, "routing_minutes", "7")
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    save = editor._rates_store.save

    def fail(*args):
        raise RuntimeError("Database unavailable")

    monkeypatch.setattr(editor._rates_store, "save", fail)
    dialog.ok()
    assert errors and "Database unavailable" in errors[0][1]
    assert dialog.winfo_exists() and dialog.fields["routing_minutes"].get() == "7"
    assert editor._operations[0] == initial
    assert editor._rates_store.get_rate("Mill") == initial
    monkeypatch.setattr(editor._rates_store, "save", save)
    dialog.ok()
    assert dialog.result.routing_minutes == 7
    assert editor._rates_store.get_rate("Mill").routing_minutes == 7
