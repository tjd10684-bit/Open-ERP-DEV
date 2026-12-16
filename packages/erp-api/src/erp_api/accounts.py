"""Server-side user accounts and revocable API sessions."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from sqlite3 import Row
from time import time
from uuid import uuid4

from qms_common.database import (
    Connection, begin_write, initialize_database, open_connection, record_schema_version, schema_setup, table_exists,
)
from qms_common.database_adapter import HybridRow

PASSWORD_ITERATIONS = 600_000
SESSION_HOURS = 8
LOGIN_WINDOW_SECONDS = 60
LOGIN_ACCOUNT_LIMIT = 5
LOGIN_CLIENT_LIMIT = 30
_HASH_NAME = "pbkdf2_sha256"
_DUMMY_SALT = bytes.fromhex("31d6cfe0d16ae931b73c59d7e0c089c0")
_DUMMY_DIGEST = hashlib.pbkdf2_hmac("sha256", b"not-a-real-password", _DUMMY_SALT, PASSWORD_ITERATIONS)
_DUMMY_PASSWORD_HASH = f"{_HASH_NAME}${PASSWORD_ITERATIONS}${_DUMMY_SALT.hex()}${_DUMMY_DIGEST.hex()}"
_ACCOUNT_COLUMNS = "id, username, employee_id, is_admin, active"


class AccountConflict(ValueError):
    """The account change conflicts with the workspace's current state."""


class AccountNotFound(LookupError):
    """The requested account does not exist or is not eligible for recovery."""


class AdminRequired(PermissionError):
    """The current session is not an active administrator session."""


class LoginThrottled(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Too many sign-in attempts. Try again shortly.")
        self.retry_after = retry_after


@dataclass(frozen=True)
class UserAccount:
    account_id: str
    username: str
    employee_id: str | None
    is_admin: bool
    active: bool


@dataclass(frozen=True)
class UserSession:
    session_id: str
    account: UserAccount


def _normalize_username(username: str) -> str:
    value = username.strip().casefold()
    if not value or len(value) > 128 or "\0" in value or any(character.isspace() for character in value):
        raise ValueError("Usernames must contain 1-128 characters, without spaces or null characters.")
    _utf8(value, "Username")
    return value


def _utf8(value: str, label: str) -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError(f"{label} contains invalid Unicode.") from error


def _hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError("Passwords must be at least 12 characters.")
    if len(password) > 1024:
        raise ValueError("Passwords cannot exceed 1024 characters.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", _utf8(password, "Password"), salt, PASSWORD_ITERATIONS)
    return f"{_HASH_NAME}${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def _verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded.split("$")
        iterations = int(iterations)
        if algorithm != _HASH_NAME or not PASSWORD_ITERATIONS <= iterations <= PASSWORD_ITERATIONS * 4:
            return False
        expected = bytes.fromhex(digest_hex)
        salt = bytes.fromhex(salt_hex)
        if len(expected) != 32 or len(salt) != 16:
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations,
        )
    except (ValueError, TypeError):
        return False
    return secrets.compare_digest(actual, expected)


@schema_setup
def ensure_auth_schema(connection: Connection) -> None:
    initialize_database(connection)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS erp_user_accounts ("
        "id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, "
        "employee_id TEXT, is_admin INTEGER NOT NULL CHECK (is_admin IN (0, 1)), "
        "active INTEGER NOT NULL CHECK (active IN (0, 1)), created_at TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS erp_user_sessions ("
        "id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES erp_user_accounts(id) ON DELETE CASCADE, "
        "token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS erp_user_sessions_account_idx ON erp_user_sessions (account_id)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS erp_login_attempts ("
        "bucket TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires_at BIGINT NOT NULL)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS erp_login_attempts_expiry_idx ON erp_login_attempts (expires_at)")
    record_schema_version(connection, "erp_auth", 2)


def _insert_account(
    connection: Connection, username: str, password_hash: str, *, employee_id: str | None, is_admin: bool,
) -> UserAccount:
    account = UserAccount(str(uuid4()), username, employee_id, is_admin, active=True)
    connection.execute(
        "INSERT INTO erp_user_accounts "
        "(id, username, password_hash, employee_id, is_admin, active, created_at) "
        "VALUES (?, ?, ?, ?, ?, 1, ?)",
        (
            account.account_id, account.username, password_hash, employee_id, int(is_admin),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return account


def create_first_admin(username: str, password: str) -> UserAccount:
    """Create the initial administrator; fails once any account already exists."""
    username = _normalize_username(username)
    password_hash = _hash_password(password)
    with open_connection() as connection:
        ensure_auth_schema(connection)
        begin_write(connection)
        if connection.execute("SELECT 1 FROM erp_user_accounts LIMIT 1").fetchone() is not None:
            raise AccountConflict("An account already exists; first-administrator setup is no longer available.")
        return _insert_account(connection, username, password_hash, employee_id=None, is_admin=True)


@contextmanager
def _admin_connection(session_id: str, *, write: bool = False) -> Iterator[Connection]:
    with open_connection() as connection:
        ensure_auth_schema(connection)
        if write:
            # Recheck the actor under the same lock used to disable accounts and revoke sessions.
            begin_write(connection)
        if connection.execute(
            "SELECT 1 FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
            "WHERE s.id=? AND s.expires_at>? AND a.active=1 AND a.is_admin=1",
            (session_id, datetime.now(timezone.utc).isoformat()),
        ).fetchone() is None:
            raise AdminRequired("An active administrator session is required.")
        yield connection


def _account(row: Row | HybridRow) -> UserAccount:
    return UserAccount(row["id"], row["username"], row["employee_id"], bool(row["is_admin"]), bool(row["active"]))


def list_accounts(session_id: str) -> list[UserAccount]:
    with _admin_connection(session_id) as connection:
        return [_account(row) for row in connection.execute(
            f"SELECT {_ACCOUNT_COLUMNS} FROM erp_user_accounts ORDER BY username"
        )]


def create_account(
    session_id: str, username: str, password: str, *, employee_id: str | None = None, is_admin: bool = False,
) -> UserAccount:
    username = _normalize_username(username)
    password_hash = _hash_password(password)
    with _admin_connection(session_id, write=True) as connection:
        if connection.execute("SELECT 1 FROM erp_user_accounts WHERE username=?", (username,)).fetchone():
            raise AccountConflict("That username is already in use.")
        if employee_id is not None:
            _utf8(employee_id, "Employee ID")
            if "\0" in employee_id or not table_exists(connection, "employees") or connection.execute(
                "SELECT 1 FROM employees WHERE id=?", (employee_id,),
            ).fetchone() is None:
                raise ValueError("Choose an existing employee to link to this account.")
        return _insert_account(connection, username, password_hash, employee_id=employee_id, is_admin=is_admin)


def set_account_active(session_id: str, account_id: str, active: bool) -> None:
    with _admin_connection(session_id, write=True) as connection:
        target = connection.execute(
            "SELECT is_admin, active FROM erp_user_accounts WHERE id=?", (account_id,),
        ).fetchone()
        if target is None:
            raise AccountNotFound("Account not found.")
        if bool(target[1]) == active:
            return
        if not active and target[0] and connection.execute(
            "SELECT 1 FROM erp_user_accounts WHERE is_admin=1 AND active=1 AND id<>?",
            (account_id,),
        ).fetchone() is None:
            raise AccountConflict("The workspace must keep at least one active administrator.")
        connection.execute("UPDATE erp_user_accounts SET active=? WHERE id=?", (int(active), account_id))
        if not active:
            _revoke_account_sessions(connection, account_id)


def _revoke_account_sessions(connection: Connection, account_id: str) -> None:
    connection.execute("DELETE FROM erp_user_sessions WHERE account_id=?", (account_id,))


def _replace_password(connection: Connection, account_id: str, password_hash: str) -> None:
    if not connection.execute(
        "UPDATE erp_user_accounts SET password_hash=? WHERE id=?", (password_hash, account_id),
    ).rowcount:
        raise AccountNotFound("Account not found.")
    _revoke_account_sessions(connection, account_id)


def reset_password(session_id: str, account_id: str, password: str) -> None:
    password_hash = _hash_password(password)
    with _admin_connection(session_id, write=True) as connection:
        _replace_password(connection, account_id, password_hash)


def recover_admin(username: str, password: str) -> None:
    """Reset an existing active administrator from the trusted workspace host."""
    username = _normalize_username(username)
    password_hash = _hash_password(password)
    with open_connection() as connection:
        ensure_auth_schema(connection)
        begin_write(connection)
        target = connection.execute(
            "SELECT id FROM erp_user_accounts WHERE username=? AND is_admin=1 AND active=1", (username,),
        ).fetchone()
        if target is None:
            raise AccountNotFound("No active administrator has that username.")
        _replace_password(connection, target[0], password_hash)


def _reserve_login_attempt(connection: Connection, username: str, peer: str) -> None:
    begin_write(connection)
    now = int(time())
    buckets = {f"account:{username}": LOGIN_ACCOUNT_LIMIT, f"peer:{peer}": LOGIN_CLIENT_LIMIT}
    existing = {row[0]: (row[1], row[2]) for row in connection.execute(
        "SELECT bucket, attempts, expires_at FROM erp_login_attempts WHERE bucket IN (?, ?) AND expires_at>?",
        (*buckets, now),
    )}
    retry_after = max(
        (expiry - now for bucket, (attempts, expiry) in existing.items() if attempts >= buckets[bucket]),
        default=0,
    )
    if retry_after:
        raise LoginThrottled(retry_after)
    connection.execute("DELETE FROM erp_login_attempts WHERE expires_at<=?", (now,))
    connection.executemany(
        "INSERT INTO erp_login_attempts (bucket, attempts, expires_at) VALUES (?, 1, ?) "
        "ON CONFLICT(bucket) DO UPDATE SET attempts=erp_login_attempts.attempts+1",
        [(bucket, now + LOGIN_WINDOW_SECONDS) for bucket in buckets],
    )


def sign_in(username: str, password: str, *, peer: str) -> tuple[UserSession, str] | None:
    try:
        normalized = _normalize_username(username)
    except ValueError:
        normalized = ""
    with open_connection() as connection:
        ensure_auth_schema(connection)
        _reserve_login_attempt(connection, normalized, peer)
        row = connection.execute(
            f"SELECT {_ACCOUNT_COLUMNS}, password_hash FROM erp_user_accounts WHERE username=? AND active=1",
            (normalized,),
        ).fetchone()
    password_hash = row["password_hash"] if row is not None else _DUMMY_PASSWORD_HASH
    if not _verify_password(password, password_hash) or row is None:
        return None
    account = _account(row)
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    session_id = str(uuid4())
    with open_connection() as connection:
        begin_write(connection)
        created = datetime.now(timezone.utc)
        # A reset may have committed while the password was being verified.
        inserted = connection.execute(
            "INSERT INTO erp_user_sessions (id, account_id, token_hash, created_at, expires_at) "
            "SELECT ?, id, ?, ?, ? FROM erp_user_accounts WHERE id=? AND active=1 AND password_hash=?",
            (
                session_id, token_hash, created.isoformat(),
                (created + timedelta(hours=SESSION_HOURS)).isoformat(),
                account.account_id, password_hash,
            ),
        ).rowcount
    return (UserSession(session_id, account), token) if inserted else None


def resolve_session(token: str) -> UserSession | None:
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    with open_connection() as connection:
        ensure_auth_schema(connection)
        row = connection.execute(
            "SELECT s.id AS session_id, a.id, a.username, a.employee_id, a.is_admin, a.active "
            "FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
            "WHERE s.token_hash=? AND s.expires_at>? AND a.active=1",
            (token_hash, now),
        ).fetchone()
    if row is None:
        return None
    return UserSession(row["session_id"], _account(row))


def revoke_session(session_id: str) -> None:
    with open_connection() as connection:
        ensure_auth_schema(connection)
        begin_write(connection)
        connection.execute("DELETE FROM erp_user_sessions WHERE id=?", (session_id,))
