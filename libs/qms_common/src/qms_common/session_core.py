"""Toolkit-neutral session timeout settings, unsaved-work drafts and the participant protocol.

Open ERP times out an idle window: each screen is asked to save its unsaved work, and whatever
cannot be saved is kept as a *draft* file beside the database to reopen later (on this PC for a
server workspace, see :func:`use_draft_folder`). This module holds
the parts every client shares (API, Tk and Qt); :mod:`qms_common.session` adds Tk's unattended
save and re-exports everything here.
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from . import desktop_api
from .database import begin_write, get_config_dir, get_database_path, open_connection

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
    custom dialogs close at once (see :func:`qms_common.session.auto_answer_prompts`). The shell then calls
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


@dataclass
class PromptLog:
    """What the screen tried to say or ask while it was being saved unattended."""

    messages: list[str] = field(default_factory=list)

    def add(self, kind: str, title: object, message: object) -> None:
        text = " - ".join(str(part).strip() for part in (title, message) if part)
        self.messages.append(f"{kind}: {text}" if text else kind)

    def reason(self) -> str:
        return "\n".join(self.messages)


@dataclass
class SessionSaveResult:
    session_key: str
    title: str
    status: str  # "saved" or "draft"
    reason: str = ""
    draft: dict[str, Any] | None = None
    draft_path: Path | None = None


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


_draft_folder: Path | None = None


def use_draft_folder(folder: Path | None) -> None:
    """Keep drafts in ``folder`` instead of beside the database; None goes back to the database."""
    global _draft_folder
    _draft_folder = Path(folder) if folder is not None else None


def server_draft_folder(workspace_id: str, account_id: str) -> Path:
    """This PC's drafts for one server workspace and account (a server has no database file here)."""
    for part in (workspace_id, account_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", part):
            raise ValueError(f"The server sent an identity that cannot name a drafts folder: {part!r}")
    return get_config_dir() / "Server drafts" / workspace_id / account_id


class DraftStore:
    """Draft files kept beside the database (``<name>_drafts``) so either PC can reopen them.

    While a server workspace is open they are kept in its own folder on this PC (``use_draft_folder``).
    """

    def __init__(self, database_path: Path | str | None = None) -> None:
        if database_path is None and _draft_folder is not None:
            self.folder = _draft_folder
            return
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
