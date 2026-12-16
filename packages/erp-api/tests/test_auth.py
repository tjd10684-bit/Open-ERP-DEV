import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import uvicorn

from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts, auth_admin, server_pilot
from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer
from erp_api.maintenance_client import RemoteBackups
from qms_common import database
from qms_common.database import create_database_file, open_connection

OWNER_PASSWORD = "correct horse battery staple"
OPERATOR_PASSWORD = "a different secure password"
NEW_PASSWORD = "the replacement password"


@pytest.fixture
def auth_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "auth.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def auth_api_url(auth_database):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        create_app(None), log_level="error", access_log=False, lifespan="off", proxy_headers=False,
    ))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not server.started:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
        raise RuntimeError("The test API server did not start.")
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()


def _request(url, method, path, *, token=None, body=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url + path, json.dumps(body).encode() if body is not None else None, headers, method=method)
    try:
        response = urlopen(request, timeout=5)
    except HTTPError as error:
        response = error
    with response:
        data = response.read()
        return response.status, json.loads(data) if data else None, response.headers


def test_server_api_login_applies_and_revokes_session(auth_database, auth_api_url):
    client = ApiClient(auth_api_url)

    with pytest.raises(ApiError) as error:
        client.health()
    assert error.value.status == 401
    with pytest.raises(ApiError) as error:
        client.login("owner", OWNER_PASSWORD)
    assert error.value.status == 401

    with pytest.raises(ValueError, match="at least 12"):
        accounts.create_first_admin("owner", "short")
    account = accounts.create_first_admin("owner", OWNER_PASSWORD)
    assert account.employee_id is None
    with pytest.raises(accounts.AccountConflict, match="already exists"):
        accounts.create_first_admin("second-owner", NEW_PASSWORD)
    with open_connection(auth_database) as connection:
        assert connection.execute("SELECT password_hash FROM erp_user_accounts").fetchone()[0] != OWNER_PASSWORD

    identity = client.login("OWNER", OWNER_PASSWORD)
    assert identity["id"] == account.account_id
    assert client.health()["status"] == "ok"
    assert client.current_user()["id"] == account.account_id
    client.logout()
    with pytest.raises(ApiError) as error:
        client.health()
    assert error.value.status == 401


def test_admin_account_lifecycle_and_permissions(auth_api_url):
    admin = accounts.create_first_admin("owner", OWNER_PASSWORD)
    employee = Employee(name="Operator", employee_number="415")
    EmployeeStore.save(employee)
    sign_in = "/v1/auth/login"
    users = "/v1/auth/accounts"
    status, owner, _ = _request(auth_api_url, "POST", sign_in, body={
        "username": "owner", "password": OWNER_PASSWORD,
    })
    assert status == 200
    admin_token = owner["access_token"]
    create = {"username": "operator", "password": OPERATOR_PASSWORD, "employee_id": employee.entity_id}
    assert _request(auth_api_url, "POST", users, body=create)[0] == 401
    assert _request(auth_api_url, "POST", users, token=admin_token, body={**create, "employee_id": "missing"})[0] == 400
    status, operator, _ = _request(auth_api_url, "POST", users, token=admin_token, body=create)
    assert status == 201
    assert operator["employee_id"] == employee.entity_id
    assert _request(auth_api_url, "POST", users, token=admin_token, body={**create, "username": "OPERATOR"})[0] == 409
    operator_url = f"{users}/{operator['id']}"
    status, session, _ = _request(auth_api_url, "POST", sign_in, body=create)
    assert status == 200
    operator_token = session["access_token"]
    assert _request(auth_api_url, "GET", users, token=operator_token)[0] == 403
    assert _request(auth_api_url, "POST", users, token=operator_token, body={**create, "is_admin": True})[0] == 403
    assert _request(auth_api_url, "PUT", f"{operator_url}/active", token=operator_token, body={"active": False})[0] == 403
    assert _request(auth_api_url, "POST", f"{operator_url}/reset-password", token=operator_token, body={
        "password": NEW_PASSWORD,
    })[0] == 403

    status, error, _ = _request(auth_api_url, "POST", f"{operator_url}/reset-password", token=admin_token, body={
        "password": NEW_PASSWORD * 100,
    })
    assert status == 422 and NEW_PASSWORD not in json.dumps(error)
    assert _request(auth_api_url, "PUT", f"{users}/{admin.account_id}/active", token=admin_token, body={
        "active": False,
    })[0] == 409
    assert _request(auth_api_url, "POST", f"{operator_url}/reset-password", token=admin_token, body={
        "password": NEW_PASSWORD,
    })[0] == 204
    assert _request(auth_api_url, "GET", "/v1/auth/me", token=operator_token)[0] == 401
    assert _request(auth_api_url, "POST", sign_in, body=create)[0] == 401
    status, session, _ = _request(auth_api_url, "POST", sign_in, body={**create, "password": NEW_PASSWORD})
    assert status == 200

    assert _request(auth_api_url, "PUT", f"{operator_url}/active", token=admin_token, body={"active": False})[0] == 204
    assert _request(auth_api_url, "POST", sign_in, body={**create, "password": NEW_PASSWORD})[0] == 401
    status, listed, _ = _request(auth_api_url, "GET", users, token=admin_token)
    assert status == 200
    assert listed == [{**operator, "active": False}, {
        "id": admin.account_id, "username": "owner", "active": True, "employee_id": None, "is_admin": True,
    }]
    assert EmployeeStore.load(employee.entity_id).employee_number == "415"
    assert _request(auth_api_url, "PUT", f"{operator_url}/active", token=admin_token, body={"active": True})[0] == 204
    assert _request(auth_api_url, "GET", "/v1/auth/me", token=session["access_token"])[0] == 401
    assert _request(auth_api_url, "POST", sign_in, body={**create, "password": NEW_PASSWORD})[0] == 200


def test_concurrent_disables_keep_one_active_administrator(auth_database):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner_session, _ = accounts.sign_in("owner", OWNER_PASSWORD, peer="office")
    accounts.create_account(owner_session.session_id, "backup", OPERATOR_PASSWORD, is_admin=True)
    backup_session, _ = accounts.sign_in("backup", OPERATOR_PASSWORD, peer="office")
    barrier = threading.Barrier(2)

    def disable(session):
        barrier.wait(timeout=5)
        try:
            accounts.set_account_active(session.session_id, session.account.account_id, False)
        except accounts.AccountConflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(disable, [owner_session, backup_session])) == [False, True]
    with open_connection(auth_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM erp_user_accounts WHERE is_admin=1 AND active=1").fetchone()[0] == 1


def test_trusted_recovery_resets_only_an_existing_admin(auth_database, monkeypatch, capsys):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    session, token = accounts.sign_in("owner", OWNER_PASSWORD, peer="office")
    accounts.create_account(session.session_id, "operator", OPERATOR_PASSWORD)
    with pytest.raises(accounts.AccountNotFound):
        accounts.recover_admin("operator", NEW_PASSWORD)
    with pytest.raises(accounts.AccountNotFound):
        accounts.recover_admin("missing", NEW_PASSWORD)

    monkeypatch.setattr("sys.argv", ["auth_admin", "--recover"])
    monkeypatch.setattr("builtins.input", lambda _prompt: "owner")
    monkeypatch.setattr(auth_admin, "getpass", lambda _prompt: NEW_PASSWORD)
    auth_admin.main()

    output = capsys.readouterr().out
    assert str(auth_database) in output and NEW_PASSWORD not in output
    assert accounts.resolve_session(token) is None
    assert accounts.sign_in("owner", OWNER_PASSWORD, peer="office") is None
    assert accounts.sign_in("owner", NEW_PASSWORD, peer="office") is not None


def test_password_reset_during_login_cannot_issue_a_session_for_old_password(auth_database, monkeypatch):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    original_verify = accounts._verify_password

    def verify_then_reset(password, password_hash):
        verified = original_verify(password, password_hash)
        accounts.recover_admin("owner", NEW_PASSWORD)
        return verified

    monkeypatch.setattr(accounts, "_verify_password", verify_then_reset)
    assert accounts.sign_in("owner", OWNER_PASSWORD, peer="office") is None


def test_rate_limit_shares_normalized_account_budget_and_reports_retry(auth_api_url, monkeypatch):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    monkeypatch.setattr(accounts, "time", lambda: 10_000)
    url = "/v1/auth/login"
    for _ in range(5):
        assert _request(auth_api_url, "POST", url, body={"username": " OWNER ", "password": "wrong"})[0] == 401
    status, _, headers = _request(auth_api_url, "POST", url, body={"username": "owner", "password": OWNER_PASSWORD})
    assert status == 429
    assert headers["Retry-After"] == "60"
    with pytest.raises(accounts.LoginThrottled):
        accounts.sign_in("owner", OWNER_PASSWORD, peer="other station")
    monkeypatch.setattr(accounts, "time", lambda: 10_060)
    assert _request(auth_api_url, "POST", url, body={"username": "owner", "password": OWNER_PASSWORD})[0] == 200


def test_login_peer_limit_covers_multiple_unknown_usernames(auth_database, monkeypatch):
    monkeypatch.setattr(accounts, "_verify_password", lambda _password, _encoded: False)
    for index in range(30):
        assert accounts.sign_in(f"unknown{index}", "wrong", peer="first station") is None
    with pytest.raises(accounts.LoginThrottled):
        accounts.sign_in("different", "wrong", peer="first station")
    assert accounts.sign_in("different", "wrong", peer="second station") is None


def test_local_application_token_cannot_access_user_management():
    with LocalApiServer() as server:
        assert ApiClient(server.base_url, server.token).health()["status"] == "ok"
        assert _request(server.base_url, "GET", "/v1/auth/accounts", token=server.token)[0] == 404


def test_server_pilot_only_exposes_administrator_setup_and_identity(auth_api_url, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "host-config"))
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    account = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    operator = ApiClient(auth_api_url)
    operator.login("operator", OPERATOR_PASSWORD)
    assert operator.workspace()["workspace_id"] == owner.workspace()["workspace_id"]

    for client in (owner, operator):
        with pytest.raises(ApiError) as error:
            client.master_schedule_rows()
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
    with pytest.raises(ApiError) as error:
        backups.restore("20260101-100000-000000")
    assert error.value.status == 404

    owner.set_user_active(account.account_id, False)
    with pytest.raises(ApiError) as error:
        operator.current_user()
    assert error.value.status == 401
