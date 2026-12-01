"""Explicit user review of retained deleted-part folders and older orphan candidates."""

from __future__ import annotations

import sqlite3
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

from part_builder import folder_cleanup as cleanup
from qms_common.document_cleanup import acknowledge_reminder
from qms_common.gui_helpers import center_window
from qms_common.record_picker import RecordList

from .document_folder import open_in_file_manager


class FolderCleanupDialog:
    def __init__(self, parent: tk.Misc, root: Path) -> None:
        self.parent = parent
        self.root = root.resolve()
        self.candidates = cleanup.scan(self.root)
        acknowledge_reminder(cleanup.root_identity(self.root))
        self.window = tk.Toplevel(parent)
        self.window.title("Folder Cleanup")
        self.window.transient(parent)
        self.window.geometry("1100x650")
        self.window.minsize(850, 450)
        content = ttk.Frame(self.window, padding=12)
        content.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            content, wraplength=820,
            text="Review retained folders before deleting. Only recorded Open ERP part deletions "
                 "are eligible. Older orphan candidates are rename-only; untagged folders may "
                 "be manual archives. No folders are changed by scanning.",
        ).pack(fill=tk.X, pady=(0, 10))
        self.records = RecordList(
            content, self._records(),
            (("status", "Status", 170), ("path", "Folder", 460),
             ("deleted_at", "Part deleted (UTC)", 170), ("reason", "Reason / safeguards", 350)),
            selectmode="extended",
        )
        self.records.pack(fill=tk.BOTH, expand=True)
        actions = ttk.Frame(content)
        actions.pack(fill=tk.X, pady=(10, 0))
        for label, command in (
            ("Refresh", self.refresh),
            ("Open Folder", self.open_selected),
            ("Rename Orphans...", self.rename_selected),
            ("Delete Selected...", self.delete_selected),
            ("Delete All Eligible...", self.delete_all),
            ("Close", self.window.destroy),
        ):
            ttk.Button(actions, text=label, command=command).pack(side=tk.LEFT, padx=(0, 6))
        center_window(self.window, parent)

    def _records(self) -> list[dict[str, str]]:
        return [
            {"id": str(candidate.path), "status": candidate.status,
             "path": str(candidate.path.relative_to(self.root)), "reason": candidate.reason,
             "deleted_at": candidate.deleted_at}
            for candidate in self.candidates
        ]

    def _selected(self) -> list[cleanup.CleanupCandidate]:
        selected = set(self.records.tree.selection())
        return [candidate for candidate in self.candidates if str(candidate.path) in selected]

    def refresh(self) -> None:
        try:
            candidates = cleanup.scan(self.root)
        except (OSError, RuntimeError, sqlite3.Error) as error:
            messagebox.showerror("Folder Cleanup", str(error), parent=self.window)
            return
        self.candidates = candidates
        self.records.records = self._records()
        self.records.refresh()

    def open_selected(self) -> None:
        selected = self._selected()
        if len(selected) != 1:
            messagebox.showinfo("Folder Cleanup", "Select one folder to open.", parent=self.window)
            return
        open_in_file_manager(selected[0].path, self.window, "Folder Cleanup")

    def delete_selected(self) -> None:
        selected = self._selected()
        if any(not candidate.eligible for candidate in selected):
            messagebox.showerror(
                "Folder Cleanup", "Orphan/review-only folders cannot be deleted here. "
                "Select only rows marked Deleted part.", parent=self.window,
            )
            return
        self._delete(selected)

    def delete_all(self) -> None:
        self._delete([candidate for candidate in self.candidates if candidate.eligible])

    def _delete(self, candidates: list[cleanup.CleanupCandidate]) -> None:
        if not candidates:
            messagebox.showinfo("Folder Cleanup", "No eligible folders selected.", parent=self.window)
            return
        answer = simpledialog.askstring(
            "Permanently Delete Folders",
            f"Permanently delete these {len(candidates)} folders and ALL their contents?\n\n"
            + "\n".join(str(candidate.path) for candidate in candidates)
            + "\n\nThis affects the shared document folder on every computer. Files are NOT "
              "sent to the Recycle Bin, and database backups do NOT contain these files. "
              "Back up documents first and stop other users editing these folders during "
              "cleanup.\n\nType DELETE to confirm.",
            parent=self.window,
        )
        if answer != "DELETE":
            return
        self._apply(candidates, rename=False)

    def rename_selected(self) -> None:
        candidates = self._selected()
        if not candidates or any(candidate.eligible for candidate in candidates):
            messagebox.showinfo(
                "Folder Cleanup", "Select only orphan/review-only folders to rename.", parent=self.window,
            )
            return
        if not messagebox.askyesno(
            "Flag Orphan Folders",
            "Add the searchable ORPHANED - prefix to these folder names?\n\n"
            + "\n".join(str(candidate.path) for candidate in candidates)
            + "\n\nContents are retained. Untagged folders may be manual archives. "
              "Renaming can break external links; review the folders before proceeding.",
            parent=self.window,
        ):
            return
        self._apply(candidates, rename=True)

    def _apply(self, candidates: list[cleanup.CleanupCandidate], *, rename: bool) -> None:
        errors = []
        completed = 0
        for candidate in candidates:
            try:
                if rename:
                    cleanup.rename_orphan(self.root, candidate)
                else:
                    cleanup.delete_folder(self.root, candidate)
                completed += 1
            except (OSError, RuntimeError, sqlite3.Error) as error:
                errors.append(f"{candidate.path}\n{error}")
        self.refresh()
        verb = "Renamed/flagged" if rename else "Deleted"
        report = f"{verb} {completed} of {len(candidates)} folders."
        if errors:
            messagebox.showerror(
                "Folder Cleanup", report + "\n\nFolders not completed (a deletion may be partial "
                "if a filesystem error occurred):\n\n" + "\n\n".join(errors), parent=self.window,
            )
        else:
            messagebox.showinfo("Folder Cleanup", report, parent=self.window)
