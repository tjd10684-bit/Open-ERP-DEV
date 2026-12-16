"""Session timeout support shared by every Open ERP module.

Open ERP keeps one SQLite file for the whole shop, so an idle window is timed out: the shell
asks each screen to save its unsaved work without anyone at the keyboard, and keeps whatever
cannot be saved (a blank required field, a bad number) as a *draft* file beside the database
that can be reopened later.

A screen takes part by implementing :class:`SessionParticipant` on any widget inside its module.
The shell finds participants by walking the module's widget tree, so nothing needs registering.
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import tkinter as tk
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog
from typing import Any, Iterator, Protocol, runtime_checkable

from . import desktop_api
from .database import begin_write, get_database_path, open_connection

SESSION_TIMEOUT_KEY = "session_timeout_minutes"
DEFAULT_TIMEOUT_MINUTES = 60
MIN_TIMEOUT_MINUTES = 5
MAX_TIMEOUT_MINUTES = 480
DRAFT_SUFFIX = ".draft.json"


@runtime_checkable
class SessionParticipant(Protocol):
    """A screen whose unsaved work the session timeout can save or keep as a draft.

    ``session_save`` runs the screen's normal Save. While it runs, message boxes are recorded
    instead of shown, every question is answered No/Cancel, file pickers are cancelled and
    custom dialogs close at once (see :func:`auto_answer_prompts`). The shell then calls
    ``has_unsaved_changes`` again: if the screen is still unsaved, ``session_draft`` is kept.
    ``session_restore`` puts a draft back on screen, left unsaved, for the user to finish.
    A reusable dialog may set ``session_module_id`` to route its draft to its own sidebar
    module rather than the module that opened it.
    """

    session_key: str

    def has_unsaved_changes(self) -> bool: ...

    def session_title(self) -> str: ...

    def session_save(self) -> None: ...

    def session_draft(self) -> dict[str, Any]: ...

    def session_restore(self, draft: dict[str, Any]) -> None: ...


def is_participant(widget: object) -> bool:
    return all(
        callable(getattr(widget, name, None))
        for name in ("has_unsaved_changes", "session_title", "session_save", "session_draft", "session_restore")
    ) and isinstance(getattr(widget, "session_key", None), str)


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


@dataclass
class PromptLog:
    """What the screen tried to say or ask while it was being saved unattended."""

    messages: list[str] = field(default_factory=list)

    def add(self, kind: str, title: object, message: object) -> None:
        text = " - ".join(str(part).strip() for part in (title, message) if part)
        self.messages.append(f"{kind}: {text}" if text else kind)

    def reason(self) -> str:
        return "\n".join(self.messages)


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


@dataclass
class SessionSaveResult:
    session_key: str
    title: str
    status: str  # "saved" or "draft"
    reason: str = ""
    draft: dict[str, Any] | None = None
    draft_path: Path | None = None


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


@dataclass
class DraftRecord:
    path: Path
    session_key: str
    module_id: str
    title: str
    reason: str
    created_at: str
    computer: str
    user: str
    draft: dict[str, Any]

    @property
    def label(self) -> str:
        return f"{self.title} ({self.created_at} on {self.computer})"


class DraftStore:
    """Draft files kept beside the database (``<name>_drafts``) so either PC can reopen them."""

    def __init__(self, database_path: Path | str | None = None) -> None:
        database = Path(database_path) if database_path else get_database_path()
        self.folder = database.parent / f"{database.stem}_drafts"

    def save(self, module_id: str, result: SessionSaveResult, app_version: str = "") -> Path:
        if result.draft is None:
            raise ValueError("Only results with a draft can be kept.")
        self.folder.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        path = self.folder / f"{now:%Y%m%d-%H%M%S}-{module_id}-{uuid.uuid4().hex[:8]}{DRAFT_SUFFIX}"
        payload = {
            "format": 1,
            "module_id": module_id,
            "session_key": result.session_key,
            "title": result.title,
            "reason": result.reason,
            "created_at": now.isoformat(timespec="seconds"),
            "computer": platform.node(),
            "user": _user_name(),
            "app_version": app_version,
            "draft": result.draft,
        }
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        result.draft_path = path
        return path

    def list(self) -> list[DraftRecord]:
        if not self.folder.is_dir():
            return []
        records = []
        for path in sorted(self.folder.glob(f"*{DRAFT_SUFFIX}")):
            try:
                records.append(self.load(path))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return records

    @staticmethod
    def load(path: Path) -> DraftRecord:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        created = str(data.get("created_at", ""))
        return DraftRecord(
            path=Path(path),
            session_key=str(data["session_key"]),
            module_id=str(data["module_id"]),
            title=str(data.get("title") or data["session_key"]),
            reason=str(data.get("reason", "")),
            created_at=created.replace("T", " "),
            computer=str(data.get("computer", "")),
            user=str(data.get("user", "")),
            draft=dict(data["draft"]),
        )

    @staticmethod
    def delete(record: DraftRecord) -> None:
        record.path.unlink(missing_ok=True)


def _user_name() -> str:
    try:
        return getpass.getuser()
    except (OSError, KeyError, ImportError):
        return ""


def get_timeout_minutes(database_path: Path | str | None = None, *, strict: bool = False) -> int:
    """The shop-wide idle timeout stored in the database (``suite_metadata``)."""
    client = desktop_api.current()
    if client is not None and database_path is None:
        return client.timeout_minutes()
    try:
        with open_connection(database_path) as connection:
            row = connection.execute(
                "SELECT value FROM suite_metadata WHERE key = ?", (SESSION_TIMEOUT_KEY,)
            ).fetchone()
    except (RuntimeError, OSError):
        if strict:
            raise
        return DEFAULT_TIMEOUT_MINUTES
    try:
        return clamp_timeout(int(row[0])) if row else DEFAULT_TIMEOUT_MINUTES
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_MINUTES


def set_timeout_minutes(minutes: int, database_path: Path | str | None = None) -> int:
    if not MIN_TIMEOUT_MINUTES <= int(minutes) <= MAX_TIMEOUT_MINUTES:
        raise ValueError(
            f"The session timeout must be between {MIN_TIMEOUT_MINUTES} and {MAX_TIMEOUT_MINUTES} minutes."
        )
    client = desktop_api.current()
    if client is not None and database_path is None:
        client.save_timeout_minutes(int(minutes))
        return int(minutes)
    with open_connection(database_path) as connection:
        begin_write(connection)
        connection.execute(
            "INSERT INTO suite_metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (SESSION_TIMEOUT_KEY, str(int(minutes))),
        )
    return int(minutes)


def clamp_timeout(minutes: int) -> int:
    return max(MIN_TIMEOUT_MINUTES, min(MAX_TIMEOUT_MINUTES, int(minutes)))


def jsonable(value: Any) -> Any:
    """Dataclasses, Decimals, dates and paths as plain JSON values for a draft."""
    import dataclasses
    from datetime import date
    from decimal import Decimal

    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {item.name: jsonable(getattr(value, item.name)) for item in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(item) for item in value]
    if isinstance(value, (Decimal, Path)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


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
