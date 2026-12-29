from pathlib import Path

import pytest

from erp_api import maintenance
from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer
from erp_api.maintenance_client import RemoteBackups
from qms_common import database
from qms_common.backup_policy import BackupPolicy, get_backup_policy, save_backup_policy
from qms_common.database_targets import PostgreSQLTarget


@pytest.fixture(scope="module")
def client():
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


@pytest.fixture
def sqlite_host(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "shop.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def test_host_retention_cleanup_preserves_host_mirrors(client, sqlite_host):
    save_backup_policy(BackupPolicy(offsite_enabled=False, offsite_location="host-only"))
    expired = sqlite_host.parent / "shop_backups" / "19990101-000000-000000"
    expired.mkdir(parents=True)
    remote = RemoteBackups(client)
    policy = remote.policy()
    assert policy.offsite_location == ""
    policy.keep_monthly = False
    policy.keep_daily_days = 6
    _, removed = remote.save(policy, cleanup=True)
    assert removed == 1 and not expired.exists()
    assert remote.policy().keep_daily_days == 6
    assert get_backup_policy().offsite_location == "host-only"
    assert not get_backup_policy().offsite_enabled


def test_manual_backup_and_json_restore_never_replace_live_database(client, sqlite_host):
    remote = RemoteBackups(client)
    assert remote.snapshot(automatic=True) in remote.snapshots()
    remote.save(BackupPolicy(enabled=False))
    assert remote.snapshot(automatic=True) is None
    snapshot = remote.snapshot(automatic=False)
    assert remote.snapshots()[0] == snapshot
    path = sqlite_host.parent / "shop_backups" / snapshot
    assert (path / "manifest.json").is_file()
    (path / sqlite_host.name).unlink()  # Recovery uses the JSON, not the SQLite copy.
    restored, missing = remote.restore(snapshot)
    assert not missing
    assert Path(restored).name == restored != sqlite_host.name
    assert (sqlite_host.parent / restored).is_file()
    assert database.get_database_path() == sqlite_host
    assert not remote.policy().enabled


def test_maintenance_refuses_client_paths(client, sqlite_host):
    for method, path, payload in [
        ("PUT", "policy", {**client._get("/v1/backups/policy"), "second_location": str(sqlite_host.parent)}),
        ("POST", "restore", {"snapshot_id": "../shop_backups/20200101-000000-000000"}),
        ("POST", "restore", {"snapshot_id": "20200101-000000-000000", "destination": str(sqlite_host)}),
        ("POST", "snapshots", {"automatic": False, "destination": str(sqlite_host)}),
    ]:
        with pytest.raises(ApiError) as error:
            client._request(method, f"/v1/backups/{path}", payload=payload)
        assert error.value.status == 422
    assert not (sqlite_host.parent / "shop_backups").exists()


def test_postgresql_backup_is_server_managed_except_manual_dump(client, monkeypatch):
    target = PostgreSQLTarget("server", "shop", "operator")
    monkeypatch.setattr(database, "_database_path", target)
    calls = []
    monkeypatch.setattr(
        maintenance, "create_postgresql_snapshot", lambda db, **_: calls.append(db) or Path("shop.dump"),
    )
    remote = RemoteBackups(client)
    assert remote.policy() is None
    assert remote.status() is None
    # Missing routes reply before reading a body, which can reset the connection on Windows.
    for method, path in (("GET", "/v1/backups/status"), ("POST", "/v1/backups/retry")):
        with pytest.raises(ApiError) as error:
            client._request(method, path)
        assert error.value.status == 404
    assert remote.snapshot(automatic=True) is None
    assert not calls
    assert remote.snapshot(automatic=False) == "shop.dump"
    assert calls == [target]
    with pytest.raises(ApiError, match="PostgreSQL"):
        remote.restore("20200101-000000-000000")
    with pytest.raises(ApiError, match="PostgreSQL"):
        remote.save(BackupPolicy())
