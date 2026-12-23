"""Server setup: company profile, shared documents, backup policy and snapshots, and who may change them."""

import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import keyring
import pytest

from erp_api import accounts, audit, server_database, server_migration, server_pilot
from erp_api.access_client import RemoteAccessStore
from erp_api.client import ApiClient, ApiError
from erp_api.maintenance_client import RemoteBackups
from qms_common import database
from qms_common.database import DatabaseError, open_connection

from erp_api_testkit import OPERATOR_PASSWORD, OWNER_PASSWORD, shop_and_office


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
    for read in (operator.company_profile, operator.server_documents, RemoteBackups(operator).policy):
        with pytest.raises(ApiError) as error:
            read()
        assert error.value.status == 403

    owner.save_company_profile(replace(owner.company_profile(), name="Setup Test"))
    assert owner.company_profile().name == "Setup Test"
    assert owner.server_documents() == {"status": "not_configured"}
    folder = tmp_path / "Host Documents"
    monkeypatch.setattr("sys.argv", ["server_pilot", "--document-folder", str(folder)])
    server_pilot.main()
    assert owner.server_documents() == {"status": "ready", "name": folder.name}
    backups = RemoteBackups(owner)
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
        export = database._export_module_tables

        def export_and_revoke(connection, destination):
            export(connection, destination)
            accounts.revoke_session(session.session_id)

        monkeypatch.setattr(database, "_export_module_tables", export_and_revoke)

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
