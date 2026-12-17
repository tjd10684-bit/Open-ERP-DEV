"""Audit successful server API writes without recording submitted payloads."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager

from fastapi import HTTPException, Request

from qms_common.database import Connection, DatabaseError, DatabaseTarget, begin_write, open_connection

from . import accounts

logger = logging.getLogger(__name__)


def business_before_commit(
    request: Request, role: accounts.AccessRole, action: str, targets: list[str],
) -> Callable[[Connection], None]:
    session = request.state.user_session

    def record(connection: Connection) -> None:
        try:
            accounts.audit_business_transaction(connection, session.session_id, role, action, targets)
        except accounts.AdminRequired as error:
            raise HTTPException(403, str(error)) from error
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Could not save server business audit record")
            raise HTTPException(503, "The change was not saved because its audit record failed.") from error

    return record


@contextmanager
def _setup_audit_errors(action: str):
    try:
        yield
    except accounts.AdminRequired as error:
        raise HTTPException(403, str(error)) from error
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Could not save server setup audit record for %s", action)
        raise HTTPException(503, "The setup action was not saved because its audit record failed.") from error


def setup_before_commit(request: Request, action: str, target: str) -> Callable[[Connection], None] | None:
    session = getattr(request.state, "user_session", None)
    if session is None:
        return None

    def record(connection: Connection) -> None:
        with _setup_audit_errors(action):
            accounts.audit_setup_transaction(connection, session.session_id, action, target)

    return record


@contextmanager
def snapshot_publication(request: Request, target: DatabaseTarget, name: str):
    session = getattr(request.state, "user_session", None)
    if session is None:
        yield
        return
    action = "setup.backup_snapshot.create"
    with _setup_audit_errors(action), open_connection(target) as connection:
        begin_write(connection)
        accounts.audit_setup_transaction(connection, session.session_id, action, name)
        yield
