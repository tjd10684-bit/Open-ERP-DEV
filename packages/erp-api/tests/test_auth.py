import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import uvicorn

from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts, audit, auth_admin, server_pilot
from erp_api.access_client import RemoteAccessStore
from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError, RemoteBoardStore, RemoteMachineCapacityStore
from erp_api.local import LocalApiServer
from erp_api.maintenance_client import RemoteBackups
from master_schedule.board_model import BoardCard
from master_schedule.capacity import Machine
from master_schedule.board_store import BoardStore
from master_schedule.persistence import ScheduleStore
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import DatabaseError, create_database_file, open_connection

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

    assert _request(auth_api_url, "GET", "/v1/auth/audit")[0] == 401
    assert _request(auth_api_url, "GET", "/v1/auth/audit", token=other._token)[0] == 403
    owner.revoke_user_session(operator_session_id)
    owner.set_user_active(operator.account_id, False)
    accounts.set_account_role("operator", accounts.AccessRole.OFFICE, password=NEW_PASSWORD)

    status, events, headers = _request(auth_api_url, "GET", "/v1/auth/audit", token=owner._token)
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


def test_server_board_assignment_and_audit_are_transactional(auth_api_url, monkeypatch):
    build = PartBuild(customer="Synthetic", part_number="AUDIT", revision="A", operation_lines=[
        OperationLine(op_type="Saw Cut", description="Cut stock", total_minutes=2),
    ])
    PartBuildStore.save(build)
    order = PurchaseOrder(customer="Synthetic", po_number="AUDIT-BOARD")
    line = order.add_line_item("AUDIT", "A", 3, "2027-01-15", build.entity_id)
    PurchaseOrderStore.save(order)
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    operator = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    accounts.set_account_role("operator", accounts.AccessRole.SHOP_FLOOR, password=NEW_PASSWORD)
    shop = ApiClient(auth_api_url)
    shop.login("operator", NEW_PASSWORD)
    board = RemoteBoardStore(shop)
    capacity = RemoteMachineCapacityStore(shop)
    machine = Machine("Audit Saw", "Saw")
    capacity.save(machine)
    card = next(card for card in board.load_state([])[1] if card.row.line_id == line.entity_id)

    def fail_audit(*_args):
        raise DatabaseError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        with pytest.raises(ApiError) as error:
            board.assign_machines(card, {0: machine.entity_id})
    assert error.value.status == 503
    unchanged = next(item for item in board.load_state([])[1] if item.row.line_id == line.entity_id)
    assert unchanged.version == card.version and not unchanged.reviewed
    assert unchanged.steps[0].machine_id == ""
    assert not [entry for entry in owner.auth_audit_history() if entry.action == "shop_board.machines.assign"]

    original_audit = accounts.audit_business_transaction

    def remove_role_before_audit(connection, session_id, role, action, targets):
        connection.execute("DELETE FROM erp_account_roles WHERE account_id=?", (operator.account_id,))
        original_audit(connection, session_id, role, action, targets)

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", remove_role_before_audit)
        with pytest.raises(ApiError) as error:
            board.assign_machines(unchanged, {0: machine.entity_id})
    assert error.value.status == 403
    assert shop.current_user()["role"] == "shop_floor"
    assert next(item for item in board.load_state([])[1] if item.row.line_id == line.entity_id).steps[0].machine_id == ""

    board.assign_machines(unchanged, {0: machine.entity_id})
    updated = next(item for item in board.load_state([])[1] if item.row.line_id == line.entity_id)
    assert updated.steps[0].machine_id == machine.entity_id
    entry = next(entry for entry in owner.auth_audit_history() if entry.action == "shop_board.machines.assign")
    assert entry.actor_id == operator.account_id and entry.target_id == line.entity_id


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
        assert _request(server.base_url, "GET", "/v1/pilot/schedule", token=server.token)[0] == 404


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


def test_pilot_schedule_enforces_grants_and_projects_prices_on_the_server(
    auth_api_url, auth_database, monkeypatch, capsys,
):
    order = PurchaseOrder(po_number="12357", customer="Sampleton")
    order.add_line_item("P100", "A", 8, "2026-10-15", unit_price=75.25)
    PurchaseOrderStore.save(order)
    ScheduleStore.load_rows()
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    shop_account = owner.create_user_account("shop", OPERATOR_PASSWORD, is_admin=False)
    office_account = owner.create_user_account("office", OPERATOR_PASSWORD, is_admin=False)
    office = ApiClient(auth_api_url)
    office.login("office", OPERATOR_PASSWORD)

    path = "/v1/pilot/schedule"
    assert _request(auth_api_url, "GET", path, token="unrelated-application-token")[0] == 401
    with pytest.raises(ApiError) as error:
        owner.pilot_schedule()
    assert error.value.status == 403
    assert owner.current_user()["role"] is None
    assert office.current_user()["role"] is None
    assert _request(auth_api_url, "GET", "/v1/master-schedule/rows", token=owner._token)[0] == 403
    assert _request(auth_api_url, "GET", "/v1/shop-board", token=owner._token)[0] == 403

    monkeypatch.setattr("sys.argv", ["auth_admin", "--role", "shop_floor"])
    monkeypatch.setattr("builtins.input", lambda _prompt: "SHOP")
    monkeypatch.setattr(auth_admin, "getpass", lambda _prompt: NEW_PASSWORD)
    auth_admin.main()
    assert "shop_floor" in capsys.readouterr().out
    accounts.set_account_role("office", accounts.AccessRole.OFFICE, password=NEW_PASSWORD)
    with pytest.raises(ApiError) as error:
        office.pilot_schedule()
    assert error.value.status == 401
    with pytest.raises(ApiError) as error:
        office.login("office", OPERATOR_PASSWORD)
    assert error.value.status == 401
    office.login("office", NEW_PASSWORD)
    office_rows = office.master_schedule_rows()
    assert len(office_rows) == 1 and office_rows[0].po_unit_price == 75.25
    office.set_master_schedule_comment(office_rows[0].line_id, "Office-only note")
    office.set_master_schedule_status(office_rows[0].line_id, "BLANKET", expected="")
    assert office.master_schedule_rows()[0].comment == "Office-only note"
    assert office.master_schedule_rows()[0].manual_status == "BLANKET"
    office.set_master_schedule_status(office_rows[0].line_id, "", expected="BLANKET")
    def fake_write(*_args, before_commit, **_kwargs):
        with open_connection(auth_database) as connection:
            database.begin_write(connection)
            before_commit(connection)

    def fake_auto_close(*, audit):
        with open_connection(auth_database) as connection:
            database.begin_write(connection)
            audit(["auto-closed-line"])(connection)
        return ["auto-closed-line"]

    with monkeypatch.context() as patch:
        patch.setattr(ScheduleStore, "close_confirmed_lines", fake_write)
        patch.setattr(ScheduleStore, "reopen_confirmed_line", fake_write)
        patch.setattr(ScheduleStore, "auto_close_paid_lines", fake_auto_close)
        office.close_master_schedule_lines(["closed-line"])
        office.reopen_master_schedule_line("reopened-line")
        assert office.auto_close_paid_lines() == ["auto-closed-line"]
    schedule_events = [
        event for event in owner.auth_audit_history()
        if event.action.startswith("master_schedule.")
    ]
    assert {event.action for event in schedule_events} == {
        "master_schedule.comment.update", "master_schedule.status.update",
        "master_schedule.lines.close", "master_schedule.line.reopen", "master_schedule.lines.auto_close",
    }
    assert len(schedule_events) == 6
    assert all(
        event.actor_name == "office" and event.actor_id == office_account.account_id
        for event in schedule_events
    )
    assert {event.target_id for event in schedule_events} == {
        office_rows[0].line_id, "closed-line", "reopened-line", "auto-closed-line",
    }
    for account in (shop_account, office_account):
        with pytest.raises(ApiError) as error:
            owner.reset_user_password(account.account_id, OPERATOR_PASSWORD)
        assert error.value.status == 409

    _, login, _ = _request(auth_api_url, "POST", "/v1/auth/login", body={
        "username": "shop", "password": NEW_PASSWORD,
    })
    shop_token = login["access_token"]
    shop = ApiClient(auth_api_url, shop_token)
    assert shop.current_user()["role"] == "shop_floor"
    status, data, headers = _request(auth_api_url, "GET", path + "?show_prices=true&role=office", token=shop_token)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert data == {"show_prices": False, "rows": [{
        "po_number": "12357", "part_number": "P100", "revision": "A", "quantity": 8, "due_date": "2026-10-15",
    }]}
    assert _request(auth_api_url, "POST", path, token=shop_token)[0] == 405
    status, schedule, headers = _request(
        auth_api_url, "GET", "/v1/master-schedule/rows", token=shop_token,
    )
    assert status == 200 and headers["Cache-Control"] == "no-store"
    row = schedule["rows"][0]
    assert row["po_unit_price"] is None and row["quoted_price"] is None
    assert row["comment"] == "" and row["invoices"] == [] and row["terms"] == ""
    assert _request(auth_api_url, "PUT", f"/v1/master-schedule/rows/{row['line_id']}/comment",
                    body={"comment": "forbidden"}, token=shop_token)[0] == 403
    assert _request(auth_api_url, "POST", "/v1/master-schedule/auto-close", body={}, token=shop_token)[0] == 403
    status, board, _ = _request(auth_api_url, "GET", "/v1/shop-board", token=shop_token)
    assert status == 200
    for card in board["cards"]:
        assert card["row"]["po_unit_price"] is None
        assert card["row"]["quoted_price"] is None
        assert card["row"]["comment"] == "" and card["row"]["invoices"] == []
    capacity = RemoteMachineCapacityStore(shop)
    machine = Machine("Server Saw", "Saw", 8, (0, 1, 2, 3, 4))
    capacity.save(machine)
    assert machine in capacity.load()
    capacity.delete(machine.entity_id)
    remote_board = RemoteBoardStore(shop)
    remote_board.add_station("Audit Test")
    card = BoardCard(row=shop.master_schedule_rows()[0])
    with monkeypatch.context() as patch:
        for operation in ("review", "advance", "relocate", "undo", "assign_machines"):
            patch.setattr(BoardStore, operation, fake_write)
        remote_board.review(card, "", [])
        remote_board.advance(card)
        remote_board.relocate(card, "Saw")
        remote_board.undo(card)
        remote_board.assign_machines(card, {0: "machine-id"})
    board_events = [
        event for event in owner.auth_audit_history()
        if event.action.startswith("shop_board.")
    ]
    assert {event.action for event in board_events} == {
        "shop_board.machine.save", "shop_board.machine.delete", "shop_board.station.create",
        "shop_board.route.review", "shop_board.operations.advance", "shop_board.card.relocate",
        "shop_board.operations.undo", "shop_board.machines.assign",
    }
    assert all(event.actor_name == "shop" and event.actor_id == shop_account.account_id for event in board_events)
    assert {event.target_id for event in board_events} == {machine.entity_id, "Audit Test", card.row.line_id}
    original_comment = "Audit write failure check"

    def fail_audit(*_args):
        raise DatabaseError("audit database unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "audit_business_transaction", fail_audit)
        status, error, _ = _request(
            auth_api_url, "PUT", f"/v1/master-schedule/rows/{office_rows[0].line_id}/comment",
            token=office._token, body={"comment": original_comment},
        )
    assert status == 503
    assert "not saved" in error["detail"]
    assert ScheduleStore.load_rows(include_closed=True, include_components=True)[0].comment == "Office-only note"
    show_prices, (row,) = office.pilot_schedule()
    assert show_prices is True and row.po_unit_price == "75.25" and row.part_number == "P100"
    accounts.set_account_role("office", accounts.AccessRole.ADMIN, password=NEW_PASSWORD)
    office.login("office", NEW_PASSWORD)
    assert office.current_user()["role"] == "admin" and office.current_user()["is_admin"] is False
    assert office.pilot_schedule()[0] is True

    accounts.set_account_role("shop", None)
    assert shop.current_user()["role"] is None
    assert _request(auth_api_url, "GET", path, token=shop_token)[0] == 403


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
