"""Server accounts: sign-in, sessions, password recovery, sign-in limits and the account audit history."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts, auth_admin
from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer
from qms_common import database
from qms_common.database import open_connection

from erp_api_testkit import NEW_PASSWORD, OPERATOR_PASSWORD, OWNER_PASSWORD, raw_request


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
    status, owner, _ = raw_request(auth_api_url, "POST", sign_in, body={
        "username": "owner", "password": OWNER_PASSWORD,
    })
    assert status == 200
    admin_token = owner["access_token"]
    create = {"username": "operator", "password": OPERATOR_PASSWORD, "employee_id": employee.entity_id}
    assert raw_request(auth_api_url, "POST", users, body=create)[0] == 401
    assert raw_request(auth_api_url, "POST", users, token=admin_token, body={**create, "employee_id": "missing"})[0] == 400
    status, operator, _ = raw_request(auth_api_url, "POST", users, token=admin_token, body=create)
    assert status == 201
    assert operator["employee_id"] == employee.entity_id
    assert raw_request(auth_api_url, "POST", users, token=admin_token, body={**create, "username": "OPERATOR"})[0] == 409
    operator_url = f"{users}/{operator['id']}"
    status, session, _ = raw_request(auth_api_url, "POST", sign_in, body=create)
    assert status == 200
    operator_token = session["access_token"]
    assert raw_request(auth_api_url, "GET", users, token=operator_token)[0] == 403
    assert raw_request(auth_api_url, "POST", users, token=operator_token, body={**create, "is_admin": True})[0] == 403
    assert raw_request(auth_api_url, "PUT", f"{operator_url}/active", token=operator_token, body={"active": False})[0] == 403
    assert raw_request(auth_api_url, "POST", f"{operator_url}/reset-password", token=operator_token, body={
        "password": NEW_PASSWORD,
    })[0] == 403

    status, error, _ = raw_request(auth_api_url, "POST", f"{operator_url}/reset-password", token=admin_token, body={
        "password": NEW_PASSWORD * 100,
    })
    assert status == 422 and NEW_PASSWORD not in json.dumps(error)
    assert raw_request(auth_api_url, "PUT", f"{users}/{admin.account_id}/active", token=admin_token, body={
        "active": False,
    })[0] == 409
    assert raw_request(auth_api_url, "POST", f"{operator_url}/reset-password", token=admin_token, body={
        "password": NEW_PASSWORD,
    })[0] == 204
    assert raw_request(auth_api_url, "GET", "/v1/auth/me", token=operator_token)[0] == 401
    assert raw_request(auth_api_url, "POST", sign_in, body=create)[0] == 401
    status, session, _ = raw_request(auth_api_url, "POST", sign_in, body={**create, "password": NEW_PASSWORD})
    assert status == 200

    assert raw_request(auth_api_url, "PUT", f"{operator_url}/active", token=admin_token, body={"active": False})[0] == 204
    assert raw_request(auth_api_url, "POST", sign_in, body={**create, "password": NEW_PASSWORD})[0] == 401
    status, listed, _ = raw_request(auth_api_url, "GET", users, token=admin_token)
    assert status == 200
    assert listed == [{**operator, "active": False}, {
        "id": admin.account_id, "username": "owner", "active": True, "employee_id": None, "is_admin": True,
    }]
    assert EmployeeStore.load(employee.entity_id).employee_number == "415"
    assert raw_request(auth_api_url, "PUT", f"{operator_url}/active", token=admin_token, body={"active": True})[0] == 204
    assert raw_request(auth_api_url, "GET", "/v1/auth/me", token=session["access_token"])[0] == 401
    assert raw_request(auth_api_url, "POST", sign_in, body={**create, "password": NEW_PASSWORD})[0] == 200


def test_admin_lists_and_revokes_sessions_but_cannot_revoke_current_session(auth_api_url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    admin = ApiClient(auth_api_url)
    admin.login("owner", OWNER_PASSWORD)
    admin.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    operator_one = ApiClient(auth_api_url)
    operator_one.login("operator", OPERATOR_PASSWORD)
    operator_two = ApiClient(auth_api_url)
    operator_two.login("operator", OPERATOR_PASSWORD)

    sessions = admin.user_sessions()
    current_id = admin.current_user()["session_id"]
    assert {item.username for item in sessions} == {"owner", "operator"}
    assert len(sessions) == 3
    assert next(item for item in sessions if item.is_current).session_id == current_id
    revoked_id = operator_one.current_user()["session_id"]

    with pytest.raises(ApiError) as error:
        admin.revoke_user_session(current_id)
    assert error.value.status == 409
    assert admin.current_user()["session_id"] == current_id
    with pytest.raises(ApiError) as error:
        operator_two.user_sessions()
    assert error.value.status == 403
    with pytest.raises(ApiError) as error:
        operator_two.revoke_user_session(operator_two.current_user()["session_id"])
    assert error.value.status == 403

    admin.revoke_user_session(revoked_id)
    with pytest.raises(ApiError) as error:
        operator_one.current_user()
    assert error.value.status == 401
    assert operator_two.current_user()["username"] == "operator"
    assert {item.session_id for item in admin.user_sessions()} == {
        current_id, operator_two.current_user()["session_id"],
    }


def test_server_audit_records_verified_actor_and_host_changes_without_secrets(auth_api_url, auth_database):
    owner_account = accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    operator = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    other = ApiClient(auth_api_url)
    other.login("operator", OPERATOR_PASSWORD)
    operator_session_id = other.current_user()["session_id"]

    assert raw_request(auth_api_url, "GET", "/v1/auth/audit")[0] == 401
    assert raw_request(auth_api_url, "GET", "/v1/auth/audit", token=other._token)[0] == 403
    owner.revoke_user_session(operator_session_id)
    owner.set_user_active(operator.account_id, False)
    accounts.set_account_role("operator", accounts.AccessRole.OFFICE, password=NEW_PASSWORD)

    status, events, headers = raw_request(auth_api_url, "GET", "/v1/auth/audit", token=owner._token)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert [event["action"] for event in events] == [
        "account.role.office", "account.disable", "session.revoke", "account.create",
        "account.create_first_admin",
    ]
    assert all(event["actor_id"] == owner_account.account_id for event in events[1:4])
    assert all(event["actor_session_id"] == owner.current_user()["session_id"] for event in events[1:4])
    assert events[0]["actor_name"] == "trusted_host" and events[0]["actor_id"] is None
    assert events[2]["target_id"] == operator_session_id
    assert events[3]["target_id"] == operator.account_id
    assert all(event["occurred_at"].endswith("+00:00") for event in events)
    assert OWNER_PASSWORD not in json.dumps(events) and NEW_PASSWORD not in json.dumps(events)
    with open_connection(auth_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM erp_auth_audit").fetchone()[0] == 5


def test_account_change_rolls_back_if_audit_write_fails(auth_database, monkeypatch):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    session, _ = accounts.sign_in("owner", OWNER_PASSWORD, peer="office")

    def reject_audit(*_args):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(accounts, "_record_audit", reject_audit)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        accounts.create_account(session.session_id, "operator", OPERATOR_PASSWORD)
    with open_connection(auth_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM erp_user_accounts").fetchone()[0] == 1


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
        assert raw_request(auth_api_url, "POST", url, body={"username": " OWNER ", "password": "wrong"})[0] == 401
    status, _, headers = raw_request(auth_api_url, "POST", url, body={"username": "owner", "password": OWNER_PASSWORD})
    assert status == 429
    assert headers["Retry-After"] == "60"
    with pytest.raises(accounts.LoginThrottled):
        accounts.sign_in("owner", OWNER_PASSWORD, peer="other station")
    monkeypatch.setattr(accounts, "time", lambda: 10_060)
    assert raw_request(auth_api_url, "POST", url, body={"username": "owner", "password": OWNER_PASSWORD})[0] == 200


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
        assert raw_request(server.base_url, "GET", "/v1/auth/accounts", token=server.token)[0] == 404
        assert raw_request(server.base_url, "GET", "/v1/pilot/schedule", token=server.token)[0] == 404


def test_existing_schedule_grants_migrate_to_account_roles(auth_database):
    account = accounts.create_first_admin("owner", OWNER_PASSWORD)
    with database.open_connection() as connection:
        connection.execute(
            "CREATE TABLE erp_schedule_access (account_id TEXT PRIMARY KEY, role TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO erp_schedule_access (account_id, role) VALUES (?, 'shop_floor')",
            (account.account_id,),
        )
        connection.execute("UPDATE schema_migrations SET version=3 WHERE module='erp_auth'")
        accounts.ensure_auth_schema(connection)
        role = connection.execute(
            "SELECT role FROM erp_account_roles WHERE account_id=?", (account.account_id,),
        ).fetchone()[0]
    assert role == "shop_floor"
    accounts.set_account_role("owner", None)
    with database.open_connection() as connection:
        accounts.ensure_auth_schema(connection)
        role = connection.execute(
            "SELECT role FROM erp_account_roles WHERE account_id=?", (account.account_id,),
        ).fetchone()
    assert role is None
