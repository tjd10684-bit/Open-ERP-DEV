"""Employee-number sign-in and per-module permissions.

This is a convenience guard that keeps each person's sidebar to the modules they use. It is not
security: anyone who can reach the shared SQLite file can read or change it directly.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from employee_registry.persistence import ensure_schema as ensure_employee_schema
from qms_common.database import (
    DatabaseError,
    begin_write,
    connect_existing,
    initialize_database,
    open_connection,
    record_schema_version,
    schema_setup,
    table_names,
)
from qms_common.database_adapter import PostgreSQLConnection

from .module_catalog import MODULES

logger = logging.getLogger(__name__)

ADMIN_PERMISSION = "access_admin"
SCHEDULE_FULL_PERMISSION = "master_schedule_full"
EXTRA_PERMISSION_LABELS = {
    SCHEDULE_FULL_PERMISSION: "Master Schedule - Schedule and Blankets tabs (prices, billing)",
    ADMIN_PERMISSION: "Users & Permissions (administrator)",
}

ADMIN_ROLE = "admin"
OFFICE_ROLE = "office"
SHOP_FLOOR_ROLE = "shop_floor"
SHOP_FLOOR_PERMISSIONS = frozenset({"master_schedule", "inspection_front_end", "job_traveler", "time_tracker"})
INBOX_SCREENS = ("customer_registry", "part_builder", "po_builder", "job_traveler")
INBOX_NEEDS_SCREENS = "Needs access to Contact Registry, Part Builder, PO Builder and Job Builder."

TABLES = (
    "access_settings",
    "access_roles",
    "access_role_permissions",
    "access_employee_roles",
    "access_employee_overrides",
)
_ENABLED_KEY = "sign_in_enabled"
_SEEDED_KEY = "roles_seeded"


class AccessDenied(ValueError):
    """The entered employee number cannot open this database."""


@dataclass(frozen=True)
class Access:
    """Who is signed in and what they may open. ``permissions=None`` means everything."""

    employee_name: str = ""
    permissions: frozenset[str] | None = None
    employee_id: str = ""

    def allows(self, permission: str) -> bool:
        return self.permissions is None or permission in self.permissions

    def module_allowed(self, module_id: str) -> bool:
        if module_id == "master_schedule":
            return self.allows("master_schedule") or self.allows(SCHEDULE_FULL_PERMISSION)
        return self.allows(module_id)

    @property
    def schedule_limited(self) -> bool:
        return not self.allows(SCHEDULE_FULL_PERMISSION)

    @property
    def own_time_only(self) -> str:
        """Employee id Time Tracker is locked to, or "" when every employee's time is open."""
        return "" if self.allows(ADMIN_PERMISSION) else self.employee_id


FULL_ACCESS = Access()


@dataclass
class Role:
    name: str
    permissions: set[str] = field(default_factory=set)
    role_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass
class AccessConfig:
    enabled: bool = False
    roles: list[Role] = field(default_factory=list)
    # employee id -> role id
    employee_roles: dict[str, str] = field(default_factory=dict)
    # employee id -> {permission: allowed}; entries override the role.
    overrides: dict[str, dict[str, bool]] = field(default_factory=dict)

    def role(self, role_id: str | None) -> Role | None:
        return next((role for role in self.roles if role.role_id == role_id), None)

    def permissions_for(self, employee_id: str) -> set[str] | None:
        """Effective permissions, or None when the employee has no role."""
        role = self.role(self.employee_roles.get(employee_id))
        if role is None:
            return None
        allowed = set(role.permissions)
        for permission, granted in self.overrides.get(employee_id, {}).items():
            if granted:
                allowed.add(permission)
            else:
                allowed.discard(permission)
        return allowed


def all_permissions() -> list[tuple[str, str]]:
    """Every permission key with its label, in sidebar order."""
    result: list[tuple[str, str]] = []
    for entry in MODULES:
        label = "Master Schedule - Calendar and Board tabs" if entry.module_id == "master_schedule" else entry.label
        result.append((entry.module_id, label))
        if entry.module_id == "master_schedule":
            result.append((SCHEDULE_FULL_PERMISSION, EXTRA_PERMISSION_LABELS[SCHEDULE_FULL_PERMISSION]))
    result.append((ADMIN_PERMISSION, EXTRA_PERMISSION_LABELS[ADMIN_PERMISSION]))
    return result


def _default_roles() -> list[Role]:
    everything = {key for key, _label in all_permissions()}
    return [
        Role("Admin", set(everything), ADMIN_ROLE),
        Role("Office", everything - {ADMIN_PERMISSION}, OFFICE_ROLE),
        Role("Shop Floor", set(SHOP_FLOOR_PERMISSIONS), SHOP_FLOOR_ROLE),
    ]


BUILT_IN_ROLE_IDS = (ADMIN_ROLE, OFFICE_ROLE, SHOP_FLOOR_ROLE)


def built_in_role_access(role_id: str, employee_name: str = "") -> Access:
    """Desktop access for a built-in role, as granted to a server account.

    This only shapes the desktop; the server enforces the same role on every request.
    """
    role = next((role for role in _default_roles() if role.role_id == role_id), None)
    if role is None:
        raise ValueError(f"Unknown role: {role_id}")
    return Access(employee_name, frozenset(role.permissions))


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_employee_schema(connection)
    connection.execute("CREATE TABLE IF NOT EXISTS access_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS access_roles "
        "(id TEXT PRIMARY KEY, name TEXT NOT NULL CHECK (length(trim(name)) > 0))"
    )
    # PostgreSQL has no NOCASE collation; LOWER() keeps role names unique regardless of case there too.
    name_key = "LOWER(name)" if isinstance(connection, PostgreSQLConnection) else "name COLLATE NOCASE"
    connection.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS access_roles_name_idx ON access_roles ({name_key})")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS access_role_permissions "
        "(role_id TEXT NOT NULL, permission TEXT NOT NULL, PRIMARY KEY (role_id, permission))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS access_employee_roles (employee_id TEXT PRIMARY KEY, role_id TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS access_employee_overrides (employee_id TEXT NOT NULL, permission TEXT NOT NULL, "
        "allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)), PRIMARY KEY (employee_id, permission))"
    )
    seeded = connection.execute("SELECT 1 FROM access_settings WHERE key=?", (_SEEDED_KEY,)).fetchone()
    if seeded is None:
        if connection.execute("SELECT COUNT(*) FROM access_roles").fetchone()[0] == 0:
            _write_roles(connection, _default_roles())
        connection.execute("INSERT INTO access_settings (key, value) VALUES (?, '1')", (_SEEDED_KEY,))
    record_schema_version(connection, "access", 1)


def _write_roles(connection: sqlite3.Connection, roles: list[Role]) -> None:
    connection.execute("DELETE FROM access_role_permissions")
    connection.execute("DELETE FROM access_roles")
    for role in roles:
        connection.execute("INSERT INTO access_roles (id, name) VALUES (?, ?)", (role.role_id, role.name.strip()))
        connection.executemany(
            "INSERT INTO access_role_permissions (role_id, permission) VALUES (?, ?)",
            [(role.role_id, permission) for permission in sorted(role.permissions)],
        )


def _read_config(connection: sqlite3.Connection) -> AccessConfig:
    enabled = connection.execute("SELECT value FROM access_settings WHERE key=?", (_ENABLED_KEY,)).fetchone()
    roles = {
        row[0]: Role(row[1], set(), row[0])
        for row in connection.execute("SELECT id, name FROM access_roles ORDER BY LOWER(name), name")
    }
    for role_id, permission in connection.execute("SELECT role_id, permission FROM access_role_permissions"):
        if role_id in roles:
            roles[role_id].permissions.add(permission)
    overrides: dict[str, dict[str, bool]] = {}
    for employee_id, permission, allowed in connection.execute(
        "SELECT employee_id, permission, allowed FROM access_employee_overrides"
    ):
        overrides.setdefault(employee_id, {})[permission] = bool(allowed)
    return AccessConfig(
        enabled=enabled is not None and enabled[0] == "1",
        roles=list(roles.values()),
        employee_roles={row[0]: row[1] for row in connection.execute(
            "SELECT employee_id, role_id FROM access_employee_roles"
        ) if row[1] in roles},
        overrides=overrides,
    )


def _sign_in_employees(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    """Active employees who have an employee number: (id, name)."""
    return [(row[0], row[1]) for row in connection.execute(
        "SELECT id, name FROM employees WHERE active=1 AND trim(employee_number)<>''"
    )]


def has_admin(config: AccessConfig, employees: list[tuple[str, str]]) -> bool:
    return any(ADMIN_PERMISSION in (config.permissions_for(employee_id) or ()) for employee_id, _name in employees)


def validate(config: AccessConfig, employees: list[tuple[str, str]]) -> None:
    names = [role.name.strip().casefold() for role in config.roles]
    if any(not name for name in names):
        raise ValueError("Every role needs a name.")
    if len(set(names)) != len(names):
        raise ValueError("Role names must be different.")
    role_ids = {role.role_id for role in config.roles}
    if any(role_id not in role_ids for role_id in config.employee_roles.values()):
        raise ValueError("An employee is assigned to a role that no longer exists.")
    if config.enabled and not has_admin(config, employees):
        raise ValueError(
            "At least one active employee with an employee number must keep Users & Permissions access "
            "while sign-in is on; otherwise nobody could change these settings."
        )


class AccessStore:
    @staticmethod
    def load() -> AccessConfig:
        with open_connection() as connection:
            ensure_schema(connection)
            return _read_config(connection)

    @staticmethod
    def save(config: AccessConfig) -> None:
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                validate(config, _sign_in_employees(connection))
                connection.execute(
                    "INSERT INTO access_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (_ENABLED_KEY, "1" if config.enabled else "0"),
                )
                _write_roles(connection, config.roles)
                connection.execute("DELETE FROM access_employee_roles")
                connection.executemany(
                    "INSERT INTO access_employee_roles (employee_id, role_id) VALUES (?, ?)",
                    sorted(config.employee_roles.items()),
                )
                connection.execute("DELETE FROM access_employee_overrides")
                connection.executemany(
                    "INSERT INTO access_employee_overrides (employee_id, permission, allowed) VALUES (?, ?, ?)",
                    [(employee_id, permission, int(allowed))
                     for employee_id, entries in sorted(config.overrides.items())
                     for permission, allowed in sorted(entries.items())],
                )
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save permissions: {error}") from error


def sign_in(path: str | Path, employee_number: str) -> Access:
    """Check an employee number against ``path`` before any module is built.

    Reads without changing the schema; a database that has never turned sign-in on opens with
    full access. Raises ``AccessDenied`` with a message for the person at the picker.
    """
    connection = connect_existing(path, mode="ro")
    try:
        tables = table_names(connection)
        if not {*TABLES, "employees"}.issubset(tables):
            return FULL_ACCESS
        config = _read_config(connection)
        if not config.enabled:
            return FULL_ACCESS
        if not has_admin(config, _sign_in_employees(connection)):
            # An admin was deactivated or lost their number in Employee Registry. Opening fully
            # (and saying so in the log) beats locking everyone out of the database.
            logger.warning("Sign-in is on but no active employee has Users & Permissions access; opening fully")
            return FULL_ACCESS
        number = employee_number.strip()
        if not number:
            raise AccessDenied("Enter your employee number to open this database.")
        employee = connection.execute(
            "SELECT id, name FROM employees WHERE active=1 AND employee_number=? COLLATE NOCASE",
            (number,),
        ).fetchone()
        if employee is None:
            raise AccessDenied(f"Employee number {number} was not found, or that employee is inactive.")
        permissions = config.permissions_for(employee[0])
        if permissions is None:
            raise AccessDenied(f"{employee[1]} has no Open ERP role yet. Ask an administrator to assign one.")
        access = Access(employee[1], frozenset(permissions), employee[0])
        if not any(access.module_allowed(key) for key, _label in all_permissions() if key != ADMIN_PERMISSION):
            raise AccessDenied(f"{employee[1]}'s permissions do not include any modules.")
        return access
    finally:
        connection.close()
