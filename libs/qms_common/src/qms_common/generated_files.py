"""Destination and confirmation helpers for generated convenience copies."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Sequence
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from .database import DatabaseError
from .document_store import PATH_LIMIT, DocumentStoreError, copy_into_folder, current_document_root, sanitize_component
from .documents import downloads_folder, open_file
from .folder_actions import record_folder_or_documents
from .gui_helpers import center_window
from .theme import add_theme_listener


def generated_destination(
    parent: tk.Misc, title: str, resolve: Callable[[Path], Path], filename: str,
    *, extension: str, filetypes: list[tuple[str, str]],
) -> tuple[Path, bool] | None:
    """Choose the ERP output automatically, with an explicit Save As fallback."""
    stem = filename.removesuffix(extension)
    safe_filename = sanitize_component(stem, limit=len(stem)) + extension
    try:
        root = current_document_root().resolve()
        folder = resolve(root).resolve()
        if not folder.is_relative_to(root):
            raise DocumentStoreError("The generated document folder is outside the ERP document folder.")
        target = folder / safe_filename
        if len(str(target)) > PATH_LIMIT:
            raise DocumentStoreError("The generated document path exceeds the Windows path limit. Choose a shorter location.")
        return target, True
    except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
        if not messagebox.askyesno(
            title,
            f"The ERP document folder could not be used:\n{error}\n\n"
            "Choose another location instead? This will not create an ERP copy.",
            default=messagebox.NO, parent=parent,
        ):
            return None
    destination = filedialog.asksaveasfilename(
        parent=parent, title=title, initialdir=str(record_folder_or_documents(None)),
        initialfile=safe_filename, defaultextension=extension,
        filetypes=filetypes, confirmoverwrite=False,
    )
    return (Path(destination), False) if destination else None


def confirm_generated_replacement(parent: tk.Misc, title: str, paths: Sequence[Path]) -> bool:
    existing = [path for path in paths if path.exists()]
    return not existing or messagebox.askyesno(
        title, "Replace the existing generated document(s)?\n\n"
        + "\n".join(path.name for path in existing),
        default=messagebox.NO, parent=parent,
    )


def complete_generated_files(
    parent: tk.Misc, title: str, paths: Sequence[Path], *, downloads_subfolder: str,
    erp_message: str, details: str = "", open_output: bool = False,
) -> tuple[Path, ...] | None:
    """Verify convenience copies before reporting success; retain saved originals on failure."""
    if not paths:
        raise ValueError("At least one generated document is required.")
    try:
        folder = downloads_folder() / downloads_subfolder
        folder.mkdir(parents=True, exist_ok=True)
        copies = tuple(copy_into_folder(path, folder).path for path in paths)
    except (DocumentStoreError, OSError) as error:
        messagebox.showerror(
            f"{title} - Downloads Copy Failed",
            "The generated documents were saved to:\n"
            + "\n".join(str(path) for path in paths)
            + f"\n\nThe Downloads copy failed:\n{error}\n\n"
            "Saved originals remain available. Downloads may be incomplete or out of date.",
            parent=parent,
        )
        return None
    names = "\n".join(path.name for path in copies) if len(copies) > 1 else ""
    show_generated_files(
        parent, title, copies[0] if len(copies) == 1 else folder, folder=folder,
        erp_message=erp_message, details="\n\n".join(text for text in (names, details) if text),
    )
    if open_output:
        try:
            open_file(copies[0])
        except OSError as error:
            messagebox.showerror(
                title, f"The documents were saved, but the PDF could not be opened:\n{copies[0]}\n\n{error}",
                parent=parent,
            )
    return copies


def show_generated_files(
    parent: tk.Misc, title: str, download_path: Path, *, folder: Path,
    erp_message: str, details: str = "",
) -> tk.Toplevel:
    """Show a keyboard-accessible link to the generated user's folder."""
    window = tk.Toplevel(parent)
    window.title(title)
    window.transient(parent.winfo_toplevel())
    frame = ttk.Frame(window, padding=16)
    frame.pack(fill=tk.BOTH, expand=True)
    ttk.Label(frame, text=erp_message, wraplength=700, justify=tk.LEFT).pack(anchor=tk.W)
    ttk.Label(frame, text="Your copy (click to open its folder):").pack(anchor=tk.W, pady=(10, 0))
    link_font = font.Font(root=window, font="TkDefaultFont")
    link_font.configure(underline=True)
    link = ttk.Label(frame, text=str(download_path), font=link_font, cursor="hand2",
                     takefocus=True, wraplength=700, justify=tk.LEFT)
    link.generated_file_font = link_font
    link.pack(anchor=tk.W)
    add_theme_listener(link, lambda colors: link.configure(foreground=colors["charge"]))

    def open_folder(_event=None):
        try:
            open_file(folder)
        except OSError as error:
            messagebox.showerror(
                title, f"The files were saved, but their folder could not be opened:\n{folder}\n\n{error}",
                parent=window,
            )

    link.bind("<Button-1>", open_folder)
    link.bind("<Return>", open_folder)
    link.bind("<space>", open_folder)
    if details:
        ttk.Label(frame, text=details, wraplength=700, justify=tk.LEFT).pack(anchor=tk.W, pady=(12, 0))
    ttk.Button(frame, text="Close", command=window.destroy).pack(pady=(14, 0))
    window.bind("<Escape>", lambda _event: window.destroy())
    center_window(window, parent)
    return window
