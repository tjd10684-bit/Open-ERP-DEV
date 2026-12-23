"""Trusted server-local bootstrap, administrator recovery, business roles and employee links."""

from __future__ import annotations

from argparse import ArgumentParser
from getpass import GetPassWarning, getpass
from warnings import catch_warnings, simplefilter

from qms_common.database import DatabaseError, configure_database, get_database_target
from qms_common.database_targets import PostgreSQLTarget

from .accounts import (
    AccessRole, AccountNotFound, create_first_admin, recover_admin, set_account_employee, set_account_role,
)


def _read_password(prompt: str) -> str:
    with catch_warnings():
        simplefilter("error", GetPassWarning)
        password = getpass(prompt)
        confirmation = getpass("Confirm password: ")
    if password != confirmation:
        raise SystemExit("Passwords do not match.")
    return password


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--recover", action="store_true", help="Reset an existing active administrator's password.")
    actions.add_argument(
        "--role", choices=("none", *(role.value for role in AccessRole)),
        help="Set the business role (same as desktop sign-in roles) for an existing account. "
             "Grants require a new password.",
    )
    actions.add_argument(
        "--employee", action="store_true",
        help="Link an existing account to an employee by employee number, or leave it blank to unlink. "
             "Time Tracker then opens that employee's time, and records show the employee's name.",
    )
    args = parser.parse_args()
    try:
        target = get_database_target()
        configure_database(target)
        location = f"{target.database} on {target.host}:{target.port}" if isinstance(target, PostgreSQLTarget) else target
        print(f"Workspace database: {location}")
        if args.role is not None:
            username = input("Account username: ")
            role = None if args.role == "none" else AccessRole(args.role)
            password = _read_password("New account password (12+ characters): ") if role is not None else None
            username = set_account_role(username, role, password=password)
            print(f"Set the business role for '{username}' to {args.role}.")
            return
        if args.employee:
            username = input("Account username: ")
            number = input("Employee number (blank to unlink): ")
            username, name = set_account_employee(username, number)
            print(f"Linked '{username}' to employee {name}." if name else f"Unlinked '{username}' from its employee.")
            print("The account was signed out everywhere; the change applies when it signs in again.")
            return
        username = input("Administrator username: ")
        password = _read_password("Administrator password (12+ characters): ")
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
