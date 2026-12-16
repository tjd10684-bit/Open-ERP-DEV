"""Backup Settings dialog: retention tiers and optional second-drive/offsite copies.

Admin-only (the menu item is hidden without the admin permission). The policy is stored in
the database's ``suite_metadata`` so every PC using this database follows the same rules.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from erp_api.client import ApiClient

from qms_common.backup_policy import (
    BackupPolicy,
    get_backup_policy,
    prune_mirrors,
    prune_snapshots,
    save_backup_policy,
)
from qms_common.database import DatabaseError, get_database_target
from qms_common.database_targets import PostgreSQLTarget
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton


class BackupSettingsDialog:
    def __init__(
        self, parent: tk.Misc, api_client: ApiClient | None = None, *, server_setup: bool = False,
    ) -> None:
        self.remote = None
        self.server_setup = server_setup
        if api_client is not None:
            from erp_api.maintenance_client import RemoteBackups

            self.remote = RemoteBackups(api_client)
            self.policy = self.remote.policy()
        else:
            target = get_database_target()
            self.policy = None if isinstance(target, PostgreSQLTarget) else get_backup_policy(target)
            self.database_path = target

        self.window = tk.Toplevel(parent)
        self.window.title("Backup Settings")
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.window.destroy)
        if self.policy is None:
            self._build_server_managed()
        else:
            self._build()
            self._load()
        center_window(self.window)
        self.window.grab_set()

    def _build_server_managed(self) -> None:
        """On PostgreSQL the server owns backups; the app only points the user there."""
        frame = ttk.Frame(self.window, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="Backups are handled by the server", font=("", 12, "bold")).pack(anchor=tk.W)
        ttk.Label(
            frame, wraplength=520, justify=tk.LEFT,
            text="An administrator must configure and verify scheduled backups for this "
                 "PostgreSQL database on the server. These are not scheduled by Open ERP.\n\n"
                 "PO deletion also requires a fresh recovery snapshot. If it cannot be "
                 "created, the purchase order is not deleted.",
        ).pack(anchor=tk.W, pady=(8, 12))
        ttk.Button(frame, text="Close", command=self.window.destroy).pack(anchor=tk.E)

    # ----- layout -----

    def _build(self) -> None:
        frame = ttk.Frame(self.window, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        self.enabled_var = tk.BooleanVar(master=self.window, value=True)
        ttk.Checkbutton(
            frame, text=("Allow automatic backups when triggered by the host" if self.server_setup else
                         "Automatically back up this database (hourly, on close, and before big changes)"),
            variable=self.enabled_var,
        ).pack(anchor=tk.W)

        retention = ttk.LabelFrame(frame, text="Keep backups", padding=10)
        retention.pack(fill=tk.X, pady=(12, 0))
        self.hours_var = tk.StringVar(master=self.window)
        self.days_var = tk.StringVar(master=self.window)
        self.weeks_var = tk.StringVar(master=self.window)
        self.monthly_var = tk.BooleanVar(master=self.window, value=True)
        self._retention_row(retention, 0, "Every backup for the last", self.hours_var, "hours")
        self._retention_row(retention, 1, "Then one per day for the last", self.days_var, "days")
        self._retention_row(retention, 2, "Then one per week for the last", self.weeks_var, "weeks")
        ttk.Checkbutton(
            retention, text="Then keep one per month forever", variable=self.monthly_var
        ).grid(row=3, column=0, columnspan=3, sticky=tk.W, pady=(6, 0))
        ttk.Label(
            retention, style="Hint.TLabel", wraplength=560, justify=tk.LEFT,
            text="Older backups outside these tiers are deleted after each new backup. "
                 "Manually named backups are always kept.",
        ).grid(row=4, column=0, columnspan=3, sticky=tk.W, pady=(6, 0))

        if self.remote is None:
            self._build_mirrors(frame)
        else:
            text = "Configure extra backup locations on the API host."
            if self.server_setup:
                text += " The setup pilot does not schedule backups."
            ttk.Label(frame, text=text, style="Hint.TLabel", wraplength=560).pack(anchor=tk.W, pady=(12, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT)
        SaveButton(buttons, text="Save", command=self.save).pack(side=tk.RIGHT, padx=8)
        ttk.Button(buttons, text="Clean Up Now", command=self.clean_up_now).pack(side=tk.LEFT)

    def _build_mirrors(self, frame) -> None:
        copies = ttk.LabelFrame(frame, text="Extra copies (3-2-1 backup)", padding=10)
        copies.pack(fill=tk.X, pady=(12, 0))
        ttk.Label(
            copies, style="Hint.TLabel", wraplength=560, justify=tk.LEFT,
            text="The first copy always sits beside the database. Add a second copy on a different "
                 "drive, and an offsite copy on a network share or cloud-synced folder, so one drive "
                 "failure or loss cannot take every copy.",
        ).pack(anchor=tk.W, pady=(0, 8))
        self.second_var = tk.StringVar(master=self.window)
        self.offsite_var = tk.StringVar(master=self.window)
        self.offsite_enabled_var = tk.BooleanVar(master=self.window, value=True)
        self._location_row(copies, "Second drive:", self.second_var, self._browse_second)
        offsite_row = ttk.Frame(copies)
        offsite_row.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(offsite_row, text="Offsite:", variable=self.offsite_enabled_var, width=11).pack(side=tk.LEFT)
        ttk.Entry(offsite_row, textvariable=self.offsite_var, width=52).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(offsite_row, text="Browse...", command=self._browse_offsite).pack(side=tk.LEFT)

    def _retention_row(self, parent, row, label, variable, unit) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky=tk.W)
        ttk.Entry(parent, textvariable=variable, width=6).grid(row=row, column=1, padx=6)
        ttk.Label(parent, text=unit).grid(row=row, column=2, sticky=tk.W)

    def _location_row(self, parent, label, variable, browse) -> None:
        row = ttk.Frame(parent)
        row.pack(fill=tk.X, pady=2)
        ttk.Label(row, text=label, width=12).pack(side=tk.LEFT)
        ttk.Entry(row, textvariable=variable, width=52).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row, text="Browse...", command=browse).pack(side=tk.LEFT)

    # ----- data -----

    def _load(self) -> None:
        self.enabled_var.set(self.policy.enabled)
        self.hours_var.set(str(self.policy.keep_all_hours))
        self.days_var.set(str(self.policy.keep_daily_days))
        self.weeks_var.set(str(self.policy.keep_weekly_weeks))
        self.monthly_var.set(self.policy.keep_monthly)
        if self.remote is None:
            self.second_var.set(self.policy.second_location)
            self.offsite_var.set(self.policy.offsite_location)
            self.offsite_enabled_var.set(self.policy.offsite_enabled)

    def _browse_second(self) -> None:
        folder = filedialog.askdirectory(parent=self.window, title="Second-drive backup folder")
        if folder:
            self.second_var.set(folder)

    def _browse_offsite(self) -> None:
        folder = filedialog.askdirectory(parent=self.window, title="Offsite backup folder (network or cloud)")
        if folder:
            self.offsite_var.set(folder)

    def _read_policy(self) -> BackupPolicy:
        try:
            hours = int(self.hours_var.get())
            days = int(self.days_var.get())
            weeks = int(self.weeks_var.get())
        except ValueError:
            raise DatabaseError("The retention numbers must be whole numbers.")
        policy = BackupPolicy(
            enabled=self.enabled_var.get(),
            keep_all_hours=hours,
            keep_daily_days=days,
            keep_weekly_weeks=weeks,
            keep_monthly=self.monthly_var.get(),
        )
        if self.remote is None:
            policy.second_location = self.second_var.get()
            policy.offsite_location = self.offsite_var.get()
            policy.offsite_enabled = self.offsite_enabled_var.get()
        return policy

    # ----- actions -----

    def save(self, *, cleanup: bool = False) -> None:
        try:
            if self.remote is not None:
                self.policy, removed = self.remote.save(self._read_policy(), cleanup=cleanup)
            else:
                self.policy = save_backup_policy(self._read_policy(), self.database_path)
                if cleanup:
                    folder = self.database_path.parent / f"{self.database_path.stem}_backups"
                    removed = prune_snapshots(folder, self.policy)
                    prune_mirrors(self.policy)
        except (DatabaseError, ValueError, OSError) as error:
            messagebox.showerror("Backup Settings", str(error), parent=self.window)
            return
        if not cleanup:
            self.window.destroy()
            return
        self._load()
        messagebox.showinfo(
            "Backup Settings",
            f"Removed {removed} old backup{'s' if removed != 1 else ''} from the primary folder"
            " (mirrors pruned with the same rules).",
            parent=self.window,
        )

    def clean_up_now(self) -> None:
        self.save(cleanup=True)


def show_backup_settings(parent: tk.Misc, api_client: ApiClient | None = None) -> None:
    try:
        BackupSettingsDialog(parent, api_client)
    except DatabaseError as error:
        messagebox.showerror("Backup Settings", str(error), parent=parent)


def show_host_snapshots(parent: tk.Misc, api_client: ApiClient) -> None:
    """Browse host snapshots and rebuild exports without passing paths between machines."""
    from erp_api.maintenance_client import RemoteBackups

    remote = RemoteBackups(api_client)
    try:
        names = remote.snapshots()
    except DatabaseError as error:
        messagebox.showerror("Recovery Snapshots", str(error), parent=parent)
        return
    if not names:
        messagebox.showinfo("Recovery Snapshots", "No snapshots are available on the API host.", parent=parent)
        return

    window = tk.Toplevel(parent)
    window.title("Recovery Snapshots")
    window.transient(parent)
    frame = ttk.Frame(window, padding=14)
    frame.pack(fill=tk.BOTH, expand=True)
    ttk.Label(frame, text="Snapshot on the API host (newest first):").pack(anchor=tk.W)
    selection = ttk.Combobox(frame, state="readonly", values=names, width=32)
    selection.current(0)
    selection.pack(fill=tk.X, pady=8)
    ttk.Label(frame, text="Restore JSON exports to a new database beside the original.\n"
              "The active database and snapshot will not change.").pack(anchor=tk.W)

    def restore() -> None:
        try:
            filename, missing = remote.restore(selection.get())
        except DatabaseError as error:
            messagebox.showerror("Database Restore Failed", str(error), parent=window)
            return
        window.destroy()
        warning = "\n\nOlder snapshot: these exports were absent:\n" + "\n".join(missing) if missing else ""
        messagebox.showinfo(
            "Database Restored",
            f"New database on the API host:\n{filename}\n\n"
            f"Select this file on the host at the next launch.{warning}",
            parent=parent,
        )

    ttk.Button(frame, text="Close", command=window.destroy).pack(side=tk.RIGHT, pady=(12, 0))
    ttk.Button(frame, text="Restore to New Database", command=restore).pack(side=tk.LEFT, pady=(12, 0))
    center_window(window)
    window.grab_set()
