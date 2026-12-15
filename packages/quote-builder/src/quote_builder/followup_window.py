"""The Quote Follow-up window: a quote's status, next reminder date and a plain-text notepad."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from datetime import date, datetime
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from qms_common.database import DatabaseError
from qms_common.date_picker import DatePicker
from qms_common.document_store import DocumentStoreError
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.unsaved_changes import confirm_unsaved_changes

from . import followup_notes
from .followup import CLOSED_STATUSES, OPEN, STATUSES, FollowUp, FollowUpStore, default_follow_up_date
from .persistence import QuoteStore

_TITLE = "Quote Follow-up"
_ERRORS = (DatabaseError, OSError, ValueError)


class _CloseQuoteDialog:
    """Won, Lost or No response; ``result`` is None when cancelled."""

    def __init__(self, parent: tk.Misc, quote_label: str) -> None:
        self.result: str | None = None
        self.dialog = tk.Toplevel(parent)
        self.dialog.title("Close Quote")
        self.dialog.transient(parent)
        self.dialog.resizable(False, False)
        frame = ttk.Frame(self.dialog, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=f"How did {quote_label} end?").pack(anchor=tk.W, pady=(0, 10))
        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X)
        for status in CLOSED_STATUSES:
            ttk.Button(buttons, text=status, command=lambda value=status: self._choose(value)).pack(
                side=tk.LEFT, padx=(0, 8)
            )
        ttk.Button(buttons, text="Cancel", command=self.dialog.destroy).pack(side=tk.RIGHT)
        self.dialog.bind("<Escape>", lambda _event: self.dialog.destroy())
        center_window(self.dialog, parent)
        self.dialog.grab_set()
        self.dialog.wait_window()

    def _choose(self, status: str) -> None:
        self.result = status
        self.dialog.destroy()


class QuoteFollowUpWindow:
    """Edits one quote's follow-up. Open it with :func:`open_follow_up`."""

    _open: dict[str, "QuoteFollowUpWindow"] = {}

    def __init__(
        self, parent: tk.Misc, quote, follow_up: FollowUp, on_change: Callable[[], None] | None,
        *, follow_up_store=FollowUpStore,
    ) -> None:
        self.parent = parent
        self.quote = quote
        self.on_change = on_change
        self.follow_up_store = follow_up_store
        self.window = tk.Toplevel(parent)
        label = quote.quote_number.strip() or "(unnumbered quote)"
        self.window.title(f"{_TITLE} - {label} ({quote.customer.strip() or 'no customer'})")
        self.window.transient(parent.winfo_toplevel())
        self.window.geometry("860x560")
        self.window.minsize(760, 400)

        self.sent_date = follow_up.sent_date
        self.status_var = tk.StringVar(self.window, value=follow_up.status)
        self.reminder_var = tk.StringVar(self.window, value=follow_up.follow_up_date)
        self.sent_var = tk.StringVar(self.window)
        self.saved_var = tk.StringVar(self.window)
        self._notes_path = None
        self._notes_fingerprint = ""
        self._notes_error = ""

        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)

        top = ttk.Frame(frame)
        top.grid(row=0, column=0, sticky=tk.EW)
        ttk.Label(top, text="Status").grid(row=0, column=0, sticky=tk.W, padx=(0, 6))
        self.status_combo = ttk.Combobox(top, textvariable=self.status_var, values=STATUSES, state="readonly", width=14)
        self.status_combo.grid(row=0, column=1, sticky=tk.W)
        ttk.Label(top, text="Next reminder").grid(row=0, column=2, sticky=tk.W, padx=(18, 6))
        self.reminder_entry = ttk.Entry(top, textvariable=self.reminder_var, state="readonly", width=12)
        self.reminder_entry.grid(row=0, column=3, sticky=tk.W)
        self.reminder_button = ttk.Button(top, text="Choose...", command=self._choose_reminder)
        self.reminder_button.grid(row=0, column=4, padx=(6, 0))
        self.close_button = ttk.Button(top, text="Close Quote...", command=self._close_quote)
        self.close_button.grid(row=0, column=5, padx=(18, 0), sticky=tk.E)
        top.columnconfigure(5, weight=1)
        sent_row = ttk.Frame(top)
        sent_row.grid(row=1, column=0, columnspan=6, sticky=tk.W, pady=(8, 0))
        ttk.Label(sent_row, textvariable=self.sent_var).pack(side=tk.LEFT)
        self.sent_button = ttk.Button(sent_row, text="Change...", command=self._choose_sent)
        self.sent_button.pack(side=tk.LEFT, padx=(12, 0))
        self.not_sent_button = ttk.Button(sent_row, text="Not Sent", command=self._mark_not_sent)
        self.not_sent_button.pack(side=tk.LEFT, padx=(6, 0))

        notes = ttk.LabelFrame(frame, text="Notes", padding=6)
        notes.grid(row=1, column=0, sticky=tk.NSEW, pady=(10, 0))
        notes.columnconfigure(0, weight=1)
        notes.rowconfigure(1, weight=1)
        self.notes_hint = ttk.Label(notes, text="", style="Hint.TLabel", wraplength=620, justify=tk.LEFT)
        self.notes_hint.grid(row=0, column=0, sticky=tk.W)
        self.text = ScrolledText(notes, wrap=tk.WORD, undo=True, height=12)
        self.text.grid(row=1, column=0, sticky=tk.NSEW, pady=(4, 0))

        bottom = ttk.Frame(frame)
        bottom.grid(row=2, column=0, sticky=tk.EW, pady=(10, 0))
        ttk.Label(bottom, textvariable=self.saved_var, style="Hint.TLabel").pack(side=tk.LEFT)
        ttk.Button(bottom, text="Close", command=self.close).pack(side=tk.RIGHT)
        SaveButton(bottom, text="Save", command=self.save).pack(side=tk.RIGHT, padx=(0, 8))

        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self.status_var.trace_add("write", lambda *_args: self._status_changed())
        self._load_notes()
        self._refresh_controls()
        self._saved_state = self._state()
        center_window(self.window, parent)

    # -- state --------------------------------------------------------------------------

    def _notes_text(self) -> str:
        return self.text.get("1.0", "end-1c")

    def _state(self) -> tuple[str, str, str, str]:
        return (self.status_var.get(), self.reminder_var.get(), self.sent_date, self._notes_text())

    def dirty(self) -> bool:
        return self._state() != self._saved_state

    def _load_notes(self) -> None:
        try:
            self._notes_path = followup_notes.notes_path(self.quote, self.sent_date)
            text, self._notes_fingerprint = followup_notes.read_notes(self._notes_path)
        except (DocumentStoreError, OSError) as error:
            self._notes_error = str(error)
            self.notes_hint.configure(text=f"Notes are unavailable on this computer: {error}")
            self.text.configure(state=tk.DISABLED)
            return
        self.notes_hint.configure(text=f"Saved as {self._notes_path.name} in the customer's quotes folder.")
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", text)
        self.text.edit_reset()

    def _refresh_controls(self) -> None:
        sent = bool(self.sent_date)
        closed = self.status_var.get() != OPEN
        self.sent_var.set(f"Sent {self.sent_date}" if sent else "Not sent yet - reminders start once a sent date is set.")
        self.sent_button.configure(text="Change..." if sent else "Set Sent Date...")
        self.not_sent_button.configure(state=tk.NORMAL if sent else tk.DISABLED)
        self.status_combo.configure(state="readonly" if sent else tk.DISABLED)
        self.close_button.configure(state=tk.NORMAL if sent and not closed else tk.DISABLED)
        self.reminder_button.configure(state=tk.NORMAL if sent and not closed else tk.DISABLED)

    def _status_changed(self) -> None:
        if self.status_var.get() == OPEN:
            if not self.reminder_var.get():
                self.reminder_var.set(default_follow_up_date(date.today()))
        else:
            self.reminder_var.set("")
        self._refresh_controls()

    # -- actions ------------------------------------------------------------------------

    def _choose_reminder(self) -> None:
        DatePicker(
            self.window, self.reminder_var.get() or date.today().isoformat(),
            self.reminder_var.set, "Next Reminder",
        )

    def _choose_sent(self) -> None:
        def chosen(value: str) -> None:
            first_time = not self.sent_date
            self.sent_date = value
            if first_time:
                self.status_var.set(OPEN)
                self.reminder_var.set(default_follow_up_date(value))
            self._refresh_controls()

        DatePicker(self.window, self.sent_date or date.today().isoformat(), chosen, "Date Sent")

    def _mark_not_sent(self) -> None:
        if not messagebox.askyesno(
            _TITLE, "Mark this quote as not sent?\n\nIts reminder is removed. The notes file is kept.",
            parent=self.window,
        ):
            return
        self.sent_date = ""
        self.status_var.set(OPEN)
        self.reminder_var.set("")
        self._refresh_controls()

    def _close_quote(self) -> None:
        label = self.quote.quote_number.strip() or "this quote"
        status = _CloseQuoteDialog(self.window, label).result
        if status:
            self.status_var.set(status)
            self.save()

    def save(self) -> bool:
        """Save the status and dates, then the notes. Returns False when something is left unsaved."""
        try:
            if self.sent_date:
                self.follow_up_store.save(
                    self.quote.entity_id, sent_date=self.sent_date,
                    follow_up_date=self.reminder_var.get(), status=self.status_var.get(),
                )
                saved = self.follow_up_store.get(self.quote.entity_id)
                if saved is not None:
                    self.reminder_var.set(saved.follow_up_date)
            else:
                self.follow_up_store.clear(self.quote.entity_id)
        except _ERRORS as error:
            messagebox.showerror(_TITLE, str(error), parent=self.window)
            return False
        notes_saved = self._save_notes()
        state = self._state()
        self._saved_state = (*state[:3], state[3] if notes_saved else self._saved_state[3])
        if notes_saved:
            self.saved_var.set(f"Saved {datetime.now():%I:%M %p}".replace(" 0", " "))
        if self.on_change is not None:
            self.on_change()
        return notes_saved

    def _save_notes(self) -> bool:
        text = self._notes_text()
        if self._notes_error or text == self._saved_state[3]:
            return True
        try:
            try:
                path, self._notes_fingerprint = followup_notes.write_notes(
                    self.quote, self.sent_date, text, self._notes_fingerprint,
                )
            except followup_notes.NotesChanged:
                return self._resolve_notes_conflict(text)
        except (DocumentStoreError, OSError) as error:
            messagebox.showerror(_TITLE, f"The notes could not be saved:\n{error}", parent=self.window)
            return False
        self._notes_path = path
        return True

    def _resolve_notes_conflict(self, text: str) -> bool:
        answer = messagebox.askyesnocancel(
            _TITLE,
            "Someone else changed these notes after you opened them.\n\n"
            "Yes: replace their version with mine\n"
            "No: load their version (my notes text is discarded)\n"
            "Cancel: keep editing",
            parent=self.window,
        )
        if answer is None:
            return False
        if answer:
            try:
                _, current = followup_notes.read_notes(self._notes_path)
                self._notes_path, self._notes_fingerprint = followup_notes.write_notes(
                    self.quote, self.sent_date, text, current,
                )
            except (followup_notes.NotesChanged, DocumentStoreError, OSError) as error:
                messagebox.showerror(_TITLE, f"The notes could not be saved:\n{error}", parent=self.window)
                return False
            return True
        theirs, self._notes_fingerprint = followup_notes.read_notes(self._notes_path)
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", theirs)
        self._saved_state = (*self._saved_state[:3], theirs)
        return False

    def close(self) -> None:
        if self.dirty() and not confirm_unsaved_changes(
            self.window, _TITLE, "follow-up", self.save, lambda: not self.dirty()
        ):
            return
        self._open.pop(self.quote.entity_id, None)
        self.window.destroy()


def open_follow_up(
    parent: tk.Misc, quote_id: str, on_change: Callable[[], None] | None = None,
    *, quote_store=QuoteStore, follow_up_store=FollowUpStore,
) -> QuoteFollowUpWindow | None:
    """Open (or raise) the follow-up window for a saved quote; problems are shown in a message box."""
    existing = QuoteFollowUpWindow._open.get(quote_id)
    if existing is not None and existing.window.winfo_exists():
        existing.window.lift()
        existing.window.focus_force()
        return existing
    try:
        quote = quote_store.load(quote_id)
        if quote is None:
            raise ValueError("This quote is no longer in the database.")
        follow_up = follow_up_store.get(quote_id) or FollowUp(quote_id)
    except _ERRORS as error:
        messagebox.showerror(_TITLE, f"Could not open the follow-up:\n{error}", parent=parent)
        return None
    window = QuoteFollowUpWindow(
        parent, quote, follow_up, on_change, follow_up_store=follow_up_store
    )
    QuoteFollowUpWindow._open[quote_id] = window
    return window
