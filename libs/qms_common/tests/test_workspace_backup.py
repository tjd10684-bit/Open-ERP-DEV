"""Paired server backups, using only disposable databases and document trees."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from uuid import uuid4

import pytest

from qms_common import document_store, workspace_backup as backup
from qms_common.database import WORKSPACE_ID_KEY, DatabaseError
from qms_common.database_targets import PostgreSQLTarget
from qms_common.restic_backup import ResticBackup


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    documents = tmp_path / "documents"
    dumps = tmp_path / "backups"
    documents.mkdir()
    dumps.mkdir()
    root_id = str(uuid4())
    (documents / ".open-erp-root").write_text(json.dumps({"root_id": root_id}))
    (documents / "Sales" / "Customer" / "empty").mkdir(parents=True)
    (documents / "Sales" / "Customer" / ".open-erp-id").write_bytes(b"customer identity")
    (documents / "Sales" / "Customer" / "notes.docx").write_bytes(b"first version")
    monkeypatch.setenv("OPEN_ERP_POSTGRES_BACKUP_DIR", str(dumps))
    monkeypatch.setenv("RESTIC_REPOSITORY", str(tmp_path / "repository"))
    password = tmp_path / "password"
    password.write_text(uuid4().hex)
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", str(password))
    return documents, dumps, root_id


def test_only_the_selected_postgres_and_its_registered_active_root_are_accepted(workspace, monkeypatch, tmp_path):
    documents, dumps, root_id = workspace
    target = PostgreSQLTarget("test-host", "example", "openerp")
    monkeypatch.setattr(backup, "get_database_target", lambda: target)
    registry = document_store.DocumentRootRegistry(tmp_path / "roots.json")
    monkeypatch.setattr(backup, "DocumentRootRegistry", lambda: registry)
    registry.remember(root_id, documents)
    workspace_id = str(uuid4())
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE suite_metadata (key TEXT PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO suite_metadata VALUES (?, ?)", (WORKSPACE_ID_KEY, workspace_id))
        document_store.write_root_setting(connection, document_store.DocumentRootSetting(root_id, "Shop"))
        monkeypatch.setattr(backup, "open_connection", lambda selected: connection)
        assert backup._workspace(target.id) == (target, workspace_id, documents, dumps)
        monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", str(uuid4()))
        with pytest.raises(DatabaseError, match="monitored workspace"):
            backup._workspace(target.id)
        monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", workspace_id)
        with pytest.raises(DatabaseError, match="must match"):
            backup._workspace("another-target")
        (documents / ".open-erp-root.retired").touch()
        with pytest.raises(DatabaseError, match="marker"):
            backup._workspace(target.id)
        (documents / ".open-erp-root.retired").unlink()
        (documents / ".open-erp-root").write_text(json.dumps({"root_id": str(uuid4())}))
        with pytest.raises(DatabaseError, match="marker"):
            backup._workspace(target.id)
    finally:
        connection.close()


def test_reject_missing_or_recursive_repository_and_password_in_source(workspace, monkeypatch, tmp_path):
    documents, dumps, _ = workspace
    with pytest.raises(DatabaseError, match="initialized"):
        ResticBackup("shop", documents, dumps)
    assert not (tmp_path / "repository").exists()
    nested = documents / "repository"
    nested.mkdir()
    (nested / "config").touch()
    monkeypatch.setenv("RESTIC_REPOSITORY", str(nested))
    with pytest.raises(DatabaseError, match="separate"):
        ResticBackup("shop", documents, dumps)
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", str(documents / ".open-erp-root"))
    with pytest.raises(DatabaseError, match="password outside"):
        ResticBackup("shop", documents, dumps)


def test_service_commands_keep_standalone_dump_and_report_retention_failure(workspace, tmp_path, monkeypatch, capsys):
    documents, dumps, _ = workspace
    target = PostgreSQLTarget("test-host", "example", "openerp")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("RUNTIME_DIRECTORY", str(runtime))
    workspace_id = str(uuid4())
    monkeypatch.setattr(backup, "_workspace", lambda connection_id: (target, workspace_id, documents, dumps))
    provider = Mock(spec=backup.BackupProvider)
    provider.capture.return_value = "pending"
    provider.confirm.return_value = "verified"
    provider.retain.side_effect = DatabaseError("forget failed")
    monkeypatch.setattr(backup, "ResticBackup", lambda *args: provider)
    monkeypatch.setattr(backup, "pg_restore_executable", Mock())
    archive = dumps / "open-erp-sample.dump"
    archive.write_bytes(b"PGDMP sample")
    dump = Mock(return_value=archive)
    monkeypatch.setattr(backup, "create_postgresql_snapshot", dump)
    monkeypatch.setattr(backup, "verify_postgresql_snapshot", Mock())

    def restore(snapshot, folder):
        shutil.copytree(documents, folder / documents.name)
        (folder / dumps.name).mkdir()
        shutil.copy(archive, folder / dumps.name)

    provider.restore.side_effect = restore
    for action in ("preflight", "capture", "verify"):
        monkeypatch.setattr(sys, "argv", ["workspace_backup", action, "--connection", target.id])
        if action == "verify":
            with pytest.raises(SystemExit) as exc:
                backup.main()
            assert exc.value.code == 1
        else:
            backup.main()
    provider.preflight.assert_called_once()
    dump.assert_called_once_with(target, timeout=1800)
    provider.confirm.assert_called_once_with("pending")
    assert "forget failed" in capsys.readouterr().err
    assert list(dumps.iterdir()) == [archive]


@pytest.mark.parametrize("status, result, error", [
    (3, {"snapshot_id": "a" * 64}, "exit 3"),
    (0, {"snapshot_id": "latest"}, "valid snapshot_id"),
])
def test_incomplete_capture_is_not_a_recovery_point(workspace, tmp_path, monkeypatch, status, result, error):
    documents, dumps, _ = workspace
    (tmp_path / "repository").mkdir()
    (tmp_path / "repository" / "config").touch()
    archive = dumps / "open-erp-test.dump"
    archive.write_bytes(b"PGDMP fake")
    provider = ResticBackup("shop", documents, dumps)
    monkeypatch.setenv("RESTIC_PASSWORD", "unwanted")
    monkeypatch.setenv("RESTIC_PASSWORD_COMMAND", "unwanted")

    def run(args, *, env, **kwargs):
        assert "backup" in args and not any(key.startswith("RESTIC_") for key in env)
        assert provider.password_file.read_text() not in str(args)
        return subprocess.CompletedProcess(args, status, stdout=json.dumps(result), stderr="partial read")

    monkeypatch.setattr(subprocess, "run", run)
    state = tmp_path / "pending.json"
    with pytest.raises(DatabaseError, match=error):
        backup.capture(provider, documents, archive, state)
    assert not state.exists()


@pytest.mark.parametrize("damage", ["file", "empty folder", "extra", "unreadable dump"])
def test_failed_verification_never_promotes_or_expires_history(workspace, tmp_path, monkeypatch, damage):
    documents, dumps, _ = workspace
    archive = dumps / "open-erp-test.dump"
    archive.write_bytes(b"PGDMP fake")
    state = tmp_path / "pending.json"
    provider = Mock(spec=backup.BackupProvider)
    provider.capture.return_value = "pending"
    backup.capture(provider, documents, archive, state)

    def restore(snapshot, folder):
        assert snapshot == "pending"
        copy = folder / documents.name
        shutil.copytree(documents, copy)
        (folder / dumps.name).mkdir()
        shutil.copy(archive, folder / dumps.name)
        if damage == "file":
            (copy / "Sales" / "Customer" / ".open-erp-id").write_bytes(b"changed")
        elif damage == "empty folder":
            (copy / "Sales" / "Customer" / "empty").rmdir()
        elif damage == "extra":
            (folder / "extra").touch()

    provider.restore.side_effect = restore
    reader = Mock(side_effect=DatabaseError("unreadable"))
    monkeypatch.setattr(backup, "verify_postgresql_snapshot", reader)
    with pytest.raises(DatabaseError, match="unreadable" if damage == "unreadable dump" else "differ"):
        backup.verify(provider, documents, dumps, state)
    assert reader.called == (damage == "unreadable dump")
    provider.confirm.assert_not_called()
    provider.retain.assert_not_called()
    assert list(dumps.iterdir()) == [archive]


@pytest.mark.skipif(not os.environ.get("OPEN_ERP_TEST_RESTIC"), reason="Set OPEN_ERP_TEST_RESTIC to exercise Restic.")
def test_disposable_restic_snapshots_restore_versions_and_scope_retention(workspace, tmp_path, monkeypatch):
    documents, dumps, _ = workspace
    program = os.environ["OPEN_ERP_TEST_RESTIC"]
    monkeypatch.setenv("OPEN_ERP_RESTIC", program)
    with TemporaryDirectory(dir=tmp_path) as scratch:
        repo = Path(scratch) / "repository"
        monkeypatch.setenv("RESTIC_REPOSITORY", str(repo))
        environment = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
        password = Path(os.environ["RESTIC_PASSWORD_FILE"])

        def restic(*args):
            return subprocess.run(
                [program, "--repo", str(repo), "--password-file", str(password), "--no-cache",
                 "--json", "--quiet", *args], cwd=tmp_path, env=environment,
                check=True, text=True, capture_output=True, timeout=120,
            ).stdout

        restic("init")
        provider = ResticBackup(str(uuid4()), documents, dumps)
        provider.preflight()
        original = password.read_bytes()
        password.write_text(uuid4().hex)
        with pytest.raises(DatabaseError, match="Restic cat failed"):
            provider.preflight()
        password.write_bytes(original)

        # Seed 13 older days plus two snapshots the policy must never delete.
        (tmp_path / "seed").touch()
        for day in range(1, 16):
            host = "another-shop" if day == 1 else provider.scope
            tag = provider.scope + ("-pending" if day == 2 else "")
            restic("backup", "--host", host, "--tag", tag, "--time", f"2020-01-{day:02} 12:00:00", "seed")

        # The two real runs are one day apart. Only the clock and the PostgreSQL tools are simulated.
        run = provider._run
        dates = iter(["2020-01-16 12:00:00", "2020-01-17 12:00:00"])

        def dated(command, *args, **kwargs):
            if command == "backup":
                args = ("--time", next(dates), *args)
            return run(command, *args, **kwargs)

        monkeypatch.setattr(provider, "_run", dated)
        unchanged = os.urandom(1024 * 1024)
        (documents / "drawing.pdf").write_bytes(unchanged)
        (dumps / "open-erp-unrelated.dump").touch()
        versions = (b"first version", b"second revision")
        for number, version in enumerate(versions):
            (documents / "Sales" / "Customer" / "notes.docx").write_bytes(version)
            archive = dumps / f"open-erp-{number}.dump"
            archive.write_bytes(b"PGDMP " + version)
            state = tmp_path / f"run-{number}.json"
            backup.capture(provider, documents, archive, state)
            (documents / "Sales" / "Customer" / "notes.docx").write_bytes(b"edited after restart")
            reader = Mock()
            monkeypatch.setattr(backup, "verify_postgresql_snapshot", reader)
            backup.verify(provider, documents, dumps, state)
            reader.assert_called_once()

        snapshots = json.loads(restic("snapshots"))
        assert len(snapshots) == 16
        assert any(s["hostname"] == "another-shop" for s in snapshots)
        assert any(s["tags"] == [provider.scope + "-pending"] for s in snapshots)
        kept = sorted((s for s in snapshots if s["hostname"] == provider.scope and s["tags"] == [provider.scope]),
                      key=lambda s: s["time"])
        assert [s["time"][:10] for s in kept] == [f"2020-01-{day:02}" for day in range(4, 18)]
        assert kept[-1]["summary"]["data_added"] < len(unchanged)
        for number, snapshot in enumerate(kept[-2:]):
            restored = Path(scratch) / f"restore-{number}"
            provider.restore(snapshot["id"], restored)
            customer = restored / "documents" / "Sales" / "Customer"
            assert (customer / "notes.docx").read_bytes() == versions[number]
            assert (customer / ".open-erp-id").read_bytes() == b"customer identity"
            assert (customer / "empty").is_dir()
            assert (restored / "documents" / "drawing.pdf").read_bytes() == unchanged
            assert [p.read_bytes() for p in (restored / "backups").iterdir()] == [b"PGDMP " + versions[number]]
