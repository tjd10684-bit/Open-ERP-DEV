"""Trusted server-local bootstrap, administrator recovery, business roles and employee links."""

from __future__ import annotations

import sys
from argparse import ArgumentParser
from getpass import GetPassWarning, getpass
from warnings import catch_warnings, simplefilter

from qms_common.database import DatabaseError, configure_database, get_database_target
from qms_common.database_targets import PostgreSQLTarget

from .accounts import (
    AccountNotFound, create_first_admin, recover_admin, resolve_role_ids, set_account_employee, set_account_roles,
)


def _read_answer() -> str:
    line = sys.stdin.readline()
    if not line:
        raise SystemExit("Standard input ended before every answer was given.")
    return line.removesuffix("\n").removesuffix("\r")


def _read_password(prompt: str, piped: bool = False) -> str:
    if piped:
        return _read_answer()
    with catch_warnings():
        simplefilter("error", GetPassWarning)
        password = getpass(prompt)
        confirmation = getpass("Confirm password: ")
    if password != confirmation:
        raise SystemExit("Passwords do not match.")
    return password


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--answers-stdin", action="store_true",
        help="Read the answers from standard input, one per line and without prompts: the username, then the "
             "password (once, unconfirmed) or the employee number. For setup tools that have already asked for "
             "them and confirmed the password.",
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--recover", action="store_true", help="Reset an existing active administrator's password.")
    actions.add_argument(
        "--role", action="append", metavar="ROLE",
        help="Set the business roles (the same roles as desktop Users & Permissions) of an existing account: "
             "a role id or name such as admin, office or shop_floor. Repeat it to give several roles; "
             "'none' removes them all. Giving roles requires a new password.",
    )
    actions.add_argument(
        "--employee", action="store_true",
        help="Link an existing account to an employee by employee number, or leave it blank to unlink. "
             "Time Tracker then opens that employee's time, and records show the employee's name.",
    )
    args = parser.parse_args()
    piped = args.answers_stdin

    def ask(prompt: str) -> str:
        return _read_answer() if piped else input(prompt)

    try:
        target = get_database_target()
        configure_database(target)
        location = f"{target.database} on {target.host}:{target.port}" if isinstance(target, PostgreSQLTarget) else target
        print(f"Workspace database: {location}")
        if args.role is not None:
            values = [value for value in args.role if value.strip().casefold() != "none"]
            if values and len(values) != len(args.role):
                raise SystemExit("Use --role none on its own to remove every role.")
            role_ids = resolve_role_ids(values)
            username = ask("Account username: ")
            password = _read_password("New account password (12+ characters): ", piped) if role_ids else None
            username = set_account_roles(username, role_ids, password=password)
            print(f"Set the business roles for '{username}' to {', '.join(role_ids) or 'none'}.")
            return
        if args.employee:
            username = ask("Account username: ")
            number = ask("Employee number (blank to unlink): ")
            username, name = set_account_employee(username, number)
            print(f"Linked '{username}' to employee {name}." if name else f"Unlinked '{username}' from its employee.")
            print("The account was signed out everywhere; the change applies when it signs in again.")
            return
        username = ask("Administrator username: ")
        password = _read_password("Administrator password (12+ characters): ", piped)
        if args.recover:
            recover_admin(username, password)
            print("Administrator password reset. Previous sessions were revoked.")
        else:
            account = create_first_admin(username, password)
            print(f"Created the initial administrator account '{account.username}'.")
    except GetPassWarning as error:
        raise SystemExit("Run this command in an interactive terminal that can hide password input.") from error
    except (AccountNotFound, DatabaseError, ValueError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
