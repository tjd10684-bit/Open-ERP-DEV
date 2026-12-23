"""Run a request's check inside every write transaction, just before it commits.

The server API sets a hook for each signed-in request so that whatever a screen's route saves is
audited in the same transaction. A hook that raises stops the commit, so the save is rolled back.
The hook lives in a context variable: it follows the request into worker threads that copy the
context (FastAPI's sync endpoints do), and desktop use never sets one.
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

CommitHook = Callable[[Any], None]

_hook: ContextVar[CommitHook | None] = ContextVar("open_erp_commit_hook", default=None)


def set_commit_hook(hook: CommitHook | None) -> None:
    """Use ``hook`` for every commit with changes in the current context (None stops it)."""
    _hook.set(hook)


def before_commit(connection: Any) -> None:
    """Called by the connection classes when a transaction with changes is about to commit."""
    hook = _hook.get()
    if hook is not None:
        hook(connection)
