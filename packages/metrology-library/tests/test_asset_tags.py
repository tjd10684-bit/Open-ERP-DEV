import json
import re
import sqlite3
import subprocess
import sys
import tkinter as tk
from tkinter import ttk

import pytest

from inspection_tools import app as metrology_app, asset_tags, db, gui, reference_data
from inspection_tools.asset_tags import DEFAULT_TYPE_CODES, TAG_SETTINGS_TABLE, TYPE_CODE_TABLE
from inspection_tools.reference_data import DEFAULT_CATEGORIES
from qms_common import database
from qms_common.administrator import set_administrator


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = db.create_database_file(tmp_path / "tools.sqlite3")
    monkeypatch.setattr(db, "_database_path", path)
    monkeypatch.setattr(database, "_database_path", path)
    monkeypatch.setattr(reference_data, "get_app_root", lambda: tmp_path)
    return path


def tool(category="Caliper", name="Tool", **extra):
    values = dict(
        name=name, category=category, manufacturer=None, model=None, serial_number=None, asset_tag=None,
        description=None, calibration_interval_days=None, last_calibrated_on=None,
        next_calibration_due_on=None, status="serviceable", range_min=None, range_max=None,
        range_unit=None,
    )
    values.update(extra)
    return values


def add(category="Caliper"):
    with db.open_connection() as connection:
        return asset_tags.add_tool_with_new_tag(connection, tool(category)).asset_tag


def all_tags():
    with db.open_connection() as connection:
        return sorted(row[0] for row in connection.execute("SELECT asset_tag FROM inspection_tools"))


def test_new_database_starts_with_the_default_prefix_and_first_number(store):
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection) == asset_tags.TagSettings("TAG", 1)
        assert asset_tags.preview_asset_tag(connection, "") == "TAG-???-0001"
        assert asset_tags.preview_asset_tag(connection, "Caliper") == "TAG-CAL-0001"
    assert all_tags() == []


def test_one_sequence_runs_across_every_type_and_prefix(store):
    assert add("Caliper") == "TAG-CAL-0001"
    assert add("ID Micrometer") == "TAG-IDM-0002"
    with db.open_connection() as connection:
        assert asset_tags.set_prefix(connection, " tjd ", expected="TAG") == "TJD"
    assert add("Caliper") == "TJD-CAL-0003"
    assert add("Thread Gauge") == "TJD-THD-0004"
    assert all_tags() == ["TAG-CAL-0001", "TAG-IDM-0002", "TJD-CAL-0003", "TJD-THD-0004"]
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection).next_sequence == 5


def test_retag_legacy_tools_preserves_ids_and_old_tags_as_reserved_aliases(store):
    with db.open_connection() as connection:
        first = db.add_tool(connection, tool(asset_tag="TJD-0001"))
        second = db.add_tool(connection, tool(category="OD Micrometer", asset_tag="TJD-0002"))
    with db.open_connection() as connection:
        asset_tags.set_prefix(connection, "TDM")
    with db.open_connection() as connection:
        result = asset_tags.retag_legacy_tools(connection, {
            str(first.id): "TJD-0001", str(second.id): "TJD-0002",
        })
    assert result == {str(first.id): "TDM-CAL-0001", str(second.id): "TDM-ODM-0002"}
    with db.open_connection() as connection:
        assert db.find_tool_by_asset_tag(connection, "TJD-0001").id == first.id
        assert db.find_tool_by_asset_tag(connection, "tdm-odm-0002").id == second.id
        assert asset_tags.get_settings(connection).next_sequence == 3
        with pytest.raises(sqlite3.IntegrityError, match="reserved"):
            db.add_tool(connection, tool(asset_tag="tjd-0001"))


def test_failed_retag_does_not_change_any_tool_or_reserve_aliases(store):
    with db.open_connection() as connection:
        first = db.add_tool(connection, tool(asset_tag="TJD-0001"))
        second = db.add_tool(connection, tool(category="OD Micrometer", asset_tag="TJD-0002"))
    with db.open_connection() as connection:
        with pytest.raises(ValueError, match="changed"):
            asset_tags.retag_legacy_tools(connection, {str(first.id): "TJD-0001", str(second.id): "wrong"})
        assert db.get_tool(connection, first.id).asset_tag == "TJD-0001"
        assert connection.execute("SELECT COUNT(*) FROM metrology_tag_aliases").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM metrology_type_codes").fetchone()[0] == 0


def test_previewing_changes_nothing_and_matches_the_next_assignment(store):
    with db.open_connection() as connection:
        preview = asset_tags.preview_asset_tag(connection, "Hardness Tester")
        assert preview == "TAG-HT-0001"
        assert connection.execute(f"SELECT COUNT(*) FROM {TYPE_CODE_TABLE}").fetchone()[0] == 0
        assert asset_tags.get_settings(connection).next_sequence == 1
    assert add("Hardness Tester") == preview


def test_existing_tags_set_the_starting_number_once(tmp_path, monkeypatch):
    path = db.create_database_file(tmp_path / "old.sqlite3")
    monkeypatch.setattr(db, "_database_path", path)
    with db.open_connection() as connection:
        for tag in ("TAG-0007", "EX-GAGE-0012", "SN-12345678901", "no tag here", None):
            db.add_tool(connection, tool(asset_tag=tag))
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection).next_sequence == 13
    assert add("Caliper") == "TAG-CAL-0013"


def test_numbers_already_used_by_any_tag_are_skipped_even_if_the_counter_lags(store):
    with db.open_connection() as connection:
        asset_tags.ensure_schema(connection)
        for tag in ("TAG-0001", "OLD-GAUGE-0002", "XYZ-3"):
            db.add_tool(connection, tool(asset_tag=tag))
    assert add("Caliper") == "TAG-CAL-0004"
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection).next_sequence == 5
        connection.execute(f"UPDATE {TAG_SETTINGS_TABLE} SET next_sequence = 1")
    assert add("Caliper") == "TAG-CAL-0005"


def test_failed_save_does_not_consume_a_number(store, monkeypatch):
    with db.open_connection() as connection:
        with pytest.raises(ValueError, match="Range Min"):
            asset_tags.add_tool_with_new_tag(connection, tool(range_min=5.0, range_max=1.0, range_unit="in"))
    with monkeypatch.context() as patch:
        patch.setattr(db, "add_tool", lambda *_a: (_ for _ in ()).throw(RuntimeError("disk full")))
        with pytest.raises(RuntimeError, match="disk full"):
            with db.open_connection() as connection:
                asset_tags.add_tool_with_new_tag(connection, tool())
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection).next_sequence == 1
        assert connection.execute(f"SELECT COUNT(*) FROM {TYPE_CODE_TABLE}").fetchone()[0] == 0
    assert add("Caliper") == "TAG-CAL-0001"


def test_tags_need_a_category_and_a_write_transaction(store):
    with db.open_connection() as connection:
        with pytest.raises(ValueError, match="category"):
            asset_tags.add_tool_with_new_tag(connection, tool(category=" "))
    with db.open_connection() as connection:
        with pytest.raises(RuntimeError, match="write transaction"):
            asset_tags.allocate_asset_tag(connection, "Caliper")


def test_default_codes_cover_the_standard_categories_and_stay_distinct(store):
    with db.open_connection() as connection:
        rows = asset_tags.list_type_codes(connection, DEFAULT_CATEGORIES)
    assert {row.category: row.code for row in rows} == DEFAULT_TYPE_CODES
    assert not any(row.stored for row in rows)
    assert len({row.code for row in rows}) == len(rows)


@pytest.mark.parametrize("category,code", [
    ("Hardness Tester", "HT"), ("Go/No-Go", "GNG"), ("Go/No-Go Gauge", "GNGG"), ("Micrometer", "MIC"),
    ("  caliper ", "CAL"), ("Ring", "RIN"), ("X", "XX"), ("???", "GEN"),
])
def test_custom_category_codes_are_derived_from_the_name(category, code):
    assert asset_tags.default_code(category) == code


def test_colliding_defaults_get_a_numbered_variant_and_are_saved_on_first_use(store):
    with db.open_connection() as connection:
        rows = asset_tags.list_type_codes(connection, ["Caliper", "Cal"])
    assert [row.code for row in rows] == ["CAL", "CAL2"]
    assert add("Cal") == "TAG-CAL-0001"
    with db.open_connection() as connection:
        assert connection.execute(f"SELECT category, code FROM {TYPE_CODE_TABLE}").fetchall()[0][:] == ("Cal", "CAL")
        rows = asset_tags.list_type_codes(connection, ["Caliper", "Cal"])
    assert [(row.category, row.code, row.stored) for row in rows] == [
        ("Caliper", "CAL2", False), ("Cal", "CAL", True),
    ]


def test_changing_a_code_or_prefix_only_affects_new_tags(store):
    old = add("Caliper")
    with db.open_connection() as connection:
        assert asset_tags.set_type_code(connection, "caliper", "cl", expected="CAL") == "CL"
        asset_tags.set_prefix(connection, "qc")
    assert add("Caliper") == "QC-CL-0002"
    assert old in all_tags() and old == "TAG-CAL-0001"
    with db.open_connection() as connection:
        rows = asset_tags.list_type_codes(connection, ["Caliper", "Retired Gauge"])
        assert [(row.category, row.code, row.stored) for row in rows] == [
            ("Caliper", "CL", True), ("Retired Gauge", "RG", False),
        ]


def test_codes_are_validated_unique_and_protected_from_stale_edits(store):
    with db.open_connection() as connection:
        for bad in ("A", "TOOLONG", "A B", "", "A-B"):
            with pytest.raises(ValueError, match="2 to 4"):
                asset_tags.set_type_code(connection, "Caliper", bad)
        with pytest.raises(ValueError, match='already used by "ID Micrometer"'):
            asset_tags.set_type_code(connection, "Caliper", "idm", known_categories=DEFAULT_CATEGORIES)
        with pytest.raises(ValueError, match="Choose a category"):
            asset_tags.set_type_code(connection, " ", "AB")
        with pytest.raises(RuntimeError, match="changed to CAL"):
            asset_tags.set_type_code(connection, "Caliper", "XX", expected="OLD")
        assert connection.execute(f"SELECT COUNT(*) FROM {TYPE_CODE_TABLE}").fetchone()[0] == 0


def test_prefix_is_validated_and_stale_edits_are_refused(store):
    with db.open_connection() as connection:
        for bad in ("", "   ", "bad prefix!", "TOOLONGPRE", "A-B"):
            with pytest.raises(ValueError):
                asset_tags.set_prefix(connection, bad)
        asset_tags.set_prefix(connection, "acme2", expected="TAG")
    with db.open_connection() as connection:
        with pytest.raises(RuntimeError, match='changed to "ACME2"'):
            asset_tags.set_prefix(connection, "other", expected="TAG")
        assert asset_tags.get_settings(connection).prefix == "ACME2"


@pytest.mark.parametrize("column,value", [("prefix", "bad prefix"), ("next_sequence", 0)])
def test_invalid_shared_settings_fail_visibly_instead_of_resetting(store, column, value):
    with db.open_connection() as connection:
        asset_tags.ensure_schema(connection)
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(f"UPDATE {TAG_SETTINGS_TABLE} SET {column} = ?", (value,))
    with db.open_connection() as connection:
        with pytest.raises(RuntimeError, match="invalid"):
            asset_tags.get_settings(connection)


def test_two_computers_adding_at_once_never_share_a_number(store):
    with db.open_connection() as connection:
        asset_tags.ensure_schema(connection)
    script = (
        "import json,sys; from inspection_tools import db, asset_tags; db.configure_database(sys.argv[1]); "
        "values = json.loads(sys.argv[2])\n"
        "for _ in range(6):\n"
        "    with db.open_connection() as connection:\n"
        "        asset_tags.add_tool_with_new_tag(connection, values)\n"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(store), json.dumps(tool(category))],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for category in ("Caliper", "Thread Gauge")
    ]
    try:
        for process in processes:
            _output, error = process.communicate(timeout=60)
            assert process.returncode == 0, error
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()
    numbers = sorted(int(re.search(r"-(\d+)$", tag).group(1)) for tag in all_tags())
    assert numbers == list(range(1, 13))


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def test_add_dialog_previews_the_tag_for_the_chosen_category_and_assigns_it_on_save(store, root):
    screen = gui.InspectionToolsTab(root)
    screen.open_add_dialog(wait=False)
    entries = screen._active_editor["entries"]
    assert entries["asset_tag"].get() == "TAG-???-0001"
    assert str(entries["asset_tag"].cget("state")) == "readonly"
    entries["category"].set("Thread Gauge")
    entries["category"].event_generate("<<ComboboxSelected>>")
    assert entries["asset_tag"].get() == "TAG-THD-0001"
    screen._active_editor["save"]()
    assert all_tags() == ["TAG-THD-0001"]
    entries = None
    screen.open_add_dialog(wait=False)
    assert screen._active_editor["entries"]["asset_tag"].get() == "TAG-???-0002"
    screen._active_editor["dialog"].destroy()


def test_save_tells_the_user_when_another_computer_took_the_previewed_number(store, root, monkeypatch):
    shown = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: shown.append(a))
    screen = gui.InspectionToolsTab(root)
    screen.open_add_dialog(wait=False)
    entries = screen._active_editor["entries"]
    entries["category"].set("Caliper")
    entries["category"].event_generate("<<ComboboxSelected>>")
    assert entries["asset_tag"].get() == "TAG-CAL-0001"
    assert add("Caliper") == "TAG-CAL-0001"
    screen._active_editor["save"]()
    assert all_tags() == ["TAG-CAL-0001", "TAG-CAL-0002"]
    assert shown and "TAG-CAL-0002" in shown[0][1]


def test_editing_a_tool_never_changes_its_tag_or_category_code(store, root):
    tag = add("Caliper")
    with db.open_connection() as connection:
        saved = db.list_tools(connection)[0]
    screen = gui.InspectionToolsTab(root)
    screen.open_edit_dialog(saved, wait=False)
    entries = screen._active_editor["entries"]
    assert str(entries["asset_tag"].cget("state")) == "readonly" and entries["asset_tag"].get() == tag
    entries["category"].set("Thread Gauge")
    screen._active_editor["save"]()
    assert all_tags() == [tag]


@pytest.fixture
def application(store, root):
    app = metrology_app.MetrologyApplication(root, store, title_window=None, allow_database_switch=False)
    menu = tk.Menu(root)
    app.build_menu(menu)
    settings = root.nametowidget(menu.entrycget(menu.index("end"), "menu"))
    return app, settings


def entry_state(menu, label):
    return next(str(menu.entrycget(index, "state")) for index in range(menu.index("end") + 1)
                if menu.type(index) == "command" and menu.entrycget(index, "label") == label)


def test_only_administrators_can_change_the_shared_tag_settings(application, root, monkeypatch):
    app, settings = application
    for label in ("Asset Tag Prefix...", "Asset Tag Type Codes..."):
        assert entry_state(settings, label) == "normal"
    set_administrator(root, False)
    menu = tk.Menu(root)
    app.build_menu(menu)
    locked = root.nametowidget(menu.entrycget(menu.index("end"), "menu"))
    for label in ("Asset Tag Prefix...", "Asset Tag Type Codes...", ):
        assert entry_state(locked, label) == "disabled"
    assert entry_state(locked, "Manage Lookup Lists...") == "normal"
    shown, asked = [], []
    monkeypatch.setattr(metrology_app.messagebox, "showinfo", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(metrology_app.simpledialog, "askstring", lambda *a, **k: asked.append(a) or "ZZ")
    app.edit_asset_tag_prefix()
    app.edit_type_codes()
    assert not asked and len(shown) == 2 and all("administrator" in message[1] for message in shown)
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection).prefix == "TAG"


def test_administrator_changes_the_shared_prefix_and_sees_an_example(application, monkeypatch):
    app, _settings = application
    shown, errors = [], []
    monkeypatch.setattr(metrology_app.messagebox, "showinfo", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(metrology_app.messagebox, "showerror", lambda *a, **k: errors.append(a))
    answers = iter(["bad prefix!", "qc"])
    monkeypatch.setattr(metrology_app.simpledialog, "askstring", lambda *a, **k: next(answers))
    app.edit_asset_tag_prefix()
    assert errors and errors[0][0] == "Invalid prefix"
    app.edit_asset_tag_prefix()
    assert 'QC-CAL-0001' in shown[-1][1]
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection).prefix == "QC"


def test_stale_prefix_edit_is_reported_and_not_saved(application, monkeypatch):
    app, _settings = application
    errors = []
    monkeypatch.setattr(metrology_app.messagebox, "showerror", lambda *a, **k: errors.append(a))

    def other_computer_changes_it(*_args, **_kwargs):
        with db.open_connection() as connection:
            asset_tags.set_prefix(connection, "first")
        return "second"

    monkeypatch.setattr(metrology_app.simpledialog, "askstring", other_computer_changes_it)
    app.edit_asset_tag_prefix()
    assert errors and "changed" in errors[0][1]
    with db.open_connection() as connection:
        assert asset_tags.get_settings(connection).prefix == "FIRST"


def test_type_code_dialog_lists_codes_and_saves_a_change(store, root, monkeypatch):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    answers = iter(["idm", "zz"])
    monkeypatch.setattr(gui.simpledialog, "askstring", lambda *a, **k: next(answers))
    seen = {}

    def interact():
        dialog = next(widget for widget in root.winfo_children() if isinstance(widget, tk.Toplevel))
        tree = next(widget for widget in descendants(dialog) if isinstance(widget, ttk.Treeview))
        change = next(widget for widget in descendants(dialog)
                      if isinstance(widget, ttk.Button) and widget.cget("text") == "Change Code...")
        seen["rows"] = [tree.item(item, "values") for item in tree.get_children()]
        tree.selection_set(tree.get_children()[3])
        change.invoke()
        seen["after_conflict"] = tree.item(tree.get_children()[3], "values")
        change.invoke()
        seen["after_change"] = tree.item(tree.get_children()[3], "values")
        dialog.destroy()

    root.after(100, interact)
    gui.open_type_codes_dialog(root)
    assert seen["rows"][3][:2] == ("Caliper", "CAL") and seen["rows"][3][2] == "suggested"
    assert errors and "already used" in errors[0][1]
    assert seen["after_conflict"][:2] == ("Caliper", "CAL")
    assert seen["after_change"][:2] == ("Caliper", "ZZ") and seen["after_change"][2] == ""
    with db.open_connection() as connection:
        assert asset_tags.type_code_for(connection, "Caliper") == "ZZ"


def test_example_database_uses_its_own_prefix(tmp_path):
    from datetime import date

    from master_front_end.example_data import build_example_database

    path = build_example_database(tmp_path / "example.sqlite3", today=date(2026, 10, 26))
    with database.open_connection(path) as connection:
        settings = asset_tags.get_settings(connection)
        assert settings.prefix == "EX" and settings.next_sequence == 5
        assert connection.execute(
            f"SELECT COUNT(*) FROM {TAG_SETTINGS_TABLE}").fetchone()[0] == 1
