import json
import subprocess
import sys
import tkinter as tk

import pytest

from inspection_front_end.modules.lookup_lists import load_inspection_method_options
from inspection_tools import db, gui, reference_data
from inspection_tools.reference_data import (
    DEFAULT_CATEGORIES, DEFAULT_MANUFACTURERS, LOOKUP_TABLE, ReferenceData, ensure_schema,
)
from qms_common import database


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = db.create_database_file(tmp_path / "tools.sqlite3")
    monkeypatch.setattr(db, "_database_path", path)
    monkeypatch.setattr(database, "_database_path", path)
    monkeypatch.setattr(reference_data, "get_app_root", lambda: tmp_path)
    return ReferenceData(path)


def test_defaults_are_shared_without_creating_a_local_file(store, tmp_path):
    assert store.load() == dict(categories=list(DEFAULT_CATEGORIES), manufacturers=list(DEFAULT_MANUFACTURERS))
    assert not (tmp_path / "config").exists()
    store.set_categories(["Comparator", "Caliper"])
    store.set_manufacturers(["Acme"])
    assert ReferenceData().load() == dict(categories=["Comparator", "Caliper"], manufacturers=["Acme"])
    assert load_inspection_method_options() == ["Comparator", "Caliper"]
    assert not (tmp_path / "config").exists()


def test_suite_upgrade_imports_once_before_modules_open(store, tmp_path):
    from master_front_end.__main__ import _prepare_database

    legacy = tmp_path / "config" / "lookup_lists.json"
    legacy.parent.mkdir()
    legacy.write_text('{"categories": ["Shop-specific gauge"], "manufacturers": []}', encoding="utf-8")
    _prepare_database(store.database_path)
    assert store.load() == dict(categories=["Shop-specific gauge"], manufacturers=[])
    legacy.write_text("Another PC's file must not replace the database", encoding="utf-8")
    _prepare_database(store.database_path)
    assert store.load() == dict(categories=["Shop-specific gauge"], manufacturers=[])


def test_legacy_migration_preserves_order_empty_lists_and_original_file(store, tmp_path):
    legacy = tmp_path / "config" / "lookup_lists.json"
    legacy.parent.mkdir()
    original = b'{"categories": ["Custom Gauge", "Caliper", "Custom Gauge"], "manufacturers": []}'
    legacy.write_bytes(original)
    expected = dict(categories=["Custom Gauge", "Caliper", "Custom Gauge"], manufacturers=[])
    assert store.load() == expected
    store.set_categories([])
    assert legacy.read_bytes() == original
    other_pc = tmp_path / "other-pc.json"
    other_pc.write_bytes(b"not valid JSON")
    assert ReferenceData(store.database_path, legacy_path=other_pc).load() == dict(categories=[], manufacturers=[])
    assert legacy.read_bytes() == original
    assert other_pc.read_bytes() == b"not valid JSON"


@pytest.mark.parametrize("contents", [
    b"{", b"[]", b'{"categories": "bad"}', b'{"manufacturers": [3]}', b"\xff",
])
def test_bad_legacy_file_fails_visibly_without_initializing_lists(store, tmp_path, contents):
    legacy = tmp_path / "legacy.json"
    legacy.write_bytes(contents)
    data = ReferenceData(store.database_path, legacy_path=legacy)
    with pytest.raises(RuntimeError):
        data.load()
    with database.open_connection(store.database_path) as connection:
        assert connection.execute(f"SELECT COUNT(*) FROM {LOOKUP_TABLE}").fetchone()[0] == 0
    assert legacy.read_bytes() == contents
    legacy.write_text('{"categories": ["Repaired"]}', encoding="utf-8")
    assert data.load() == dict(categories=["Repaired"], manufacturers=list(DEFAULT_MANUFACTURERS))


def test_database_selection_determines_inspection_choices(store, tmp_path, monkeypatch):
    store.set_categories(["Shop A"])
    other_path = db.create_database_file(tmp_path / "other.sqlite3")
    other = ReferenceData(other_path)
    other.set_categories(["Shop B"])
    assert load_inspection_method_options() == ["Shop A"]
    monkeypatch.setattr(database, "_database_path", other_path)
    assert load_inspection_method_options() == ["Shop B"]
    assert store.get_categories() == ["Shop A"]


def test_stale_same_list_edit_is_rejected_and_other_list_edits_do_not_overwrite(store):
    store.load()
    other = ReferenceData(store.database_path)
    other.load()
    store.set_categories(["PC One"])
    other.set_manufacturers(["PC Two"])
    with pytest.raises(RuntimeError, match="changed on another computer"):
        other.set_categories(["Stale replacement"])
    assert store.load() == dict(categories=["PC One"], manufacturers=["PC Two"])
    other.load()
    other.set_categories(["Reviewed replacement"])
    assert store.get_categories() == ["Reviewed replacement"]


def test_first_initializer_wins_without_merging_another_computers_file(store, tmp_path):
    with database.open_connection(store.database_path) as connection:
        ensure_schema(connection)
    paths = [tmp_path / "one.json", tmp_path / "two.json"]
    values = [dict(categories=[name], manufacturers=[]) for name in ("One", "Two")]
    for path, data in zip(paths, values):
        path.write_text(json.dumps(data), encoding="utf-8")

    script = (
        "import json,sys; from pathlib import Path; "
        "from inspection_tools.reference_data import ReferenceData; "
        "print(json.dumps(ReferenceData(Path(sys.argv[1]), legacy_path=Path(sys.argv[2])).load()))"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(store.database_path), str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for path in paths
    ]
    results = []
    try:
        for process in processes:
            output, error = process.communicate(timeout=30)
            assert process.returncode == 0, error
            results.append(json.loads(output))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()
    assert results[0] == results[1]
    assert results[0] in values
    assert store.load() == results[0]


def test_failed_write_rolls_back_and_can_be_retried(store):
    original = store.load()
    with database.open_connection(store.database_path) as connection:
        connection.execute(f"""
            CREATE TRIGGER reject_lookup_update BEFORE UPDATE ON {LOOKUP_TABLE}
            BEGIN SELECT RAISE(ABORT, 'Synthetic write failure'); END
        """)
    with pytest.raises(database.DatabaseError, match="Synthetic write failure"):
        store.set_categories(["Must not save"])
    assert ReferenceData(store.database_path).load() == original
    with database.open_connection(store.database_path) as connection:
        connection.execute("DROP TRIGGER reject_lookup_update")
    store.set_categories(["Retry"])
    assert ReferenceData(store.database_path).get_categories() == ["Retry"]


@pytest.mark.parametrize("value", ['{"bad": 1}', '["Gauge", 3]', "{", b"\xff"])
def test_malformed_shared_values_are_not_replaced_by_defaults(store, value):
    store.load()
    with database.open_connection(store.database_path) as connection:
        connection.execute(f"UPDATE {LOOKUP_TABLE} SET categories = ?", (value,))
    with pytest.raises(RuntimeError):
        store.load()
    with database.open_connection(store.database_path) as connection:
        assert connection.execute(f"SELECT categories FROM {LOOKUP_TABLE}").fetchone()[0] == value


@pytest.mark.parametrize("action", ["add", "rename", "remove", "move"])
def test_editor_does_not_display_failed_changes_as_saved(store, monkeypatch, action):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(gui.simpledialog, "askstring", lambda *a, **k: "Changed")

    def fail(_items):
        raise RuntimeError("Lookup save failed")

    root = tk.Tk()
    root.withdraw()
    try:
        editor = gui._LookupListEditor(root, "Categories", ["One", "Two"], fail)
        editor._listbox.selection_set(0)
        if action == "move":
            editor._move(1)
        else:
            getattr(editor, "_" + action)()
        assert editor._items == ["One", "Two"]
        assert list(editor._listbox.get(0, tk.END)) == ["One", "Two"]
        assert errors == [("Manage Lookup Lists", "Lookup save failed")]
    finally:
        root.destroy()


@pytest.mark.parametrize("action", ["add", "edit", "manage"])
def test_load_failure_prevents_opening_an_empty_edit_dialog(store, monkeypatch, action):
    with db.open_connection() as connection:
        tool = db.add_tool(connection, dict(
            name="Caliper", category="Caliper", manufacturer=None, model=None, serial_number=None,
            asset_tag="TEST-1", description=None, calibration_interval_days=None,
            last_calibrated_on=None, next_calibration_due_on=None, status="serviceable",
            range_min=None, range_max=None, range_unit=None,
        ))
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))

    def fail(_self):
        raise database.DatabaseError("Shared lists unavailable")

    root = tk.Tk()
    root.withdraw()
    try:
        screen = gui.InspectionToolsTab(root)
        monkeypatch.setattr(ReferenceData, "load", fail)
        if action == "add":
            screen.open_add_dialog(wait=False)
        elif action == "edit":
            screen.open_edit_dialog(tool, wait=False)
        else:
            gui.open_manage_lookup_lists_dialog(root)
        assert errors == [("Unable to load lookup lists", "Shared lists unavailable")]
        assert not any(isinstance(child, tk.Toplevel) for child in root.winfo_children())
        assert screen._active_editor is None
    finally:
        root.destroy()


def test_metrology_dropdown_refreshes_its_inventory_database_and_reports_read_errors(store, tmp_path, monkeypatch):
    initial = store.load()
    other_path = db.create_database_file(tmp_path / "unrelated.sqlite3")
    ReferenceData(other_path).set_categories(["Wrong database"])
    monkeypatch.setattr(database, "_database_path", other_path)
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    root = tk.Tk()
    root.withdraw()
    try:
        combo = gui._make_field_widget(root, "category", "Saved historical category", lookup_lists=initial)
        store.set_categories(["Fresh choice"])
        combo.tk.call(combo.cget("postcommand"))
        assert list(combo.cget("values")) == ["Fresh choice"]
        assert combo.get() == "Saved historical category"

        def fail(_self):
            raise RuntimeError("Lookup read failed")

        monkeypatch.setattr(ReferenceData, "load", fail)
        combo.tk.call(combo.cget("postcommand"))
        assert combo.cget("values") in ("", ())
        assert combo.get() == "Saved historical category"
        assert errors == [("Unable to load lookup lists", "Lookup read failed")]
    finally:
        root.destroy()
