"""Trusted server-local bootstrap and emergency administrator recovery."""

from __future__ import annotations

from argparse import ArgumentParser
from getpass import GetPassWarning, getpass
from warnings import catch_warnings, simplefilter

from qms_common.database import DatabaseError, configure_database, get_database_target
from qms_common.database_targets import PostgreSQLTarget

from .accounts import AccountNotFound, create_first_admin, recover_admin


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--recover", action="store_true", help="Reset an existing active administrator's password.")
    args = parser.parse_args()
    try:
        target = get_database_target()
        configure_database(target)
        location = f"{target.database} on {target.host}:{target.port}" if isinstance(target, PostgreSQLTarget) else target
        print(f"Workspace database: {location}")
        username = input("Administrator username: ")
        with catch_warnings():
            simplefilter("error", GetPassWarning)
            password = getpass("Administrator password (12+ characters): ")
            confirmation = getpass("Confirm administrator password: ")
        if password != confirmation:
            raise SystemExit("Passwords do not match.")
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
