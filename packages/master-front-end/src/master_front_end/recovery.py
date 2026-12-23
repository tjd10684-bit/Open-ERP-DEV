"""Tk startup dialog for recovering a database; the restore logic lives in ``erp_api.recovery``."""

from __future__ import annotations

from pathlib import Path

from erp_api.recovery import missing_known_module_exports, restore_database_from_exports, restore_database_from_sqlite
from qms_common.database import DatabaseError


def recover_database_dialog(parent) -> Path | None:
    """Startup recovery is available even when no database can be opened."""
    from tkinter import filedialog, messagebox

    choice = messagebox.askyesnocancel(
        "Recover Database",
        "Recover to a NEW database; originals and backups will not be overwritten.\n\n"
        "Yes - copy an intact SQLite backup (preferred).\n"
        "No - rebuild from a snapshot's JSON exports.\n"
        "Cancel - return to the database chooser.\n\n"
        "External documents need their own backup.",
        parent=parent,
    )
    if choice is None:
        return None
    if choice:
        selected = filedialog.askopenfilename(
            parent=parent, title="Select a SQLite Recovery Backup",
            filetypes=(("SQLite databases", "*.sqlite3 *.sqlite *.db"), ("All files", "*.*")),
        )
    else:
        selected = filedialog.askdirectory(parent=parent, title="Select a Recovery Snapshot Folder", mustexist=True)
    if not selected:
        return None
    filename = filedialog.asksaveasfilename(
        parent=parent, title="Recover to a New Database", defaultextension=".sqlite3",
        filetypes=(("SQLite databases", "*.sqlite3"),),
    )
    if not filename:
        return None
    try:
        missing = [] if choice else missing_known_module_exports(Path(selected))
        recovered = (restore_database_from_sqlite(Path(filename), Path(selected)) if choice
                     else restore_database_from_exports(Path(filename), Path(selected)))
    except (OSError, DatabaseError) as error:
        messagebox.showerror("Database Recovery Failed", str(error), parent=parent)
        return None
    warning = ("\n\nOlder snapshot: these exports were absent:\n" + "\n".join(missing)) if missing else ""
    messagebox.showinfo("Database Recovered", f"Recovered database:\n{recovered}\n\n"
                        "The original files were preserved. The recovered database will now be checked "
                        f"before opening.{warning}", parent=parent)
    return recovered
