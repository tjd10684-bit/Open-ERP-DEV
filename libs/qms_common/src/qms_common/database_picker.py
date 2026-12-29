"""Tk database picker shared by the Open ERP suite."""

from __future__ import annotations

import sqlite3
import queue
import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .database import (
    DatabaseError,
    DatabaseRegistry,
    RetiredWorkspace,
    WORKSPACE_ID_KEY,
    assign_new_workspace_id,
    configure_database,
    connect_existing,
    create_database_file,
    ensure_workspace_id,
    has_suite_schema,
    initialize_database,
    require_active_workspace,
)
from .file_field import register_file_drop, single_file_from_drop
from .gui_helpers import center_window

DATABASE_EXTENSIONS = frozenset({".db", ".sqlite", ".sqlite3"})


def check_database(
    path: Path, *, time_limit: float | None = 10, lock_timeout: float = 1,
    cancelled: Callable[[], bool] | None = None, raise_busy: bool = False,
) -> tuple[str, str]:
    """Read-only health check; only SQLite corruption codes mean corrupt.

    time_limit keeps a background status check from waiting on a slow drive; pass None when the
    user is opening the file, so a cloud-synced copy that is still downloading is not refused.
    """
    try:
        connection = connect_existing(path, mode="ro", timeout=lock_timeout)
        try:
            connection.execute("PRAGMA query_only=ON")
            if time_limit is not None:
                deadline = time.monotonic() + time_limit
                connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            elif cancelled is not None:
                connection.set_progress_handler(cancelled, 1000)
            results = connection.execute("PRAGMA quick_check").fetchall()
            if results != [("ok",)]:
                return "Corrupt", "; ".join(str(row[0]) for row in results)
            return "Ready", "SQLite quick check passed; opening checks the database again."
        finally:
            connection.close()
    except RetiredWorkspace as error:
        return "Retired", str(error)
    except (OSError, DatabaseError) as error:
        return "Unavailable", str(error)
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 255
        if raise_busy and code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN):
            raise
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return "Corrupt", str(error)
        if code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM, sqlite3.SQLITE_IOERR):
            return "Unavailable", str(error)
        return "Not checked", str(error)


class DatabasePicker:
    def __init__(
        self,
        root: tk.Tk,
        registry: DatabaseRegistry,
        *,
        example_path: Path | None = None,
        create_example: Callable[[bool], Path] | None = None,
        recover_database: Callable[[tk.Misc], Path | None] | None = None,
        authorize: Callable[[Path, str], None] | None = None,
        workspace_view: bool = False,
        open_server_workspaces: Callable[[tk.Misc], None] | None = None,
    ) -> None:
        self.root = root
        self.registry = registry
        self.example_path = example_path
        self.create_example = create_example
        self.recover_database = recover_database
        # Called with (database path, employee number) before the database is chosen; raising
        # ValueError keeps the picker open with that message.
        self.authorize = authorize
        self.workspace_view = workspace_view
        self.open_server_workspaces = open_server_workspaces
        self.employee_number = tk.StringVar(master=root)
        self.health: dict[str, tuple[str, str]] = {}
        self._results: queue.Queue[tuple[int, str, tuple[str, str]]] = queue.Queue()
        self._poll_id: str | None = None
        self.selected_path: Path | None = None
        self.settings = registry.load()

        self.window = tk.Toplevel(root)
        self.window.title("Choose Open ERP Workspace" if workspace_view else "Choose Open ERP Database")
        self.window.geometry("900x500")
        self.window.minsize(760, 450)
        self.window.protocol("WM_DELETE_WINDOW", self.cancel)
        self._build_layout()
        self._start_checks()
        self.window.bind("<Destroy>", self._on_destroy, add="+")
        register_file_drop(self.window, self.handle_drop, include_children=True)
        self.window.deiconify()
        self.window.lift()
        center_window(self.window)
        self.window.grab_set()
        self.window.focus_set()
        if self.authorize is not None:
            self.employee_entry.focus_set()

    def _build_layout(self) -> None:
        frame = ttk.Frame(self.window, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        heading = "Choose an Open ERP workspace" if self.workspace_view else "Choose an Open ERP database"
        ttk.Label(frame, text=heading, font=("", 16, "bold")).pack(anchor=tk.W)
        selection_help = (
            "Select a local workspace or open an existing SQLite file (you can also drag it here). "
            if self.workspace_view else
            "Select a recent SQLite database, browse for one (or drag it here), or create a new database. "
        )
        ttk.Label(
            frame,
            text=(
                f"{selection_help}"
                "Use one active copy at a time; close Open ERP and allow file sync to finish "
                "before opening it at another location."
            ),
            wraplength=700,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(4, 12))

        if self.authorize is not None:
            sign_in = ttk.Frame(frame)
            sign_in.pack(fill=tk.X, pady=(0, 10))
            ttk.Label(sign_in, text="Employee #").pack(side=tk.LEFT)
            self.employee_entry = ttk.Entry(sign_in, textvariable=self.employee_number, width=16)
            self.employee_entry.pack(side=tk.LEFT, padx=(6, 10))
            self.employee_entry.bind("<Return>", lambda _event: self.open_selected())
            ttk.Label(
                sign_in, text="Needed only for databases that use sign-in; leave blank otherwise.",
                style="Hint.TLabel",
            ).pack(side=tk.LEFT)

        list_frame = ttk.Frame(frame)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.database_list = tk.Listbox(list_frame, height=8, exportselection=False)
        self.database_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.database_list.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.database_list.configure(yscrollcommand=scrollbar.set)
        self.database_list.bind("<Double-1>", lambda _event: self.open_selected())
        self.database_list.bind("<<ListboxSelect>>", self._show_health)
        self.health_text = tk.StringVar(value="Checking recent databases (read-only)...")
        ttk.Label(frame, textvariable=self.health_text, wraplength=840, justify=tk.LEFT).pack(
            anchor=tk.W, pady=(8, 0)
        )
        recovery = ttk.Frame(frame)
        recovery.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(recovery, text="Recheck", command=self._start_checks).pack(side=tk.LEFT)
        if self.recover_database is not None:
            ttk.Button(recovery, text="Recover Database...", command=self.recover).pack(side=tk.LEFT, padx=8)
        if self.open_server_workspaces is not None:
            ttk.Button(recovery, text="Server Workspaces...", command=self._open_servers).pack(side=tk.RIGHT)
        ttk.Label(recovery, text="Ready means a quick check passed, not a full data audit.").pack(side=tk.LEFT)

        actions = ttk.Frame(frame)
        actions.pack(fill=tk.X, pady=(12, 0))
        ttk.Button(actions, text="Remove from List", command=self.remove_selected).pack(side=tk.LEFT)
        ttk.Button(actions, text="Open Existing..." if self.workspace_view else "Browse...",
                   command=self.browse_database).pack(side=tk.RIGHT)
        ttk.Button(actions, text="Create Local Workspace..." if self.workspace_view else "Create Database...",
                   command=self.create_database).pack(
            side=tk.RIGHT, padx=8
        )
        ttk.Button(actions, text="Open Selected", command=self.open_selected).pack(side=tk.RIGHT)
        if self.workspace_view:
            ttk.Button(actions, text="Copy as New Workspace...", command=self.copy_selected_workspace).pack(
                side=tk.LEFT, padx=8
            )
        if self.create_example is not None and self.example_path is not None:
            ttk.Button(actions, text="Example Workspace..." if self.workspace_view else "Example Database...",
                       command=self.open_example).pack(
                side=tk.LEFT, padx=8
            )

    def _populate_databases(self) -> None:
        selected = self.database_list.curselection()
        self.database_list.delete(0, tk.END)
        databases = self.settings["databases"]
        assert isinstance(databases, list)
        default = self.settings["default"]
        for index, path in enumerate(databases):
            file_path = Path(path)
            display = str(file_path)
            if self.workspace_view:
                kind = "Example" if self.example_path is not None and file_path == self.example_path else "Local"
                display = f"{kind} | {display}"
            status = self.health.get(path, ("Checking...", ""))[0]
            display = f"[{status}]  {display}"
            self.database_list.insert(tk.END, display)
            if status == "Corrupt":
                self.database_list.itemconfigure(index, foreground="#c62828")
            if (selected and index == selected[0]) or (not selected and path == default):
                self.database_list.selection_set(index)
                self.database_list.activate(index)
        self._show_health()

    def _show_health(self, _event=None) -> None:
        path = self._selected_path()
        status, details = self.health.get(str(path), ("Checking...", "Read-only check in progress."))
        if status == "Corrupt":
            guidance = ("Use Recover Database...; the damaged original will be kept."
                        if self.recover_database is not None
                        else "Open the main Open ERP program to recover from a backup.")
            details = f"Recovery needed. {guidance}\n{details}"
        self.health_text.set(f"{status}: {details}" if path else "Select a database to see its health status.")

    def _start_checks(self) -> None:
        # Workers never touch Tk; a blocked/offline drive cannot block the chooser.
        self._generation = getattr(self, "_generation", 0) + 1
        generation = self._generation
        self.health.clear()
        self._populate_databases()

        def worker(path):
            self._results.put((generation, path, check_database(Path(path))))

        for path in self.settings["databases"]:
            threading.Thread(target=worker, args=(path,), daemon=True).start()
        if self._poll_id is None:
            self._poll_id = self.window.after(100, self._poll_checks)

    def _poll_checks(self) -> None:
        self._poll_id = None
        changed = False
        while True:
            try:
                generation, path, result = self._results.get_nowait()
            except queue.Empty:
                break
            if generation == self._generation:
                self.health[path] = result
                changed = True
        if changed:
            self._populate_databases()
        self._poll_id = self.window.after(100, self._poll_checks)

    def _on_destroy(self, event) -> None:
        if event.widget == self.window and self._poll_id is not None:
            self.window.after_cancel(self._poll_id)
            self._poll_id = None

    def recover(self) -> None:
        assert self.recover_database is not None
        restored = self.recover_database(self.window)
        if restored is not None:
            self._attach(restored)

    def _selected_path(self) -> Path | None:
        selection = self.database_list.curselection()
        if not selection:
            return None
        databases = self.settings["databases"]
        assert isinstance(databases, list)
        return Path(databases[selection[0]])

    def _attach(self, path: Path, is_new: bool = False) -> None:
        path = path.expanduser().resolve()
        try:
            if not path.is_file():
                require_active_workspace(path)
                messagebox.showerror("Database not found", f"The selected file does not exist:\n{path}", parent=self.window)
                return
            connection = connect_existing(path)
            try:
                integrity = connection.execute("PRAGMA quick_check").fetchone()
                if integrity is None or integrity[0] != "ok":
                    raise DatabaseError(
                        f"Database integrity check failed: {integrity[0] if integrity else 'no result'}"
                    )
                recognized = has_suite_schema(connection)
                if not recognized and not is_new:
                    confirmed = messagebox.askyesno(
                        "Add Open ERP tables?",
                        "This SQLite database is not yet an Open ERP database. Add the Open ERP "
                        "metadata tables while preserving its existing tables?",
                        parent=self.window,
                    )
                    if not confirmed:
                        return
                initialize_database(connection)
                workspace_id = ensure_workspace_id(connection)
                connection.commit()
            finally:
                connection.close()
        except RetiredWorkspace as error:
            messagebox.showerror("Workspace retired", str(error), parent=self.window)
            return
        except (OSError, sqlite3.Error, DatabaseError) as error:
            messagebox.showerror(
                "Unable to open database", f"{error}\n\nThe database was not opened. "
                + ("Use Recover Database... to recover to a new file from a backup."
                   if self.recover_database is not None else
                   "Open the main Open ERP program to recover from a backup."),
                parent=self.window,
            )
            self._start_checks()
            return
        if self.authorize is not None:
            try:
                self.authorize(path, self.employee_number.get())
            except (ValueError, OSError, sqlite3.Error, DatabaseError) as error:
                messagebox.showerror("Sign In", str(error), parent=self.window)
                if hasattr(self, "employee_entry"):
                    self.employee_entry.focus_set()
                    self.employee_entry.select_range(0, tk.END)
                return
        if self.workspace_view:
            try:
                duplicates = self.registry.matching_workspace_ids(path, workspace_id)
            except DatabaseError as error:
                messagebox.showerror("Unable to Check Workspace Identity", str(error), parent=self.window)
                return
            if duplicates:
                existing = "\n".join(duplicates[:3])
                if len(duplicates) > 3:
                    existing += f"\n(and {len(duplicates) - 3} more)"
                answer = messagebox.askyesnocancel(
                    "Workspace Identity Already in Use",
                    f"This database has the same workspace identity as:\n{existing}\n\n"
                    "Yes - assign a new identity and open this as an independent copy.\n"
                    "No - keep the identity for a move/restore and replace the old path in the recent list "
                    "(the old file is not deleted).\n"
                    "Cancel - return to the workspace picker.",
                    parent=self.window,
                )
                if answer is None:
                    return
                replace_paths: tuple[str, ...] = ()
                if answer:
                    try:
                        connection = connect_existing(path)
                        try:
                            workspace_id = assign_new_workspace_id(connection)
                            connection.commit()
                        finally:
                            connection.close()
                    except (OSError, sqlite3.Error, DatabaseError) as error:
                        messagebox.showerror(
                            "Unable to Copy Workspace",
                            f"Could not assign a new workspace identity:\n{error}",
                            parent=self.window,
                        )
                        return
                else:
                    replace_paths = tuple(duplicates)
            else:
                replace_paths = ()
        else:
            replace_paths = ()
        try:
            self.registry.remember(
                path, workspace_id=workspace_id, replace_paths=replace_paths,
            )
        except DatabaseError as error:
            messagebox.showerror("Unable to Update Workspace List", str(error), parent=self.window)
            return
        configure_database(path)
        self.selected_path = path
        self.window.destroy()

    def copy_selected_workspace(self) -> None:
        source = self._selected_path()
        if source is None:
            messagebox.showinfo("Select a workspace", "Choose a workspace to copy first.", parent=self.window)
            return
        source = source.expanduser().resolve()
        filename = filedialog.asksaveasfilename(
            parent=self.window,
            title="Copy as a New Open ERP Workspace",
            initialdir=source.parent,
            initialfile=f"{source.stem} Copy{source.suffix}",
            defaultextension=".sqlite3",
            filetypes=(("SQLite databases", "*.db *.sqlite *.sqlite3"), ("All files", "*.*")),
        )
        if not filename:
            return
        target = Path(filename).expanduser().resolve()
        if target == source:
            messagebox.showerror(
                "Choose a Different File", "The copy must be saved to a different file.", parent=self.window,
            )
            return
        if target.exists():
            messagebox.showerror(
                "File Already Exists", "The destination already exists. Choose a new file.", parent=self.window,
            )
            return
        created = False
        source_connection = None
        target_connection = None
        copy_error: Exception | None = None
        try:
            require_active_workspace(target)
            if not source.is_file():
                raise DatabaseError(f"The selected workspace does not exist: {source}")
            target.parent.mkdir(parents=True, exist_ok=True)
            source_connection = connect_existing(source, mode="ro")
            source_connection.execute("PRAGMA query_only=ON")
            if not has_suite_schema(source_connection):
                raise DatabaseError("Only an existing Open ERP workspace can be copied.")
            with target.open("xb"):
                pass
            created = True
            target_connection = sqlite3.connect(target)
            source_connection.backup(target_connection)
            initialize_database(target_connection)
            assign_new_workspace_id(target_connection)
            target_connection.commit()
        except (OSError, sqlite3.Error, DatabaseError) as error:
            copy_error = error
        finally:
            if target_connection is not None:
                target_connection.close()
            if source_connection is not None:
                source_connection.close()
        if copy_error is not None:
            messagebox.showerror("Unable to Copy Workspace", str(copy_error), parent=self.window)
            if created:
                try:
                    target.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    messagebox.showerror(
                        "Incomplete Workspace Copy",
                        f"The copy failed and its incomplete file could not be removed:\n{target}\n\n{cleanup_error}",
                        parent=self.window,
                    )
            return
        self._attach(target)

    def open_selected(self) -> None:
        path = self._selected_path()
        if path is None:
            messagebox.showinfo("Select a database", "Choose a database from the list first.", parent=self.window)
            return
        self._attach(path)

    def handle_drop(self, paths: list[Path]) -> None:
        path, problem = single_file_from_drop(paths, DATABASE_EXTENSIONS, kind="SQLite database")
        if path is None:
            messagebox.showwarning("Choose Open ERP Database", problem, parent=self.window)
            return
        self._attach(path)

    def browse_database(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self.window,
            title="Select an Open ERP SQLite database",
            filetypes=(("SQLite databases", "*.db *.sqlite *.sqlite3"), ("All files", "*.*")),
        )
        if filename:
            self._attach(Path(filename))

    def create_database(self) -> None:
        filename = filedialog.asksaveasfilename(
            parent=self.window,
            title="Create an Open ERP database",
            defaultextension=".sqlite3",
            filetypes=(("SQLite databases", "*.sqlite3"), ("SQLite databases", "*.db"), ("All files", "*.*")),
        )
        if not filename:
            return
        path = Path(filename)
        if path.exists():
            messagebox.showinfo(
                "File already exists",
                "That file already exists. Select it with Open Selected or open the existing file instead.",
                parent=self.window,
            )
            return
        try:
            path = create_database_file(path)
        except (OSError, sqlite3.Error, DatabaseError) as error:
            messagebox.showerror("Unable to create database", str(error), parent=self.window)
            return
        self._attach(path, is_new=True)

    def open_example(self) -> None:
        """Open the made-up example database, offering a fresh copy if one already exists."""
        assert self.create_example is not None and self.example_path is not None
        replace = False
        if self.example_path.exists():
            answer = messagebox.askyesnocancel(
                "Example Database",
                "Open the existing example database?\n\n"
                "Yes - open it with your changes.\n"
                "No - replace it with a fresh copy of the example data.",
                parent=self.window,
            )
            if answer is None:
                return
            replace = not answer
        self.window.configure(cursor="watch")
        self.window.update_idletasks()
        try:
            path = self.create_example(replace)
        except Exception as error:  # noqa: BLE001 - show any failure instead of closing the picker.
            messagebox.showerror("Example Database", f"Could not create the example database:\n{error}", parent=self.window)
            return
        finally:
            if self.window.winfo_exists():
                self.window.configure(cursor="")
        self._attach(path, is_new=True)

    def remove_selected(self) -> None:
        path = self._selected_path()
        if path is None:
            messagebox.showinfo("Select a database", "Choose a database from the list first.", parent=self.window)
            return
        try:
            self.registry.forget(path)
            self.settings = self.registry.load()
        except DatabaseError as error:
            messagebox.showerror("Unable to update database list", str(error), parent=self.window)
            return
        self._populate_databases()

    def cancel(self) -> None:
        self.window.destroy()

    def _open_servers(self) -> None:
        if self.open_server_workspaces is not None:
            try:
                self.open_server_workspaces(self.window)
            finally:
                if self.window.winfo_exists():
                    self.window.grab_set()


def choose_database(
    root: tk.Tk,
    registry: DatabaseRegistry,
    *,
    example_path: Path | None = None,
    create_example: Callable[[bool], Path] | None = None,
    recover_database: Callable[[tk.Misc], Path | None] | None = None,
    authorize: Callable[[Path, str], None] | None = None,
    workspace_view: bool = False,
    open_server_workspaces: Callable[[tk.Misc], None] | None = None,
) -> Path | None:
    picker = DatabasePicker(root, registry, example_path=example_path, create_example=create_example,
                            recover_database=recover_database, authorize=authorize, workspace_view=workspace_view,
                            open_server_workspaces=open_server_workspaces)
    root.wait_window(picker.window)
    return picker.selected_path
