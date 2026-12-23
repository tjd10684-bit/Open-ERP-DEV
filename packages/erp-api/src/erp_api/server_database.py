"""Save or show the PostgreSQL connection this server account uses. Run it on the trusted server host.

Saved connections belong to the operating-system account that runs this command, so run it as the
account that runs the API, ``auth_admin`` and the scheduled backups.
"""

from __future__ import annotations

import os
import sqlite3
from argparse import ArgumentParser
from getpass import GetPassWarning, getpass, getuser
from warnings import catch_warnings, simplefilter

from qms_common.database import WORKSPACE_ID_KEY, DatabaseError, DatabaseRegistry
from qms_common.database_adapter import connect_postgresql
from qms_common.database_targets import CredentialStoreError, PostgreSQLCredentialStore, PostgreSQLTarget

LINUX_SOCKET_FOLDER = "/var/run/postgresql"
SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


def check_database(target: PostgreSQLTarget, password: str | None) -> str:
    """Sign in once and describe the database; refuse one Open ERP cannot use."""
    try:
        connection = connect_postgresql(target, password)
    except (RuntimeError, sqlite3.Error) as error:
        hint = "" if target.uses_password else (
            f" Peer sign-in needs a PostgreSQL login named after this Linux account ({getuser()})."
        )
        raise DatabaseError(f"Could not sign in to PostgreSQL: {error}{hint}") from error
    try:
        row = connection.execute(
            "SELECT has_schema_privilege(current_schema(), 'CREATE'), "
            "(SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'), "
            "to_regclass('suite_metadata') IS NOT NULL"
        ).fetchone()
        can_create, tables, open_erp = bool(row[0]), int(row[1]), bool(row[2])
        if not can_create:
            raise DatabaseError(
                f"The login {target.username} cannot create tables in {target.database}. "
                "Make it the database owner, as the server guide shows."
            )
        if not tables:
            return "The database is empty. Open ERP starts a new workspace in it when the server first runs."
        if not open_erp:
            raise DatabaseError(
                f"{target.database} already holds {tables} {'table' if tables == 1 else 'tables'} "
                "that Open ERP did not create. Create a new, empty database for Open ERP."
            )
        identity = connection.execute(
            "SELECT value FROM suite_metadata WHERE key = ?", (WORKSPACE_ID_KEY,)
        ).fetchone()
        return f"The database holds Open ERP workspace {identity[0] if identity else '(not set up yet)'}."
    finally:
        connection.rollback()
        connection.close()


def _saved_server(registry: DatabaseRegistry, host: str, port: int, database: str, username: str):
    servers = registry.load().get("servers", [])
    assert isinstance(servers, list)
    for server in servers:
        saved = PostgreSQLTarget.from_dict(server)
        if (saved.host, saved.port, saved.database, saved.username) == (host, port, database, username):
            return saved
    return None


def _read_password(username: str) -> str:
    with catch_warnings():
        simplefilter("error", GetPassWarning)
        return getpass(f"PostgreSQL password for {username}: ")


def _warn_if_overridden() -> None:
    configured = os.environ.get("OPEN_ERP_DATABASE_PATH", "").strip()
    if configured:
        print(f"Note: OPEN_ERP_DATABASE_PATH is set, so this account still opens {configured}. Unset it to use PostgreSQL.")


def save(args) -> None:
    peer = args.peer
    host = args.host or (LINUX_SOCKET_FOLDER if peer else None)
    if host is None:
        raise ValueError("Enter the server with --host, or use --peer on the server itself.")
    registry = DatabaseRegistry()
    previous = _saved_server(registry, host, args.port, args.database, args.username)
    details = {"credential_id": previous.id} if previous is not None else {}
    target = PostgreSQLTarget(
        host, args.database, args.username, args.port, args.sslmode,
        authentication="peer" if peer else "password", **details,
    )
    password = None if peer else _read_password(target.username)
    print(check_database(target, password))
    store = PostgreSQLCredentialStore()
    try:
        if password is not None:
            store.save(target, password)
        elif previous is not None and previous.uses_password:
            store.delete(previous.id)
    except CredentialStoreError as error:
        hint = " On a Linux server, use --peer so no password needs saving." if password is not None else ""
        raise DatabaseError(f"{error}{hint}") from error
    registry.remember_server(target)
    print(f"Saved. Open ERP commands run by {getuser()} now use {target.database} on {target.host}:{target.port}.")
    print(f"Connection ID for scheduled backups: {target.id}")
    _warn_if_overridden()


def show() -> None:
    settings = DatabaseRegistry().load()
    servers = settings.get("servers", [])
    assert isinstance(servers, list)
    if not servers:
        print(f"No PostgreSQL connections are saved for {getuser()}.")
    for server in servers:
        target = PostgreSQLTarget.from_dict(server)
        selected = "*" if target.id == settings["default"] else " "
        print(
            f"{selected} {target.database} on {target.host}:{target.port} as {target.username} "
            f"({target.authentication} sign-in) - {target.id}"
        )
    default = settings["default"]
    if isinstance(default, str) and not default.startswith("postgresql:"):
        print(f"* SQLite file {default}")
    if default is not None:
        print("* marks the database this account's Open ERP commands use.")
    _warn_if_overridden()


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    saving = actions.add_parser(
        "save", help="Check a PostgreSQL connection, then save it and use it for this account.",
    )
    saving.add_argument(
        "--host", help=f"Server name or address. With --peer, the socket folder (default {LINUX_SOCKET_FOLDER}).",
    )
    saving.add_argument("--port", type=int, default=5432)
    saving.add_argument("--database", required=True)
    saving.add_argument("--username", required=True, help="PostgreSQL login.")
    saving.add_argument("--sslmode", choices=SSL_MODES, default="prefer")
    saving.add_argument(
        "--peer", action="store_true",
        help="Sign in as this Linux account through PostgreSQL's local socket, with no password to save.",
    )
    actions.add_parser("show", help="List this account's saved connections and the one in use.")
    args = parser.parse_args()
    try:
        if args.action == "save":
            save(args)
        else:
            show()
    except GetPassWarning as error:
        raise SystemExit("Run this command in an interactive terminal that can hide password input.") from error
    except (DatabaseError, ValueError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
