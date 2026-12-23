"""The master front end shell: a vertical sidebar of major modules on the left, and each
module's own screens (its horizontal tabs, if any) filling the rest of the window.
"""

from __future__ import annotations

import tkinter as tk
import os
import queue
import sqlite3
import threading
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from erp_api.client import ApiClient
from erp_api.access import ADMIN_PERMISSION, FULL_ACCESS, Access
from erp_api.recovery import missing_known_module_exports, restore_database_from_exports
from . import __version__
from .application_icon import apply_company_icon
from .backup_dialog import show_backup_settings, show_host_snapshots
from .company_profile_dialog import CompanyProfileDialog
from .diagnostics import about_text, log_dir, logger
from .document_folder import DocumentFolderDialog, open_in_file_manager
from .module_registry import (
    GROUPS, MODULES, ModuleEntry, MenuBuilder, ScheduleCommentSaver, ScheduleRowsLoader, open_todo_record,
    set_api_client,
    set_module_opener,
    set_schedule_comment_saver,
    set_schedule_rows_loader,
)
from .module_update_dialogs import TkModuleUpdates
from .session_timeout import DraftsDialog, SessionTimeout, change_timeout
from .todo_window import TodoSettingsDialog, show_todo
from .update_dialogs import UpdateChecker
from qms_common.backup_policy import backups_enabled
from qms_common import sync_guard
from qms_common.cpi_updates import get_cpi_updater
from qms_common.administrator import is_administrator, set_administrator, set_signed_in_employee
from .user_guide import TOUR_PATH
from qms_common.user_guide import show_user_guide
from qms_common.database import DatabaseRegistry, create_recovery_snapshot, get_database_path
from qms_common.document_store import DocumentRootNotConfigured, DocumentRootUnavailable, current_document_root
from qms_common.document_cleanup import acknowledge_reminder, reminder_due
from qms_common.gui_helpers import input_grabbed
from qms_common.report_widgets import ScrollableTab
from qms_common.session import DraftRecord, DraftStore, find_participants
from qms_common.theme import (
    DARK,
    LIGHT,
    add_theme_listener,
    apply_theme,
    current_mode,
    save_theme_preference,
    theme_menu,
)
from quote_builder.margin_settings import MarginLimitsDialog

# Easter egg: pressing Back this many times in a row opens EASTER_EGG_URL.
# Set high so it never fires by accident; lower it if a dev wants to use it.
EASTER_EGG_BACKS = 99
EASTER_EGG_URL = (
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ&start_radio=1&pp=ygUIcmlja3JvbGygBwE%3D"
)

# Modules a paired assistant may never switch the window to, even when the employee can open them.
AGENT_API_HIDDEN_MODULES = frozenset({"employee_registry"})

QT_DRAFT_MARKERS = {
    "part_builder.part": "line_editor",
    "quote_builder.quote": "saved_customer",
    "po_builder.purchase_order": "baseline",
    "invoicing.invoice": "data",
    "expense_tracker.purchase": "snapshot",
    "finance.scenario": "original_scenario",
    "material_planner.plan": "baseline",
    "material_certificates.certificate": "original_certificate",
    "inspection_front_end.plan": "original_signature",
    "inspection_front_end.inspection": "source_signature",
    "inspection_front_end.in_process": "source_signature",
}


def open_guided_tour(parent: tk.Misc, path: Path = TOUR_PATH) -> bool:
    """Open the bundled HTML tour (screenshots with described buttons) in the default browser."""
    try:
        if not path.is_file():
            raise OSError(f"{path} is missing.")
        if not webbrowser.open(path.as_uri()):
            raise OSError("No web browser could be started.")
    except OSError as error:
        logger.error("Could not open guided tour: %s", error)
        messagebox.showerror("Guided Tour", f"Could not open the guided tour:\n{error}", parent=parent)
        return False
    return True


class MasterShell:
    def __init__(
        self, root: tk.Tk, access: Access = FULL_ACCESS,
        schedule_rows_loader: ScheduleRowsLoader | None = None,
        schedule_comment_saver: ScheduleCommentSaver | None = None,
        api_client: "ApiClient | None" = None,
    ) -> None:
        self.root = root
        self.access = access
        self._api_client = api_client
        self._agent_api_server = None
        self._agent_api_actions: queue.Queue | None = None
        self._agent_api_poll_id: str | None = None
        # Set on the Tk thread while a person reviews an assistant step edit; read by API threads.
        self._agent_api_review_open = False
        from qms_common import desktop_api

        desktop_api.configure(api_client)
        root.bind("<Destroy>", lambda event: desktop_api.configure(None) if event.widget is root else None, add="+")
        apply_company_icon(root)
        # Only the modules this employee may use get a sidebar row.
        self._modules = [entry for entry in MODULES if access.module_allowed(entry.module_id)]
        if not self._modules:
            raise ValueError("The signed-in employee has no modules to open.")
        title = f"Open ERP {__version__}"
        self.root.title(f"{title} - {access.employee_name}" if access.employee_name else title)
        self.root.geometry("1300x800")
        self.root.minsize(1000, 600)

        self._containers: dict[str, ttk.Frame] = {}
        self._viewports: dict[str, ScrollableTab] = {}
        self._menu_builders: dict[str, MenuBuilder | None] = {}
        self._built_module_ids: set[str] = set()
        self._active_module_id: str | None = None
        self._menu_model: tk.Menu | None = None
        # Browser-style module history. Screens stay alive when hidden, so going back
        # returns to the module exactly as it was left, including unsaved work.
        self._nav_back: list[str] = []
        self._nav_forward: list[str] = []
        self._navigating = False
        self._backs_in_a_row = 0
        # Parallel to the Listbox rows: the module a row selects, or None for a group-header row.
        self._row_module_ids: list[str | None] = []
        self.dark_mode_var = tk.BooleanVar(master=root, value=current_mode() == DARK)
        self.update_checker = UpdateChecker(root, self._confirm_close, self._finish_close, TkModuleUpdates())
        self.cpi_updater = get_cpi_updater(root)
        # Only an administrator refreshes the shared CPI table or changes shared Metrology tag settings.
        set_administrator(root, access.allows(ADMIN_PERMISSION))
        set_signed_in_employee(root, access.employee_id, access.employee_name)
        self.cpi_updater.allowed = is_administrator(root)
        self.cpi_updater.updated_by = access.employee_name

        self._build_layout()
        set_module_opener(self.open_module, access)
        set_schedule_rows_loader(schedule_rows_loader)
        set_schedule_comment_saver(schedule_comment_saver)
        set_api_client(api_client)

        # The first permitted module (Part Builder for full access) is the default on launch.
        default_row = self._row_module_ids.index(self._modules[0].module_id)
        self.sidebar_list.selection_set(default_row)
        self._select_module(self._modules[0].module_id)
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self._backup_after_id = self.root.after(60 * 60 * 1000, self._periodic_backup)
        self._cleanup_notice: ttk.Frame | None = None
        self._cleanup_after_id = self.root.after(1500, self._check_folder_cleanup)
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")
        self.session_timeout: SessionTimeout | None = SessionTimeout(
            root, self._built_modules, before_close=self._cancel_backup, automatic_backup=self._automatic_backup,
        )

    def _built_modules(self) -> list[tuple[str, ttk.Frame]]:
        return [(entry.module_id, self._containers[entry.module_id])
                for entry in MODULES if entry.module_id in self._built_module_ids]

    def _build_layout(self) -> None:
        self.menu_ribbon = ttk.Frame(self.root, style="MenuBar.TFrame")
        self.menu_ribbon.pack(side="top", fill="x")

        self.back_button = ttk.Button(
            self.menu_ribbon, text="◀ Back", style="MenuBar.Toolbutton",
            command=self._go_back, state=tk.DISABLED,
        )
        self.back_button.pack(side="left")
        self.forward_button = ttk.Button(
            self.menu_ribbon, text="Forward ▶", style="MenuBar.Toolbutton",
            command=self._go_forward, state=tk.DISABLED,
        )
        self.forward_button.pack(side="left", padx=(0, 8))
        # Whoever can open Master Schedule gets the summary; it is packed first on the right so the
        # menu buttons that are rebuilt after it never move it.
        self.todo_button: ttk.Button | None = None
        if self.access.module_allowed("master_schedule"):
            self.todo_button = ttk.Button(
                self.menu_ribbon, text="To Do", style="MenuBar.Toolbutton", command=self.show_todo,
            )
            self.todo_button.pack(side="right", padx=(0, 8))
        self.root.bind("<Alt-Left>", lambda _event: self._go_back())
        self.root.bind("<Alt-Right>", lambda _event: self._go_forward())

        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)

        sidebar = ttk.Frame(outer, padding=(6, 8))
        sidebar.pack(side="left", fill="y")

        ttk.Label(sidebar, text="Open ERP", font=("", 13, "bold")).pack(anchor="w", padx=6, pady=(0, 10))

        self.sidebar_list = tk.Listbox(
            sidebar,
            exportselection=False,
            activestyle="none",
            highlightthickness=0,
            borderwidth=0,
            font=("", 11),
            width=24,
        )
        self._group_header_rows: list[int] = []

        modules_by_group: dict[str, list[ModuleEntry]] = {group: [] for group in GROUPS}
        for entry in self._modules:
            modules_by_group[entry.group].append(entry)

        for group in [group for group in GROUPS if modules_by_group[group]]:
            if self._row_module_ids:
                self.sidebar_list.insert("end", "")
                self._row_module_ids.append(None)
            self.sidebar_list.insert("end", group.upper())
            self._row_module_ids.append(None)
            header_row = self.sidebar_list.size() - 1
            self._group_header_rows.append(header_row)

            for entry in modules_by_group[group]:
                self.sidebar_list.insert("end", f"  {entry.label}")
                self._row_module_ids.append(entry.module_id)

        add_theme_listener(self.sidebar_list, self._apply_sidebar_colors)
        self.sidebar_list.pack(fill="y", expand=True, padx=4)
        self.sidebar_list.bind("<<ListboxSelect>>", self._on_sidebar_select)

        ttk.Separator(outer, orient="vertical").pack(side="left", fill="y")

        self.content_area = ttk.Frame(outer)
        self.content_area.pack(side="left", fill="both", expand=True)

        for entry in MODULES:
            viewport = ScrollableTab(self.content_area, padding=0)
            self._viewports[entry.module_id] = viewport
            self._containers[entry.module_id] = viewport.content

        # Use a themed in-window ribbon instead of the native OS menu bar so dark mode can
        # control this strip too.
        self.root.configure(menu="")

    def _apply_sidebar_colors(self, colors: dict[str, str]) -> None:
        # The sidebar sits on the window background (not a white list box) in both modes.
        self.sidebar_list.configure(
            background=colors["bg"],
            foreground=colors["fg"],
            selectbackground=colors["select_bg"],
            selectforeground=colors["select_fg"],
        )
        for row in self._group_header_rows:
            self.sidebar_list.itemconfig(
                row, foreground=colors["hint"], selectbackground=colors["bg"], selectforeground=colors["hint"]
            )

    def _on_sidebar_select(self, _event=None) -> None:
        selection = self.sidebar_list.curselection()
        if not selection:
            return
        module_id = self._row_module_ids[selection[0]]
        if module_id is None:
            # A blank spacer or group-header row isn't selectable; restore the previous
            # (or default) selection instead of leaving the sidebar on a dead row.
            self.sidebar_list.selection_clear(0, "end")
            active_row = self._row_module_ids.index(self._active_module_id or self._modules[0].module_id)
            self.sidebar_list.selection_set(active_row)
            return
        self._select_module(module_id)

    def open_module(self, module_id: str) -> bool:
        """Show ``module_id`` as if it were picked in the sidebar (used for cross-module jumps).

        Returns False, after telling the user, when the signed-in employee can't use the module.
        """
        if not self.access.module_allowed(module_id):
            messagebox.showinfo(
                "Not Available", f"You don't have access to {self._module_label(module_id)}.\n\n"
                "Ask an administrator if you need it.", parent=self.root,
            )
            return False
        self.sidebar_list.selection_clear(0, "end")
        self.sidebar_list.selection_set(self._row_module_ids.index(module_id))
        self._select_module(module_id)
        self.root.update_idletasks()
        return True

    def _select_module(self, module_id: str) -> None:
        if self._active_module_id == module_id:
            return

        previous = self._active_module_id
        if previous is not None:
            self._viewports[previous].pack_forget()

        entry = next(candidate for candidate in MODULES if candidate.module_id == module_id)
        container = self._containers[module_id]

        if module_id not in self._built_module_ids:
            self._menu_builders[module_id] = entry.build(container)
            self._built_module_ids.add(module_id)

        viewport = self._viewports[module_id]
        viewport.pack(fill="both", expand=True)
        viewport.bind_wheel()
        self._active_module_id = module_id
        if not self._navigating and previous is not None:
            self._nav_back.append(previous)
            del self._nav_back[:-50]
            self._nav_forward.clear()
            self._backs_in_a_row = 0
        self._update_nav_buttons()
        self._refresh_menu(module_id)

    def _navigate(self, stack: list[str], other: list[str]) -> bool:
        if not stack or self._active_module_id is None or input_grabbed(self.root):
            return False
        target = stack.pop()
        other.append(self._active_module_id)
        self._navigating = True
        try:
            self.open_module(target)
        finally:
            self._navigating = False
        self._update_nav_buttons()
        return True

    def _go_back(self) -> None:
        if not self._navigate(self._nav_back, self._nav_forward):
            return
        self._backs_in_a_row += 1
        if self._backs_in_a_row >= EASTER_EGG_BACKS:
            self._backs_in_a_row = 0
            logger.info("Back pressed %d times in a row; never gonna give you up", EASTER_EGG_BACKS)
            try:
                webbrowser.open(EASTER_EGG_URL)
            except Exception:  # noqa: BLE001 - a joke must never break navigation.
                logger.exception("Could not open the easter egg link")

    def _go_forward(self) -> None:
        if self._navigate(self._nav_forward, self._nav_back):
            self._backs_in_a_row = 0

    def _update_nav_buttons(self) -> None:
        self.back_button.configure(state=tk.NORMAL if self._nav_back else tk.DISABLED)
        self.forward_button.configure(state=tk.NORMAL if self._nav_forward else tk.DISABLED)

    def _refresh_menu(self, module_id: str) -> None:
        menu_bar = tk.Menu(self.root)
        database_menu = tk.Menu(menu_bar, tearoff=False)
        database_menu.add_command(label="Current Database...", command=self._show_database_location)
        database_menu.add_command(label="Create Recovery Snapshot Now", command=self._manual_backup)
        if self._api_client is not None:
            database_menu.add_command(label="Browse and Restore Host Snapshots...", command=self._restore_exports)
        else:
            database_menu.add_command(label="Restore Database from JSON Exports...", command=self._restore_exports)
            database_menu.add_command(label="Open Backup Folder", command=self._open_backup_folder)
        database_menu.add_separator()
        database_menu.add_command(label="Document Folder...", command=self._show_document_folder)
        database_menu.add_command(label="Open Document Folder", command=self._open_document_folder)
        database_menu.add_command(label="Document Inbox...", command=self._show_document_inbox)
        database_menu.add_command(label="Folder Cleanup...", command=self._show_folder_cleanup)
        database_menu.add_separator()
        if self.access.module_allowed("master_schedule"):
            database_menu.add_command(label="Agent API...", command=self._show_agent_api)
            database_menu.add_command(label="Start Assistant", command=self._start_assistant)
            database_menu.add_command(label="Assistant Program...", command=self._choose_assistant_program)
            database_menu.add_separator()
        database_menu.add_command(label="Company Profile...", command=self._show_company_profile)
        database_menu.add_command(label="Session Timeout...", command=self._change_session_timeout)
        database_menu.add_command(label="Unsaved Drafts...", command=self.show_drafts)
        if self.access.allows(ADMIN_PERMISSION):
            database_menu.add_separator()
            database_menu.add_command(label="Users & Permissions...", command=self._show_permissions)
            database_menu.add_command(label="Backup Settings...", command=self._show_backup_settings)
            database_menu.add_command(label="To Do Settings...", command=self._show_todo_settings)
            database_menu.add_command(label="Margin Colors...", command=self._show_margin_colors)
        menu_bar.add_cascade(label="Database", menu=database_menu)
        view_menu = tk.Menu(menu_bar, tearoff=False)
        view_menu.add_checkbutton(label="Dark Mode", variable=self.dark_mode_var, command=self._toggle_dark_mode)
        menu_bar.add_cascade(label="View", menu=view_menu)
        menu_builder = self._menu_builders.get(module_id)
        if menu_builder is not None:
            menu_builder(menu_bar)
        help_menu = next((
            menu_bar.nametowidget(menu_bar.entrycget(index, "menu"))
            for index in range(menu_bar.index("end") + 1)
            if menu_bar.type(index) == "cascade" and menu_bar.entrycget(index, "label") == "Help"
        ), None)
        if help_menu is None:
            help_menu = tk.Menu(menu_bar, tearoff=False)
            menu_bar.add_cascade(label="Help", menu=help_menu)
        else:
            help_menu.add_separator()
        help_menu.add_command(label="User Guide...", command=lambda: show_user_guide(self.root))
        help_menu.add_command(label="Guided Tour...", command=lambda: open_guided_tour(self.root))
        help_menu.add_command(label="Check for Updates...", command=lambda: self.update_checker.check(manual=True))
        help_menu.add_command(label="About Open ERP...", command=self._show_about)
        help_menu.add_command(label="Open Error Log Folder", command=self._open_log_folder)
        self._menu_model = menu_bar
        self._render_menu_ribbon()

    def _render_menu_ribbon(self) -> None:
        for child in self.menu_ribbon.winfo_children():
            if child not in (self.back_button, self.forward_button, self.todo_button):
                child.destroy()
        if self._menu_model is None:
            return
        end = self._menu_model.index("end")
        if end is None:
            return
        for index in range(end + 1):
            if self._menu_model.type(index) != "cascade":
                continue
            submenu_name = self._menu_model.entrycget(index, "menu")
            if not submenu_name:
                continue
            try:
                submenu = self._menu_model.nametowidget(submenu_name)
            except KeyError:
                continue
            theme_menu(submenu)
            button = ttk.Menubutton(
                self.menu_ribbon,
                text=self._menu_model.entrycget(index, "label"),
                style="MenuBar.Toolbutton",
                direction="below",
            )
            button.configure(menu=submenu)
            button.pack(side="left")

    def _toggle_dark_mode(self) -> None:
        mode = DARK if self.dark_mode_var.get() else LIGHT
        apply_theme(self.root, mode)
        save_theme_preference(mode)
        self._render_menu_ribbon()

    def _show_database_location(self) -> None:
        try:
            database_path = get_database_path()
        except RuntimeError as error:
            messagebox.showerror("Database", str(error), parent=self.root)
            return
        messagebox.showinfo("Current Database", f"Open ERP is using:\n{database_path}", parent=self.root)

    def _show_about(self) -> None:
        try:
            database_path = get_database_path()
        except RuntimeError:
            database_path = None
        messagebox.showinfo("About Open ERP", about_text(database_path), parent=self.root)

    def _open_log_folder(self) -> None:
        try:
            open_in_file_manager(log_dir(), self.root, "Error Log Folder")
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unable to Open Error Log Folder", str(error), parent=self.root)

    def _backup_folder(self) -> Path:
        database_path = get_database_path()
        return database_path.parent / f"{database_path.stem}_backups"

    def _manual_backup(self) -> None:
        try:
            if self._api_client is not None:
                from erp_api.maintenance_client import RemoteBackups

                snapshot = RemoteBackups(self._api_client).snapshot(automatic=False)
                message = f"Recovery snapshot saved on the API host:\n{snapshot}"
            else:
                snapshot = create_recovery_snapshot()
                message = f"Database backup and module exports saved to:\n{snapshot}"
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Recovery Snapshot Failed", str(error), parent=self.root)
            return
        messagebox.showinfo("Recovery Snapshot Created", message, parent=self.root)

    def _open_backup_folder(self) -> None:
        if self._api_client is not None:
            show_host_snapshots(self.root, self._api_client)
            return
        try:
            backup_folder = self._backup_folder()
            backup_folder.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(backup_folder))  # type: ignore[attr-defined]
            else:
                messagebox.showinfo("Backup Folder", str(backup_folder), parent=self.root)
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unable to Open Backup Folder", str(error), parent=self.root)

    def _show_document_folder(self) -> None:
        try:
            dialog = DocumentFolderDialog(self.root)
        except RuntimeError as error:
            messagebox.showerror("Document Folder", str(error), parent=self.root)
            return
        dialog.show()

    def _document_root_or_prompt(self, title: str) -> Path | None:
        try:
            return current_document_root()
        except DocumentRootUnavailable as error:
            if messagebox.askyesno(title, f"{error}\n\nOpen the Document Folder settings?", parent=self.root):
                self._show_document_folder()
        except RuntimeError as error:
            messagebox.showerror(title, str(error), parent=self.root)
        return None

    def _show_document_inbox(self) -> None:
        root = self._document_root_or_prompt("Document Inbox")
        if root is None:
            return
        from .document_inbox import DocumentInboxDialog

        try:
            DocumentInboxDialog(self.root, root)
        except (OSError, RuntimeError) as error:
            messagebox.showerror("Document Inbox", str(error), parent=self.root)

    def _open_document_folder(self) -> None:
        root = self._document_root_or_prompt("Document Folder")
        if root is None:
            return
        try:
            open_in_file_manager(root, self.root, "Document Folder")
        except OSError as error:
            messagebox.showerror("Document Folder", str(error), parent=self.root)

    def _show_folder_cleanup(self) -> None:
        root = self._document_root_or_prompt("Folder Cleanup")
        if root is None:
            return
        from .folder_cleanup import FolderCleanupDialog

        try:
            FolderCleanupDialog(self.root, root)
        except (OSError, RuntimeError, sqlite3.Error) as error:
            messagebox.showerror("Folder Cleanup", str(error), parent=self.root)
            return
        self._hide_cleanup_notice()

    def _hide_cleanup_notice(self) -> None:
        if self._cleanup_notice is not None:
            self._cleanup_notice.destroy()
            self._cleanup_notice = None

    def _dismiss_cleanup_notice(self) -> None:
        from part_builder.folder_cleanup import root_identity

        try:
            acknowledge_reminder(root_identity(current_document_root()))
        except (OSError, RuntimeError, sqlite3.Error) as error:
            messagebox.showerror("Folder Cleanup Reminder", str(error), parent=self.root)
            return
        self._hide_cleanup_notice()

    def _check_folder_cleanup(self) -> None:
        from part_builder.folder_cleanup import root_identity

        try:
            due = reminder_due(root_identity(current_document_root()))
            if not due:
                self._hide_cleanup_notice()
            if due and self._cleanup_notice is None:
                notice = self._cleanup_notice = ttk.Frame(self.root, padding=8)
                notice.pack(side=tk.TOP, fill=tk.X, before=self.menu_ribbon)
                ttk.Label(notice, text="Monthly folder cleanup review is due.").pack(side=tk.LEFT)
                ttk.Button(notice, text="Review Folders...", command=self._show_folder_cleanup).pack(side=tk.LEFT, padx=10)
                ttk.Button(notice, text="Dismiss This Month", command=self._dismiss_cleanup_notice).pack(side=tk.LEFT)
        except DocumentRootNotConfigured:
            self._hide_cleanup_notice()
        except (OSError, RuntimeError, sqlite3.Error):
            logger.exception("Could not check the monthly folder cleanup reminder")
        self._cleanup_after_id = self.root.after(60 * 60 * 1000, self._check_folder_cleanup)

    def _restore_exports(self) -> None:
        if self._api_client is not None:
            show_host_snapshots(self.root, self._api_client)
            return
        export_folder = filedialog.askdirectory(
            parent=self.root,
            title="Select a Recovery Snapshot Folder",
            mustexist=True,
        )
        if not export_folder:
            return
        target_filename = filedialog.asksaveasfilename(
            parent=self.root,
            title="Restore to a New Database",
            defaultextension=".sqlite3",
            filetypes=(("SQLite databases", "*.sqlite3"), ("All files", "*.*")),
        )
        if not target_filename:
            return
        missing_exports = missing_known_module_exports(Path(export_folder))
        try:
            restored_path = restore_database_from_exports(Path(target_filename), Path(export_folder))
            DatabaseRegistry().remember(restored_path)
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Database Restore Failed", str(error), parent=self.root)
            return
        warning = ""
        if missing_exports:
            warning = (
                "\n\nWarning: this older snapshot had no manifest, and these known module "
                "exports were not present:\n" + "\n".join(missing_exports)
            )
        messagebox.showinfo(
            "Database Restored",
            f"A restored database was created at:\n{restored_path}\n\n"
            "Close Open ERP and choose this database from the picker at the next launch."
            f"{warning}",
            parent=self.root,
        )

    def _automatic_backup(self) -> None:
        if self._api_client is not None:
            from erp_api.maintenance_client import RemoteBackups

            RemoteBackups(self._api_client).snapshot(automatic=True)
            return
        sync_guard.stamp_if_changed()
        if backups_enabled():
            create_recovery_snapshot()

    def _periodic_backup(self) -> None:
        try:
            self._automatic_backup()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Automatic Recovery Snapshot Failed", str(error), parent=self.root)
        self._backup_after_id = self.root.after(60 * 60 * 1000, self._periodic_backup)

    def _show_backup_settings(self) -> None:
        show_backup_settings(self.root, self._api_client)

    def _show_company_profile(self) -> None:
        try:
            dialog = CompanyProfileDialog(self.root)
        except RuntimeError as error:
            messagebox.showerror("Company Profile", str(error), parent=self.root)
            return
        dialog.show()

    def _show_permissions(self) -> None:
        from .access_dialog import AccessDialog

        try:
            AccessDialog(self.root)
        except (RuntimeError, OSError, sqlite3.Error) as error:
            messagebox.showerror("Users & Permissions", str(error), parent=self.root)

    def _change_session_timeout(self) -> None:
        minutes = change_timeout(self.root, self.session_timeout)
        if minutes is not None:
            messagebox.showinfo("Session Timeout", f"Open ERP will now close after {minutes} idle minutes.", parent=self.root)

    def _show_agent_api(self) -> None:
        from .agent_api_dialog import show_agent_api_dialog

        if self._ensure_agent_api():
            show_agent_api_dialog(self.root, self._agent_api_server, self.stop_agent_api)

    def _choose_assistant_program(self) -> Path | None:
        from .assistant_launcher import load_assistant_program, save_assistant_program

        current = load_assistant_program()
        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="Choose the Assistant Program",
            initialdir=str(current.parent) if current else None,
            filetypes=[("Programs and launchers", "*.exe *.cmd *.bat"), ("All files", "*.*")],
        )
        if not chosen:
            return None
        program = Path(chosen)
        try:
            save_assistant_program(program)
        except (OSError, ValueError) as error:
            messagebox.showerror("Assistant Program", str(error), parent=self.root)
            return None
        return program

    def _start_assistant(self) -> None:
        """Start the Agent API if needed, then launch the chosen assistant so it pairs itself."""
        from .assistant_launcher import launch_assistant, load_assistant_program

        program = load_assistant_program()
        if program is None:
            messagebox.showinfo(
                "Choose an Assistant",
                "Choose the program or launcher that starts your assistant. "
                "Open ERP remembers it on this computer; change it later from Database > Assistant Program...",
                parent=self.root,
            )
            program = self._choose_assistant_program()
            if program is None:
                return
        server = self._agent_api_server
        if server is not None and not server.pairing_available:
            if not messagebox.askyesno(
                "Restart Agent API?",
                "An assistant has already paired with the Agent API, or its one-time code expired. "
                "Restart the Agent API so the new assistant can pair? Any assistant already paired "
                "will be disconnected.",
                parent=self.root,
            ):
                return
            self.stop_agent_api()
        if not self._ensure_agent_api():
            return
        server = self._agent_api_server
        try:
            launch_assistant(program, f"http://127.0.0.1:{server.port}", server.pairing_code)
        except (OSError, ValueError) as error:
            messagebox.showerror("Unable to Start Assistant", str(error), parent=self.root)

    def _ensure_agent_api(self) -> bool:
        """Start the Agent API after the user approves it; True when it is running."""
        from master_schedule.agent_api import AgentApiServer, RemoteAgentReads
        from qms_common.database import get_database_target

        if self._agent_api_server is None:
            if not self.access.module_allowed("master_schedule"):
                messagebox.showerror(
                    "Agent API Unavailable",
                    "Your Open ERP permissions do not allow Master Schedule access.",
                    parent=self.root,
                )
                return False
            if "master_schedule" not in self._built_module_ids:
                messagebox.showinfo(
                    "Open Master Schedule First",
                    "Open Master Schedule once, then return here to enable the Agent API. "
                    "This lets Open ERP prepare its schedule tables through the normal workflow.",
                    parent=self.root,
                )
                return False
            try:
                if self._api_client is not None:
                    database_path = RemoteAgentReads(self._api_client)
                    database_label = f"{database_path.name} via {self._api_client.base_url}"
                else:
                    database_path = get_database_target()
                    if not isinstance(database_path, Path):
                        raise ValueError("Connect through the ERP API to use the assistant with PostgreSQL.")
                    database_label = str(database_path)
            except (RuntimeError, ValueError) as error:
                messagebox.showerror("Agent API Unavailable", str(error), parent=self.root)
                return False
            approved = messagebox.askyesno(
                "Enable Agent API?",
                "This will expose sanitized job, schedule and Part Builder routing queries to one "
                "paired assistant on this computer. The assistant may also request opening a saved "
                "part in Part Builder, or propose a build-step edit that you review in Part Builder's "
                "Edit Build Step dialog. Nothing is saved unless you click Save in Part Builder. "
                "After you approve it in the assistant's chat, the assistant may also add open PO "
                "lines to this week's Material Planner plan, which Open ERP saves directly. "
                "It may also read Contact Registry names, emails and phone numbers, and show a saved "
                "quote or invoice PDF in File Explorer so you can attach it to an email. "
                "It may also switch this window to any module you can use, except Employee Registry, "
                "and open a saved PO, quote, invoice or Job Builder line there; each builder still asks "
                "before discarding unsaved work. It may read which parts customers order together and "
                "limit Crystal Ball's Projections to a list of parts. "
                "It may also read record identifiers and timestamps from modules you can access, "
                "including Time Tracker employee names and session times within your permissions. "
                "It may list the files in a saved part, PO, job or contact's document folder and, after "
                "you approve each one in the assistant's chat, open a document, drawing, program, "
                "spreadsheet or picture from that folder in its default program. "
                "Billing fields are not exposed.\n\n"
                f"Current database:\n{database_label}\n\n"
                "Open ERP cannot verify that this is a training snapshot. Continue only if this is "
                "the database you intend the assistant to read.",
                parent=self.root,
            )
            if not approved:
                return False
            try:
                self._agent_api_actions = queue.Queue(maxsize=10)
                self._agent_api_server = AgentApiServer(
                    database_path,
                    self.access,
                    open_part=self._queue_agent_api_part_open,
                    edit_step=self._queue_agent_api_step_edit,
                    add_plan_lines=self._queue_agent_api_plan_lines,
                    show_document=self._queue_agent_api_document,
                    open_module=self._queue_agent_api_module_open,
                    modules=self._agent_api_modules(),
                    open_record=self._queue_agent_api_record_open,
                    show_crystal_ball=self._queue_agent_api_crystal_ball,
                    list_documents=self._queue_agent_api_document_list,
                    open_document=self._queue_agent_api_document_open,
                )
                self._schedule_agent_api_action_poll()
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
                self._agent_api_actions = None
                messagebox.showerror("Agent API Unavailable", str(error), parent=self.root)
                return False
        return True

    def _queue_agent_api_part_open(self, request: dict[str, str]) -> bool:
        return bool(self._run_agent_api_ui_action({**request, "action": "open_part"}, 120).get("opened"))

    def _queue_agent_api_step_edit(self, request: dict) -> bool:
        # A person reviews the step in a dialog, so allow far longer than plain navigation.
        return bool(self._run_agent_api_ui_action({**request, "action": "edit_step"}, 600).get("staged"))

    def _queue_agent_api_plan_lines(self, request: dict) -> dict:
        return dict(self._run_agent_api_ui_action({**request, "action": "add_plan_lines"}, 120)["plan"])

    def _queue_agent_api_document(self, request: dict) -> dict:
        return dict(self._run_agent_api_ui_action({**request, "action": "show_document"}, 120)["document"])

    def _agent_api_modules(self) -> dict[str, str]:
        return {
            entry.module_id: entry.label for entry in self._modules
            if entry.module_id not in AGENT_API_HIDDEN_MODULES
        }

    def _queue_agent_api_module_open(self, module_id: str) -> bool:
        return bool(self._run_agent_api_ui_action({"action": "open_module", "module": module_id}, 120).get("opened"))

    def _queue_agent_api_record_open(self, request: dict) -> bool:
        return bool(self._run_agent_api_ui_action({**request, "action": "open_record"}, 120).get("opened"))

    def _queue_agent_api_crystal_ball(self, request: dict) -> dict:
        return dict(self._run_agent_api_ui_action({**request, "action": "show_crystal_ball"}, 120)["crystal_ball"])

    def _queue_agent_api_document_list(self, request: dict) -> dict:
        return dict(self._run_agent_api_ui_action({**request, "action": "list_documents"}, 120)["listing"])

    def _queue_agent_api_document_open(self, request: dict) -> dict:
        return dict(self._run_agent_api_ui_action({**request, "action": "open_document"}, 120)["opened_document"])

    def _run_agent_api_ui_action(self, request: dict, timeout: float) -> dict[str, object]:
        actions = self._agent_api_actions
        if actions is None:
            raise TimeoutError("Open ERP is not accepting navigation requests.")
        if self._agent_api_review_open:
            # Queued requests cannot run until that modal dialog closes, so say so now instead of waiting.
            raise TimeoutError(
                "Open ERP is still waiting for you to finish reviewing the assistant's step edit. "
                "Click Save or Cancel in the open Open ERP window, then ask again."
            )
        completed = threading.Event()
        result: dict[str, object] = {}
        try:
            actions.put_nowait((request, completed, result))
        except queue.Full as error:
            raise TimeoutError("Open ERP is busy with other navigation requests.") from error
        if not completed.wait(timeout=timeout):
            result["cancelled"] = True
            completed.set()
            raise TimeoutError("Open ERP did not complete the request in time; check the Open ERP window.")
        if "error" in result:
            if isinstance(result["error"], (ValueError, PermissionError, OSError, sqlite3.Error)):
                raise result["error"]
            raise RuntimeError(str(result["error"]))
        return result

    def _schedule_agent_api_action_poll(self) -> None:
        if self._agent_api_server is not None and self._agent_api_poll_id is None:
            self._agent_api_poll_id = self.root.after(50, self._process_agent_api_actions)

    def _process_agent_api_actions(self) -> None:
        self._agent_api_poll_id = None
        actions = self._agent_api_actions
        if actions is None:
            return
        if input_grabbed(self.root):
            self._schedule_agent_api_action_poll()
            return
        for _ in range(10):
            try:
                request, completed, result = actions.get_nowait()
            except queue.Empty:
                break
            if completed.is_set():
                continue
            try:
                from qms_common.database import get_database_target

                from .module_registry import (
                    add_lines_to_material_plan, list_record_folder_documents, open_part_build,
                    open_record_folder_document, open_saved_record, review_part_build_step_edit,
                    show_assistant_parts_in_crystal_ball, show_saved_document_pdf,
                )

                from master_schedule.agent_api import RemoteAgentReads

                server = self._agent_api_server
                source = getattr(server, "database_path", None)
                if isinstance(source, RemoteAgentReads):
                    if source.client is not self._api_client:
                        raise ValueError("Open ERP's connection changed; restart the Agent API.")
                    source.check_target()
                elif request.get("action") in (
                    "add_plan_lines", "show_document", "open_record", "show_crystal_ball", "list_documents",
                    "open_document",
                ):
                    target = get_database_target()
                    if server is None or not isinstance(target, Path) or target.resolve() != server.database_path:
                        raise ValueError("Open ERP's database changed after the Agent API started; restart the API.")
                if request.get("action") == "open_module":
                    result["opened"] = self.open_module(request["module"])
                elif request.get("action") == "open_record":
                    result["opened"] = open_saved_record(
                        request["kind"], request["record_id"], request.get("line_id", ""),
                    )
                elif request.get("action") == "show_crystal_ball":
                    result["crystal_ball"] = show_assistant_parts_in_crystal_ball(
                        [tuple(part) for part in request["parts"]], request["label"],
                    )
                elif request.get("action") == "show_document":
                    result["document"] = show_saved_document_pdf(request["kind"], request["record_id"])
                elif request.get("action") == "list_documents":
                    result["listing"] = list_record_folder_documents(
                        request["record_type"], request["record_id"], request["subfolder"],
                    )
                elif request.get("action") == "open_document":
                    result["opened_document"] = open_record_folder_document(
                        request["record_type"], request["record_id"], request["path"],
                    )
                elif request.get("action") == "add_plan_lines":
                    result["plan"] = add_lines_to_material_plan(
                        request["week_of"], request["line_refs"], request["material"], request["notes"],
                    )
                elif request.get("action") == "edit_step":
                    self._agent_api_review_open = True
                    try:
                        result["staged"] = review_part_build_step_edit(
                            request["customer"],
                            request["part_number"],
                            request["revision"],
                            request["part_build_id"],
                            request["position"],
                            request["current"],
                            request["changes"],
                        )
                    finally:
                        self._agent_api_review_open = False
                else:
                    result["opened"] = open_part_build(
                        request["customer"],
                        request["part_number"],
                        request["revision"],
                        request["part_build_id"],
                    )
            except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
                result["error"] = error
            except Exception as error:
                result["error"] = str(error)
                logger.exception("Could not complete a UI request from the Agent API")
            finally:
                completed.set()
        self._schedule_agent_api_action_poll()

    def stop_agent_api(self) -> None:
        server, self._agent_api_server = self._agent_api_server, None
        if server is not None:
            try:
                server.stop()
            except Exception:  # noqa: BLE001 - a failed stop must not leave a hidden, half-closed window.
                logger.exception("Could not stop the Open ERP Agent API cleanly")
        if self._agent_api_poll_id is not None:
            try:
                self.root.after_cancel(self._agent_api_poll_id)
            except tk.TclError:
                pass
            self._agent_api_poll_id = None
        actions, self._agent_api_actions = self._agent_api_actions, None
        if actions is not None:
            while True:
                try:
                    _request, completed, result = actions.get_nowait()
                except queue.Empty:
                    break
                result["error"] = "The Open ERP Agent API was stopped."
                completed.set()

    def show_todo(self, automatic: bool = False) -> None:
        """Open the To Do summary. ``automatic`` is the startup call, which never interrupts startup."""
        if not self.access.module_allowed("master_schedule"):
            return
        try:
            show_todo(
                self.root, include_billing=not self.access.schedule_limited,
                open_record=open_todo_record, automatic=automatic, api_client=self._api_client,
            )
        except Exception as error:  # noqa: BLE001 - the summary must never stop Open ERP from working.
            logger.exception("Could not show the To Do summary")
            if not automatic:
                messagebox.showerror("To Do", f"Could not open the To Do list:\n{error}", parent=self.root)

    def _show_todo_settings(self) -> None:
        TodoSettingsDialog(self.root, api_client=self._api_client)

    def _show_margin_colors(self) -> None:
        MarginLimitsDialog(self.root)

    def offer_drafts(self) -> None:
        """At startup, list drafts left by an earlier session timeout, if there are any."""
        try:
            if DraftStore().list():
                self.show_drafts()
        except (RuntimeError, OSError) as error:
            logger.warning("Could not check for session drafts: %s", error)

    def show_drafts(self) -> DraftsDialog | None:
        try:
            return DraftsDialog(self.root, self.restore_draft, self._module_label)
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Unsaved Drafts", str(error), parent=self.root)
            return None

    def _module_label(self, module_id: str) -> str:
        return next((entry.label for entry in MODULES if entry.module_id == module_id), module_id)

    def restore_draft(self, record: DraftRecord) -> bool:
        marker = QT_DRAFT_MARKERS.get(record.session_key)
        if marker is not None and marker in record.draft:
            messagebox.showerror(
                "Unsaved Drafts",
                "This Qt draft cannot be safely restored in the Tk client. "
                "The draft was kept; reopen it in the Qt client.",
                parent=self.root,
            )
            return False
        if record.module_id not in self._containers:
            messagebox.showerror("Unsaved Drafts", f"Unknown module: {record.module_id}", parent=self.root)
            return False
        if not self.open_module(record.module_id):
            return False
        screen = next(
            (participant for participant in find_participants(self._containers[record.module_id])
             if participant.session_key == record.session_key),
            None,
        )
        if screen is None:
            messagebox.showerror(
                "Unsaved Drafts", f"{self._module_label(record.module_id)} has no screen for this draft.", parent=self.root
            )
            return False
        if hasattr(screen, "confirm_discard"):
            if not screen.confirm_discard():
                return False
        elif screen.has_unsaved_changes() and not messagebox.askyesno(
            "Unsaved Drafts", "Replace the unsaved work on this screen with the draft?", parent=self.root
        ):
            return False
        try:
            screen.session_restore(record.draft)
        except Exception as error:  # noqa: BLE001 - a stale draft must not crash the window.
            logger.exception("Could not reopen draft %s", record.path)
            messagebox.showerror("Unsaved Drafts", f"The draft could not be reopened:\n{error}", parent=self.root)
            return False
        return True

    def _cancel_backup(self) -> None:
        self.stop_agent_api()
        self.update_checker.stop()
        self.cpi_updater.stop()
        if self._cleanup_after_id is not None:
            self.root.after_cancel(self._cleanup_after_id)
            self._cleanup_after_id = None
        if self._backup_after_id is not None:
            try:
                self.root.after_cancel(self._backup_after_id)
            except tk.TclError:
                pass
            self._backup_after_id = None

    def _on_root_destroy(self, event: tk.Event) -> None:
        if event.widget is self.root:
            self._cancel_backup()

    def _close(self) -> None:
        if self._confirm_close(hide=True):
            self._finish_close()

    def _confirm_close(self, hide: bool = False) -> bool:
        for module in ("expense_tracker", "finance", "material_certificates", "material_planner", "tooling_library"):
            container = self._containers.get(module)
            if container is not None:
                for content in container.winfo_children():
                    if hasattr(content, "confirm_discard") and not content.confirm_discard():
                        return False
        inspection = self._containers.get("inspection_front_end")
        if inspection is not None:
            from inspection_front_end.app import confirm_close

            if not confirm_close(inspection):
                return False
        if hide:
            # Disappear now: on a cloud-synced drive the snapshot and teardown take several seconds.
            self.root.withdraw()
            self.root.update_idletasks()
        try:
            self._automatic_backup()
        except (RuntimeError, OSError) as error:
            if hide:
                self.root.deiconify()
            close_anyway = messagebox.askyesno(
                "Recovery Snapshot Failed",
                f"Could not create the close-time recovery snapshot:\n{error}\n\nClose Open ERP anyway?",
                parent=self.root,
            )
            if not close_anyway:
                return False
        return True

    def _finish_close(self) -> None:
        if self.session_timeout is not None:
            self.session_timeout.stop()
        self._cancel_backup()
        self.root.destroy()
