from __future__ import annotations

import os
import sys
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from pathlib import Path

from inspection_tools import asset_tags, db
from inspection_tools.app_paths import get_config_dir
from inspection_tools.gui import InspectionToolsTab, open_manage_lookup_lists_dialog, open_type_codes_dialog
from inspection_tools.stores import LocalMetrologyStore, MetrologyStore

from .database_picker import choose_database
from .database_registry import DatabaseRegistry
from qms_common.administrator import is_administrator
from qms_common.database_targets import PostgreSQLTarget
from qms_common.theme import apply_saved_theme


class MetrologyApplication:
    """Builds this module's screens.

    ``content_parent`` is where the tab Notebook is packed (a plain Frame when embedded in the
    master front end shell, or the root window itself when run standalone). ``title_window``,
    if given, is the actual top-level window whose title bar should reflect the connected
    database - pass ``None`` when embedded, since the shell owns the window title.
    """

    def __init__(
        self,
        content_parent: tk.Widget,
        database_path: Path | PostgreSQLTarget,
        registry: DatabaseRegistry | None = None,
        title_window: tk.Misc | None = None,
        allow_database_switch: bool = True,
        store: MetrologyStore | None = None,
    ) -> None:
        self.content_parent = content_parent
        self.title_window = title_window
        self.registry = registry or DatabaseRegistry()
        self.allow_database_switch = allow_database_switch
        self.database_path = database_path
        self.store = store or LocalMetrologyStore()
        db.configure_database(database_path)

        self.tabs = ttk.Notebook(content_parent)
        self.tabs.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)
        self.refreshable_tabs: list[InspectionToolsTab] = []
        self.add_tab("Inspection Tools", InspectionToolsTab(self.tabs, store=self.store))

        self._update_title()

    def add_tab(self, title: str, content: ttk.Frame) -> None:
        self.tabs.add(content, text=title)
        if isinstance(content, InspectionToolsTab):
            self.refreshable_tabs.append(content)

    def build_menu(self, menu_bar: tk.Menu) -> None:
        """Add this module's Database/Settings menus to an existing menu bar."""
        if self.allow_database_switch:
            database_menu = tk.Menu(menu_bar, tearoff=0)
            database_menu.add_command(label="Manage Databases...", command=self.manage_databases)
            database_menu.add_separator()
            database_menu.add_command(label="Current Database Location...", command=self.show_current_database)
            menu_bar.add_cascade(label="Database", menu=database_menu)

        settings_menu = tk.Menu(menu_bar, tearoff=0)
        tag_state = tk.NORMAL if is_administrator(self.content_parent) else tk.DISABLED
        settings_menu.add_command(label="Asset Tag Prefix...", command=self.edit_asset_tag_prefix, state=tag_state)
        settings_menu.add_command(label="Asset Tag Type Codes...", command=self.edit_type_codes, state=tag_state)
        settings_menu.add_command(label="Manage Lookup Lists...", command=self.manage_lookup_lists)
        settings_menu.add_separator()
        settings_menu.add_command(label="Open Config Folder...", command=self.open_config_folder)
        menu_bar.add_cascade(label="Settings", menu=settings_menu)

    def _update_title(self) -> None:
        if self.title_window is not None:
            name = self.database_path.name if isinstance(self.database_path, Path) else self.database_path.database
            self.title_window.title(f"Metrology - {name}")

    def manage_databases(self) -> None:
        selected_path = choose_database(self.content_parent.winfo_toplevel(), self.registry)
        if selected_path is None or selected_path == self.database_path:
            return
        self.database_path = selected_path
        db.configure_database(selected_path)
        self.store = LocalMetrologyStore()
        self._update_title()
        for tab in self.refreshable_tabs:
            tab.store = self.store
            tab.refresh_tools()

    def show_current_database(self) -> None:
        messagebox.showinfo(
            "Current Database",
            f"Metrology is currently connected to:\n{self.database_path}",
            parent=self.content_parent,
        )

    def _require_administrator(self, title: str) -> bool:
        if is_administrator(self.content_parent):
            return True
        messagebox.showinfo(title, "Only an administrator can change this shared setting.", parent=self.content_parent)
        return False

    def edit_asset_tag_prefix(self) -> None:
        if not self._require_administrator("Asset Tag Prefix"):
            return
        try:
            settings = self.store.get_tag_settings()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unable to load asset tag settings", str(error), parent=self.content_parent)
            return

        new_prefix = simpledialog.askstring(
            "Asset Tag Prefix",
            "Prefix at the start of every new asset tag (up to 8 letters or numbers, e.g. QC).\n"
            "This is shared by every PC using this database. Tags already assigned never change.",
            initialvalue=settings.prefix,
            parent=self.content_parent,
        )
        if new_prefix is None:
            return

        try:
            saved = self.store.set_prefix(new_prefix, expected=settings.prefix)
        except ValueError as error:
            messagebox.showerror("Invalid prefix", str(error), parent=self.content_parent)
            return
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unable to save asset tag settings", str(error), parent=self.content_parent)
            return

        example = asset_tags.format_tag(saved, "CAL", settings.next_sequence)
        messagebox.showinfo(
            "Asset Tag Prefix Updated",
            f'New tools will be tagged like "{example}". Existing tags are unchanged.',
            parent=self.content_parent,
        )

    def edit_type_codes(self) -> None:
        if self._require_administrator("Asset Tag Type Codes"):
            open_type_codes_dialog(self.content_parent.winfo_toplevel(), store=self.store)

    def manage_lookup_lists(self) -> None:
        open_manage_lookup_lists_dialog(self.content_parent.winfo_toplevel(), store=self.store)

    def open_config_folder(self) -> None:
        try:
            config_dir = get_config_dir()
        except OSError as error:
            messagebox.showerror("Unable to open config folder", str(error), parent=self.content_parent)
            return

        try:
            if sys.platform.startswith("win"):
                os.startfile(config_dir)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                os.system(f'open "{config_dir}"')
            else:
                os.system(f'xdg-open "{config_dir}"')
        except OSError as error:
            messagebox.showerror("Unable to open config folder", str(error), parent=self.content_parent)
            return


def main() -> None:
    root = tk.Tk()
    apply_saved_theme(root)
    root.withdraw()
    try:
        registry = DatabaseRegistry()
        database_path = choose_database(root, registry)
    except RuntimeError as error:
        from tkinter import messagebox

        messagebox.showerror("Metrology startup failed", str(error), parent=root)
        root.destroy()
        return
    if database_path is None:
        root.destroy()
        return

    root.geometry("1100x620")
    root.minsize(800, 460)

    app = MetrologyApplication(root, database_path, registry=registry, title_window=root)
    menu_bar = tk.Menu(root)
    app.build_menu(menu_bar)
    root.config(menu=menu_bar)

    root.deiconify()
    root.mainloop()
