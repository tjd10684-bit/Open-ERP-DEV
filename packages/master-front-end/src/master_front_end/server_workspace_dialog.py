"""Sign in to a server workspace and guide administrators through first-run setup."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from tkinter import messagebox, simpledialog, ttk
from typing import TypeVar

from erp_api.client import AccountSummary, ApiError, server_origin
from erp_api.maintenance_client import RemoteBackups
from qms_common.database import DatabaseError
from qms_common.gui_helpers import center_window

from .backup_dialog import BackupSettingsDialog
from .company_profile_dialog import CompanyProfileDialog
from .workspace_connection import ServerProfiles, ServerSession, connect_server

_ERRORS = (DatabaseError, OSError, ValueError)
_Result = TypeVar("_Result")


def _submit(action: Callable[[], _Result]) -> Future[_Result]:
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="open-erp-workspace")
    future = executor.submit(action)
    executor.shutdown(wait=False)
    return future


def _message(error: Exception) -> str:
    if isinstance(error, ApiError):
        if error.status == 401:
            return "The sign-in was refused or the session expired. Check your credentials and sign in again."
        if isinstance(error.detail, str):
            return error.detail
        if isinstance(error.detail, dict) and isinstance(error.detail.get("message"), str):
            return error.detail["message"]
    return str(error)


class ServerWorkspaceDialog:
    def __init__(self, parent: tk.Misc, profiles: ServerProfiles) -> None:
        self.profiles = profiles
        saved = list(profiles.load())
        self.session: ServerSession | None = None
        self.connecting: Future[ServerSession] | None = None
        self.backup: Future[str | None] | None = None
        self.window = tk.Toplevel(parent)
        self.window.title("Server Workspaces - Setup Pilot")
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.frame = ttk.Frame(self.window, padding=16)
        self.frame.pack(fill=tk.BOTH, expand=True)
        self.url = tk.StringVar(self.window, value=saved[0] if saved else "")
        self.username = tk.StringVar(self.window)
        self.password = tk.StringVar(self.window)
        self.status = tk.StringVar(self.window)
        self._show_sign_in(saved)
        center_window(self.window, parent)

    def _clear(self) -> None:
        for child in self.frame.winfo_children():
            child.destroy()

    def _show_sign_in(self, urls: list[str]) -> None:
        self._clear()
        ttk.Label(self.frame, text="Connect to a private Open ERP server over HTTPS.").grid(
            row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 10),
        )
        ttk.Label(self.frame, text="Server URL").grid(row=1, column=0, sticky=tk.W)
        self.server_entry = ttk.Combobox(self.frame, textvariable=self.url, values=urls, width=48)
        self.server_entry.grid(row=1, column=1, sticky=tk.EW, padx=(8, 0), pady=3)
        for row, label, variable, mask in (
            (2, "Username", self.username, ""), (3, "Password", self.password, "*"),
        ):
            ttk.Label(self.frame, text=label).grid(row=row, column=0, sticky=tk.W)
            entry = ttk.Entry(self.frame, textvariable=variable, show=mask)
            entry.grid(row=row, column=1, sticky=tk.EW, padx=(8, 0), pady=3)
            entry.bind("<Return>", lambda _event: self.sign_in())
        buttons = ttk.Frame(self.frame)
        buttons.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(10, 0))
        ttk.Button(buttons, text="Forget Server", command=self.forget).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Back to Chooser", command=self.close).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Sign In", command=self.sign_in).pack(side=tk.RIGHT, padx=8)
        ttk.Label(self.frame, textvariable=self.status).grid(row=5, column=0, columnspan=2, sticky=tk.W)
        self.server_entry.focus_set()

    def _error(self, error: Exception) -> None:
        messagebox.showerror("Server Workspace", _message(error), parent=self.window)

    def forget(self) -> None:
        if self.connecting is not None:
            return
        try:
            origin = server_origin(self.url.get())
            self.profiles.forget(origin)
            self.server_entry.configure(values=list(self.profiles.load()))
        except _ERRORS as error:
            self._error(error)
            return
        self.url.set("")

    def sign_in(self) -> None:
        if self.connecting is not None:
            return
        url, username = self.url.get(), self.username.get()
        password = self.password.get()
        self.password.set("")
        self.status.set("Checking the server and signing in...")
        self.connecting = _submit(lambda: connect_server(self.profiles, url, username, password))
        self.window.after(100, self._poll_sign_in)

    def _poll_sign_in(self) -> None:
        if self.connecting is None:
            return
        if not self.connecting.done():
            self.window.after(100, self._poll_sign_in)
            return
        finished, self.connecting = self.connecting, None
        self.status.set("")
        try:
            self.session = finished.result()
        except _ERRORS as error:
            self._error(error)
            return
        self._show_setup(self.session)

    def _show_setup(self, session: ServerSession) -> None:
        self._clear()
        ttk.Label(
            self.frame, text=f"Signed in as {session.username} at {session.client.base_url}", wraplength=520,
        ).pack(anchor=tk.W)
        ttk.Label(
            self.frame, text=f"Workspace: {session.workspace_id} ({session.backend})", style="Hint.TLabel",
        ).pack(anchor=tk.W)
        ttk.Label(
            self.frame, text="Business screens are locked until server permissions are available.",
            wraplength=520, justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(6, 12))

        if session.is_admin:
            setup = ttk.LabelFrame(self.frame, text="First-run administrator setup", padding=10)
            setup.pack(fill=tk.X)
            actions = (
                ("1. Company Profile...", lambda: CompanyProfileDialog(
                    self.window, api_client=session.client,
                ).show()),
                ("2. Check Shared Documents...", lambda: self.check_documents(session)),
                ("3. Backup Settings...", lambda: self.window.wait_window(
                    BackupSettingsDialog(self.window, session.client, server_setup=True).window,
                )),
                ("Create Test Backup...", lambda: self.start_backup(session)),
                ("4. Manage Accounts...", lambda: self.manage_accounts(session)),
            )
            for label, action in actions:
                ttk.Button(setup, text=label, command=lambda run=action: self._run_setup(run)).pack(fill=tk.X, pady=2)
        ttk.Label(self.frame, textvariable=self.status, wraplength=520).pack(anchor=tk.W)
        ttk.Button(self.frame, text="Sign Out and Return", command=self.close).pack(anchor=tk.E, pady=(10, 0))

    def _run_setup(self, action: Callable[[], object]) -> None:
        if self.backup is not None:
            return
        try:
            action()
        except _ERRORS as error:
            self._error(error)
        finally:
            self.window.grab_set()

    def check_documents(self, session: ServerSession) -> None:
        data = session.client.server_documents()
        if data["status"] == "ready":
            text = f"The API host can access the shared document folder '{data['name']}'."
        else:
            state = "not configured" if data["status"] == "not_configured" else "not reachable by the API host"
            text = (
                f"The document folder is {state}.\n\n"
                "On the server, under the API's workspace configuration, run:\n"
                'python -m erp_api.server_pilot --document-folder "<absolute host folder>"\n\n'
                "Then check the folder again here."
            )
        messagebox.showinfo("Shared Documents", text, parent=self.window)

    def start_backup(self, session: ServerSession) -> None:
        if not messagebox.askyesno(
            "Create Test Backup", "Write a backup of this workspace on the API host?", parent=self.window,
        ):
            return
        self.status.set("Creating a backup on the API host...")
        self.backup = _submit(lambda: RemoteBackups(session.client).snapshot(automatic=False))
        self.window.after(100, self._poll_backup)

    def _poll_backup(self) -> None:
        if self.backup is None:
            return
        if not self.backup.done():
            self.window.after(100, self._poll_backup)
            return
        finished, self.backup = self.backup, None
        self.status.set("")
        try:
            name = finished.result()
            if not name:
                raise DatabaseError("The host did not report a backup.")
        except _ERRORS as error:
            self._error(error)
        else:
            self.status.set(f"Backup created on the host: {name}. This does not set a backup schedule.")

    def manage_accounts(self, session: ServerSession) -> None:
        ServerAccountsDialog(self.window, session).show()

    def close(self) -> None:
        if self.connecting is not None:
            messagebox.showinfo("Server Workspace", "Wait for the sign-in check to finish.", parent=self.window)
            return
        if self.backup is not None:
            messagebox.showinfo("Server Workspace", "Wait for the host backup to finish.", parent=self.window)
            return
        if self.session is not None:
            try:
                self.session.client.logout()
            except _ERRORS as error:
                self._error(error)
        self.window.destroy()


class ServerAccountsDialog:
    def __init__(self, parent: tk.Misc, session: ServerSession) -> None:
        self.session = session
        self.accounts = session.client.user_accounts()
        self.window = tk.Toplevel(parent)
        self.window.title("Server Accounts")
        self.window.transient(parent)
        frame = ttk.Frame(self.window, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        self.listbox = tk.Listbox(frame, width=56, height=10, exportselection=False)
        self.listbox.pack(fill=tk.BOTH, expand=True)
        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(8, 0))
        for text, command in (("New Account...", self.create), ("Reset Password...", self.reset),
                              ("Enable / Disable...", self.toggle), ("Close", self.window.destroy)):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        self._render()
        center_window(self.window, parent)

    def show(self) -> None:
        self.window.grab_set()
        self.window.wait_window()

    def _render(self) -> None:
        self.listbox.delete(0, tk.END)
        for account in self.accounts:
            self.listbox.insert(tk.END, f"{account.username} | "
                                f"{'Administrator' if account.is_admin else 'User'} | "
                                f"{'Active' if account.active else 'Disabled'}")

    def _selected_other(self) -> AccountSummary | None:
        selected = self.listbox.curselection()
        if not selected or self.accounts[selected[0]].account_id == self.session.account_id:
            messagebox.showinfo("Server Accounts", "Select an account other than your own.", parent=self.window)
            return None
        return self.accounts[selected[0]]

    def _password(self) -> str | None:
        password = simpledialog.askstring("Server Accounts", "Password (12+ characters):", show="*", parent=self.window)
        if password is None:
            return None
        confirmation = simpledialog.askstring("Server Accounts", "Confirm password:", show="*", parent=self.window)
        if confirmation is None:
            return None
        if password != confirmation:
            messagebox.showerror("Server Accounts", "Passwords do not match.", parent=self.window)
            return None
        return password

    def _update(self, action: Callable[[], object]) -> None:
        try:
            action()
            self.accounts = self.session.client.user_accounts()
        except _ERRORS as error:
            messagebox.showerror("Server Accounts", _message(error), parent=self.window)
            return
        self._render()

    def create(self) -> None:
        name = simpledialog.askstring("New Account", "Username:", parent=self.window)
        if name is None:
            return
        password = self._password()
        if password is None:
            return
        is_admin = messagebox.askyesno("New Account", "Make this user a workspace administrator?", parent=self.window)
        self._update(lambda: self.session.client.create_user_account(name, password, is_admin=is_admin))

    def reset(self) -> None:
        account = self._selected_other()
        if account is not None and (password := self._password()) is not None:
            self._update(lambda: self.session.client.reset_user_password(account.account_id, password))

    def toggle(self) -> None:
        account = self._selected_other()
        if account is not None and messagebox.askyesno(
            "Server Accounts", f"{'Disable' if account.active else 'Enable'} {account.username}?", parent=self.window,
        ):
            self._update(lambda: self.session.client.set_user_active(account.account_id, not account.active))


def show_server_workspaces(parent: tk.Misc) -> None:
    try:
        dialog = ServerWorkspaceDialog(parent, ServerProfiles())
    except _ERRORS as error:
        messagebox.showerror("Server Workspaces", _message(error), parent=parent)
        return
    dialog.window.grab_set()
    dialog.window.wait_window()
