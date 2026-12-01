from __future__ import annotations

import sqlite3
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from inspection_tools import db
from qms_common.database_picker import DATABASE_EXTENSIONS
from qms_common.file_field import register_file_drop, single_file_from_drop
from qms_common.gui_helpers import center_window

from .database_registry import DatabaseRegistry


class DatabasePicker:
    def __init__(self, root: tk.Tk, registry: DatabaseRegistry) -> None:
        self.root = root
        self.registry = registry
        self.selected_path: Path | None = None
        self.settings = registry.load()

        self.window = tk.Toplevel(root)
        self.window.title("Choose Metrology Database")
        self.window.geometry("680x390")
        self.window.minsize(540, 320)
        self.window.protocol("WM_DELETE_WINDOW", self.cancel)

        self._build_layout()
        self._populate_databases()
        register_file_drop(self.window, self.handle_drop, include_children=True)
        self.window.deiconify()
        self.window.lift()
        center_window(self.window)
        self.window.grab_set()
        self.window.focus_set()

    def _build_layout(self) -> None:
        frame = ttk.Frame(self.window, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="Choose a Metrology database", font=("", 16, "bold")).pack(anchor=tk.W)
        ttk.Label(
            frame,
            text="Select a recent database, browse for a SQLite file (or drag it here), or create a new one.",
        ).pack(anchor=tk.W, pady=(4, 12))

        list_frame = ttk.Frame(frame)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.database_list = tk.Listbox(list_frame, height=8, exportselection=False)
        self.database_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.database_list.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.database_list.configure(yscrollcommand=scrollbar.set)
        self.database_list.bind("<Double-1>", lambda _event: self.open_selected())

        actions = ttk.Frame(frame)
        actions.pack(fill=tk.X, pady=(12, 0))
        ttk.Button(actions, text="Remove from List", command=self.remove_selected).pack(side=tk.LEFT)
        ttk.Button(actions, text="Browse...", command=self.browse_database).pack(side=tk.RIGHT)
        ttk.Button(actions, text="Create Database...", command=self.create_database).pack(side=tk.RIGHT, padx=8)
        ttk.Button(actions, text="Open Selected", command=self.open_selected).pack(side=tk.RIGHT)

    def _populate_databases(self) -> None:
        self.database_list.delete(0, tk.END)
        databases = self.settings["databases"]
        assert isinstance(databases, list)
        default = self.settings["default"]
        default_index = None
        for index, path in enumerate(databases):
            file_path = Path(path)
            display = str(file_path)
            if not file_path.is_file():
                display += "  (file not found)"
            self.database_list.insert(tk.END, display)
            if path == default:
                default_index = index
        if default_index is not None:
            self.database_list.selection_set(default_index)
            self.database_list.activate(default_index)

    def _selected_saved_path(self) -> Path | None:
        selection = self.database_list.curselection()
        if not selection:
            return None
        databases = self.settings["databases"]
        assert isinstance(databases, list)
        return Path(databases[selection[0]])

    def _attach(self, path: Path, initialize_if_needed: bool = False) -> None:
        path = path.expanduser().resolve()
        if not path.is_file():
            messagebox.showerror("Database not found", f"The selected file does not exist:\n{path}", parent=self.window)
            return

        try:
            connection = sqlite3.connect(path)
            try:
                has_schema = db.has_inventory_schema(connection)
                if not has_schema and not initialize_if_needed:
                    should_initialize = messagebox.askyesno(
                        "Initialize database?",
                        "This SQLite file does not contain a Metrology inventory table. "
                        "Would you like to add the Metrology schema to this file?",
                        parent=self.window,
                    )
                    if not should_initialize:
                        return
                if not has_schema:
                    db.initialize_schema(connection)
                    connection.commit()
            finally:
                connection.close()
        except (OSError, sqlite3.Error, RuntimeError) as error:
            messagebox.showerror("Unable to open database", str(error), parent=self.window)
            return

        try:
            self.registry.remember(path)
            self.settings = self.registry.load()
        except RuntimeError as error:
            messagebox.showerror("Unable to save database preference", str(error), parent=self.window)
            return

        self.selected_path = path
        self.window.destroy()

    def open_selected(self) -> None:
        path = self._selected_saved_path()
        if path is None:
            messagebox.showinfo("Select a database", "Choose a database from the list first.", parent=self.window)
            return
        self._attach(path)

    def handle_drop(self, paths: list[Path]) -> None:
        path, problem = single_file_from_drop(paths, DATABASE_EXTENSIONS, kind="SQLite database")
        if path is None:
            messagebox.showwarning("Choose Metrology Database", problem, parent=self.window)
            return
        self._attach(path)

    def browse_database(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self.window,
            title="Select a Metrology SQLite database",
            filetypes=(
                ("SQLite databases", "*.db *.sqlite *.sqlite3"),
                ("All files", "*.*"),
            ),
        )
        if filename:
            self._attach(Path(filename))

    def create_database(self) -> None:
        filename = filedialog.asksaveasfilename(
            parent=self.window,
            title="Create a Metrology database",
            defaultextension=".db",
            filetypes=(
                ("SQLite databases", "*.db"),
                ("SQLite databases", "*.sqlite"),
                ("All files", "*.*"),
            ),
        )
        if not filename:
            return
        path = Path(filename)
        if path.exists():
            messagebox.showinfo(
                "File already exists",
                "That file already exists. Select it with Open Selected or Browse instead.",
                parent=self.window,
            )
            return
        try:
            db.create_database_file(path)
        except (OSError, sqlite3.Error, RuntimeError) as error:
            messagebox.showerror("Unable to create database", str(error), parent=self.window)
            return
        self._attach(path, initialize_if_needed=True)

    def remove_selected(self) -> None:
        path = self._selected_saved_path()
        if path is None:
            messagebox.showinfo("Select a database", "Choose a database from the list first.", parent=self.window)
            return
        try:
            self.registry.forget(path)
            self.settings = self.registry.load()
        except RuntimeError as error:
            messagebox.showerror("Unable to update database list", str(error), parent=self.window)
            return
        self._populate_databases()

    def cancel(self) -> None:
        self.window.destroy()


def choose_database(root: tk.Tk, registry: DatabaseRegistry) -> Path | None:
    picker = DatabasePicker(root, registry)
    root.wait_window(picker.window)
    return picker.selected_path
