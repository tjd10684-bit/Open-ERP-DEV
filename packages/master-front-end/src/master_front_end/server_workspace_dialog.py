"""Sign in to a server workspace and guide administrators through first-run setup."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from tkinter import messagebox, simpledialog, ttk
from time import monotonic
from typing import TypeVar
from weakref import WeakKeyDictionary, WeakSet

from erp_api.access import BUILT_IN_ROLE_IDS
from erp_api.client import AccountSummary, ApiError, UserSessionSummary, server_origin
from erp_api.maintenance_client import RemoteBackups
from qms_common.database import DatabaseError
from qms_common.gui_helpers import center_window
from qms_common.session import get_timeout_minutes

from .backup_dialog import BackupSettingsDialog
from .company_profile_dialog import CompanyProfileDialog
from .workspace_connection import ServerProfiles, ServerSession, connect_server

_ERRORS = (DatabaseError, OSError, ValueError)
_Result = TypeVar("_Result")
_SESSION_CHECK_MS = 15_000
_SESSION_RECHECK_SECONDS = 30
_ACTIVITY_EVENTS = ("<KeyPress>", "<ButtonPress>", "<MouseWheel>", "<Motion>")
_SERVER_WORKSPACES: WeakSet = WeakSet()
_ACTIVITY_ROOTS: WeakKeyDictionary = WeakKeyDictionary()


def _note_server_activity(_event: tk.Event) -> None:
    now = monotonic()
    for dialog in tuple(_SERVER_WORKSPACES):
        if dialog.session is not None:
            dialog._last_activity = now
            dialog._idle_warning_shown = False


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
        self.schedule_window: tk.Toplevel | None = None
        self.session_check: Future[dict] | None = None
        self._session_check_after: str | None = None
        self._next_session_check = 0.0
        self._last_activity = monotonic()
        self._idle_timeout_seconds = get_timeout_minutes() * 60
        self._idle_warning_shown = False
        self.window = tk.Toplevel(parent)
        self.window.title("Server Workspaces - Setup Pilot")
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        _SERVER_WORKSPACES.add(self)
        root = self.window._root()
        if root not in _ACTIVITY_ROOTS:
            _ACTIVITY_ROOTS[root] = [
                root.bind_all(sequence, _note_server_activity, add="+") for sequence in _ACTIVITY_EVENTS
            ]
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

    def _schedule_session_check(self) -> None:
        if self.session is not None and self._session_check_after is None:
            self._session_check_after = self.window.after(_SESSION_CHECK_MS, self._monitor_session)

    def _monitor_session(self) -> None:
        self._session_check_after = None
        session = self.session
        if session is None:
            return
        idle_seconds = monotonic() - self._last_activity
        if idle_seconds >= self._idle_timeout_seconds:
            self._lock_session("Server session locked after inactivity. Sign in to continue.")
            return
        if idle_seconds >= self._idle_timeout_seconds - 120 and not self._idle_warning_shown:
            self._idle_warning_shown = True
            stay_signed_in = messagebox.askyesno(
                "Server Session Lock", "Your server session will lock in two minutes. Stay signed in?",
                parent=self.window,
            )
            if not stay_signed_in:
                self._lock_session("Server session locked after inactivity. Sign in to continue.")
                return
            self._last_activity = monotonic()
            self._idle_warning_shown = False
        if self.session_check is not None:
            if not self.session_check.done():
                self._schedule_session_check()
                return
            finished, self.session_check = self.session_check, None
            try:
                identity = finished.result()
                self._apply_session_identity(identity)
            except _ERRORS as error:
                self._lock_session(f"Server session ended or could not be verified. {_message(error)}")
                return
        elif monotonic() >= self._next_session_check:
            self.session_check = _submit(session.client.current_user)
            self._next_session_check = monotonic() + _SESSION_RECHECK_SECONDS
        self._schedule_session_check()

    def _apply_session_identity(self, identity: dict) -> None:
        session = self.session
        role = identity.get("role")
        if (session is None or identity.get("id") != session.account_id
                or not isinstance(identity.get("username"), str)
                or not isinstance(identity.get("is_admin"), bool)
                or (role is not None and role not in BUILT_IN_ROLE_IDS)):
            raise ApiError("The server returned an invalid session identity.")
        if (identity["username"], identity["is_admin"], role) == (
            session.username, session.is_admin, session.role,
        ):
            return
        self._close_schedule()
        self.session = replace(session, username=identity["username"], is_admin=identity["is_admin"], role=role)
        self._show_setup(self.session)

    def _cancel_session_check(self) -> None:
        if self._session_check_after is not None:
            self.window.after_cancel(self._session_check_after)
            self._session_check_after = None
        if self.session_check is not None:
            self.session_check.cancel()
            self.session_check = None

    def _close_schedule(self) -> None:
        window, self.schedule_window = self.schedule_window, None
        if window is not None and window.winfo_exists():
            window.destroy()

    def lock_and_switch(self) -> None:
        self._lock_session("Signed out. Sign in to continue or switch users.")

    def _lock_session(self, message: str) -> None:
        self._cancel_session_check()
        self._close_schedule()
        session, self.session = self.session, None
        logout_error = None
        if session is not None:
            try:
                session.client.logout()
            except _ERRORS as error:
                logout_error = error
        self.password.set("")
        self.username.set("")
        if session is not None:
            self.url.set(session.client.base_url)
        try:
            urls = list(self.profiles.load())
        except _ERRORS as error:
            urls = [self.url.get()] if self.url.get() else []
            logout_error = logout_error or error
        self._show_sign_in(urls)
        self.status.set(message if logout_error is None else f"{message} Sign-out status: {_message(logout_error)}")
        self.window.grab_set()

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
        self._last_activity = monotonic()
        self._idle_warning_shown = False
        self._show_setup(self.session)
        self._schedule_session_check()

    def _show_setup(self, session: ServerSession) -> None:
        self._clear()
        ttk.Label(
            self.frame, text=f"Signed in as {session.username} at {session.client.base_url}", wraplength=520,
        ).pack(anchor=tk.W)
        ttk.Label(
            self.frame, text=f"Workspace: {session.workspace_id} ({session.backend})", style="Hint.TLabel",
        ).pack(anchor=tk.W)
        access = session.access
        can_view_schedule = access is not None and access.module_allowed("master_schedule")
        ttk.Label(
            self.frame, text=(
                f"Your {session.role.replace('_', ' ').title()} role can open the server-authorized "
                "Schedule, Calendar, and Board."
                if can_view_schedule else "This account does not have access to server business screens."
            ),
            wraplength=520, justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(6, 12))

        if can_view_schedule:
            ttk.Button(
                self.frame, text="Master Schedule...", command=lambda: self._run_setup(
                    lambda: self.show_schedule(session),
                ),
            ).pack(anchor=tk.W, pady=(0, 10))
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
        buttons = ttk.Frame(self.frame)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Lock / Switch User", command=self.lock_and_switch).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Sign Out and Return", command=self.close).pack(side=tk.RIGHT)
        self._schedule_session_check()

    def _run_setup(self, action: Callable[[], object]) -> None:
        if self.backup is not None:
            return
        try:
            action()
        except _ERRORS as error:
            self._error(error)
        finally:
            self.window.grab_set()

    def show_schedule(self, session: ServerSession) -> None:
        from erp_api.client import RemoteBoardStore, RemoteMachineCapacityStore, RemoteScheduleStore
        from master_schedule.gui import MasterScheduleFrame

        access = session.access
        if access is None or not access.module_allowed("master_schedule"):
            raise ValueError("This account does not have server schedule access.")
        window = tk.Toplevel(self.window)
        window.title("Master Schedule")
        window.geometry("1400x760")
        window.transient(self.window)
        self.schedule_window = window
        try:
            controls = ttk.Frame(window, padding=(12, 8, 12, 0))
            controls.pack(fill=tk.X)
            ttk.Button(controls, text="Lock / Switch User", command=self.lock_and_switch).pack(side=tk.RIGHT)
            frame = MasterScheduleFrame(
                window,
                limited=access.schedule_limited,
                schedule_rows_loader=session.client.master_schedule_rows,
                schedule_comment_saver=session.client.set_master_schedule_comment,
                schedule_store=RemoteScheduleStore(session.client),
                board_store=RemoteBoardStore(session.client),
                capacity_store=RemoteMachineCapacityStore(session.client),
                server_workspace=True,
            )
            frame.pack(fill=tk.BOTH, expand=True)
            window.protocol("WM_DELETE_WINDOW", window.destroy)
            center_window(window, self.window)
            window.grab_set()
            self.window.wait_window(window)
        finally:
            if self.schedule_window is window:
                self.schedule_window = None
            if window.winfo_exists():
                window.destroy()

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
        self._cancel_session_check()
        self._close_schedule()
        _SERVER_WORKSPACES.discard(self)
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
                              ("Enable / Disable...", self.toggle), ("Sessions...", self.open_sessions),
                              ("Audit History...", self.open_audit),
                              ("Close", self.window.destroy)):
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

    def open_sessions(self) -> None:
        try:
            ServerSessionsDialog(self.window, self.session).show()
        except _ERRORS as error:
            messagebox.showerror("Active Sessions", _message(error), parent=self.window)

    def open_audit(self) -> None:
        try:
            entries = self.session.client.auth_audit_history()
        except _ERRORS as error:
            messagebox.showerror("Account Audit History", _message(error), parent=self.window)
            return
        window = tk.Toplevel(self.window)
        window.title("Account Audit History")
        window.transient(self.window)
        frame = ttk.Frame(window, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        listing = tk.Listbox(frame, width=110, height=16)
        listing.pack(fill=tk.BOTH, expand=True)
        for entry in entries:
            listing.insert(
                tk.END, f"{entry.occurred_at} | {entry.actor_name} | {entry.action} | {entry.target_id}",
            )
        ttk.Button(frame, text="Close", command=window.destroy).pack(pady=(8, 0))
        center_window(window, self.window)
        window.grab_set()
        window.wait_window()


class ServerSessionsDialog:
    def __init__(self, parent: tk.Misc, session: ServerSession) -> None:
        self.session = session
        self.sessions = session.client.user_sessions()
        self.window = tk.Toplevel(parent)
        self.window.title("Active Server Sessions")
        self.window.transient(parent)
        frame = ttk.Frame(self.window, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        self.listbox = tk.Listbox(frame, width=92, height=10, exportselection=False)
        self.listbox.pack(fill=tk.BOTH, expand=True)
        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(8, 0))
        for text, command in (("Refresh", self.refresh), ("Revoke Selected...", self.revoke),
                              ("Close", self.window.destroy)):
            ttk.Button(buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        self._render()
        center_window(self.window, parent)

    def show(self) -> None:
        self.window.grab_set()
        self.window.wait_window()

    def _render(self) -> None:
        self.listbox.delete(0, tk.END)
        for item in self.sessions:
            current = " | Current session" if item.is_current else ""
            self.listbox.insert(
                tk.END,
                f"{item.username} | Started {item.created_at} | Expires {item.expires_at}{current}",
            )

    def refresh(self) -> None:
        try:
            self.sessions = self.session.client.user_sessions()
        except _ERRORS as error:
            messagebox.showerror("Active Sessions", _message(error), parent=self.window)
            return
        self._render()

    def revoke(self) -> None:
        selected = self.listbox.curselection()
        if not selected:
            messagebox.showinfo("Active Sessions", "Select an active session.", parent=self.window)
            return
        target = self.sessions[selected[0]]
        if target.is_current:
            messagebox.showinfo(
                "Active Sessions", "Use Lock / Switch User to sign out of your current session.",
                parent=self.window,
            )
            return
        if not messagebox.askyesno(
            "Revoke Session", f"Sign out {target.username}'s session now?", parent=self.window,
        ):
            return
        try:
            self.session.client.revoke_user_session(target.session_id)
        except _ERRORS as error:
            messagebox.showerror("Active Sessions", _message(error), parent=self.window)
            return
        self.refresh()


def show_server_workspaces(parent: tk.Misc) -> None:
    try:
        dialog = ServerWorkspaceDialog(parent, ServerProfiles())
    except _ERRORS as error:
        messagebox.showerror("Server Workspaces", _message(error), parent=parent)
        return
    dialog.window.grab_set()
    dialog.window.wait_window()
