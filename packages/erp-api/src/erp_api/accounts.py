"""Server-side user accounts and revocable API sessions."""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from sqlite3 import Error as SQLiteError, Row
from time import time
from uuid import uuid4

from qms_common.database import (
    Connection, DatabaseError, begin_write, initialize_database, open_connection, record_schema_version,
    schema_setup, table_columns, table_exists,
)
from qms_common.database_adapter import HybridRow

from .access import (
    ADMIN_PERMISSION, PRICES_PERMISSION, SCHEDULE_FULL_PERMISSION, Role, ensure_schema as ensure_access_schema,
    role_template, validate_roles, write_roles,
)
from .compatibility import release_key

logger = logging.getLogger(__name__)
PASSWORD_ITERATIONS = 600_000
SESSION_HOURS = 8
SEEN_INTERVAL_SECONDS = 60  # How often a session's last contact is written
LOGIN_WINDOW_SECONDS = 60
LOGIN_ACCOUNT_LIMIT = 5
LOGIN_CLIENT_LIMIT = 30
_HASH_NAME = "pbkdf2_sha256"
_DUMMY_SALT = bytes.fromhex("31d6cfe0d16ae931b73c59d7e0c089c0")
_DUMMY_DIGEST = hashlib.pbkdf2_hmac("sha256", b"not-a-real-password", _DUMMY_SALT, PASSWORD_ITERATIONS)
_DUMMY_PASSWORD_HASH = f"{_HASH_NAME}${PASSWORD_ITERATIONS}${_DUMMY_SALT.hex()}${_DUMMY_DIGEST.hex()}"
_ACCOUNT_COLUMNS = "id, username, employee_id, is_admin, active"
SKIP_RELEASE_ACTION = "setup.newer_client.skip"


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


class ConfirmationFailed(PermissionError):
    """The acting administrator did not confirm the change with their own password."""


OWNER_REQUIRED = (
    "Only a setup administrator who also has a role with Users & Permissions can change roles, employee "
    "links or the passwords of people with a role."
)
ROLE_HOLDER_RESET = (
    "This person has a business role. Reset their password as a setup administrator with a Users & "
    "Permissions role (confirm with your own password), or on the server PC."
)


@dataclass(frozen=True)
class AccessRole:
    """A server account's business roles and everything they allow together.

    The roles are the shared Users & Permissions roles (``access_roles``); a person with several
    roles gets every permission any of them grants.
    """

    # (role id, name) in name order.
    roles: tuple[tuple[str, str], ...]
    permissions: frozenset[str]

    @property
    def role_ids(self) -> tuple[str, ...]:
        return tuple(role_id for role_id, _name in self.roles)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(name for _role_id, name in self.roles)

    @property
    def label(self) -> str:
        """The role ids joined with "+", as stored in audit records."""
        return "+".join(self.role_ids)

    @property
    def schedule_full(self) -> bool:
        """Matches the desktop's master_schedule_full permission: prices, billing, and edits."""
        return self.allows(SCHEDULE_FULL_PERMISSION)

    @property
    def sees_prices(self) -> bool:
        """Without it the server blanks prices, costs and contact details and opens only price-free screens."""
        return self.allows(PRICES_PERMISSION)

    def allows(self, permission: str) -> bool:
        """Whether the roles grant a screen (module id) or permission key."""
        return permission in self.permissions


def template_access(role_id: str) -> AccessRole:
    """A standard role template's permissions as an account's access: for checks that need no database."""
    template = role_template(role_id)
    if template is None:
        raise ValueError(f"Unknown role template: {role_id}")
    return AccessRole(((template.role_id, template.name),), template.permissions)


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
    role: AccessRole | None = None


@dataclass(frozen=True)
class ActiveUserSession:
    session_id: str
    account_id: str
    username: str
    created_at: str
    expires_at: str
    is_current: bool
    device: str | None = None  # The computer name the desktop gave at sign-in
    address: str | None = None
    release: str | None = None
    last_seen_at: str | None = None


@dataclass(frozen=True)
class AuditEvent:
    event_id: str
    occurred_at: str
    actor_id: str | None
    actor_name: str
    actor_session_id: str | None
    action: str
    target_id: str


@dataclass(frozen=True)
class AccountDetails:
    """An account as the accounts list shows it: its business role and linked employee too."""

    account: UserAccount
    role: AccessRole | None
    employee_name: str | None
    employee_number: str | None


@dataclass(frozen=True)
class NewerClient:
    """Someone signed in with a release this server is too old for, so it refused them."""

    release: str
    contract: int
    username: str
    attempts: int
    last_seen: str


def _record_audit(
    connection: Connection, actor_session_id: str | None, action: str, target_id: str,
) -> None:
    if actor_session_id is None:
        actor_id, actor_name = None, "trusted_host"
    else:
        actor = connection.execute(
            "SELECT a.id, a.username FROM erp_user_sessions s "
            "JOIN erp_user_accounts a ON a.id=s.account_id WHERE s.id=?",
            (actor_session_id,),
        ).fetchone()
        if actor is None:
            raise AdminRequired("The acting session is no longer active.")
        actor_id, actor_name = actor[0], actor[1]
    connection.execute(
        "INSERT INTO erp_auth_audit "
        "(id, occurred_at, actor_id, actor_name, actor_session_id, action, target_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(uuid4()), datetime.now(timezone.utc).isoformat(), actor_id, actor_name,
         actor_session_id, action, target_id),
    )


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
    # Account roles are the shared Users & Permissions roles.
    ensure_access_schema(connection)
    auth_version = connection.execute(
        "SELECT version FROM schema_migrations WHERE module='erp_auth'"
    ).fetchone()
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
    # Added without a new erp_auth version: older servers ignore them, so they can still open this database.
    session_columns = table_columns(connection, "erp_user_sessions")
    for column in ("device_name", "client_address", "client_release", "last_seen_at"):
        if column not in session_columns:
            connection.execute(f"ALTER TABLE erp_user_sessions ADD COLUMN {column} TEXT")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS erp_login_attempts ("
        "bucket TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires_at BIGINT NOT NULL)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS erp_login_attempts_expiry_idx ON erp_login_attempts (expires_at)")
    if (auth_version is not None and auth_version[0] < 5 and table_exists(connection, "erp_account_roles")
            and "role" in table_columns(connection, "erp_account_roles")):
        _allow_several_account_roles(connection)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS erp_account_roles ("
        "account_id TEXT NOT NULL REFERENCES erp_user_accounts(id) ON DELETE CASCADE, "
        "role_id TEXT NOT NULL, PRIMARY KEY (account_id, role_id))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS erp_auth_audit ("
        "id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, actor_id TEXT, actor_name TEXT NOT NULL, "
        "actor_session_id TEXT, action TEXT NOT NULL, target_id TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS erp_auth_audit_time_idx ON erp_auth_audit (occurred_at)"
    )
    # Added without a new erp_auth version: older servers ignore it, so they can still open this database.
    connection.execute(
        "CREATE TABLE IF NOT EXISTS erp_newer_clients ("
        "client_release TEXT NOT NULL, "
        "account_id TEXT NOT NULL REFERENCES erp_user_accounts(id) ON DELETE CASCADE, "
        "contract INTEGER NOT NULL, attempts INTEGER NOT NULL, last_seen TEXT NOT NULL, "
        "PRIMARY KEY (client_release, account_id))"
    )
    if (auth_version is None or auth_version[0] < 4) and table_exists(connection, "erp_schedule_access"):
        previous_roles = connection.execute(
            "SELECT account_id, role FROM erp_schedule_access WHERE role IN ('shop_floor', 'office')"
        ).fetchall()
        connection.executemany(
            "INSERT INTO erp_account_roles (account_id, role_id) VALUES (?, ?) "
            "ON CONFLICT(account_id, role_id) DO NOTHING",
            [(row[0], row[1]) for row in previous_roles],
        )
    if auth_version is None or auth_version[0] < 5:
        _restore_granted_templates(connection)
    record_schema_version(connection, "erp_auth", 5)


def _allow_several_account_roles(connection: Connection) -> None:
    """Version 4 held one built-in role per account; version 5 grants any number of shared roles."""
    connection.execute(
        "CREATE TABLE erp_account_roles_v5 ("
        "account_id TEXT NOT NULL REFERENCES erp_user_accounts(id) ON DELETE CASCADE, "
        "role_id TEXT NOT NULL, PRIMARY KEY (account_id, role_id))"
    )
    connection.execute(
        "INSERT INTO erp_account_roles_v5 (account_id, role_id) SELECT account_id, role FROM erp_account_roles"
    )
    connection.execute("DROP TABLE erp_account_roles")
    connection.execute("ALTER TABLE erp_account_roles_v5 RENAME TO erp_account_roles")


def _restore_granted_templates(connection: Connection) -> None:
    """Version 4 roles were built into the server; make sure the shared roles they name exist."""
    existing = {row[0]: row[1] for row in connection.execute("SELECT id, name FROM access_roles").fetchall()}
    taken = {name.casefold() for name in existing.values()}
    for row in connection.execute("SELECT DISTINCT role_id FROM erp_account_roles").fetchall():
        template = role_template(row[0])
        if template is None or template.role_id in existing:
            continue
        role = template.role()
        if role.name.casefold() in taken:
            role.name = f"{role.name} (server)"
        taken.add(role.name.casefold())
        connection.execute("INSERT INTO access_roles (id, name) VALUES (?, ?)", (role.role_id, role.name))
        connection.executemany(
            "INSERT INTO access_role_permissions (role_id, permission) VALUES (?, ?)",
            [(role.role_id, permission) for permission in sorted(role.permissions)],
        )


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
        account = _insert_account(connection, username, password_hash, employee_id=None, is_admin=True)
        _record_audit(connection, None, "account.create_first_admin", account.account_id)
        return account


@contextmanager
def _admin_connection(session_id: str, *, write: bool = False) -> Iterator[Connection]:
    with open_connection() as connection:
        ensure_auth_schema(connection)
        if write:
            # Recheck the actor under the same lock used to disable accounts and revoke sessions.
            begin_write(connection)
        _require_active_admin(connection, session_id)
        yield connection


def _require_active_admin(connection: Connection, session_id: str) -> None:
    if connection.execute(
        "SELECT 1 FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
        "WHERE s.id=? AND s.expires_at>? AND a.active=1 AND a.is_admin=1",
        (session_id, datetime.now(timezone.utc).isoformat()),
    ).fetchone() is None:
        raise AdminRequired("An active administrator session is required.")


def _account(row: Row | HybridRow) -> UserAccount:
    return UserAccount(row["id"], row["username"], row["employee_id"], bool(row["is_admin"]), bool(row["active"]))


def _account_roles(connection: Connection, account_id: str | None = None) -> dict[str, AccessRole]:
    """Each account's business roles (every account, or just ``account_id``).

    A grant of a role that has since been deleted counts for nothing."""
    where, parameters = ("WHERE g.account_id=?", (account_id,)) if account_id is not None else ("", ())
    rows = connection.execute(
        "SELECT g.account_id, r.id, r.name, p.permission FROM erp_account_roles g "
        "JOIN access_roles r ON r.id=g.role_id LEFT JOIN access_role_permissions p ON p.role_id=r.id "
        f"{where}",
        parameters,
    ).fetchall()
    names: dict[str, dict[str, str]] = {}
    permissions: dict[str, set[str]] = {}
    for row in rows:
        names.setdefault(row[0], {})[row[1]] = row[2]
        if row[3] is not None:
            permissions.setdefault(row[0], set()).add(row[3])
    return {
        account: AccessRole(
            tuple(sorted(held.items(), key=lambda item: (item[1].casefold(), item[0]))),
            frozenset(permissions.get(account, ())),
        )
        for account, held in names.items()
    }


def list_accounts(session_id: str) -> list[AccountDetails]:
    with _admin_connection(session_id) as connection:
        roles = _account_roles(connection)
        employees: dict[str, tuple[str, str]] = {}
        if table_exists(connection, "employees"):
            number = "employee_number" if "employee_number" in table_columns(connection, "employees") else "''"
            employees = {
                row["id"]: (row["name"], row["number"])
                for row in connection.execute(f"SELECT id, name, {number} AS number FROM employees").fetchall()
            }
        details = []
        for row in connection.execute(f"SELECT {_ACCOUNT_COLUMNS} FROM erp_user_accounts ORDER BY username").fetchall():
            account = _account(row)
            name, number = employees.get(account.employee_id or "", (None, None))
            details.append(AccountDetails(account, roles.get(account.account_id), name, number or None))
        return details


def list_active_sessions(session_id: str) -> list[ActiveUserSession]:
    with _admin_connection(session_id) as connection:
        rows = connection.execute(
            "SELECT s.id, a.id AS account_id, a.username, s.created_at, s.expires_at, s.device_name, "
            "s.client_address, s.client_release, s.last_seen_at "
            "FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
            "WHERE s.expires_at>? AND a.active=1 ORDER BY a.username, s.created_at",
            (datetime.now(timezone.utc).isoformat(),),
        )
        return [
            ActiveUserSession(row["id"], row["account_id"], row["username"], row["created_at"],
                              row["expires_at"], row["id"] == session_id, row["device_name"],
                              row["client_address"], row["client_release"], row["last_seen_at"])
            for row in rows
        ]


def session_activity(now: datetime, since: datetime) -> tuple[int, int]:
    """Signed-in sessions heard from since ``since``, and those silent longer."""
    with open_connection() as connection:
        ensure_auth_schema(connection)
        row = connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN s.last_seen_at>=? THEN 1 ELSE 0 END), 0), COUNT(*) "
            "FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
            "WHERE s.expires_at>? AND a.active=1",
            (since.isoformat(), now.isoformat()),
        ).fetchone()
    return int(row[0]), int(row[1]) - int(row[0])


def list_audit_events(session_id: str, *, limit: int = 100) -> list[AuditEvent]:
    with _admin_connection(session_id) as connection:
        return [
            AuditEvent(row["id"], row["occurred_at"], row["actor_id"], row["actor_name"],
                       row["actor_session_id"], row["action"], row["target_id"])
            for row in connection.execute(
                "SELECT id, occurred_at, actor_id, actor_name, actor_session_id, action, target_id "
                "FROM erp_auth_audit ORDER BY occurred_at DESC, id DESC LIMIT ?",
                (limit,),
            )
        ]


def audit_setup_transaction(connection: Connection, session_id: str, action: str, target_id: str) -> None:
    _require_active_admin(connection, session_id)
    _record_audit(connection, session_id, action, target_id)


def audit_business_transaction(
    connection: Connection, session_id: str, role: AccessRole, action: str, target_ids: list[str],
) -> None:
    current = connection.execute(
        "SELECT a.id FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
        "WHERE s.id=? AND s.expires_at>? AND a.active=1",
        (session_id, datetime.now(timezone.utc).isoformat()),
    ).fetchone()
    held = _account_roles(connection, current[0]).get(current[0]) if current is not None else None
    if held is None or held.permissions != role.permissions:
        raise AdminRequired("The session or business role changed; sign in or refresh before retrying.")
    for target_id in target_ids:
        _record_audit(connection, session_id, action, target_id)


def revoke_user_session(admin_session_id: str, target_session_id: str) -> None:
    with _admin_connection(admin_session_id, write=True) as connection:
        if target_session_id == admin_session_id:
            raise AccountConflict("Sign out or lock your own session instead of revoking it here.")
        active = connection.execute(
            "SELECT s.id FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
            "WHERE s.id=? AND s.expires_at>? AND a.active=1",
            (target_session_id, datetime.now(timezone.utc).isoformat()),
        ).fetchone()
        if active is None:
            raise AccountNotFound("Active session not found.")
        connection.execute("DELETE FROM erp_user_sessions WHERE id=?", (target_session_id,))
        _record_audit(connection, admin_session_id, "session.revoke", target_session_id)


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
        account = _insert_account(connection, username, password_hash, employee_id=employee_id, is_admin=is_admin)
        _record_audit(connection, session_id, "account.create", account.account_id)
        return account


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
        _record_audit(connection, session_id, "account.enable" if active else "account.disable", account_id)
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


def _has_role(connection: Connection, account_id: str) -> bool:
    return account_id in _account_roles(connection, account_id)


def reset_password(
    session_id: str, account_id: str, password: str, *, confirm_password: str | None = None, peer: str = "unknown",
) -> None:
    """Set a new password. A role holder's needs an owner-level account and its own password (see `change_role`)."""
    password_hash = _hash_password(password)
    if confirm_password is None:
        with _admin_connection(session_id, write=True) as connection:
            if _has_role(connection, account_id):
                raise AccountConflict(ROLE_HOLDER_RESET)
            _record_audit(connection, session_id, "account.reset_password", account_id)
            _replace_password(connection, account_id, password_hash)
        return
    checked = _confirm_owner(session_id, confirm_password, peer)
    with _owner_connection(session_id, checked) as (connection, _actor):
        _record_audit(connection, session_id, "account.reset_password", account_id)
        _replace_password(connection, account_id, password_hash)


def _actor(connection: Connection, session_id: str) -> Row | HybridRow | None:
    return connection.execute(
        "SELECT a.id, a.username, a.password_hash, a.is_admin, EXISTS ("
        "SELECT 1 FROM erp_account_roles g JOIN access_role_permissions p ON p.role_id=g.role_id "
        "WHERE g.account_id=a.id AND p.permission=?) AS owner "
        "FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
        "WHERE s.id=? AND s.expires_at>? AND a.active=1",
        (ADMIN_PERMISSION, session_id, datetime.now(timezone.utc).isoformat()),
    ).fetchone()


def _check_owner(actor: Row | HybridRow | None) -> None:
    if actor is None or not actor["is_admin"]:
        raise AdminRequired("An active administrator session is required.")
    if not actor["owner"]:
        raise AdminRequired(OWNER_REQUIRED)


def _confirm_owner(session_id: str, password: str, peer: str) -> str:
    """Check the session is owner-level (setup administrator with Users & Permissions) and ``password`` is its own.

    A wrong password counts against the account's sign-in limit, so a session left open cannot be used
    to guess it; a right one gives its try back, so setting up several people is not throttled.
    Returns the checked hash; `_owner_connection` makes sure it has not changed.
    """
    with open_connection() as connection:
        ensure_auth_schema(connection)
        actor = _actor(connection, session_id)
        _check_owner(actor)
        _reserve_login_attempt(connection, actor["username"], peer)
    # Checked outside the write lock: the deliberately slow hash would hold up every other write.
    if not _verify_password(password, actor["password_hash"]):
        raise ConfirmationFailed("That is not your password. Nothing was changed.")
    with open_connection() as connection:
        begin_write(connection)
        connection.executemany(
            "UPDATE erp_login_attempts SET attempts=attempts-1 WHERE bucket=? AND attempts>0",
            [(f"account:{actor['username']}",), (f"peer:{peer}",)],
        )
    return actor["password_hash"]


@contextmanager
def _owner_connection(session_id: str, password_hash: str) -> Iterator[tuple[Connection, Row | HybridRow]]:
    with open_connection() as connection:
        ensure_auth_schema(connection)
        begin_write(connection)
        actor = _actor(connection, session_id)
        _check_owner(actor)
        if actor["password_hash"] != password_hash:
            raise ConfirmationFailed("Your password changed while it was being checked. Nothing was changed.")
        yield connection, actor


def _target(connection: Connection, account_id: str) -> None:
    if connection.execute("SELECT 1 FROM erp_user_accounts WHERE id=?", (account_id,)).fetchone() is None:
        raise AccountNotFound("Account not found.")


def _role_names(connection: Connection) -> dict[str, str]:
    return {row[0]: row[1] for row in connection.execute("SELECT id, name FROM access_roles").fetchall()}


def _grant_roles(connection: Connection, account_id: str, role_ids: list[str]) -> str:
    """Replace the account's roles; returns the audit action naming them."""
    known = _role_names(connection)
    missing = [role_id for role_id in role_ids if role_id not in known]
    if missing:
        raise ValueError("That role no longer exists. Refresh the list and try again.")
    connection.execute("DELETE FROM erp_account_roles WHERE account_id=?", (account_id,))
    connection.executemany(
        "INSERT INTO erp_account_roles (account_id, role_id) VALUES (?, ?)",
        [(account_id, role_id) for role_id in sorted(set(role_ids))],
    )
    return "account.roles." + ("+".join(sorted(set(role_ids))) or "none")


def change_roles(
    session_id: str, account_id: str, role_ids: list[str], *, confirm_password: str,
    password: str | None = None, peer: str = "unknown",
) -> None:
    """Give another account its business roles (none removes them all) from a desktop: owner-level accounts only.

    As on the trusted host, giving roles also sets a fresh password for that person, so whoever
    created the account cannot keep using it. Their sessions are signed out either way.
    """
    if role_ids and password is None:
        raise ValueError("Set a new password for this person when giving them a role.")
    password_hash = _hash_password(password) if role_ids and password is not None else None
    checked = _confirm_owner(session_id, confirm_password, peer)
    with _owner_connection(session_id, checked) as (connection, actor):
        _target(connection, account_id)
        if account_id == actor["id"]:
            raise AccountConflict("Change your own roles on the server PC (python -m erp_api.auth_admin --role).")
        action = _grant_roles(connection, account_id, role_ids)
        if password_hash is not None:
            _replace_password(connection, account_id, password_hash)
        _revoke_account_sessions(connection, account_id)
        _record_audit(connection, session_id, action, account_id)


def list_roles(session_id: str) -> list[Role]:
    """The shared roles with their permissions, in name order, for setup administrators."""
    with _admin_connection(session_id) as connection:
        return _roles_in(connection)


def _roles_in(connection: Connection) -> list[Role]:
    roles = {row[0]: Role(row[1], set(), row[0]) for row in connection.execute(
        "SELECT id, name FROM access_roles ORDER BY LOWER(name), name"
    ).fetchall()}
    for row in connection.execute("SELECT role_id, permission FROM access_role_permissions").fetchall():
        if row[0] in roles:
            roles[row[0]].permissions.add(row[1])
    return list(roles.values())


def save_roles(session_id: str, roles: list[Role], *, confirm_password: str, peer: str = "unknown") -> None:
    """Replace the shared role list: owner-level accounts only, confirmed with their own password.

    A role still given to someone cannot be removed, and the acting account must keep Users &
    Permissions. Everyone else holding a changed role is signed out, so their desktop picks it up.
    """
    validate_roles(roles)
    checked = _confirm_owner(session_id, confirm_password, peer)
    with _owner_connection(session_id, checked) as (connection, actor):
        before = {role.role_id: role for role in _roles_in(connection)}
        after = {role.role_id: role for role in roles}
        granted = {row[0] for row in connection.execute("SELECT DISTINCT role_id FROM erp_account_roles").fetchall()}
        removed = sorted(before[role_id].name for role_id in granted & (before.keys() - after.keys()))
        if removed:
            raise AccountConflict(
                f"Still given to someone: {', '.join(removed)}. Take it away from them before deleting it."
            )
        mine = {row[0] for row in connection.execute(
            "SELECT role_id FROM erp_account_roles WHERE account_id=?", (actor["id"],),
        ).fetchall()}
        if not any(ADMIN_PERMISSION in after[role_id].permissions for role_id in mine if role_id in after):
            raise AccountConflict("Keep Users & Permissions in one of your own roles, or nobody could change roles.")
        changed = sorted(
            role_id for role_id in before.keys() & after.keys()
            if before[role_id].permissions != after[role_id].permissions
        )
        write_roles(connection, roles)
        if changed:
            placeholders = ", ".join("?" for _ in changed)
            connection.execute(
                f"DELETE FROM erp_user_sessions WHERE id<>? AND account_id IN "
                f"(SELECT account_id FROM erp_account_roles WHERE role_id IN ({placeholders}))",
                (session_id, *changed),
            )
        _record_audit(connection, session_id, "roles.save", "roles")


def change_employee(
    session_id: str, account_id: str, employee_id: str | None, *, confirm_password: str, peer: str = "unknown",
) -> str | None:
    """Link an account to an active employee (None removes the link): owner-level accounts only.

    The account's other sessions are signed out, so its next sign-in picks up the change. Returns the
    linked employee's name.
    """
    checked = _confirm_owner(session_id, confirm_password, peer)
    with _owner_connection(session_id, checked) as (connection, _actor):
        _target(connection, account_id)
        name = None
        if employee_id is not None:
            _utf8(employee_id, "Employee ID")
            employee = connection.execute(
                "SELECT name, active FROM employees WHERE id=?", (employee_id,),
            ).fetchone() if "\0" not in employee_id and table_exists(connection, "employees") else None
            if employee is None:
                raise ValueError("Choose an existing employee to link to this account.")
            if not employee["active"]:
                raise ValueError(f"{employee['name']} is inactive in Employee Registry. Reactivate them first.")
            name = employee["name"]
        connection.execute("UPDATE erp_user_accounts SET employee_id=? WHERE id=?", (employee_id, account_id))
        connection.execute("DELETE FROM erp_user_sessions WHERE account_id=? AND id<>?", (account_id, session_id))
        _record_audit(
            connection, session_id, "account.employee." + ("link" if employee_id is not None else "unlink"), account_id,
        )
        return name


def _resolve_roles(connection: Connection, roles: list[str]) -> list[str]:
    known = _role_names(connection)
    by_name = {name.casefold(): role_id for role_id, name in known.items()}
    role_ids = []
    for value in roles:
        role_id = value if value in known else by_name.get(value.strip().casefold())
        if role_id is None:
            choices = ", ".join(f"{role_id} ({name})" for role_id, name in sorted(known.items()))
            raise ValueError(f"No role is called {value!r}. Roles: {choices}.")
        role_ids.append(role_id)
    return role_ids


def resolve_role_ids(roles: list[str]) -> list[str]:
    """Role ids for role ids or names typed on the trusted host; ValueError names the choices."""
    with open_connection() as connection:
        ensure_auth_schema(connection)
        return _resolve_roles(connection, roles)


def set_account_roles(username: str, roles: list[str], *, password: str | None = None) -> str:
    """Give an account its business roles from the trusted host, independent of setup administration.

    ``roles`` holds role ids or names; an empty list removes them all.
    """
    username = _normalize_username(username)
    if roles and password is None:
        raise ValueError("Set a new password on the server when granting a role.")
    password_hash = _hash_password(password) if roles and password is not None else None
    with open_connection() as connection:
        ensure_auth_schema(connection)
        begin_write(connection)
        target = connection.execute("SELECT id FROM erp_user_accounts WHERE username=?", (username,)).fetchone()
        if target is None:
            raise AccountNotFound("Account not found.")
        account_id = target[0]
        role_ids = _resolve_roles(connection, roles)
        action = _grant_roles(connection, account_id, role_ids)
        if password_hash is not None:
            # Existing passwords and sessions may have come from desktop account administration.
            _replace_password(connection, account_id, password_hash)
        _record_audit(connection, None, action, account_id)
    return username


def set_account_employee(username: str, employee_number: str) -> tuple[str, str | None]:
    """Link an account to the active employee with ``employee_number``, from the trusted host.

    A blank number removes the link. The account's sessions are signed out, so its next sign-in
    picks up the change. Returns the username and the linked employee's name (None when unlinked).
    """
    username = _normalize_username(username)
    number = employee_number.strip()
    if len(number) > 128 or "\0" in number:
        raise ValueError("Employee numbers have at most 128 characters, without null characters.")
    _utf8(number, "Employee number")
    with open_connection() as connection:
        ensure_auth_schema(connection)
        begin_write(connection)
        target = connection.execute("SELECT id FROM erp_user_accounts WHERE username=?", (username,)).fetchone()
        if target is None:
            raise AccountNotFound("Account not found.")
        employee = None
        if number:
            if table_exists(connection, "employees") and "employee_number" in table_columns(connection, "employees"):
                employee = connection.execute(
                    "SELECT id, name, active FROM employees "
                    "WHERE employee_number<>'' AND LOWER(employee_number)=LOWER(?)",
                    (number,),
                ).fetchone()
            if employee is None:
                raise ValueError("No employee has that employee number. Set it in Employee Registry first.")
            if not employee[2]:
                raise ValueError(f"{employee[1]} is inactive in Employee Registry. Reactivate them first.")
        connection.execute(
            "UPDATE erp_user_accounts SET employee_id=? WHERE id=?",
            (employee[0] if employee is not None else None, target[0]),
        )
        _revoke_account_sessions(connection, target[0])
        _record_audit(
            connection, None, "account.employee." + ("link" if employee is not None else "unlink"), target[0],
        )
    return username, employee[1] if employee is not None else None


def employee_name(employee_id: str | None) -> str | None:
    """The name of an account's linked employee, or None when it has none."""
    if not employee_id:
        return None
    with open_connection() as connection:
        if not table_exists(connection, "employees"):
            return None
        row = connection.execute("SELECT name FROM employees WHERE id=?", (employee_id,)).fetchone()
    return row[0] if row is not None else None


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
        _record_audit(connection, None, "account.recover_admin", target[0])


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


def _checked_account(username: str, password: str, peer: str) -> tuple[Row | HybridRow, str] | None:
    """The active account and its password hash when ``password`` is right; every try counts toward the limit."""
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
    return row, password_hash


def _device_name(value: str | None) -> str | None:
    cleaned = "".join(character for character in value or "" if character.isprintable()).strip()[:64]
    return cleaned or None


def sign_in(
    username: str, password: str, *, peer: str, device: str | None = None, release: str | None = None,
    before_session: Callable[[], None] | None = None,
) -> tuple[UserSession, str] | None:
    """``device`` is the desktop's computer name and ``release`` its release, for Connected Devices."""
    checked = _checked_account(username, password, peer)
    if checked is None:
        return None
    row, password_hash = checked
    account = _account(row)
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    session_id = str(uuid4())
    with open_connection() as connection:
        begin_write(connection)
        if before_session is not None:
            before_session()
        created = datetime.now(timezone.utc)
        # A reset may have committed while the password was being verified.
        inserted = connection.execute(
            "INSERT INTO erp_user_sessions (id, account_id, token_hash, created_at, expires_at, device_name, "
            "client_address, client_release, last_seen_at) "
            "SELECT ?, id, ?, ?, ?, ?, ?, ?, ? FROM erp_user_accounts WHERE id=? AND active=1 AND password_hash=?",
            (
                session_id, token_hash, created.isoformat(),
                (created + timedelta(hours=SESSION_HOURS)).isoformat(),
                _device_name(device), None if peer == "unknown" else peer,
                release if release_key(release) is not None else None, created.isoformat(),
                account.account_id, password_hash,
            ),
        ).rowcount
    return (UserSession(session_id, account), token) if inserted else None


def note_newer_client(username: str, password: str, *, peer: str, release: str | None, contract: int) -> bool:
    """Check the password of a client newer than this server as sign_in does, without signing it in.

    With the right password, a client that named its release (compatibility.RELEASE_HEADER) is noted
    for the administrators' sign-in message. Returns False when the password is wrong."""
    checked = _checked_account(username, password, peer)
    if checked is None:
        return False
    if release_key(release) is not None:
        with open_connection() as connection:
            begin_write(connection)
            connection.execute(
                "INSERT INTO erp_newer_clients (client_release, account_id, contract, attempts, last_seen) "
                "VALUES (?, ?, ?, 1, ?) ON CONFLICT(client_release, account_id) DO UPDATE SET "
                "contract=excluded.contract, attempts=erp_newer_clients.attempts+1, last_seen=excluded.last_seen",
                (release, checked[0]["id"], contract, datetime.now(timezone.utc).isoformat()),
            )
    return True


def newer_clients(session_id: str, server_contract: int) -> list[NewerClient]:
    """Releases newer than this server that people signed in with, newest first.

    Leaves out releases up to the newest one an administrator skipped. Once the server accepts a
    release's contract number, its attempts drop out by themselves."""
    with _admin_connection(session_id) as connection:
        skipped = [release_key(row[0]) for row in connection.execute(
            "SELECT target_id FROM erp_auth_audit WHERE action=?", (SKIP_RELEASE_ACTION,),
        )]
        rows = connection.execute(
            "SELECT n.client_release, n.contract, a.username, n.attempts, n.last_seen FROM erp_newer_clients n "
            "JOIN erp_user_accounts a ON a.id=n.account_id WHERE n.contract>?",
            (server_contract,),
        ).fetchall()
    newest_skipped = max((key for key in skipped if key is not None), default=())
    found = [
        NewerClient(row["client_release"], row["contract"], row["username"], row["attempts"], row["last_seen"])
        for row in rows if (release_key(row["client_release"]) or ()) > newest_skipped
    ]
    return sorted(found, key=lambda item: (release_key(item.release), item.last_seen), reverse=True)


def skip_newer_release(session_id: str, release: str) -> None:
    """Stop showing ``release`` and older ones in the administrators' message; it is kept in the audit history."""
    if release_key(release) is None:
        raise ValueError("Enter a release number such as 0.5.0.")
    with _admin_connection(session_id, write=True) as connection:
        _record_audit(connection, session_id, SKIP_RELEASE_ACTION, release)


def approve_server_update(session_id: str, release: str) -> None:
    """Only the last signed-in administrator may hand the workspace over to the updater."""
    with _admin_connection(session_id, write=True) as connection:
        if connection.execute(
            "SELECT 1 FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
            "WHERE s.id<>? AND s.expires_at>? AND a.active=1 LIMIT 1",
            (session_id, datetime.now(timezone.utc).isoformat()),
        ).fetchone() is not None:
            raise AccountConflict("Other sessions are still signed in. Review Connected devices first.")
        _record_audit(connection, session_id, "setup.server_update.request", release)
        connection.execute("DELETE FROM erp_user_sessions WHERE id=?", (session_id,))


def resolve_session(token: str) -> UserSession | None:
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    moment = datetime.now(timezone.utc)
    now = moment.isoformat()
    with open_connection() as connection:
        ensure_auth_schema(connection)
        row = connection.execute(
            "SELECT s.id AS session_id, s.last_seen_at, a.id, a.username, a.employee_id, a.is_admin, a.active "
            "FROM erp_user_sessions s JOIN erp_user_accounts a ON a.id=s.account_id "
            "WHERE s.token_hash=? AND s.expires_at>? AND a.active=1",
            (token_hash, now),
        ).fetchone()
        role = _account_roles(connection, row["id"]).get(row["id"]) if row is not None else None
    if row is None:
        return None
    seen = (moment - timedelta(seconds=SEEN_INTERVAL_SECONDS)).isoformat()
    if row["last_seen_at"] is None or row["last_seen_at"] < seen:
        _note_activity(row["session_id"], now)
    return UserSession(row["session_id"], _account(row), role)


def _note_activity(session_id: str, now: str) -> None:
    """Record when a session was last used, at most once a minute; never fails the request."""
    try:
        with open_connection() as connection:
            begin_write(connection)
            connection.execute("UPDATE erp_user_sessions SET last_seen_at=? WHERE id=?", (now, session_id))
    except (DatabaseError, SQLiteError):
        logger.warning("Could not record when session %s was last used", session_id, exc_info=True)


def revoke_session(session_id: str) -> None:
    with open_connection() as connection:
        ensure_auth_schema(connection)
        begin_write(connection)
        connection.execute("DELETE FROM erp_user_sessions WHERE id=?", (session_id,))
