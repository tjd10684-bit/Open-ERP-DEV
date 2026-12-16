"""Database > Document Folder: set up, locate and open this database's document root."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from qms_common import desktop_api
from qms_common.database import get_database_path
from qms_common.document_store import (
    DocumentRootAlreadyMarked,
    DocumentRootRegistry,
    DocumentRootUnavailable,
    DocumentRootUnmarked,
    DocumentStoreError,
    current_document_root,
    load_root_setting,
    locate_root_manually,
    setup_document_root,
)
from qms_common.file_field import register_file_drop
from qms_common.folder_actions import open_in_file_manager
from qms_common.gui_helpers import center_window

DEFAULT_FOLDER_NAME = "Open ERP Documents"
_INTRO = (
    "Documents stay ordinary files you can open, copy and back up in Explorer. Open ERP saves "
    "links relative to this folder, so they work on every computer, whatever drive letter the "
    "shared drive uses."
)


def suggested_folder(database_path: Path | None) -> Path:
    if database_path is None:
        return Path.home() / DEFAULT_FOLDER_NAME
    return Path(database_path.anchor or database_path.parent) / DEFAULT_FOLDER_NAME


class DocumentFolderDialog:
    """Shows the document root's status on this computer and the actions that apply."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        database_path: Path | None = None,
        registry: DocumentRootRegistry | None = None,
    ) -> None:
        self.parent = parent
        self.database_path = Path(database_path) if database_path else (
            None if desktop_api.current() is not None else get_database_path()
        )
        self.registry = registry if registry is not None else DocumentRootRegistry()
        self.root_path: Path | None = None
        self.configured = False

        self.window = tk.Toplevel(parent)
        self.window.title("Document Folder")
        self.window.transient(parent)
        self.window.resizable(False, False)
        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text=_INTRO, wraplength="5.2i", justify=tk.LEFT, style="Hint.TLabel").grid(
            row=0, column=0, columnspan=3, sticky=tk.W, pady=(0, 12)
        )
        ttk.Label(frame, text="Database").grid(row=1, column=0, sticky=tk.NW, padx=(0, 10), pady=2)
        ttk.Label(frame, text=str(self.database_path or "ERP API"), wraplength="4.5i", justify=tk.LEFT).grid(
            row=1, column=1, columnspan=2, sticky=tk.W, pady=2
        )
        ttk.Label(frame, text="Status").grid(row=2, column=0, sticky=tk.NW, padx=(0, 10), pady=2)
        self.status_var = tk.StringVar()
        ttk.Label(frame, textvariable=self.status_var, wraplength="4.5i", justify=tk.LEFT).grid(
            row=2, column=1, columnspan=2, sticky=tk.W, pady=2
        )

        self.setup_row = ttk.Frame(frame)
        self.setup_row.grid(row=3, column=0, columnspan=3, sticky=tk.EW, pady=(10, 0))
        self.setup_row.columnconfigure(1, weight=1)
        ttk.Label(self.setup_row, text="Folder").grid(row=0, column=0, sticky=tk.W, padx=(0, 10))
        self.folder_var = tk.StringVar(value=str(suggested_folder(self.database_path)))
        ttk.Entry(self.setup_row, textvariable=self.folder_var, width=56).grid(row=0, column=1, sticky=tk.EW)
        ttk.Button(self.setup_row, text="Browse...", command=self._browse).grid(row=0, column=2, padx=(6, 0))
        register_file_drop(self.setup_row, self._folder_dropped, include_children=True)

        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, columnspan=3, sticky=tk.E, pady=(14, 0))
        self.setup_button = ttk.Button(buttons, text="Set Up Document Folder", command=self.set_up)
        self.open_button = ttk.Button(buttons, text="Open Folder", command=self.open_folder)
        self.search_button = ttk.Button(buttons, text="Search Again", command=self.refresh)
        self.locate_button = ttk.Button(buttons, text="Locate...", command=self.locate)
        self.close_button = ttk.Button(buttons, text="Close", command=self.window.destroy)
        self._buttons = buttons
        self.window.bind("<Escape>", lambda _event: self.window.destroy())

        self.refresh()
        center_window(self.window, parent)

    def show(self) -> None:
        self.window.grab_set()
        self.window.wait_window()

    # -- status -------------------------------------------------------------------------

    def refresh(self) -> None:
        self.root_path = None
        try:
            setting = load_root_setting(self.database_path)
        except RuntimeError as error:
            self.configured = False
            self.status_var.set(f"Could not read the database: {error}")
            self._layout_buttons()
            return
        self.configured = setting is not None
        if setting is None:
            self.status_var.set(
                "Not set up. Choose where this database's documents should be kept. "
                "Use a shared drive if Open ERP is used on more than one computer."
            )
        else:
            try:
                self.root_path = current_document_root(
                    database_path=self.database_path, registry=self.registry
                )
            except DocumentRootUnavailable:
                self.status_var.set(
                    f"'{setting.name}' was not found on this computer. Check that the shared drive "
                    "is connected and click Search Again, or use Locate to choose the folder."
                )
            else:
                self.status_var.set(f"Found on this computer at:\n{self.root_path}")
        self._layout_buttons()

    def _layout_buttons(self) -> None:
        for button in self._buttons.winfo_children():
            button.pack_forget()
        if not self.configured:
            self.setup_row.grid()
            visible = [self.setup_button]
        else:
            self.setup_row.grid_remove()
            visible = [self.open_button, self.locate_button] if self.root_path else [
                self.search_button, self.locate_button,
            ]
        for button in [*visible, self.close_button]:
            button.pack(side=tk.LEFT, padx=(8, 0))

    # -- actions ------------------------------------------------------------------------

    def _folder_dropped(self, paths: list[Path]) -> None:
        if len(paths) != 1 or not paths[0].is_dir():
            messagebox.showwarning("Document Folder", "Drop one folder.", parent=self.window)
            return
        self.folder_var.set(str(paths[0]))

    def _browse(self) -> None:
        current = Path(self.folder_var.get().strip() or suggested_folder(self.database_path))
        start = current if current.is_dir() else current.parent
        chosen = filedialog.askdirectory(
            parent=self.window,
            title="Choose or Create the Document Folder",
            initialdir=str(start) if start.is_dir() else None,
            mustexist=False,
        )
        if chosen:
            self.folder_var.set(str(Path(chosen)))

    def set_up(self) -> None:
        text = self.folder_var.get().strip()
        if not text:
            messagebox.showwarning("Document Folder", "Choose a folder first.", parent=self.window)
            return
        folder = Path(text).expanduser()
        if not folder.is_absolute():
            messagebox.showwarning(
                "Document Folder", "Enter a full folder path, including the drive.", parent=self.window
            )
            return
        if not messagebox.askyesno(
            "Set Up Document Folder",
            f"Use this as the document folder for this database?\n\n{folder}\n\n"
            "Open ERP will create the folder if needed and add a hidden marker file and the "
            "standard folders (100 CUSTOMERS, 200 MATERIAL CERTS, 300 FINANCE, 800 TEMPLATES, "
            "900 INBOX). Nothing already in the folder is changed.",
            parent=self.window,
        ):
            return
        try:
            try:
                setup_document_root(folder, database_path=self.database_path, registry=self.registry)
            except DocumentRootAlreadyMarked as error:
                created = f" (created {error.marker.created_at})" if error.marker.created_at else ""
                if not messagebox.askyesno(
                    "Folder Already Marked",
                    f"{folder} is already marked as an Open ERP document folder{created}.\n\n"
                    "Use it for this database as well? Only do this if it was set up for this "
                    "database (for example, before restoring it from a backup).",
                    parent=self.window,
                ):
                    return
                setup_document_root(
                    folder, database_path=self.database_path, registry=self.registry, adopt_existing=True
                )
        except (DocumentStoreError, RuntimeError, OSError) as error:
            messagebox.showerror("Document Folder", str(error), parent=self.window)
            return
        self.refresh()

    def locate(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self.window, title="Locate the Document Folder", mustexist=True
        )
        if not chosen:
            return
        folder = Path(chosen)
        try:
            try:
                locate_root_manually(folder, database_path=self.database_path, registry=self.registry)
            except DocumentRootUnmarked:
                if not messagebox.askyesno(
                    "Folder Not Marked",
                    f"{folder} is not marked as this database's document folder.\n\n"
                    "Use it anyway? Choose Yes only if it is the document folder (for example, "
                    "restored from a backup). Links will be looked up inside it.",
                    parent=self.window,
                ):
                    return
                locate_root_manually(
                    folder, database_path=self.database_path, registry=self.registry, mark_if_unmarked=True
                )
        except (DocumentStoreError, RuntimeError, OSError) as error:
            messagebox.showerror("Document Folder", str(error), parent=self.window)
            return
        self.refresh()

    def open_folder(self) -> None:
        if self.root_path is None:
            return
        try:
            open_in_file_manager(self.root_path, self.window, "Document Folder")
        except OSError as error:
            messagebox.showerror("Document Folder", str(error), parent=self.window)
