"""Tk actions for record folders: open a record's folder and offer to rename it."""

from __future__ import annotations

import os
import subprocess
import sys
import tkinter as tk
from collections.abc import Callable
from datetime import date
from pathlib import Path, PurePosixPath
from tkinter import messagebox

from .database import DatabaseError
from .document_store import (
    DocumentRootNotConfigured,
    DocumentRootUnavailable,
    DocumentStoreError,
    current_document_root,
    ensure_folder,
    finance_reports_folder,
    path_length_warning,
)
from .record_folders import move_record_folder, planned_move

_ERRORS = (DocumentStoreError, DatabaseError, ValueError, OSError)


def open_in_file_manager(path: Path, parent: tk.Misc, title: str = "Open Folder") -> None:
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        messagebox.showinfo(title, str(path), parent=parent)


def resolve_record_folder(
    parent: tk.Misc, title: str, resolve: Callable[[Path], Path]
) -> Path | None:
    """Resolve (creating on first use) a record folder, reporting problems in a box.

    ``resolve`` receives this computer's document root and returns the record folder.
    """
    try:
        root = current_document_root()
        folder = resolve(root)
    except DocumentRootNotConfigured as error:
        messagebox.showinfo(title, str(error), parent=parent)
        return None
    except DocumentRootUnavailable as error:
        messagebox.showerror(
            title,
            f"{error}\n\nChoose Database > Document Folder... in Open ERP to locate it.",
            parent=parent,
        )
        return None
    except _ERRORS as error:
        messagebox.showerror(title, str(error), parent=parent)
        return None
    warning = path_length_warning(folder)
    if warning:
        messagebox.showwarning(title, warning, parent=parent)
    return folder


def open_record_folder(
    parent: tk.Misc, title: str, resolve: Callable[[Path], Path]
) -> Path | None:
    """Resolve (creating on first use) and open a record folder in the file manager."""
    folder = resolve_record_folder(parent, title, resolve)
    if folder is None:
        return None
    try:
        open_in_file_manager(folder, parent, title)
    except OSError as error:
        messagebox.showerror(title, f"Could not open {folder}: {error}", parent=parent)
    return folder


def record_folder_or_documents(resolve: Callable[[Path], Path] | None) -> Path:
    """Starting folder for a Save As dialog: the record's folder when the document folder is
    available (creating it on first use), otherwise the user's Documents folder."""
    if resolve is not None:
        try:
            return resolve(current_document_root())
        except _ERRORS:
            pass
    documents = Path.home() / "Documents"
    return documents if documents.is_dir() else Path.home()


def finance_export_folder() -> Path:
    """``300 FINANCE/REPORTS/<this year>`` when the document folder is available."""
    return record_folder_or_documents(lambda root: ensure_folder(root, finance_reports_folder(date.today())))


def offer_folder_move(
    parent: tk.Misc,
    title: str,
    record_type: str,
    record_id: str,
    target: Callable[[Path], PurePosixPath],
) -> Path | None:
    """After a save that changed a record's identifying fields, offer to rename its folder.

    Does nothing when no document folder is available or the record has no folder yet.
    """
    if not record_id:
        return None
    try:
        root = current_document_root()
        move = planned_move(root, record_type, record_id, target(root))
    except _ERRORS:
        return None
    if move is None:
        return None
    current, destination = move
    if not messagebox.askyesno(
        title,
        "This record's folder no longer matches its details.\n\n"
        f"Rename\n{current}\nto\n{destination}?",
        parent=parent,
    ):
        return None
    try:
        return move_record_folder(root, record_type, record_id, target(root))
    except _ERRORS as error:
        messagebox.showerror(title, str(error), parent=parent)
        return None
