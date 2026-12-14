"""Backup Settings dialog: retention tiers and optional second-drive/offsite copies.

Admin-only (the menu item is hidden without the admin permission). The policy is stored in
the database's ``suite_metadata`` so every PC using this database follows the same rules.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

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
    def __init__(self, parent: tk.Misc) -> None:
        target = get_database_target()
        if not isinstance(target, PostgreSQLTarget):
            self.database_path = target
            self.policy = get_backup_policy(target)

        self.window = tk.Toplevel(parent)
        self.window.title("Backup Settings")
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.window.destroy)
        if isinstance(target, PostgreSQLTarget):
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
            frame, text="Automatically back up this database (hourly, on close, and before big changes)",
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

        buttons = ttk.Frame(frame)
        buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT)
        SaveButton(buttons, text="Save", command=self.save).pack(side=tk.RIGHT, padx=8)
        ttk.Button(buttons, text="Clean Up Now", command=self.clean_up_now).pack(side=tk.LEFT)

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
        return BackupPolicy(
            enabled=self.enabled_var.get(),
            keep_all_hours=hours,
            keep_daily_days=days,
            keep_weekly_weeks=weeks,
            keep_monthly=self.monthly_var.get(),
            second_location=self.second_var.get(),
            offsite_location=self.offsite_var.get(),
            offsite_enabled=self.offsite_enabled_var.get(),
        )

    # ----- actions -----

    def save(self) -> None:
        try:
            self.policy = save_backup_policy(self._read_policy(), self.database_path)
        except (DatabaseError, ValueError) as error:
            messagebox.showerror("Backup Settings", str(error), parent=self.window)
            return
        self.window.destroy()

    def clean_up_now(self) -> None:
        try:
            policy = save_backup_policy(self._read_policy(), self.database_path)
        except (DatabaseError, ValueError) as error:
            messagebox.showerror("Backup Settings", str(error), parent=self.window)
            return
        backup_folder = self.database_path.parent / f"{self.database_path.stem}_backups"
        removed = prune_snapshots(backup_folder, policy)
        prune_mirrors(policy)
        messagebox.showinfo(
            "Backup Settings",
            f"Removed {removed} old backup{'s' if removed != 1 else ''} from the local folder"
            " (mirrors pruned with the same rules).",
            parent=self.window,
        )


def show_backup_settings(parent: tk.Misc) -> None:
    BackupSettingsDialog(parent)
