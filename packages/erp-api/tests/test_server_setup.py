"""Server setup: company profile, shared documents, backup policy and snapshots, and who may change them."""

import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import keyring
import pytest

from erp_api import accounts, audit, backup_status, server_database, server_migration, server_pilot, server_updates
from erp_api.access_client import RemoteAccessStore
from erp_api.client import ApiClient, ApiError
from erp_api.maintenance_client import RemoteBackups
from erp_api.recovery import restore_database_from_sqlite
from qms_common import database, document_store
from qms_common.database import DatabaseError, open_connection
from qms_common.database_targets import PostgreSQLTarget

from erp_api_testkit import OPERATOR_PASSWORD, OWNER_PASSWORD, shop_and_office


@pytest.mark.sqlite_only
def test_server_pilot_only_exposes_administrator_setup_and_identity(auth_api_url, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "host-config"))
    owner_account = accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    account = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    operator = ApiClient(auth_api_url)
    operator.login("operator", OPERATOR_PASSWORD)
    assert operator.workspace()["workspace_id"] == owner.workspace()["workspace_id"]

    for client in (owner, operator):
        with pytest.raises(ApiError) as error:
            client.master_schedule_rows()
        assert error.value.status == 403
        # Desktop sign-in permissions are local only; server accounts get roles on the trusted host.
        with pytest.raises(ApiError) as error:
            RemoteAccessStore(client).load()
        assert error.value.status == 404
    for read in (operator.company_profile, operator.server_documents, RemoteBackups(operator).policy,
                 RemoteBackups(operator).status):
        with pytest.raises(ApiError) as error:
            read()
        assert error.value.status == 403
    with pytest.raises(ApiError) as error:
        RemoteBackups(operator).retry("local", None, confirm_pause=True)
    assert error.value.status == 403

    owner.save_company_profile(replace(owner.company_profile(), name="Setup Test"))
    assert owner.company_profile().name == "Setup Test"
    assert owner.server_documents() == {"status": "not_configured"}
    folder = tmp_path / "Host Documents"
    monkeypatch.setattr("sys.argv", ["server_pilot", "--document-folder", str(folder)])
    server_pilot.main()
    assert owner.server_documents() == {"status": "ready", "name": folder.name}
    backups = RemoteBackups(owner)
    status = backups.status()
    assert status.local.state == status.offsite.state == "disabled"
    policy = backups.policy()
    assert policy is not None
    backups.save(replace(policy, keep_daily_days=15))
    assert backups.policy().keep_daily_days == 15
    snapshot_id = backups.snapshot(automatic=False)
    assert snapshot_id is not None
    setup_events = [
        event for event in owner.auth_audit_history()
        if event.action.startswith("setup.")
    ]
    assert {event.action for event in setup_events} == {
        "setup.company.update", "setup.backup_policy.update", "setup.backup_snapshot.create",
    }
    assert all(event.actor_name == "owner" and event.actor_id == owner_account.account_id for event in setup_events)
    assert {event.target_id for event in setup_events} == {"company_profile", "backup_policy", snapshot_id}
    with pytest.raises(ApiError) as error:
        backups.restore("20260101-100000-000000")
    assert error.value.status == 404

    owner.set_user_active(account.account_id, False)
    with pytest.raises(ApiError) as error:
        operator.current_user()
    assert error.value.status == 401


@pytest.fixture
def monitored(auth_api_url, tmp_path, monkeypatch):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    client = ApiClient(auth_api_url)
    client.login("owner", OWNER_PASSWORD)
    workspace = client.workspace()["workspace_id"]
    # The real setup routes, workspace identity and audit use the disposable auth database.
    target = PostgreSQLTarget("fixture", "shop", "openerp")
    monkeypatch.setattr(backup_status, "get_database_target", lambda: target)
    monkeypatch.setenv("OPEN_ERP_BACKUP_CONNECTION", target.id)
    monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", workspace)
    monkeypatch.delenv("OPEN_ERP_MONITOR_OFFSITE", raising=False)
    requests = tmp_path / "requests"
    requests.mkdir()
    monkeypatch.setattr(backup_status, "_REQUESTS", requests)
    monkeypatch.setattr(backup_status, "_RECORDS", tmp_path)
    units = {}
    for job in ("backup", "offsite"):
        service = f"open-erp-{job}.service"
        folder = f"/etc/systemd/system/{service}.d"
        units[service] = {"ActiveState": "inactive", "DropInPaths": f"{folder}/backup-status.conf"}
        if job == "backup":
            units[service]["DropInPaths"] += f" {folder}/workspace-backup.conf"
        units[f"open-erp-retry@{job}.path"] = {"ActiveState": "active", "Unit": service}

    def show(command, **kwargs):
        assert command[:2] == ["/usr/bin/systemctl", "show"]
        output = "LoadState=loaded\n" + "\n".join(f"{k}={v}" for k, v in units[command[-1]].items())
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", show)

    def stamp(job, event, when):
        path = tmp_path / f"{workspace}.open-erp-{job}.{event}"
        path.touch()
        os.utime(path, (when.timestamp(), when.timestamp()))

    return client, RemoteBackups(client), units, requests, stamp


def test_backup_monitor_deadline_interrupted_run_and_unavailable_service(monitored, monkeypatch):
    client, backups, units, requests, stamp = monitored

    class Clock(datetime):
        now_at = datetime(2026, 12, 29, 4, 29, 59)

        @classmethod
        def now(cls):
            return cls.now_at

    monkeypatch.setattr(backup_status, "datetime", Clock)
    previous = datetime(2026, 12, 28, 2, 40)
    stamp("backup", "attempt", previous - timedelta(minutes=10))
    stamp("backup", "verified", previous)
    assert backups.status().local.state == "verified"
    Clock.now_at += timedelta(seconds=1)
    assert backups.status().local.state == "missed"
    stamp("backup", "attempt", Clock.now_at)
    unit = units["open-erp-backup.service"]
    unit["ActiveState"] = "activating"
    assert backups.status().local.state == "running"
    unit["ActiveState"] = "inactive"
    failed = backups.status().local
    assert failed.state == "failed" and failed.last_verified == previous.astimezone()
    stamp("backup", "verified", Clock.now_at + timedelta(minutes=1))
    Clock.now_at += timedelta(minutes=2)
    assert not backups.status().needs_attention
    monkeypatch.setenv("OPEN_ERP_MONITOR_OFFSITE", "1")
    stamp("offsite", "attempt", Clock.now_at - timedelta(minutes=3))
    stamp("offsite", "verified", Clock.now_at)
    assert backups.status().offsite.state == "missed"  # Began before the local retry verified.
    stamp("offsite", "attempt", Clock.now_at)
    assert not backups.status().needs_attention
    stamp("backup", "verified", Clock.now_at + timedelta(days=1))
    assert backups.status().local.state == "unavailable"
    stamp("backup", "verified", Clock.now_at)
    unit["DropInPaths"] = ""
    assert backups.status().local.state == "unavailable"
    monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", str(uuid4()))
    with pytest.raises(ApiError) as error:
        backups.retry("local", None, confirm_pause=True)
    assert error.value.status == 503 and not list(requests.iterdir())


def test_backup_monitor_distinguishes_unclaimed_signals_from_systemd_jobs(monitored, monkeypatch):
    _, backups, units, requests, _ = monitored
    monkeypatch.setenv("OPEN_ERP_MONITOR_OFFSITE", "1")
    request = requests / "open-erp-offsite"
    request.touch()
    assert backups.status().offsite.state == "queued"
    assert not backups.status().local.can_retry
    watcher = units["open-erp-retry@offsite.path"]
    watcher["ActiveState"] = "failed"
    assert backups.status().offsite.state == "unavailable"
    watcher["ActiveState"] = "active"
    stale = (datetime.now() - timedelta(hours=1)).timestamp()
    os.utime(request, (stale, stale))
    assert backups.status().offsite.state == "unavailable"
    units["open-erp-offsite.service"]["Job"] = "123"
    assert backups.status().offsite.state == "queued"
    with pytest.raises(ApiError) as error:
        backups.retry("local", None, confirm_pause=True)
    assert error.value.status == 409 and not (requests / "open-erp-backup").exists()


def test_retry_requires_consent_and_a_fresh_failed_job_and_queues_just_one_request(monitored, monkeypatch):
    client, backups, units, requests, stamp = monitored
    assert backups.status().offsite.state == "disabled"
    for destination in ("offsite", "local"):
        with pytest.raises(ApiError) as error:
            backups.retry(destination, None, confirm_pause=False)
        assert error.value.status == 409
    with pytest.raises(ApiError) as error:
        client._request("POST", "/v1/backups/retry", payload={
            "destination": "../other", "expected_attempt": None, "command": "other",
        })
    assert error.value.status == 422
    stamp("backup", "attempt", datetime.now() - timedelta(minutes=2))
    with pytest.raises(ApiError) as error:
        backups.retry("local", None, confirm_pause=True)
    assert error.value.status == 409
    attempt = backups.status().local.last_attempt
    assert attempt is not None and not list(requests.iterdir())
    backups.retry("local", attempt, confirm_pause=True)
    assert (requests / "open-erp-backup").read_bytes() == b""
    assert backups.status().local.state == "queued"
    with pytest.raises(ApiError) as error:
        backups.retry("local", attempt, confirm_pause=True)
    assert error.value.status == 409
    (requests / "open-erp-backup").unlink()
    stamp("backup", "verified", datetime.now())
    with pytest.raises(ApiError) as error:
        backups.retry("local", attempt, confirm_pause=True)
    assert error.value.status == 409

    monkeypatch.setenv("OPEN_ERP_MONITOR_OFFSITE", "1")
    watcher = units["open-erp-retry@offsite.path"]
    watcher["ActiveState"] = "inactive"
    assert not backups.status().offsite.can_retry
    watcher["ActiveState"] = "active"
    units["open-erp-offsite.service"]["SubState"] = "auto-restart"
    assert backups.status().offsite.state == "retrying"
    with pytest.raises(ApiError) as error:
        backups.retry("offsite", None, confirm_pause=False)
    assert error.value.status == 409
    units["open-erp-offsite.service"]["SubState"] = "failed"
    units["open-erp-offsite.service"]["ActiveState"] = "failed"
    backups.retry("offsite", None, confirm_pause=False)
    assert list(requests.iterdir()) == [requests / "open-erp-offsite"]
    assert sorted(e.target_id for e in client.auth_audit_history() if e.action == "setup.backup_retry.request") == [
        "local", "offsite",
    ]


def test_cannot_signal_backup_job_when_admin_audit_fails(monitored, monkeypatch):
    _, backups, _, requests, _ = monitored

    def reject(*_args):
        raise DatabaseError("audit unavailable")

    monkeypatch.setattr(accounts, "_record_audit", reject)
    with pytest.raises(ApiError, match="audit record failed"):
        backups.retry("local", None, confirm_pause=True)
    assert not list(requests.iterdir())


@pytest.fixture
def update_host(monitored, tmp_path, monkeypatch):
    client, _, units, signals, _ = monitored
    units["open-erp-retry@update.path"] = {"ActiveState": "active", "Unit": "open-erp-update.service"}
    units["open-erp-update.service"] = {"ActiveState": "inactive"}
    monkeypatch.setattr(server_updates, "_STATUS", tmp_path / "status.json")
    monkeypatch.setattr(server_updates, "_PAUSED", tmp_path / "paused")
    offer = server_updates.ServerUpdate(
        state="ready", message="Ready.", installed="1.2.3", available="1.2.4", commit="a" * 40,
        updated_at=datetime.now(timezone.utc),
    )
    server_updates._STATUS.write_text(offer.model_dump_json())
    return client, units, signals / "open-erp-update", offer


def test_server_update_only_setup_admins_can_request_a_check_and_a_check_never_installs(update_host, auth_api_url):
    client, units, signal, offer = update_host
    client.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    accounts.set_account_roles("operator", ["admin"], password=OPERATOR_PASSWORD)
    operator = ApiClient(auth_api_url)
    operator.login("operator", OPERATOR_PASSWORD)
    for operation in (operator.server_update, operator.check_server_update,
                      lambda: operator.install_server_update(offer.available, offer.commit, confirm_pause=True)):
        with pytest.raises(ApiError) as error:
            operation()
        assert error.value.status == 403
    watcher = units["open-erp-retry@update.path"]
    watcher["ActiveState"] = "inactive"
    assert client.server_update().state == "unconfigured"
    with pytest.raises(ApiError) as error:
        client.check_server_update()
    assert error.value.status == 409 and not signal.exists()
    watcher["ActiveState"] = "active"
    server_updates._STATUS.unlink()
    assert client.server_update().state == "idle"
    client.check_server_update()
    assert client.server_update().state == "checking" and signal.read_bytes() == b""
    with pytest.raises(ApiError) as error:
        client.check_server_update()
    assert error.value.status == 409
    ApiClient(auth_api_url).login("owner", OWNER_PASSWORD)  # No interruption during discovery.
    signal.unlink()
    server_updates._STATUS.write_text(offer.model_dump_json())
    assert client.server_update() == offer


def test_server_update_refuses_unreviewed_busy_or_unaudited_installs(update_host, auth_api_url, monkeypatch):
    client, units, signal, offer = update_host
    assert client.server_update() == offer

    def refused(version=offer.available, commit=offer.commit, confirm=True, status=409):
        with pytest.raises(ApiError) as error:
            client.install_server_update(version, commit, confirm_pause=confirm)
        assert error.value.status == status
        assert not list(signal.parent.iterdir())
        return error.value.detail

    refused(confirm=False)
    refused(commit="b" * 40)
    refused(version="1.2.5")
    with pytest.raises(ApiError) as error:
        client._request("POST", "/v1/server-updates/install", payload={
            "version": offer.available, "commit": offer.commit, "confirm_pause": True, "command": "other",
        })
    assert error.value.status == 422
    expired = offer.model_copy(update={"updated_at": offer.updated_at - timedelta(minutes=31)})
    server_updates._STATUS.write_text(expired.model_dump_json())
    assert client.server_update().state == "idle"
    refused()
    server_updates._STATUS.write_text(offer.model_dump_json())
    backup = units["open-erp-backup.service"]
    backup["ActiveState"] = "activating"
    assert "Backup Status" in refused()
    backup["ActiveState"] = "inactive"
    with monkeypatch.context() as change:
        change.delenv("OPEN_ERP_MONITOR_WORKSPACE")
        assert "paired backup" in refused()
    second = ApiClient(auth_api_url)
    second.login("owner", OWNER_PASSWORD)
    assert "Connected devices" in refused()
    second.logout()

    def reject(*args):
        raise DatabaseError("audit unavailable")

    monkeypatch.setattr(accounts, "_record_audit", reject)
    refused(status=503)
    assert client.current_user()["username"] == "owner"
    assert not any(e.action == "setup.server_update.request" for e in client.auth_audit_history())


def test_server_update_closes_sign_in_gap_and_records_approval_before_handoff(update_host, auth_api_url, monkeypatch):
    client, _, signal, offer = update_host
    committed, publish = Event(), Event()
    approve = accounts.approve_server_update

    def pause_after_commit(*args):
        approve(*args)
        committed.set()
        assert publish.wait(10)

    def blocked():
        with pytest.raises(ApiError) as error:
            ApiClient(auth_api_url).login("owner", OWNER_PASSWORD)
        assert error.value.status == 503 and "updating" in error.value.detail

    monkeypatch.setattr(accounts, "approve_server_update", pause_after_commit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        queued = pool.submit(client.install_server_update, offer.available, offer.commit, confirm_pause=True)
        try:
            assert committed.wait(10) and not signal.exists()
            blocked()
        finally:
            publish.set()
        queued.result()
    assert signal.read_text() == f"{offer.available} {offer.commit}"
    blocked()
    server_updates._PAUSED.touch()
    signal.unlink()  # systemd removes the API's runtime directory at restart.
    blocked()
    server_updates._PAUSED.unlink()
    client.logout()  # Closing the requesting desktop no longer requires a live API.
    client.login("owner", OWNER_PASSWORD)
    assert len(client.user_sessions()) == 1
    assert [(e.actor_name, e.target_id) for e in client.auth_audit_history()
            if e.action == "setup.server_update.request"] == [("owner", offer.available)]


def test_server_update_interruption_is_not_success_and_expired_signal_does_not_lock_out_users(
    update_host, auth_api_url,
):
    client, units, signal, offer = update_host
    signal.write_text(f"{offer.available} {offer.commit}")
    os.utime(signal, (1000, 1000))
    assert client.server_update().state == "failed"
    ApiClient(auth_api_url).login("owner", OWNER_PASSWORD)
    signal.unlink()
    units["open-erp-update.service"]["ActiveState"] = "failed"
    assert client.server_update().state == "failed"  # Never offer the previous result after a failed job.
    units["open-erp-update.service"]["ActiveState"] = "inactive"
    interrupted = server_updates.ServerUpdate(state="installing", message="Restarting.")
    server_updates._STATUS.write_text(interrupted.model_dump_json())
    assert "interrupted" in client.server_update().message


@pytest.mark.sqlite_only
def test_setup_audit_failure_rolls_back_settings_and_prevents_snapshot_publication(
    auth_database, auth_api_url, monkeypatch,
):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    profile = replace(owner.company_profile(), name="Original")
    owner.save_company_profile(profile)
    backups = RemoteBackups(owner)
    policy = backups.policy()
    assert policy is not None
    expired = auth_database.parent / "auth_backups" / "19990101-000000-000000"
    expired.mkdir(parents=True)
    history = owner.auth_audit_history()

    def reject_audit(*_args):
        raise DatabaseError("test audit failure")

    monkeypatch.setattr(accounts, "_record_audit", reject_audit)
    for action in (
        lambda: owner.save_company_profile(replace(profile, name="Not saved")),
        lambda: backups.save(replace(policy, keep_daily_days=1, keep_monthly=False), cleanup=True),
        lambda: backups.snapshot(automatic=False),
    ):
        with pytest.raises(ApiError) as error:
            action()
        assert error.value.status == 503
        assert "audit record failed" in (error.value.detail or str(error.value))

    assert owner.company_profile() == profile
    assert backups.policy() == policy
    assert list(expired.parent.iterdir()) == [expired]
    assert owner.auth_audit_history() == history


@pytest.mark.sqlite_only
@pytest.mark.parametrize("failure", ["commit", "revoked"])
def test_snapshot_is_withdrawn_if_audit_cannot_commit(auth_database, auth_api_url, monkeypatch, failure):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    session = accounts.resolve_session(owner._token)
    assert session is not None
    folder = auth_database.parent / "auth_backups"
    history = owner.auth_audit_history()
    if failure == "commit":
        @contextmanager
        def fail_commit(target):
            with open_connection(target) as connection:
                yield connection
                assert any(not item.name.startswith(".") for item in folder.iterdir())
                raise DatabaseError("test commit failure")

        monkeypatch.setattr(audit, "open_connection", fail_commit)
    else:
        export = database.export_module_tables

        def export_and_revoke(connection, destination):
            tables = export(connection, destination)
            accounts.revoke_session(session.session_id)
            return tables

        monkeypatch.setattr(database, "export_module_tables", export_and_revoke)

    with pytest.raises(ApiError) as error:
        RemoteBackups(owner).snapshot(automatic=False)
    assert error.value.status == (503 if failure == "commit" else 403)
    assert list(folder.iterdir()) == []
    owner.login("owner", OWNER_PASSWORD)
    assert owner.auth_audit_history() == history


def test_server_accounts_with_a_role_read_the_company_profile_but_only_admins_change_it(auth_api_url):
    _owner, shop, office = shop_and_office(auth_api_url)
    profile = office.company_profile()
    assert shop.company_profile() == profile
    with pytest.raises(ApiError) as error:
        office.save_company_profile(replace(profile, name="Not Allowed"))
    assert error.value.status == 403


class FakePostgreSQL:
    """Answers the connection check like a database where the login may create tables."""

    def __init__(self, can_create=True, tables=0, open_erp=False):
        self.rows = [(can_create, tables, open_erp), ("workspace-1",)]

    def execute(self, _statement, _parameters=()):
        row = self.rows.pop(0)
        return SimpleNamespace(fetchone=lambda: row)

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.fixture
def host_account(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "host-config"))
    monkeypatch.delenv("OPEN_ERP_DATABASE_PATH", raising=False)
    monkeypatch.setattr(database, "_database_path", None)


def test_server_database_checks_then_saves_the_connection_this_account_uses(host_account, monkeypatch, capsys):
    vault = {}
    monkeypatch.setattr(keyring, "set_password", lambda _service, key, password: vault.__setitem__(key, password))
    monkeypatch.setattr(keyring, "delete_password", lambda _service, key: vault.pop(key))
    sign_ins = []
    monkeypatch.setattr(
        server_database, "connect_postgresql",
        lambda target, password: sign_ins.append((target.authentication, password)) or FakePostgreSQL(),
    )
    login = ["--database", "open_erp", "--username", "openerp"]
    monkeypatch.setattr("sys.argv", ["server_database", "save", "--host", "/var/run/postgresql", *login])
    monkeypatch.setattr(server_database, "getpass", lambda _prompt: "first-password")
    server_database.main()
    target = database.get_database_target()
    assert vault == {target.id: "first-password"}
    output = capsys.readouterr().out
    assert "The database is empty." in output and f"Connection ID for scheduled backups: {target.id}" in output

    # A new password for the same login keeps the connection ID that scheduled backups use.
    monkeypatch.setattr(server_database, "getpass", lambda _prompt: "rotated-password")
    server_database.main()
    assert database.get_database_target() == target and vault == {target.id: "rotated-password"}

    # Switching to peer sign-in keeps the ID and removes the password nobody needs any more.
    monkeypatch.setattr(server_database, "getpass", lambda _prompt: pytest.fail("Peer sign-in has no password"))
    monkeypatch.setattr("sys.argv", ["server_database", "save", "--peer", *login])
    server_database.main()
    peer = database.get_database_target()
    assert (peer.id, peer.authentication, vault, sign_ins[-1]) == (target.id, "peer", {}, ("peer", None))
    assert "rotated-password" not in database.DatabaseRegistry().settings_path.read_text(encoding="utf-8")

    capsys.readouterr()
    monkeypatch.setattr("sys.argv", ["server_database", "show"])
    server_database.main()
    assert f"* open_erp on /var/run/postgresql:5432 as openerp (peer sign-in) - {peer.id}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("database_state", "message"),
    [
        ({"can_create": False}, "cannot create tables"),
        ({"tables": 3}, "3 tables that Open ERP did not create"),
        (sqlite3.OperationalError('Peer authentication failed for user "openerp"'), "named after this Linux account"),
    ],
)
def test_server_database_saves_nothing_for_a_database_it_cannot_use(host_account, monkeypatch, database_state, message):
    monkeypatch.setattr(keyring, "set_password", lambda *_args: pytest.fail("Nothing may be saved"))

    def connect(_target, _password):
        if isinstance(database_state, Exception):
            raise database_state
        return FakePostgreSQL(**database_state)

    monkeypatch.setattr(server_database, "connect_postgresql", connect)
    monkeypatch.setattr("sys.argv", ["server_database", "save", "--peer", "--database", "open_erp", "--username", "openerp"])
    with pytest.raises(SystemExit, match=message):
        server_database.main()
    assert database.DatabaseRegistry().load()["default"] is None


def test_server_migration_refuses_when_this_account_still_uses_a_sqlite_file(host_account, tmp_path, monkeypatch):
    shop = database.create_database_file(tmp_path / "Shop.sqlite3")
    monkeypatch.setenv("OPEN_ERP_DATABASE_PATH", str(shop))
    monkeypatch.setattr("sys.argv", ["server_migration", "check", str(shop)])

    with pytest.raises(SystemExit, match=r"(?s)Nothing was moved\..*server_database save --peer"):
        server_migration.main()


@pytest.fixture
def old_sales(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    root = tmp_path / "Documents"
    database_file = database.create_database_file(root / "000 DATABASE" / "Shop.sqlite3")
    document_store.setup_document_root(root, database_path=database_file)
    folder = database_file.parent / "Sales" / "Customer"
    (folder / "Projects" / "Empty").mkdir(parents=True)
    document_store.write_folder_tag(folder, "sales_customer", "customer-id")
    (folder / "Customer Contact Notes.docx").write_bytes(b"saved edits")
    (folder / "Projects" / "January.pdf").write_bytes(b"proposal")
    return database_file, root, folder


def test_copy_sales_verifies_all_files_leaves_originals_and_refuses_conflicting_destination(old_sales, monkeypatch, capsys):
    source, root, folder = old_sales
    monkeypatch.setattr(server_migration, "server_target", lambda: pytest.fail("Sales copy contacted the server"))
    monkeypatch.setattr("sys.argv", ["server_migration", "copy-sales", str(source), "--document-folder", str(root)])
    original_tag = (folder / document_store.FOLDER_TAG_NAME).read_bytes()
    server_migration.main()
    assert "Copied and verified 3 Sales files" in capsys.readouterr().out
    new = root / "Sales" / folder.name
    for location in (folder, new):
        assert (location / document_store.FOLDER_TAG_NAME).read_bytes() == original_tag
        assert (location / "Customer Contact Notes.docx").read_bytes() == b"saved edits"
        assert (location / "Projects" / "January.pdf").read_bytes() == b"proposal"
        assert (location / "Projects" / "Empty").is_dir()
    server_migration.main()
    assert "Already in place" in capsys.readouterr().out
    (new / "Customer Contact Notes.docx").write_bytes(b"new work")
    with pytest.raises(SystemExit, match="Nothing was merged or overwritten"):
        server_migration.main()
    assert (new / "Customer Contact Notes.docx").read_bytes() == b"new work"
    assert (folder / "Customer Contact Notes.docx").read_bytes() == b"saved edits"


def test_copy_sales_refuses_wrong_root_missing_or_duplicate_tags(old_sales, tmp_path):
    source, root, folder = old_sales
    other = document_store.create_document_root(tmp_path / "Other", "different")
    with pytest.raises(DatabaseError, match="does not match"):
        server_migration.copy_sales(source, other)
    duplicate = folder.with_name("Second")
    duplicate.mkdir()
    with pytest.raises(document_store.DocumentStoreError, match="Missing or incorrect"):
        server_migration.copy_sales(source, root)
    document_store.write_folder_tag(duplicate, "sales_customer", "customer-id")
    with pytest.raises(document_store.DocumentStoreError, match="Duplicate"):
        server_migration.copy_sales(source, root)
    assert not (other / "Sales").exists() and not (root / "Sales").exists()


@pytest.mark.parametrize("changed", ["source", "staged"])
def test_copy_sales_never_publishes_an_incomplete_or_outdated_tree(old_sales, monkeypatch, changed):
    source, root, folder = old_sales
    copytree = server_migration.copytree

    def alter_after_copy(src, dst, **kwargs):
        copytree(src, dst, **kwargs)
        customer = folder if changed == "source" else dst / folder.name
        (customer / "Projects" / "January.pdf").write_bytes(b"new work")

    monkeypatch.setattr(server_migration, "copytree", alter_after_copy)
    with pytest.raises(document_store.DocumentStoreError, match="changed or did not copy"):
        server_migration.copy_sales(source, root)
    assert not (root / "Sales").exists() and not list(root.glob(".open-erp-copy-*"))
    assert (folder / "Customer Contact Notes.docx").read_bytes() == b"saved edits"


def test_retirement_requires_explicit_confirmation_and_does_not_use_the_server(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    root = tmp_path / "ERP"
    source = database.create_database_file(root / "Shop.sqlite3")
    document_store.setup_document_root(root, database_path=source)
    backup = tmp_path / "before.sqlite3"
    backup.write_bytes(source.read_bytes())
    digest = document_store.file_sha256(source)
    report = server_migration.MoveReport(source, None, source_sha256=digest)
    assert digest not in server_migration.describe(report)
    assert digest in server_migration.describe(replace(report, committed=True))
    monkeypatch.setattr(server_migration, "server_target", lambda: pytest.fail("Retirement contacted the server"))
    command = ["server_migration", "retire", str(source), "--document-folder", str(root), "--moved-sha256", digest]
    monkeypatch.setattr("sys.argv", command)
    with pytest.raises(SystemExit) as error:
        server_migration.main()
    assert error.value.code == 2 and source.is_file()
    monkeypatch.setattr("sys.argv", command + ["--confirm", "RETIRE"])
    server_migration.main()
    assert "Desktop workspace retired" in capsys.readouterr().out
    with pytest.raises(database.RetiredWorkspace, match="Private Server"):
        restore_database_from_sqlite(source, backup)
    assert not source.exists()
    assert restore_database_from_sqlite(tmp_path / "restored.sqlite3", backup).is_file()
