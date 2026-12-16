"""Idle session timeout for the Open ERP window.

The shop shares one SQLite file, so a window left open and idle is closed for the user: two
minutes before the limit a topmost warning offers "I'm still here"; at the limit every screen's
unsaved work is saved (or kept as a draft file when it can't be saved unattended), a recovery
snapshot is taken, and a lock message closes Open ERP when acknowledged.
"""

from __future__ import annotations

import time
import tkinter as tk
from dataclasses import dataclass, field
from tkinter import messagebox, simpledialog, ttk
from typing import Callable, Iterable

from qms_common.backup_policy import backups_enabled
from qms_common import sync_guard
from qms_common.database import create_recovery_snapshot
from qms_common.gui_helpers import center_window
from qms_common.session import (
    MAX_TIMEOUT_MINUTES, MIN_TIMEOUT_MINUTES, DraftRecord, DraftStore, SessionSaveResult, autosave,
    clamp_timeout, find_participants, get_timeout_minutes, set_timeout_minutes,
)

from . import __version__
from .diagnostics import logger

WARNING_SECONDS = 120
CHECK_MS = 15_000
ACTIVITY_EVENTS = ("<KeyPress>", "<ButtonPress>", "<MouseWheel>", "<Motion>")


@dataclass
class TimeoutReport:
    saved: list[SessionSaveResult] = field(default_factory=list)
    drafts: list[SessionSaveResult] = field(default_factory=list)
    lost: list[tuple[SessionSaveResult, str]] = field(default_factory=list)
    snapshot_error: str = ""

    def message(self, minutes: int) -> str:
        lines = [f"Your Open ERP session has timed out after {minutes} minutes without activity."]
        if self.saved:
            lines += ["", "Saved:"] + [f"  - {result.title}" for result in self.saved]
        if self.drafts:
            lines += ["", "Kept as drafts (reopen them from Database > Unsaved Drafts...):"]
            lines += [f"  - {result.title}" for result in self.drafts]
        if self.lost:
            lines += ["", "Could not be saved:"] + [f"  - {result.title}: {error}" for result, error in self.lost]
        if not (self.saved or self.drafts or self.lost):
            lines += ["", "There were no unsaved changes."]
        if self.snapshot_error:
            lines += ["", f"The recovery snapshot failed: {self.snapshot_error}"]
        lines += [
            "", "Open ERP will close when you click OK.",
            "It is recommended that you restart Open ERP before starting any new work.",
        ]
        return "\n".join(lines)


class SessionTimeout:
    """Watches keyboard and mouse activity on ``root`` and times the session out when idle.

    ``modules`` yields ``(module_id, container)`` for every built module; ``on_timeout_closed``
    runs after the lock message is acknowledged (normally ``root.destroy``).
    """

    def __init__(
        self,
        root: tk.Tk,
        modules: Callable[[], Iterable[tuple[str, tk.Misc]]],
        *,
        minutes: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        before_close: Callable[[], None] | None = None,
        automatic_backup: Callable[[], None] | None = None,
        on_timeout_closed: Callable[[], None] | None = None,
        check_ms: int = CHECK_MS,
    ) -> None:
        self.root = root
        self.modules = modules
        self.clock = clock
        self.before_close = before_close
        self.automatic_backup = automatic_backup
        self.on_timeout_closed = on_timeout_closed or root.destroy
        self.check_ms = check_ms
        self.minutes = clamp_timeout(minutes if minutes is not None else get_timeout_minutes())
        self.last_activity = clock()
        self.timed_out = False
        self.warning: tk.Toplevel | None = None
        self.lock: tk.Toplevel | None = None
        self.report: TimeoutReport | None = None
        self._pointer = self._pointer_position()
        self._check_id: str | None = None
        self._countdown_id: str | None = None
        self._released_grab: tk.Misc | None = None
        for sequence in ACTIVITY_EVENTS:
            root.bind_all(sequence, self._on_activity, add="+")
        self._schedule()

    @property
    def timeout_seconds(self) -> float:
        return self.minutes * 60

    def set_minutes(self, minutes: int) -> None:
        self.minutes = clamp_timeout(minutes)
        self.touch()

    def idle_seconds(self) -> float:
        return self.clock() - self.last_activity

    def touch(self) -> None:
        if self.timed_out:
            return
        self.last_activity = self.clock()
        self._close_warning()

    def stop(self) -> None:
        for after_id in (self._check_id, self._countdown_id):
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except tk.TclError:
                    pass
        self._check_id = self._countdown_id = None

    def _on_activity(self, event: tk.Event) -> None:
        if event.type == tk.EventType.Motion:
            position = (event.x_root, event.y_root)
            if position == self._pointer:
                return
            self._pointer = position
        self.touch()

    def _pointer_position(self) -> tuple[int, int] | None:
        try:
            return self.root.winfo_pointerxy()
        except tk.TclError:
            return None

    def _schedule(self) -> None:
        self._check_id = self.root.after(self.check_ms, self._tick)

    def _tick(self) -> None:
        self._check_id = None
        if self.timed_out:
            return
        position = self._pointer_position()
        if position is not None and position != self._pointer:
            self._pointer = position
            self.touch()
        self.check()
        if not self.timed_out:
            self._schedule()

    def check(self) -> None:
        """Warn or time out depending on how long the window has been idle."""
        if self.timed_out:
            return
        idle = self.idle_seconds()
        if idle >= self.timeout_seconds:
            self.time_out()
        elif idle >= self.timeout_seconds - WARNING_SECONDS and self.warning is None:
            self._show_warning()

    # Warning ---------------------------------------------------------------------------------

    def _show_warning(self) -> None:
        self._release_grab()
        window = tk.Toplevel(self.root)
        window.title("Open ERP Session Timeout")
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", self.touch)
        body = ttk.Frame(window, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Are you still there?", font=("", 12, "bold")).pack(anchor="w")
        self.countdown_var = tk.StringVar(master=window)
        ttk.Label(body, textvariable=self.countdown_var, wraplength=380, justify="left").pack(anchor="w", pady=(8, 14))
        ttk.Button(body, text="I'm still here", command=self.touch).pack(anchor="e")
        self.warning = window
        self._update_countdown()
        center_window(window, self.root)
        _bring_to_front(window)

    def _update_countdown(self) -> None:
        self._countdown_id = None
        if self.warning is None:
            return
        remaining = max(0, int(self.timeout_seconds - self.idle_seconds()))
        self.countdown_var.set(
            f"Your session will time out in {remaining // 60}:{remaining % 60:02d} because Open ERP has been idle. "
            "Unsaved work will be saved, and Open ERP will close."
        )
        if remaining <= 0:
            self.check()
            return
        self._countdown_id = self.root.after(1000, self._update_countdown)

    def _close_warning(self) -> None:
        if self._countdown_id is not None:
            try:
                self.root.after_cancel(self._countdown_id)
            except tk.TclError:
                pass
            self._countdown_id = None
        if self.warning is not None:
            try:
                self.warning.destroy()
            except tk.TclError:
                pass
            self.warning = None
            self._restore_grab()

    def _release_grab(self) -> None:
        try:
            grabbed = self.root.grab_current()
        except (tk.TclError, KeyError):
            grabbed = None
        if grabbed is not None:
            grabbed.grab_release()
            self._released_grab = grabbed

    def _restore_grab(self) -> None:
        grabbed, self._released_grab = self._released_grab, None
        if grabbed is not None:
            try:
                if grabbed.winfo_exists():
                    grabbed.grab_set()
            except tk.TclError:
                pass

    # Timeout ---------------------------------------------------------------------------------

    def time_out(self) -> TimeoutReport:
        self.timed_out = True
        self.stop()
        self._close_warning()
        self._release_grab()
        self._released_grab = None
        logger.info("Session timed out after %s idle minutes", self.minutes)
        report = save_open_work(self.modules())
        try:
            if self.automatic_backup is not None:
                self.automatic_backup()
            else:
                sync_guard.stamp_if_changed()
                if backups_enabled():
                    create_recovery_snapshot()
        except (RuntimeError, OSError) as error:
            logger.warning("Session timeout recovery snapshot failed: %s", error)
            report.snapshot_error = str(error)
        if self.before_close is not None:
            self.before_close()
        self.report = report
        self._show_lock(report)
        return report

    def _show_lock(self, report: TimeoutReport) -> None:
        window = tk.Toplevel(self.root)
        window.title("Open ERP Session Timed Out")
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", self._finish)
        body = ttk.Frame(window, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Session timed out", font=("", 12, "bold")).pack(anchor="w")
        ttk.Label(body, text=report.message(self.minutes), wraplength=460, justify="left").pack(anchor="w", pady=(8, 14))
        ttk.Button(body, text="OK", command=self._finish).pack(anchor="e")
        self.lock = window
        center_window(window, self.root)
        _bring_to_front(window)
        try:
            window.grab_set()
        except tk.TclError:
            pass

    def _finish(self) -> None:
        if self.lock is not None:
            try:
                self.lock.destroy()
            except tk.TclError:
                pass
            self.lock = None
        self.on_timeout_closed()


def save_open_work(modules: Iterable[tuple[str, tk.Misc]]) -> TimeoutReport:
    """Save every screen with unsaved work; keep what can't be saved as draft files."""
    report = TimeoutReport()
    store: DraftStore | None = None
    for module_id, container in modules:
        for participant in find_participants(container):
            try:
                result = autosave(participant)
            except Exception as error:  # noqa: BLE001 - one bad screen must not stop the rest.
                logger.exception("Session timeout could not check %s", getattr(participant, "session_key", "?"))
                result = SessionSaveResult(getattr(participant, "session_key", module_id), module_id, "draft")
                report.lost.append((result, str(error)))
                continue
            if result is None:
                continue
            if result.status == "saved":
                logger.info("Session timeout saved %s", result.title)
                report.saved.append(result)
                continue
            if result.draft is None:
                report.lost.append((result, result.reason))
                continue
            try:
                store = store or DraftStore()
                draft_module = getattr(participant, "session_module_id", module_id)
                path = store.save(draft_module, result, __version__)
            except (RuntimeError, OSError, ValueError) as error:
                logger.exception("Session timeout could not keep a draft of %s", result.title)
                report.lost.append((result, str(error)))
                continue
            logger.info("Session timeout kept a draft of %s at %s (%s)", result.title, path, result.reason)
            report.drafts.append(result)
    return report


def _bring_to_front(window: tk.Toplevel) -> None:
    try:
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()
    except tk.TclError:
        pass


def ask_timeout_minutes(parent: tk.Misc, current: int) -> int | None:
    return simpledialog.askinteger(
        "Session Timeout",
        "Close Open ERP after this many minutes without keyboard or mouse use\n"
        f"({MIN_TIMEOUT_MINUTES}-{MAX_TIMEOUT_MINUTES}). This applies to every computer using this database.",
        parent=parent, initialvalue=current, minvalue=MIN_TIMEOUT_MINUTES, maxvalue=MAX_TIMEOUT_MINUTES,
    )


def change_timeout(parent: tk.Misc, timer: SessionTimeout | None) -> int | None:
    current = timer.minutes if timer is not None else get_timeout_minutes()
    minutes = ask_timeout_minutes(parent, current)
    if minutes is None:
        return None
    try:
        set_timeout_minutes(minutes)
    except (RuntimeError, ValueError) as error:
        messagebox.showerror("Session Timeout", str(error), parent=parent)
        return None
    if timer is not None:
        timer.set_minutes(minutes)
    return minutes


class DraftsDialog:
    """Lists draft files kept by a session timeout and reopens them in their module."""

    def __init__(
        self,
        parent: tk.Misc,
        restore: Callable[[DraftRecord], bool],
        module_label: Callable[[str], str],
        store: DraftStore | None = None,
    ) -> None:
        self.restore = restore
        self.module_label = module_label
        self.store = store or DraftStore()
        self.records: list[DraftRecord] = []
        window = self.window = tk.Toplevel(parent)
        window.title("Unsaved Drafts")
        window.transient(parent)
        body = ttk.Frame(window, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body, wraplength=640, justify="left",
            text="These screens had unsaved work that could not be saved when a session timed out. "
                 "Open one to finish it in its module, then Save.",
        ).pack(anchor="w", pady=(0, 8))
        columns = ("module", "title", "saved", "computer")
        self.tree = ttk.Treeview(body, columns=columns, show="headings", selectmode="browse", height=8)
        for column, label, width in zip(columns, ("Module", "Screen", "Timed Out", "Computer"), (150, 260, 150, 120)):
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, minwidth=60)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._show_reason)
        self.tree.bind("<Double-1>", lambda _event: self.open_selected())
        self.reason = tk.StringVar(master=window)
        ttk.Label(body, textvariable=self.reason, wraplength=640, justify="left", style="Hint.TLabel").pack(
            anchor="w", fill="x", pady=8
        )
        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Close", command=window.destroy).pack(side="right")
        ttk.Button(buttons, text="Delete Draft", command=self.delete_selected).pack(side="right", padx=6)
        ttk.Button(buttons, text="Open", command=self.open_selected).pack(side="right")
        self.refresh()
        center_window(window, parent)

    def refresh(self) -> None:
        self.records = self.store.list()
        self.tree.delete(*self.tree.get_children())
        for index, record in enumerate(self.records):
            self.tree.insert("", "end", iid=str(index), values=(
                self.module_label(record.module_id), record.title, record.created_at,
                record.computer + (f" ({record.user})" if record.user else ""),
            ))
        if self.records:
            self.tree.selection_set("0")
        self._show_reason()

    def selected(self) -> DraftRecord | None:
        selection = self.tree.selection()
        return self.records[int(selection[0])] if selection else None

    def _show_reason(self, _event: object = None) -> None:
        record = self.selected()
        self.reason.set(f"Why it wasn't saved:\n{record.reason}" if record and record.reason else "")

    def open_selected(self) -> None:
        record = self.selected()
        if record is None:
            return
        if self.restore(record):
            self.store.delete(record)
            self.window.destroy()

    def delete_selected(self) -> None:
        record = self.selected()
        if record is None:
            return
        if messagebox.askyesno(
            "Delete Draft", f"Delete the draft of {record.title}? Its unsaved work will be lost.", parent=self.window
        ):
            self.store.delete(record)
            self.refresh()
