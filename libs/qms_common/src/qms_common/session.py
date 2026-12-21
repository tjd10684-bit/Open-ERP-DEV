"""Session timeout support shared by every Open ERP module.

Open ERP keeps one SQLite file for the whole shop, so an idle window is timed out: the shell
asks each screen to save its unsaved work without anyone at the keyboard, and keeps whatever
cannot be saved (a blank required field, a bad number) as a *draft* file beside the database
that can be reopened later.

A screen takes part by implementing :class:`SessionParticipant` on any widget inside its module.
The shell finds participants by walking the module's widget tree, so nothing needs registering.

The toolkit-neutral parts (timeout settings, drafts and the participant protocol) live in
:mod:`qms_common.session_core` and are re-exported here for the Tk screens.
"""

from __future__ import annotations

import json
import tkinter as tk
from contextlib import contextmanager
from tkinter import filedialog, messagebox, simpledialog
from typing import Any, Iterator

# Re-exported so Tk screens keep importing them from here.
from .session_core import (
    DEFAULT_TIMEOUT_MINUTES,
    DRAFT_SUFFIX,
    MAX_TIMEOUT_MINUTES,
    MIN_TIMEOUT_MINUTES,
    SESSION_TIMEOUT_KEY,
    DraftRecord,
    DraftStore,
    PromptLog,
    SessionParticipant,
    SessionSaveResult,
    clamp_timeout,
    get_timeout_minutes,
    is_participant,
    jsonable,
    set_timeout_minutes,
)


def find_participants(widget: tk.Misc) -> list[SessionParticipant]:
    """Every participant at or below ``widget`` (including in open Toplevels it owns)."""
    found: list[SessionParticipant] = []
    pending = [widget]
    while pending:
        current = pending.pop(0)
        if is_participant(current):
            found.append(current)  # type: ignore[arg-type]
        try:
            pending.extend(current.winfo_children())
        except tk.TclError:
            continue
    return found


@contextmanager
def auto_answer_prompts() -> Iterator[PromptLog]:
    """Run a screen's Save with no one at the keyboard.

    Information, warnings and errors are recorded. Questions get the cautious answer (No,
    Cancel, nothing typed, no file chosen) so an unattended save never overwrites, renames or
    discards anything it would have asked about. Custom dialogs are closed as soon as they
    wait for an answer, which every Open ERP dialog treats as Cancel.
    """
    log = PromptLog()
    originals: list[tuple[object, str, object]] = []

    def replace(target: object, name: str, answer: object, kind: str) -> None:
        originals.append((target, name, getattr(target, name)))

        def respond(title=None, message=None, *_args, **kwargs):
            log.add(kind, kwargs.get("title", title), kwargs.get("message", kwargs.get("prompt", message)))
            return answer

        setattr(target, name, respond)

    for name in ("showinfo",):
        replace(messagebox, name, "ok", "Note")
    for name in ("showwarning",):
        replace(messagebox, name, "ok", "Warning")
    for name in ("showerror",):
        replace(messagebox, name, "ok", "Error")
    for name, answer in (
        ("askyesno", False), ("askokcancel", False), ("askretrycancel", False),
        ("askyesnocancel", None), ("askquestion", "no"),
    ):
        replace(messagebox, name, answer, "Question (answered No)")
    for name in ("askstring", "askinteger", "askfloat"):
        replace(simpledialog, name, None, "Question (cancelled)")
    for name, answer in (
        ("askopenfilename", ""), ("asksaveasfilename", ""), ("askdirectory", ""),
        ("askopenfilenames", ()),
    ):
        replace(filedialog, name, answer, "File choice (cancelled)")

    original_wait = tk.Misc.wait_window

    def close_instead_of_waiting(self, window=None):
        target = window if window is not None else self
        try:
            title = target.winfo_toplevel().title()
        except tk.TclError:
            title = ""
        log.add("Dialog (cancelled)", title, None)
        try:
            target.destroy()
        except tk.TclError:
            pass

    tk.Misc.wait_window = close_instead_of_waiting  # type: ignore[method-assign]
    try:
        yield log
    finally:
        tk.Misc.wait_window = original_wait  # type: ignore[method-assign]
        for target, name, original in reversed(originals):
            setattr(target, name, original)


def autosave(participant: SessionParticipant) -> SessionSaveResult | None:
    """Save one screen unattended; ``None`` if it had nothing unsaved."""
    if not participant.has_unsaved_changes():
        return None
    title = _safe_title(participant)
    with auto_answer_prompts() as log:
        try:
            participant.session_save()
        except Exception as error:  # noqa: BLE001 - any failure leaves the work as a draft.
            log.add("Error", type(error).__name__, error)
    try:
        still_unsaved = participant.has_unsaved_changes()
    except Exception as error:  # noqa: BLE001
        log.add("Error", "Could not confirm the save", error)
        still_unsaved = True
    if not still_unsaved:
        return SessionSaveResult(participant.session_key, _safe_title(participant) or title, "saved")
    reason = log.reason() or "The screen could not be saved without someone checking it."
    try:
        draft = participant.session_draft()
        json.dumps(draft)
    except Exception as error:  # noqa: BLE001
        reason += f"\nThe draft could not be kept either: {error}"
        draft = None
    return SessionSaveResult(participant.session_key, title, "draft", reason, draft)


def _safe_title(participant: SessionParticipant) -> str:
    try:
        return participant.session_title()
    except Exception:  # noqa: BLE001
        return participant.session_key


def read_variables(variables: dict[str, tk.Variable]) -> dict[str, Any]:
    """The raw text of form fields, kept even when it would not pass validation."""
    values = {}
    for name, variable in variables.items():
        try:
            values[name] = variable.get()
        except (tk.TclError, ValueError):
            values[name] = None
    return values


def write_variables(variables: dict[str, tk.Variable], values: dict[str, Any]) -> None:
    for name, variable in variables.items():
        if name in values and values[name] is not None:
            try:
                variable.set(values[name])
            except (tk.TclError, ValueError):
                pass
