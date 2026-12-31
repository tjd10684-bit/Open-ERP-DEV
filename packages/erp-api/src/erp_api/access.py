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
# Everyone's time and quote follow-ups; without it a person sees only their own.
ALL_EMPLOYEES_PERMISSION = "all_employees"
# Server workspaces only: without it the server blanks prices, costs and contact details, and opens
# only PRICE_FREE_SCREENS.
PRICES_PERMISSION = "see_prices"
# Server workspaces only: without it the server refuses every change, so the role only views.
CHANGES_PERMISSION = "make_changes"
EXTRA_PERMISSION_LABELS = {
    SCHEDULE_FULL_PERMISSION: "Master Schedule - Schedule and Blankets tabs (prices, billing)",
    ALL_EMPLOYEES_PERMISSION: "Everyone's time and quote follow-ups (otherwise only their own)",
    PRICES_PERMISSION: "Prices, costs and contact details (server)",
    CHANGES_PERMISSION: "Make changes (server; without it the role can only view)",
    ADMIN_PERMISSION: "Users & Permissions (administrator)",
}

ADMIN_ROLE = "admin"
OFFICE_ROLE = "office"
SHOP_FLOOR_ROLE = "shop_floor"
# Screens whose every server route says what to blank (server_routes.NO_PRICE_VIEWS); the server
# refuses to start otherwise. A role without PRICES_PERMISSION opens only these on a server.
PRICE_FREE_SCREENS = frozenset({"master_schedule", "inspection_front_end", "job_traveler", "time_tracker"})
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
# Present once the roles carry the version 2 permissions (all_employees, see_prices, make_changes).
_PERMISSIONS_KEY = "role_permissions"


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
        """Employee id Time Tracker and quote follow-ups are locked to, or "" when everyone's are open."""
        return "" if self.allows(ALL_EMPLOYEES_PERMISSION) else self.employee_id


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
    # employee id -> role ids; a person gets everything any of their roles allows.
    employee_roles: dict[str, set[str]] = field(default_factory=dict)
    # employee id -> {permission: allowed}; entries override the roles.
    overrides: dict[str, dict[str, bool]] = field(default_factory=dict)

    def role(self, role_id: str | None) -> Role | None:
        return next((role for role in self.roles if role.role_id == role_id), None)

    def roles_for(self, employee_id: str) -> list[Role]:
        """The employee's roles in name order."""
        held = self.employee_roles.get(employee_id, set())
        return [role for role in sorted(self.roles, key=lambda role: role.name.casefold()) if role.role_id in held]

    def permissions_for(self, employee_id: str) -> set[str] | None:
        """Effective permissions, or None when the employee has no role."""
        roles = self.roles_for(employee_id)
        if not roles:
            return None
        allowed = set().union(*(role.permissions for role in roles))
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
    for permission in (ALL_EMPLOYEES_PERMISSION, PRICES_PERMISSION, CHANGES_PERMISSION, ADMIN_PERMISSION):
        result.append((permission, EXTRA_PERMISSION_LABELS[permission]))
    return result


@dataclass(frozen=True)
class RoleTemplate:
    """A standard starting role. A shop adds it as an ordinary role and can then change it freely."""

    role_id: str
    name: str
    description: str
    permissions: frozenset[str]

    def role(self) -> Role:
        return Role(self.name, set(self.permissions), self.role_id)


def _templates() -> tuple[RoleTemplate, ...]:
    everything = frozenset(key for key, _label in all_permissions())
    every_screen = frozenset(entry.module_id for entry in MODULES) | {SCHEDULE_FULL_PERMISSION}
    office = {PRICES_PERMISSION, CHANGES_PERMISSION, "master_schedule", "time_tracker"}

    def template(role_id: str, name: str, description: str, permissions: set[str]) -> RoleTemplate:
        return RoleTemplate(role_id, name, description, frozenset(permissions))

    return (
        template(ADMIN_ROLE, "Admin", "Everything, including Users & Permissions.", set(everything)),
        template(OFFICE_ROLE, "Office", "Every screen, but only their own time and not Users & Permissions.",
                 set(everything - {ADMIN_PERMISSION, ALL_EMPLOYEES_PERMISSION})),
        template(SHOP_FLOOR_ROLE, "Shop Floor",
                 "Schedule calendar and board, Job Builder, Quality Builder and their own time; no prices.",
                 set(PRICE_FREE_SCREENS) | {CHANGES_PERMISSION}),
        template("estimating", "Estimating & Sales", "Contacts, parts, quotes, customer POs, sales and forecasts.",
                 office | {"customer_registry", "part_builder", "quote_builder", "po_builder", "sales",
                           "crystal_ball", SCHEDULE_FULL_PERMISSION}),
        template("supervisor", "Production Supervisor",
                 "Runs the floor: jobs, inspection, materials, tooling and everyone's time.",
                 office | {ALL_EMPLOYEES_PERMISSION, "job_traveler", "inspection_front_end", "material_planner",
                           "part_builder", "tooling_library", "material_certificates", "metrology_library"}),
        template("quality", "Quality", "Inspection, gauges and calibration, and material certificates.",
                 office | {"job_traveler", "inspection_front_end", "metrology_library", "material_certificates"}),
        template("accounting", "Accounting", "Invoices, expenses, finance, sales and everyone's time.",
                 office | {ALL_EMPLOYEES_PERMISSION, "invoicing", "expense_tracker", "finance", "sales",
                           "customer_registry", "po_builder", SCHEDULE_FULL_PERMISSION}),
        template("engineering", "Engineering / Programming",
                 "Parts, tooling, materials and gauges for planning and programming jobs.",
                 office | {"part_builder", "job_traveler", "inspection_front_end", "tooling_library",
                           "material_certificates", "metrology_library"}),
        template("shipping", "Shipping & Receiving",
                 "Ships finished jobs and receives material and its certificates; needs contact details.",
                 office | {"job_traveler", "inspection_front_end", "material_certificates", "customer_registry"}),
        template("hr", "Human Resources", "Employee records and everyone's time.",
                 {PRICES_PERMISSION, CHANGES_PERMISSION, ALL_EMPLOYEES_PERMISSION, "employee_registry",
                  "time_tracker"}),
        template("auditor", "Auditor (view only)",
                 "Sees every screen, price and person on the server but cannot change anything.",
                 set(every_screen) | {PRICES_PERMISSION, ALL_EMPLOYEES_PERMISSION}),
    )


ROLE_TEMPLATES = _templates()


def role_template(role_id: str) -> RoleTemplate | None:
    return next((template for template in ROLE_TEMPLATES if template.role_id == role_id), None)


def _default_roles() -> list[Role]:
    return [template.role() for template in ROLE_TEMPLATES]


def access_from_permissions(permissions: frozenset[str] | set[str], employee_name: str = "",
                            employee_id: str = "") -> Access:
    """Desktop access for a server account's effective permissions.

    This only shapes the desktop; the server enforces the same permissions on every request.
    """
    return Access(employee_name, frozenset(permissions), employee_id)


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_employee_schema(connection)
    version_row = connection.execute("SELECT version FROM schema_migrations WHERE module='access'").fetchone()
    upgrading = (version_row is None or version_row[0] < 2) and "access_employee_roles" in table_names(connection)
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
    if upgrading:
        _allow_several_roles(connection)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS access_employee_roles "
        "(employee_id TEXT NOT NULL, role_id TEXT NOT NULL, PRIMARY KEY (employee_id, role_id))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS access_employee_overrides (employee_id TEXT NOT NULL, permission TEXT NOT NULL, "
        "allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)), PRIMARY KEY (employee_id, permission))"
    )
    seeded = connection.execute("SELECT 1 FROM access_settings WHERE key=?", (_SEEDED_KEY,)).fetchone()
    if seeded is None:
        if connection.execute("SELECT COUNT(*) FROM access_roles").fetchone()[0] == 0:
            write_roles(connection, _default_roles())
            connection.execute("INSERT INTO access_settings (key, value) VALUES (?, '2')", (_PERMISSIONS_KEY,))
        connection.execute("INSERT INTO access_settings (key, value) VALUES (?, '1')", (_SEEDED_KEY,))
    upgrade_roles(connection)
    record_schema_version(connection, "access", 2)


def upgrade_roles(connection: sqlite3.Connection) -> None:
    """Bring roles saved before version 2, or restored from a snapshot taken then, up to date."""
    if connection.execute("SELECT 1 FROM access_settings WHERE key=?", (_PERMISSIONS_KEY,)).fetchone() is None:
        _upgrade_role_permissions(connection)
        connection.execute("INSERT INTO access_settings (key, value) VALUES (?, '2')", (_PERMISSIONS_KEY,))


def _allow_several_roles(connection: sqlite3.Connection) -> None:
    """Version 1 kept one role per person (employee_id was the key); version 2 keys on both ids.

    The table keeps its name so an older Open ERP still finds it, then stops on the newer schema version
    instead of opening with sign-in switched off."""
    connection.execute(
        "CREATE TABLE access_employee_roles_v2 "
        "(employee_id TEXT NOT NULL, role_id TEXT NOT NULL, PRIMARY KEY (employee_id, role_id))"
    )
    connection.execute(
        "INSERT INTO access_employee_roles_v2 (employee_id, role_id) "
        "SELECT employee_id, role_id FROM access_employee_roles"
    )
    connection.execute("DROP TABLE access_employee_roles")
    connection.execute("ALTER TABLE access_employee_roles_v2 RENAME TO access_employee_roles")


def _upgraded_permissions(permissions: set[str]) -> set[str]:
    """New permissions a version 1 role gets so it keeps working as before."""
    added = {CHANGES_PERMISSION}
    if SCHEDULE_FULL_PERMISSION in permissions:
        added.add(PRICES_PERMISSION)
    if ADMIN_PERMISSION in permissions:
        added.add(ALL_EMPLOYEES_PERMISSION)
    return added


def _upgrade_role_permissions(connection: sqlite3.Connection) -> None:
    """Give version 1 roles the new permissions that keep their old behaviour, then add missing templates."""
    rows = connection.execute("SELECT role_id, permission FROM access_role_permissions").fetchall()
    held: dict[str, set[str]] = {}
    for role_id, permission in rows:
        held.setdefault(role_id, set()).add(permission)
    names: dict[str, str] = {row[0]: row[1] for row in connection.execute("SELECT id, name FROM access_roles")}
    connection.executemany(
        "INSERT INTO access_role_permissions (role_id, permission) VALUES (?, ?) "
        "ON CONFLICT(role_id, permission) DO NOTHING",
        [(role_id, permission) for role_id in sorted(names)
         for permission in sorted(_upgraded_permissions(held.get(role_id, set())))],
    )
    taken = {name.casefold() for name in names.values()}
    for template in ROLE_TEMPLATES:
        if template.role_id not in names and template.name.casefold() not in taken:
            _insert_role(connection, template.role())


def _insert_role(connection: sqlite3.Connection, role: Role) -> None:
    connection.execute("INSERT INTO access_roles (id, name) VALUES (?, ?)", (role.role_id, role.name.strip()))
    connection.executemany(
        "INSERT INTO access_role_permissions (role_id, permission) VALUES (?, ?)",
        [(role.role_id, permission) for permission in sorted(role.permissions)],
    )


def write_roles(connection: sqlite3.Connection, roles: list[Role]) -> None:
    connection.execute("DELETE FROM access_role_permissions")
    connection.execute("DELETE FROM access_roles")
    for role in roles:
        _insert_role(connection, role)


def _read_config(connection: sqlite3.Connection) -> AccessConfig:
    enabled = connection.execute("SELECT value FROM access_settings WHERE key=?", (_ENABLED_KEY,)).fetchone()
    roles = {
        row[0]: Role(row[1], set(), row[0])
        for row in connection.execute("SELECT id, name FROM access_roles ORDER BY LOWER(name), name")
    }
    for role_id, permission in connection.execute("SELECT role_id, permission FROM access_role_permissions"):
        if role_id in roles:
            roles[role_id].permissions.add(permission)
    if connection.execute("SELECT 1 FROM access_settings WHERE key=?", (_PERMISSIONS_KEY,)).fetchone() is None:
        # Signing in reads without upgrading; treat older roles as upgrade_roles() will leave them.
        for role in roles.values():
            role.permissions |= _upgraded_permissions(role.permissions)
    employee_roles: dict[str, set[str]] = {}
    for employee_id, role_id in connection.execute("SELECT employee_id, role_id FROM access_employee_roles"):
        if role_id in roles:
            employee_roles.setdefault(employee_id, set()).add(role_id)
    overrides: dict[str, dict[str, bool]] = {}
    for employee_id, permission, allowed in connection.execute(
        "SELECT employee_id, permission, allowed FROM access_employee_overrides"
    ):
        overrides.setdefault(employee_id, {})[permission] = bool(allowed)
    return AccessConfig(
        enabled=enabled is not None and enabled[0] == "1",
        roles=list(roles.values()),
        employee_roles=employee_roles,
        overrides=overrides,
    )


def _sign_in_employees(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    """Active employees who have an employee number: (id, name)."""
    return [(row[0], row[1]) for row in connection.execute(
        "SELECT id, name FROM employees WHERE active=1 AND trim(employee_number)<>''"
    )]


def has_admin(config: AccessConfig, employees: list[tuple[str, str]]) -> bool:
    return any(ADMIN_PERMISSION in (config.permissions_for(employee_id) or ()) for employee_id, _name in employees)


def validate_roles(roles: list[Role]) -> None:
    names = [role.name.strip().casefold() for role in roles]
    if any(not name for name in names):
        raise ValueError("Every role needs a name.")
    if any(len(role.name.strip()) > 100 for role in roles):
        raise ValueError("Role names have at most 100 characters.")
    if len(set(names)) != len(names):
        raise ValueError("Role names must be different.")
    role_ids = [role.role_id for role in roles]
    if any(not role_id or len(role_id) > 128 or "\0" in role_id for role_id in role_ids):
        raise ValueError("Every role needs an id of at most 128 characters.")
    if len(set(role_ids)) != len(role_ids):
        raise ValueError("Two roles have the same id.")


def validate(config: AccessConfig, employees: list[tuple[str, str]]) -> None:
    validate_roles(config.roles)
    role_ids = {role.role_id for role in config.roles}
    if any(role_id not in role_ids for held in config.employee_roles.values() for role_id in held):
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
                write_roles(connection, config.roles)
                connection.execute("DELETE FROM access_employee_roles")
                connection.executemany(
                    "INSERT INTO access_employee_roles (employee_id, role_id) VALUES (?, ?)",
                    [(employee_id, role_id) for employee_id, held in sorted(config.employee_roles.items())
                     for role_id in sorted(held)],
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
