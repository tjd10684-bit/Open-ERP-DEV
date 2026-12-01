import io
import sqlite3
import tempfile
import tkinter as tk
import unittest
from contextlib import redirect_stderr
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from inspection_tools import db
from inspection_tools.app_paths import get_app_root, get_config_dir
from inspection_tools.cli import build_parser, main
from inspection_tools.gui import _LookupListEditor, build_suggested_name, build_tool_values, open_manage_lookup_lists_dialog
from inspection_tools.models import InspectionTool
from inspection_tools.reference_data import DEFAULT_CATEGORIES, DEFAULT_MANUFACTURERS, ReferenceData
from inspection_tools.database_picker import DatabasePicker
from inspection_tools.database_registry import DatabaseRegistry
from inspection_tools.app import MetrologyApplication


class InspectionToolTests(unittest.TestCase):
    def setUp(self):
        # Isolate the "next to the app" config folder so tests never write into
        # this repository's real config directory, while still exercising the
        # real default-path wiring used by DatabaseRegistry/ReferenceData.
        self._config_dir = Path(tempfile.mkdtemp()) / "config"
        for target in (
            "inspection_tools.database_registry.get_config_dir",
        ):
            patcher = patch(target, return_value=self._config_dir)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("inspection_tools.reference_data.get_app_root", return_value=self._config_dir.parent)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tool_serializes_for_json_consumers(self):
        tool = InspectionTool(
            id=UUID("940a242a-3761-4a3a-9ac5-1eedc8bf3379"),
            name="Digital Caliper",
            category="Caliper",
            manufacturer="Example",
            model="DC-150",
            serial_number="DC-001",
            asset_tag=None,
            description=None,
            calibration_interval_days=365,
            last_calibrated_on=date(2026, 1, 15),
            next_calibration_due_on=date(2027, 1, 15),
            status="serviceable",
            range_min=0.0,
            range_max=6.0,
            range_unit="in",
            created_at=datetime(2026, 1, 15, tzinfo=timezone.utc),
            updated_at=datetime(2026, 1, 15, tzinfo=timezone.utc),
        )

        result = tool.to_dict()

        self.assertEqual(result["id"], "940a242a-3761-4a3a-9ac5-1eedc8bf3379")
        self.assertEqual(result["last_calibrated_on"], "2026-01-15")
        self.assertEqual(result["created_at"], "2026-01-15T00:00:00+00:00")

    def test_parser_accepts_add_show_and_gui_commands(self):
        parser = build_parser()
        add_args = parser.parse_args(["add", "--name", "Caliper", "--category", "Caliper"])
        show_args = parser.parse_args(["show", "940a242a-3761-4a3a-9ac5-1eedc8bf3379"])
        gui_args = parser.parse_args(["gui"])

        self.assertEqual(add_args.name, "Caliper")
        self.assertEqual(add_args.status, "serviceable")
        self.assertEqual(show_args.id, UUID("940a242a-3761-4a3a-9ac5-1eedc8bf3379"))
        self.assertEqual(gui_args.command, "gui")

    def test_gui_form_values_validate_and_normalize(self):
        values = build_tool_values({
            "name": " Caliper ",
            "category": " Measuring ",
            "manufacturer": "",
            "model": " DC-150 ",
            "serial_number": " DC-001 ",
            "asset_tag": "",
            "description": "",
            "calibration_interval_days": "365",
            "last_calibrated_on": "2026-01-15",
            "next_calibration_due_on": "2027-01-15",
            "status": "serviceable",
            "range_min": "0",
            "range_max": "6",
            "range_unit": "in",
        })

        self.assertEqual(values["name"], "Caliper")
        self.assertIsNone(values["manufacturer"])
        self.assertEqual(values["calibration_interval_days"], 365)
        self.assertEqual(values["last_calibrated_on"], date(2026, 1, 15))
        self.assertEqual(values["range_min"], 0.0)
        self.assertEqual(values["range_max"], 6.0)
        self.assertEqual(values["range_unit"], "in")

    def test_gui_form_values_reject_invalid_calibration_interval(self):
        fields = {
            "name": "Caliper",
            "category": "Measuring",
            "manufacturer": "",
            "model": "",
            "serial_number": "",
            "asset_tag": "",
            "description": "",
            "calibration_interval_days": "zero",
            "last_calibrated_on": "",
            "next_calibration_due_on": "",
            "status": "serviceable",
            "range_min": "",
            "range_max": "",
            "range_unit": "",
        }

        with self.assertRaisesRegex(ValueError, "whole number"):
            build_tool_values(fields)

    def test_gui_form_values_reject_incomplete_range(self):
        fields = {
            "name": "Caliper",
            "category": "Measuring",
            "manufacturer": "",
            "model": "",
            "serial_number": "",
            "asset_tag": "",
            "description": "",
            "calibration_interval_days": "",
            "last_calibrated_on": "",
            "next_calibration_due_on": "",
            "status": "serviceable",
            "range_min": "0",
            "range_max": "",
            "range_unit": "in",
        }

        with self.assertRaisesRegex(ValueError, "Range Min and Range Max"):
            build_tool_values(fields)

    def test_metrology_application_hosts_inspection_tools_tab(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            db.configure_database(database_path)
            with db.open_connection() as connection:
                db.add_tool(
                    connection,
                    {
                        "name": "Caliper",
                        "category": "Measuring",
                        "manufacturer": None,
                        "model": None,
                        "serial_number": "GUI-001",
                        "asset_tag": None,
                        "description": None,
                        "calibration_interval_days": None,
                        "last_calibrated_on": None,
                        "next_calibration_due_on": None,
                        "status": "serviceable",
                    },
                )

            root = tk.Tk()
            root.withdraw()
            try:
                app = MetrologyApplication(root, database_path, title_window=root)
                menu_bar = tk.Menu(root)
                app.build_menu(menu_bar)
                root.config(menu=menu_bar)

                self.assertEqual(root.title(), f"Metrology - {database_path.name}")
                self.assertEqual(len(app.tabs.tabs()), 1)
                self.assertEqual(app.tabs.tab(app.tabs.tabs()[0], "text"), "Inspection Tools")
                inventory_tab = app.tabs.nametowidget(app.tabs.tabs()[0])
                self.assertEqual(len(inventory_tab.tree.get_children()), 1)
                displayed_menu_bar = root.nametowidget(root["menu"])
                self.assertIn("Database", [displayed_menu_bar.entrycget(index, "label") for index in range(displayed_menu_bar.index(tk.END) + 1)])
            finally:
                root.destroy()

    def test_sqlite_database_round_trips_inspection_tool(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            db.configure_database(database_path)
            with db.open_connection() as connection:
                inserted = db.add_tool(
                    connection,
                    {
                        "name": "Digital Caliper",
                        "category": "Caliper",
                        "manufacturer": "Example",
                        "model": "DC-150",
                        "serial_number": "DC-001",
                        "asset_tag": None,
                        "description": None,
                        "calibration_interval_days": 365,
                        "last_calibrated_on": date(2026, 1, 15),
                        "next_calibration_due_on": date(2027, 1, 15),
                        "status": "serviceable",
                        "range_min": 0.0,
                        "range_max": 6.0,
                        "range_unit": "in",
                    },
                )
            with db.open_connection() as connection:
                tools = db.list_tools(connection)
                fetched = db.get_tool(connection, inserted.id)

            self.assertEqual(len(tools), 1)
            self.assertEqual(tools[0].id, inserted.id)
            self.assertEqual(fetched, inserted)
            self.assertEqual(fetched.next_calibration_due_on, date(2027, 1, 15))
            self.assertEqual(fetched.range_min, 0.0)
            self.assertEqual(fetched.range_max, 6.0)
            self.assertEqual(fetched.range_unit, "in")

    def test_build_suggested_name_combines_available_parts(self):
        self.assertEqual(
            build_suggested_name("Caliper", "Mitutoyo", "0-6 in"),
            "Caliper Mitutoyo - (0-6 in)",
        )
        self.assertEqual(build_suggested_name("Caliper", "", ""), "Caliper")
        self.assertEqual(build_suggested_name("", "", "0-6 in"), "(0-6 in)")
        self.assertEqual(build_suggested_name("", "", ""), "")

    def test_database_registry_remembers_default_and_recent_paths(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            settings_path = Path(temporary_directory) / "preferences" / "databases.json"
            registry = DatabaseRegistry(settings_path)
            first = Path(temporary_directory) / "first.db"
            second = Path(temporary_directory) / "second.db"

            registry.remember(first)
            registry.remember(second)
            registry.remember(first)
            settings = registry.load()

            self.assertEqual(settings["default"], str(first.resolve()))
            self.assertEqual(settings["databases"], [str(first.resolve()), str(second.resolve())])

            registry.forget(first)
            settings = registry.load()
            self.assertEqual(settings["default"], str(second.resolve()))
            self.assertEqual(settings["databases"], [str(second.resolve())])

    def test_database_picker_attaches_and_remembers_selected_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = tk.Tk()
            root.withdraw()
            database_path = Path(temporary_directory) / "existing.sqlite"
            sqlite3.connect(database_path).close()
            registry = DatabaseRegistry(Path(temporary_directory) / "settings.json")
            try:
                picker = DatabasePicker(root, registry)
                root.update_idletasks()
                self.assertEqual(picker.window.state(), "normal")
                with patch("inspection_tools.database_picker.messagebox.askyesno", return_value=True):
                    picker._attach(database_path)
                self.assertEqual(picker.selected_path, database_path.resolve())
                self.assertEqual(registry.load()["default"], str(database_path.resolve()))
                connection = sqlite3.connect(database_path)
                try:
                    self.assertTrue(db.has_inventory_schema(connection))
                finally:
                    connection.close()
            finally:
                root.destroy()

    def test_database_picker_opens_a_dropped_database_and_rejects_other_files(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = tk.Tk()
            root.withdraw()
            database_path = Path(temporary_directory) / "dropped.sqlite3"
            sqlite3.connect(database_path).close()
            other = Path(temporary_directory) / "notes.txt"
            other.write_text("x", encoding="utf-8")
            registry = DatabaseRegistry(Path(temporary_directory) / "settings.json")
            try:
                picker = DatabasePicker(root, registry)
                with patch("inspection_tools.database_picker.messagebox.showwarning") as warning:
                    picker.handle_drop([other])
                warning.assert_called_once()
                self.assertIsNone(picker.selected_path)
                with patch("inspection_tools.database_picker.messagebox.askyesno", return_value=True):
                    picker.handle_drop([database_path])
                self.assertEqual(picker.selected_path, database_path.resolve())
            finally:
                root.destroy()

    def test_schema_is_packaged_and_declares_catalog_table(self):
        schema_path = Path(__file__).parents[1] / "src" / "inspection_tools" / "schema.sql"
        schema = schema_path.read_text(encoding="utf-8")

        self.assertIn("CREATE TABLE IF NOT EXISTS inspection_tools", schema)
        self.assertIn("serial_number TEXT UNIQUE", schema)
        self.assertIn("next_calibration_due_on TEXT", schema)

    def test_cli_reports_missing_database_selection(self):
        error = io.StringIO()
        with patch("inspection_tools.db._database_path", None), patch.dict(
            "os.environ", {"METROLOGY_DATABASE_PATH": ""}, clear=True
        ), redirect_stderr(error):
            result = main(["list"])

        self.assertEqual(result, 1)
        self.assertIn("No Metrology database is selected", error.getvalue())

    def _make_tool_values(self, **overrides):
        values = {
            "asset_tag": "MET-0001",
            "name": "Test Caliper",
            "category": "Caliper",
            "manufacturer": "Mitutoyo",
            "model": "CD-6",
            "serial_number": "SN123",
            "description": "desc",
            "calibration_interval_days": 365,
            "status": "serviceable",
            "last_calibrated_on": None,
            "next_calibration_due_on": None,
            "range_min": None,
            "range_max": None,
            "range_unit": None,
        }
        values.update(overrides)
        return values

    def test_find_tool_by_asset_tag_returns_match_or_none(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        try:
            db.initialize_schema(connection)
            tool = db.add_tool(connection, self._make_tool_values())

            found = db.find_tool_by_asset_tag(connection, "MET-0001")
            self.assertIsNotNone(found)
            self.assertEqual(found.id, tool.id)

            self.assertIsNone(db.find_tool_by_asset_tag(connection, "MET-9999"))
        finally:
            connection.close()

    def test_update_tool_changes_details_but_preserves_asset_tag_and_calibration_dates(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        try:
            db.initialize_schema(connection)
            tool = db.add_tool(
                connection,
                self._make_tool_values(
                    last_calibrated_on=date(2023, 6, 1),
                    next_calibration_due_on=date(2024, 6, 1),
                ),
            )

            updated_values = self._make_tool_values(
                name="Renamed Caliper",
                last_calibrated_on=date(2023, 6, 1),
                next_calibration_due_on=date(2024, 6, 1),
            )
            updated = db.update_tool(connection, tool.id, updated_values)

            self.assertEqual(updated.name, "Renamed Caliper")
            self.assertEqual(updated.asset_tag, "MET-0001")
            self.assertEqual(updated.last_calibrated_on, date(2023, 6, 1))
            self.assertEqual(updated.next_calibration_due_on, date(2024, 6, 1))
        finally:
            connection.close()

    def test_calibration_events_are_appended_and_update_cached_tool_status(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        try:
            db.initialize_schema(connection)
            tool = db.add_tool(connection, self._make_tool_values())

            first_event = db.add_calibration_event(
                connection,
                tool.id,
                {
                    "performed_on": date(2023, 1, 1),
                    "next_due_on": date(2024, 1, 1),
                    "performed_by": "ACME Cal Lab",
                    "certificate_number": "CERT-1",
                    "offset_notes": None,
                    "notes": "first cal",
                },
            )
            db.add_calibration_event(
                connection,
                tool.id,
                {
                    "performed_on": date(2024, 1, 15),
                    "next_due_on": date(2025, 1, 15),
                    "performed_by": "ACME Cal Lab",
                    "certificate_number": "CERT-2",
                    "offset_notes": "+0.0002 in",
                    "notes": "second cal",
                },
            )

            events = db.list_calibration_events(connection, tool.id)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0].certificate_number, "CERT-2")
            self.assertEqual(events[1].certificate_number, "CERT-1")

            refreshed_tool = db.get_tool(connection, tool.id)
            self.assertEqual(refreshed_tool.last_calibrated_on, date(2024, 1, 15))
            self.assertEqual(refreshed_tool.next_calibration_due_on, date(2025, 1, 15))

            preserved_event = db.get_calibration_event(connection, first_event.id)
            self.assertEqual(preserved_event.certificate_number, "CERT-1")
        finally:
            connection.close()

    def test_edit_dialog_opens_and_closes_for_existing_tool(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            db.configure_database(database_path)
            with db.open_connection() as connection:
                tool = db.add_tool(connection, self._make_tool_values())

            root = tk.Tk()
            root.withdraw()
            try:
                app = MetrologyApplication(root, database_path)
                inventory_tab = app.tabs.nametowidget(app.tabs.tabs()[0])

                def close_edit_dialog():
                    for dialog in root.winfo_children():
                        if isinstance(dialog, tk.Toplevel) and dialog.title().startswith("Edit"):
                            dialog.destroy()

                root.after(50, close_edit_dialog)
                inventory_tab.open_edit_dialog(tool)

                with db.open_connection() as connection:
                    events = db.list_calibration_events(connection, tool.id)
                self.assertEqual(events, [])
            finally:
                root.destroy()

    def test_get_app_root_defaults_to_project_root_when_not_frozen(self):
        with patch("sys.frozen", False, create=True):
            app_root = get_app_root()
        expected_root = Path(__file__).resolve().parents[1]
        self.assertEqual(app_root, expected_root)

    def test_get_app_root_uses_executable_folder_when_frozen(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            fake_executable = Path(temporary_directory) / "Metrology.exe"
            with patch("sys.frozen", True, create=True), patch("sys.executable", str(fake_executable)):
                app_root = get_app_root()
        self.assertEqual(app_root, Path(temporary_directory).resolve())

    def test_get_config_dir_creates_folder_next_to_app_root(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("inspection_tools.app_paths.get_app_root", return_value=Path(temporary_directory)):
                config_dir = get_config_dir()
            self.assertTrue(config_dir.is_dir())
            self.assertEqual(config_dir, Path(temporary_directory) / "config")

    def test_database_registry_defaults_next_to_app(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_dir = Path(temporary_directory) / "config"
            with patch("inspection_tools.database_registry.get_config_dir", return_value=config_dir):
                registry = DatabaseRegistry()
                self.assertEqual(registry.settings_path, config_dir / "databases.json")

    def test_reference_data_seeds_defaults_and_persists_edits(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_path = Path(temporary_directory) / "lookup_lists.json"
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            reference_data = ReferenceData(database_path, legacy_path=data_path)

            self.assertFalse(data_path.exists())
            self.assertEqual(reference_data.get_categories(), list(DEFAULT_CATEGORIES))
            self.assertEqual(reference_data.get_manufacturers(), list(DEFAULT_MANUFACTURERS))
            self.assertFalse(data_path.exists())

            reference_data.set_categories(["Caliper", "Custom Gauge"])
            reference_data.set_manufacturers(["Acme"])

            data_path.write_text(
                '{"categories": ["Different PC"], "manufacturers": ["Not authoritative"]}',
                encoding="utf-8",
            )
            reloaded = ReferenceData(database_path, legacy_path=data_path)
            self.assertEqual(reloaded.get_categories(), ["Caliper", "Custom Gauge"])
            self.assertEqual(reloaded.get_manufacturers(), ["Acme"])

    def test_reference_data_rejects_malformed_lists(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_path = Path(temporary_directory) / "lookup_lists.json"
            data_path.write_text('{"categories": "not-a-list"}', encoding="utf-8")
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            reference_data = ReferenceData(database_path, legacy_path=data_path)
            with self.assertRaises(RuntimeError):
                reference_data.get_categories()

    def test_reference_data_set_categories_and_manufacturers_persist(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_path = Path(temporary_directory) / "lookup_lists.json"
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            reference_data = ReferenceData(database_path, legacy_path=data_path)

            reference_data.set_categories(["Caliper", "Optical Comparator"])
            reference_data.set_manufacturers(["Mitutoyo", "Acme"])

            reloaded = ReferenceData(database_path, legacy_path=data_path)
            self.assertEqual(reloaded.get_categories(), ["Caliper", "Optical Comparator"])
            self.assertEqual(reloaded.get_manufacturers(), ["Mitutoyo", "Acme"])

    def test_manage_lookup_lists_editor_add_rename_remove_persists(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_path = Path(temporary_directory) / "lookup_lists.json"
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            reference_data = ReferenceData(database_path, legacy_path=data_path)

            root = tk.Tk()
            root.withdraw()
            try:
                editor = _LookupListEditor(
                    root, "Categories", reference_data.get_categories(), reference_data.set_categories
                )

                with patch("inspection_tools.gui.simpledialog.askstring", return_value="Optical Comparator"):
                    editor._add()
                self.assertIn("Optical Comparator", reference_data.get_categories())

                new_index = editor._items.index("Optical Comparator")
                editor._listbox.selection_clear(0, tk.END)
                editor._listbox.selection_set(new_index)
                with patch(
                    "inspection_tools.gui.simpledialog.askstring",
                    return_value="Optical Comparator (Renamed)",
                ):
                    editor._rename()
                self.assertIn("Optical Comparator (Renamed)", reference_data.get_categories())

                renamed_index = editor._items.index("Optical Comparator (Renamed)")
                editor._listbox.selection_clear(0, tk.END)
                editor._listbox.selection_set(renamed_index)
                with patch("inspection_tools.gui.messagebox.askyesno", return_value=True):
                    editor._remove()
                self.assertNotIn("Optical Comparator (Renamed)", reference_data.get_categories())
            finally:
                root.destroy()

    def test_manage_lookup_lists_dialog_opens_and_closes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            data_path = Path(temporary_directory) / "lookup_lists.json"
            database_path = db.create_database_file(Path(temporary_directory) / "tools.db")
            with patch("inspection_tools.db._database_path", database_path):
                root = tk.Tk()
                root.withdraw()
                try:

                    def close_dialog():
                        for dialog in root.winfo_children():
                            if isinstance(dialog, tk.Toplevel) and dialog.title() == "Manage Lookup Lists":
                                dialog.destroy()

                    root.after(50, close_dialog)
                    open_manage_lookup_lists_dialog(root)
                    self.assertFalse(data_path.exists())
                    self.assertEqual(ReferenceData(database_path).get_categories(), list(DEFAULT_CATEGORIES))
                finally:
                    root.destroy()


if __name__ == "__main__":
    unittest.main()
