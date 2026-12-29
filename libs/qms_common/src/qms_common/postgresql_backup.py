"""Write a compressed PostgreSQL recovery snapshot from a saved Open ERP connection."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .database import DatabaseError, DatabaseRegistry, SnapshotPublication, publish_snapshot
from .database_targets import CredentialStoreError, PostgreSQLCredentialStore, PostgreSQLTarget

PO_SNAPSHOT_TIMEOUT = 120


class PostgreSQLBackupError(DatabaseError):
    """The PostgreSQL recovery archive could not be created."""


def _pg_dump() -> str:
    configured = os.environ.get("OPEN_ERP_PG_DUMP")
    if configured:
        path = Path(configured)
        if not path.is_absolute() or not path.is_file():
            raise PostgreSQLBackupError("OPEN_ERP_PG_DUMP must point to the installed pg_dump executable.")
        return str(path)
    executable = shutil.which("pg_dump")
    if executable is None:
        raise PostgreSQLBackupError("Install pg_dump on the API host or set OPEN_ERP_PG_DUMP to its full path.")
    return executable


def pg_restore_executable() -> Path:
    executable = Path(_pg_dump()).with_name("pg_restore.exe" if os.name == "nt" else "pg_restore")
    if not executable.is_file():
        raise PostgreSQLBackupError("Install the matching pg_restore beside pg_dump on the API host.")
    return executable


def verify_postgresql_snapshot(archive: Path) -> None:
    """Read the entire custom archive through pg_restore, without executing SQL or connecting."""
    result = subprocess.run(
        [str(pg_restore_executable()), "--exit-on-error", "--file", os.devnull, str(archive)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", timeout=1800,
    )
    if result.returncode:
        raise PostgreSQLBackupError(f"pg_restore could not read the restored database: {result.stderr.strip()}")


def create_postgresql_snapshot(
    target: PostgreSQLTarget, *, timeout: int = PO_SNAPSHOT_TIMEOUT, publication: SnapshotPublication | None = None,
) -> Path:
    """Dump the selected database to the configured backup folder on this host."""
    location = Path(os.environ.get("OPEN_ERP_POSTGRES_BACKUP_DIR", "")).expanduser()
    if not location.is_absolute() or not location.is_dir():
        raise PostgreSQLBackupError(
            "Set OPEN_ERP_POSTGRES_BACKUP_DIR to an existing absolute backup folder on this host."
        )
    executable = _pg_dump()
    password = None
    if target.uses_password:
        try:
            password = PostgreSQLCredentialStore().load(target.credential_id)
        except CredentialStoreError as error:
            raise PostgreSQLBackupError(str(error)) from error
        if not password:
            raise PostgreSQLBackupError("The PostgreSQL password is not available in this account's credential vault.")
    environment = {name: value for name, value in os.environ.items() if name.upper() != "PGPASSWORD"}
    if password:
        environment["PGPASSWORD"] = password

    from psycopg.conninfo import make_conninfo

    conninfo = make_conninfo(
        host=target.host, port=target.port, dbname=target.database, user=target.username,
        sslmode=target.sslmode, connect_timeout=10,
    )
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive = location / f"open-erp-{timestamp}-{uuid4().hex}.dump"
    try:
        with TemporaryDirectory(prefix=".open-erp-dump-", dir=location) as staging:
            partial = Path(staging) / archive.name
            result = subprocess.run(
                [executable, "--format=custom", "--no-password", "--lock-wait-timeout=5s",
                 f"--dbname={conninfo}", f"--file={partial}"],
                env=environment,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                timeout=timeout,
            )
            if result.returncode:
                details = result.stderr.strip()
                if password:
                    details = details.replace(password, "[redacted]")
                raise PostgreSQLBackupError(f"pg_dump failed (exit {result.returncode}): {details}")
            with partial.open("r+b") as output:
                if output.read(5) != b"PGDMP" or output.seek(0, os.SEEK_END) <= 5:
                    raise PostgreSQLBackupError("pg_dump did not write a valid custom archive.")
                os.fsync(output.fileno())
            publish_snapshot(partial, archive, publication)
    except subprocess.TimeoutExpired as error:
        raise PostgreSQLBackupError(f"pg_dump did not finish within {timeout} seconds.") from error
    except OSError as error:
        raise PostgreSQLBackupError(f"Could not write the PostgreSQL recovery snapshot: {error}") from error
    return archive


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connection", required=True, help="credential_id of a saved PostgreSQL connection.")
    args = parser.parse_args()
    try:
        servers = DatabaseRegistry().load().get("servers", [])
        assert isinstance(servers, list)
        target = next(
            (PostgreSQLTarget.from_dict(server) for server in servers if server["credential_id"] == args.connection),
            None,
        )
        if target is None:
            raise DatabaseError("The specified PostgreSQL connection is not saved for this OS account.")
        archive = create_postgresql_snapshot(target, timeout=1800)
    except DatabaseError as error:
        parser.exit(1, f"PostgreSQL backup failed: {error}\n")
    print(archive)


if __name__ == "__main__":
    main()
