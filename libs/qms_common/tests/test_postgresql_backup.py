import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict

from qms_common import postgresql_backup as backup
from qms_common.database import DatabaseError
from qms_common.database_targets import PostgreSQLTarget


@pytest.fixture
def configured_backup(tmp_path, monkeypatch):
    executable = tmp_path / "PostgreSQL Tools" / "pg_dump.exe"
    executable.parent.mkdir()
    executable.touch()
    destination = tmp_path / "archives"
    destination.mkdir()
    monkeypatch.setenv("OPEN_ERP_PG_DUMP", str(executable))
    monkeypatch.setenv("OPEN_ERP_POSTGRES_BACKUP_DIR", str(destination))
    monkeypatch.setenv("PGPASSWORD", "parent-value")
    monkeypatch.setattr(backup.PostgreSQLCredentialStore, "load", lambda self, key: "test-vault-password")
    return executable, destination


@pytest.mark.parametrize("commit", [True, False])
def test_dump_uses_selected_target_and_only_keeps_committed_archive(configured_backup, monkeypatch, commit):
    executable, destination = configured_backup
    target = PostgreSQLTarget("erp-host", "weird db='name'", "backup_account", 55432, "require")

    def run(args, *, env, **kwargs):
        assert args[0] == str(executable)
        assert "--no-password" in args
        assert "--format=custom" in args
        options = dict(arg[2:].split("=", 1) for arg in args[1:] if "=" in arg)
        connection = conninfo_to_dict(options["dbname"])
        assert (connection["host"], connection["dbname"], connection["user"]) == (
            target.host, target.database, target.username,
        )
        assert connection["port"] == str(target.port) and connection["sslmode"] == target.sslmode
        assert "test-vault-password" not in str(args)
        assert env["PGPASSWORD"] == "test-vault-password"
        Path(options["file"]).write_bytes(b"PGDMP custom archive")
        assert not list(destination.glob("*.dump"))
        return subprocess.CompletedProcess(args, 0, stderr="")

    monkeypatch.setattr(backup.subprocess, "run", run)

    @contextmanager
    def publication(name):
        assert not list(destination.glob("*.dump"))
        yield
        assert (destination / name).read_bytes() == b"PGDMP custom archive"
        if not commit:
            raise DatabaseError("test audit commit failure")

    if commit:
        archive = backup.create_postgresql_snapshot(target, publication=publication)
        assert list(destination.iterdir()) == [archive]
    else:
        with pytest.raises(DatabaseError, match="test audit commit failure"):
            backup.create_postgresql_snapshot(target, publication=publication)
        assert list(destination.iterdir()) == []
    assert os.environ["PGPASSWORD"] == "parent-value"


def test_peer_dump_signs_in_as_this_account_without_any_password(configured_backup, monkeypatch):
    _, destination = configured_backup
    monkeypatch.setattr(
        backup.PostgreSQLCredentialStore, "load",
        lambda *_args: pytest.fail("Peer backups must not use the credential vault"),
    )
    target = PostgreSQLTarget("/var/run/postgresql", "open_erp", "openerp", authentication="peer")
    exit_codes = [1, 0]

    def run(args, *, env, **kwargs):
        assert "PGPASSWORD" not in env
        options = dict(arg[2:].split("=", 1) for arg in args[1:] if "=" in arg)
        assert conninfo_to_dict(options["dbname"])["host"] == "/var/run/postgresql"
        Path(options["file"]).write_bytes(b"PGDMP custom archive")
        exit_code = exit_codes.pop(0)
        return subprocess.CompletedProcess(args, exit_code, stderr="Peer authentication failed" if exit_code else "")

    monkeypatch.setattr(backup.subprocess, "run", run)

    with pytest.raises(backup.PostgreSQLBackupError, match="Peer authentication failed"):
        backup.create_postgresql_snapshot(target)
    archive = backup.create_postgresql_snapshot(target)
    assert list(destination.iterdir()) == [archive]
    assert os.environ["PGPASSWORD"] == "parent-value"


@pytest.mark.parametrize(
    ("failure", "message"),
    [("exit", "exit 1"), ("timeout", "did not finish"), ("invalid", "valid custom archive")],
)
def test_unsuccessful_dump_never_leaves_a_published_archive(configured_backup, monkeypatch, failure, message):
    _, destination = configured_backup

    def run(args, *, timeout, **kwargs):
        partial = Path(next(arg.removeprefix("--file=") for arg in args if arg.startswith("--file=")))
        partial.write_bytes(b"unfinished")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, timeout)
        if failure == "exit":
            return subprocess.CompletedProcess(args, 1, stderr="failure test-vault-password")
        return subprocess.CompletedProcess(args, 0, stderr="")

    monkeypatch.setattr(backup.subprocess, "run", run)

    with pytest.raises(backup.PostgreSQLBackupError, match=message) as exc:
        backup.create_postgresql_snapshot(PostgreSQLTarget("erp-host", "erp", "backup"))

    assert "test-vault-password" not in str(exc.value)
    assert not list(destination.iterdir())


def test_verification_reads_the_restored_dump_without_opening_a_database(configured_backup, monkeypatch):
    dump, destination = configured_backup
    restore = dump.with_name("pg_restore.exe" if os.name == "nt" else "pg_restore")
    archive = destination / "recovered.dump"
    with pytest.raises(DatabaseError, match="matching pg_restore"):
        backup.pg_restore_executable()
    restore.touch()

    def run(args, **kwargs):
        assert args[0] == str(restore) and args[-1] == str(archive)
        assert args[args.index("--file") + 1] == os.devnull
        assert "--list" not in args and "-d" not in args and not any(a.startswith("--dbname") for a in args)
        return subprocess.CompletedProcess(args, 1, stderr="truncated data")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(DatabaseError, match="truncated data"):
        backup.verify_postgresql_snapshot(archive)
