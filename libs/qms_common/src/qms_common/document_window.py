"""A record's Documents window: browse its folder, add files by drop or Browse, open them."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .documents import (
    AddedDocument,
    add_documents,
    describe_added,
    folder_entries,
    open_file,
    show_in_file_manager,
    size_text,
)
from .file_field import register_file_drop
from .folder_actions import open_in_file_manager, resolve_record_folder
from .gui_helpers import center_window

_PLACEHOLDER = "::placeholder"
_HINT = (
    "Drop files on a folder to file them there. Dropped anywhere else, drawings go to DRAWINGS, "
    "programs to PROGRAMS and spreadsheets to INSPECTION PLAN when the record has those folders. "
    "Files are copied; the originals are left where they are."
)


class DocumentsWindow:
    """Lists a record folder as a tree and copies dropped or chosen files into it."""

    def __init__(
        self, parent: tk.Misc, title: str, folder: Path, files: Sequence[str | Path] = ()
    ) -> None:
        self.parent = parent
        self.title = title
        self.folder = Path(folder)
        self.window = tk.Toplevel(parent)
        self.window.title(title)
        self.window.transient(parent.winfo_toplevel())
        self.window.geometry("780x480")
        self.window.minsize(560, 320)

        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, text=str(self.folder), wraplength="7i", justify=tk.LEFT).grid(
            row=0, column=0, columnspan=2, sticky=tk.W
        )
        ttk.Label(frame, text=_HINT, wraplength="7i", justify=tk.LEFT, style="Hint.TLabel").grid(
            row=1, column=0, columnspan=2, sticky=tk.W, pady=(4, 8)
        )

        self.tree = ttk.Treeview(frame, columns=("modified", "size"), selectmode="extended")
        self.tree.heading("#0", text="Name")
        self.tree.heading("modified", text="Modified")
        self.tree.heading("size", text="Size")
        self.tree.column("#0", width=430, stretch=True)
        self.tree.column("modified", width=140, stretch=False)
        self.tree.column("size", width=80, stretch=False, anchor=tk.E)
        self.tree.grid(row=2, column=0, sticky=tk.NSEW)
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        scrollbar.grid(row=2, column=1, sticky=tk.NS)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewOpen>>", self._expand)
        self.tree.bind("<Double-1>", self._double_click)
        self.tree.bind("<Return>", lambda _event: self.open_selected())

        self.status_var = tk.StringVar()
        ttk.Label(frame, textvariable=self.status_var, style="Hint.TLabel").grid(
            row=3, column=0, columnspan=2, sticky=tk.W, pady=(6, 0)
        )
        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(8, 0))
        for text, command in (
            ("Add Files...", self.browse_files),
            ("Open", self.open_selected),
            ("Show in Explorer", self.show_selected),
            ("Open Folder", self.open_folder),
            ("Refresh", self.refresh),
        ):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(buttons, text="Close", command=self.window.destroy).pack(side=tk.RIGHT)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())

        self.drop_enabled = register_file_drop(
            frame, self._dropped, include_children=True, with_position=True
        )
        if not self.drop_enabled:
            self.status_var.set("Drag and drop is not available; use Add Files...")
        self.refresh()
        center_window(self.window, parent)
        if files:
            self.window.after_idle(lambda: self.add(files, None))

    # -- tree ---------------------------------------------------------------------------

    def _insert_children(self, parent_id: str, folder: Path) -> None:
        for entry in folder_entries(folder):
            item = str(entry.path)
            if entry.is_folder:
                self.tree.insert(parent_id, tk.END, iid=item, text=f"{entry.path.name}\\", values=("", ""))
                self.tree.insert(item, tk.END, iid=item + _PLACEHOLDER, text="")
            else:
                modified = entry.modified.strftime("%Y-%m-%d %H:%M") if entry.modified else ""
                self.tree.insert(
                    parent_id, tk.END, iid=item, text=entry.path.name, values=(modified, size_text(entry.size))
                )

    def _load_children(self, item: str) -> None:
        placeholder = item + _PLACEHOLDER
        if self.tree.exists(placeholder):
            self.tree.delete(placeholder)
            self._insert_children(item, Path(item))

    def _expand(self, _event: object = None) -> None:
        item = self.tree.focus()
        if item:
            self._load_children(item)

    def refresh(self, reveal: Iterable[Path] = ()) -> None:
        opened = [item for item in self._all_items() if self.tree.item(item, "open")]
        selected = list(self.tree.selection())
        self.tree.delete(*self.tree.get_children(""))
        if not self.folder.is_dir():
            self.status_var.set(f"The folder is missing: {self.folder}")
            return
        self._insert_children("", self.folder)
        for item in opened:
            if self.tree.exists(item):
                self._load_children(item)
                self.tree.item(item, open=True)
        targets = [str(path) for path in reveal] or selected
        shown = [item for item in (self._reveal(Path(target)) for target in targets) if item]
        if shown:
            self.tree.selection_set(shown)
            self.tree.focus(shown[0])
            self.tree.see(shown[0])

    def _reveal(self, path: Path) -> str | None:
        """Open the tree down to ``path`` and return its item, or None when outside the folder."""
        try:
            parts = path.relative_to(self.folder).parts
        except ValueError:
            return None
        current = self.folder
        for part in parts[:-1]:
            current = current / part
            item = str(current)
            if not self.tree.exists(item):
                return None
            self._load_children(item)
            self.tree.item(item, open=True)
        return str(path) if self.tree.exists(str(path)) else None

    def _all_items(self, parent: str = "") -> list[str]:
        items: list[str] = []
        for child in self.tree.get_children(parent):
            if child.endswith(_PLACEHOLDER):
                continue
            items.append(child)
            items.extend(self._all_items(child))
        return items

    def _selected_paths(self) -> list[Path]:
        return [Path(item) for item in self.tree.selection() if not item.endswith(_PLACEHOLDER)]

    def _folder_for_item(self, item: str) -> Path | None:
        if not item or item.endswith(_PLACEHOLDER):
            return None
        path = Path(item)
        return path if path.is_dir() else path.parent

    # -- actions ------------------------------------------------------------------------

    def add(self, files: Sequence[str | Path], destination: Path | None) -> list[AddedDocument]:
        results = add_documents(self.folder, files, destination)
        summary = describe_added(results, self.folder)
        self.refresh(reveal=[item.result.path for item in results if item.result is not None])
        added = sum(1 for item in results if item.result is not None)
        self.status_var.set(f"{added} of {len(results)} file(s) added." if results else "")
        if any(item.result is None for item in results):
            messagebox.showwarning(self.title, summary, parent=self.window)
        return results

    def _dropped(self, paths: list[Path], position: tuple[int, int]) -> None:
        destination: Path | None = None
        x = position[0] - self.tree.winfo_rootx()
        y = position[1] - self.tree.winfo_rooty()
        if position != (0, 0) and 0 <= x < self.tree.winfo_width() and 0 <= y < self.tree.winfo_height():
            destination = self._folder_for_item(self.tree.identify_row(y))
        self.add(paths, destination)

    def browse_files(self) -> None:
        focus = self.tree.focus() or next(iter(self.tree.selection()), "")
        destination = self._folder_for_item(focus)
        chosen = filedialog.askopenfilenames(parent=self.window, title=f"{self.title} - Add Files")
        if chosen:
            self.add(list(chosen), destination)

    def open_selected(self) -> None:
        files = [path for path in self._selected_paths() if path.is_file()]
        if not files:
            messagebox.showinfo(self.title, "Select a file to open.", parent=self.window)
            return
        for path in files:
            try:
                open_file(path)
            except OSError as error:
                messagebox.showerror(self.title, f"Could not open {path.name}: {error}", parent=self.window)

    def show_selected(self) -> None:
        selected = self._selected_paths()
        if not selected:
            self.open_folder()
            return
        try:
            show_in_file_manager(selected[0])
        except OSError as error:
            messagebox.showerror(self.title, str(error), parent=self.window)

    def open_folder(self) -> None:
        try:
            open_in_file_manager(self.folder, self.window, self.title)
        except OSError as error:
            messagebox.showerror(self.title, str(error), parent=self.window)

    def _double_click(self, event: tk.Event) -> str | None:
        item = self.tree.identify_row(event.y)
        if item and Path(item).is_file():
            self.open_selected()
            return "break"
        return None


def open_record_documents(
    parent: tk.Misc,
    title: str,
    resolve: Callable[[Path], Path],
    files: Sequence[str | Path] = (),
) -> DocumentsWindow | None:
    """Resolve (creating on first use) a record folder and show its Documents window,
    adding ``files`` when given. Problems are reported in a message box."""
    folder = resolve_record_folder(parent, title, resolve)
    if folder is None:
        return None
    return DocumentsWindow(parent, title, folder, files)
