"""Server accounts: sign-in, sessions, password recovery, sign-in limits and the account audit history."""

import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts, auth_admin
from erp_api.access import ROLE_TEMPLATES
from erp_api.client import ApiClient, ApiError, ServerRole
from erp_api.local import LocalApiServer
from qms_common import database
from qms_common.database import open_connection
from qms_common.database_targets import PostgreSQLTarget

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
    assert listed == [{
        **operator, "active": False, "roles": [], "employee_name": "Operator", "employee_number": "415",
    }, {
        "id": admin.account_id, "username": "owner", "active": True, "employee_id": None, "is_admin": True,
        "roles": [], "employee_name": None, "employee_number": None,
    }]
    assert EmployeeStore.load(employee.entity_id).employee_number == "415"
    assert raw_request(auth_api_url, "PUT", f"{operator_url}/active", token=admin_token, body={"active": True})[0] == 204
    assert raw_request(auth_api_url, "GET", "/v1/auth/me", token=session["access_token"])[0] == 401
    assert raw_request(auth_api_url, "POST", sign_in, body={**create, "password": NEW_PASSWORD})[0] == 200


def test_owner_level_admin_grants_roles_links_employees_and_resets_role_holders_from_a_desktop(auth_api_url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    accounts.set_account_roles("owner", ["admin"], password=OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    helper = owner.create_user_account("helper", OPERATOR_PASSWORD, is_admin=True)
    operator = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    worker = Employee(name="Operator", employee_number="415")
    retired = Employee(name="Retired", employee_number="9", active=False)
    EmployeeStore.save(worker)
    EmployeeStore.save(retired)

    def refused(call, status, text):
        with pytest.raises(ApiError) as error:
            call()
        assert error.value.status == status and text in str(error.value.detail), error.value.detail

    # A setup administrator without the Admin role cannot hand out access, even with its own password.
    setup_only = ApiClient(auth_api_url)
    setup_only.login("helper", OPERATOR_PASSWORD)
    refused(lambda: setup_only.set_user_roles(operator.account_id, ["admin"], confirm_password=OPERATOR_PASSWORD,
                                              password=NEW_PASSWORD), 403, "Users & Permissions")
    refused(lambda: owner.set_user_roles(operator.account_id, ["office"], confirm_password="not my password at all",
                                         password=NEW_PASSWORD), 403, "not your password")
    refused(lambda: owner.set_user_roles(operator.account_id, ["office"], confirm_password=OWNER_PASSWORD), 400,
            "new password")
    refused(lambda: owner.set_user_roles(owner.current_user()["id"], ["office"], confirm_password=OWNER_PASSWORD,
                                         password=NEW_PASSWORD), 409, "server PC")
    refused(lambda: owner.set_user_roles(operator.account_id, ["no_such_role"], confirm_password=OWNER_PASSWORD,
                                         password=NEW_PASSWORD), 400, "no longer exists")
    assert next(a for a in owner.user_accounts() if a.username == "operator").roles == ()

    old_session = ApiClient(auth_api_url)
    old_session.login("operator", OPERATOR_PASSWORD)
    owner.set_user_roles(operator.account_id, ["shop_floor", "hr"], confirm_password=OWNER_PASSWORD,
                         password=NEW_PASSWORD)
    refused(old_session.current_user, 401, "")
    refused(lambda: ApiClient(auth_api_url).login("operator", OPERATOR_PASSWORD), 401, "")
    office = ApiClient(auth_api_url)
    office.login("operator", NEW_PASSWORD)
    me = office.current_user()
    assert me["roles"] == [
        {"role_id": "hr", "name": "Human Resources"}, {"role_id": "shop_floor", "name": "Shop Floor"},
    ]
    # Several roles allow everything any of them allows: Human Resources adds prices and Employee Registry.
    shop_floor, hr = accounts.template_access("shop_floor").permissions, accounts.template_access("hr").permissions
    assert {"see_prices", "employee_registry"} <= hr - shop_floor and set(me["permissions"]) == shop_floor | hr

    # A role holder's password: setup-only administrators are refused; the owner confirms with its own.
    refused(lambda: setup_only.reset_user_password(operator.account_id, OPERATOR_PASSWORD), 409, "business role")
    refused(lambda: setup_only.reset_user_password(operator.account_id, OPERATOR_PASSWORD,
                                                   confirm_password=OPERATOR_PASSWORD), 403, "Users & Permissions")
    owner.reset_user_password(operator.account_id, OPERATOR_PASSWORD, confirm_password=OWNER_PASSWORD)
    refused(office.current_user, 401, "")

    refused(lambda: owner.set_user_employee(operator.account_id, retired.entity_id, confirm_password=OWNER_PASSWORD),
            400, "inactive")
    assert owner.set_user_employee(operator.account_id, worker.entity_id, confirm_password=OWNER_PASSWORD) == "Operator"
    # Linking your own account keeps you signed in on this PC.
    assert owner.set_user_employee(owner.current_user()["id"], worker.entity_id,
                                   confirm_password=OWNER_PASSWORD) == "Operator"
    listed = {account.username: account for account in owner.user_accounts()}
    assert (listed["operator"].role_ids, listed["operator"].employee_name, listed["operator"].employee_number) == (
        ("hr", "shop_floor"), "Operator", "415",
    )
    assert listed["operator"].role_names == "Human Resources, Shop Floor"
    assert listed["helper"].roles == () and listed["helper"].is_admin
    owner.set_user_roles(operator.account_id, [], confirm_password=OWNER_PASSWORD)
    assert next(a for a in owner.user_accounts() if a.username == "operator").roles == ()

    actions = [event.action for event in owner.auth_audit_history()]
    assert actions[:5] == [
        "account.roles.none", "account.employee.link", "account.employee.link", "account.reset_password",
        "account.roles.hr+shop_floor",
    ]
    assert all(event.actor_name == "owner" for event in owner.auth_audit_history()[:5])
    assert helper.account_id not in {event.target_id for event in owner.auth_audit_history()[:5]}


def test_wrong_confirmation_passwords_count_against_the_sign_in_limit(auth_api_url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    accounts.set_account_roles("owner", ["admin"], password=OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    operator = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    statuses = []
    for _ in range(accounts.LOGIN_ACCOUNT_LIMIT - 1):
        try:
            owner.set_user_roles(operator.account_id, [], confirm_password="a wrong guess, again")
        except ApiError as error:
            statuses.append(error.status)
    # Signing in used one try and each wrong password one more: the right one is now throttled too.
    assert statuses == [403] * (accounts.LOGIN_ACCOUNT_LIMIT - 1)
    with pytest.raises(ApiError) as error:
        owner.set_user_roles(operator.account_id, [], confirm_password=OWNER_PASSWORD)
    assert error.value.status == 429


def test_right_confirmation_passwords_do_not_use_up_the_sign_in_limit(auth_api_url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    accounts.set_account_roles("owner", ["admin"], password=OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    operator = owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    for _ in range(accounts.LOGIN_ACCOUNT_LIMIT * 2):
        owner.set_user_roles(operator.account_id, [], confirm_password=OWNER_PASSWORD)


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
    accounts.set_account_roles("operator", ["office"], password=NEW_PASSWORD)

    status, events, headers = raw_request(auth_api_url, "GET", "/v1/auth/audit", token=owner._token)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert [event["action"] for event in events] == [
        "account.roles.office", "account.disable", "session.revoke", "account.create",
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
    location = str(auth_database)
    if isinstance(auth_database, PostgreSQLTarget):
        location = f"{auth_database.database} on {auth_database.host}:{auth_database.port}"
    assert f"Workspace database: {location}" in output and NEW_PASSWORD not in output
    assert accounts.resolve_session(token) is None
    assert accounts.sign_in("owner", OWNER_PASSWORD, peer="office") is None
    assert accounts.sign_in("owner", NEW_PASSWORD, peer="office") is not None


def test_trusted_host_reads_piped_answers_without_prompts_or_echo(auth_database, monkeypatch, capsys):
    def no_terminal(_prompt):
        raise AssertionError("asked the terminal")

    monkeypatch.setattr(auth_admin, "getpass", no_terminal)
    monkeypatch.setattr("builtins.input", no_terminal)

    def run(answers, *arguments):
        monkeypatch.setattr("sys.stdin", io.StringIO(answers))
        monkeypatch.setattr("sys.argv", ["auth_admin", "--answers-stdin", *arguments])
        auth_admin.main()
        return capsys.readouterr().out

    output = run(f"owner\r\n{OWNER_PASSWORD} \n")
    assert "Created the initial administrator account 'owner'." in output and OWNER_PASSWORD not in output
    assert "username:" not in output
    # Only the line ending is removed; spaces belong to the password.
    assert accounts.sign_in("owner", f"{OWNER_PASSWORD} ", peer="office") is not None
    assert "to admin." in run(f"owner\n{NEW_PASSWORD}\n", "--role", "admin")
    assert accounts.sign_in("owner", NEW_PASSWORD, peer="office") is not None
    with pytest.raises(SystemExit, match="ended before every answer"):
        run("owner\n", "--recover")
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
            "SELECT role_id FROM erp_account_roles WHERE account_id=?", (account.account_id,),
        ).fetchone()[0]
    assert role == "shop_floor"
    accounts.set_account_roles("owner", [])
    with database.open_connection() as connection:
        accounts.ensure_auth_schema(connection)
        role = connection.execute(
            "SELECT role_id FROM erp_account_roles WHERE account_id=?", (account.account_id,),
        ).fetchone()
    assert role is None


def test_single_role_accounts_upgrade_to_shared_roles(auth_database):
    owner = accounts.create_first_admin("owner", OWNER_PASSWORD)
    with database.open_connection() as connection:
        # Version 4: one built-in role per account, and no shared roles on this database yet.
        connection.execute("DROP TABLE erp_account_roles")
        connection.execute(
            "CREATE TABLE erp_account_roles (account_id TEXT PRIMARY KEY REFERENCES erp_user_accounts(id) "
            "ON DELETE CASCADE, role TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO erp_account_roles (account_id, role) VALUES (?, 'office')", (owner.account_id,))
        connection.execute("DELETE FROM access_role_permissions")
        connection.execute("DELETE FROM access_roles")
        connection.execute("INSERT INTO access_roles (id, name) VALUES ('mine', 'Office')")
        connection.execute("UPDATE schema_migrations SET version=4 WHERE module='erp_auth'")
        accounts.ensure_auth_schema(connection)
        connection.commit()
    role = accounts.resolve_session(accounts.sign_in("owner", OWNER_PASSWORD, peer="office")[1]).role
    # The granted template comes back under a name that does not clash with the shop's own role.
    assert role.roles == (("office", "Office (server)"),)
    assert role.permissions == accounts.template_access("office").permissions
    accounts.set_account_roles("owner", ["office", "Office"], password=NEW_PASSWORD)
    assert accounts.resolve_session(accounts.sign_in("owner", NEW_PASSWORD, peer="office")[1]).role.role_ids == (
        "mine", "office",
    )


def test_owner_edits_the_shared_roles_but_keeps_held_roles_and_its_own_access(auth_api_url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    accounts.set_account_roles("owner", ["admin"], password=OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    owner.create_user_account("inspector", OPERATOR_PASSWORD, is_admin=False)
    accounts.set_account_roles("inspector", ["quality"], password=NEW_PASSWORD)
    inspector = ApiClient(auth_api_url)
    inspector.login("inspector", NEW_PASSWORD)
    roles = owner.server_roles()
    assert {role.role_id for role in roles} == {template.role_id for template in ROLE_TEMPLATES}

    def edited(role_id, permissions):
        return [replace(role, permissions=permissions(role.permissions)) if role.role_id == role_id else role
                for role in roles]

    def refused(changed, status, text):
        with pytest.raises(ApiError) as error:
            owner.save_server_roles(changed, confirm_password=OWNER_PASSWORD)
        assert error.value.status == status and text in str(error.value.detail), error.value.detail
        assert owner.server_roles() == roles

    refused([role for role in roles if role.role_id != "quality"], 409, "Still given to someone: Quality.")
    refused(edited("admin", lambda held: held - {"access_admin"}), 409, "Keep Users & Permissions")
    refused([*roles, ServerRole("night", " quality ", frozenset())], 400, "must be different")
    with pytest.raises(ApiError) as error:
        owner.save_server_roles(roles, confirm_password="not my password at all")
    assert error.value.status == 403

    # An unused role can go; holders of a changed role sign in again, everyone else stays signed in.
    night = ServerRole("night", "Night Inspection", frozenset({"inspection_front_end"}))
    changed = [role for role in edited("quality", lambda held: held - {"metrology_library"})
               if role.role_id != "auditor"]
    owner.save_server_roles([*changed, night], confirm_password=OWNER_PASSWORD)
    saved = {role.role_id: role for role in owner.server_roles()}
    assert "auditor" not in saved and saved["night"] == night
    assert "metrology_library" not in saved["quality"].permissions
    with pytest.raises(ApiError) as error:
        inspector.current_user()
    assert error.value.status == 401
    assert owner.auth_audit_history()[0].action == "roles.save"
    inspector.login("inspector", NEW_PASSWORD)
    assert "metrology_library" not in inspector.current_user()["permissions"]


def test_trusted_host_gives_roles_by_id_or_name_and_none_removes_them(auth_database, monkeypatch, capsys):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    session, _token = accounts.sign_in("owner", OWNER_PASSWORD, peer="office")
    accounts.create_account(session.session_id, "operator", OPERATOR_PASSWORD)
    monkeypatch.setattr("builtins.input", lambda _prompt: "operator")
    monkeypatch.setattr(auth_admin, "getpass", lambda _prompt: NEW_PASSWORD)

    def run(*roles):
        monkeypatch.setattr("sys.argv", ["auth_admin", *(part for role in roles for part in ("--role", role))])
        auth_admin.main()
        return capsys.readouterr().out

    def roles():
        signed_in = accounts.sign_in("operator", NEW_PASSWORD, peer="office")
        role = accounts.resolve_session(signed_in[1]).role
        return role.role_ids if role is not None else ()

    assert "Set the business roles for 'operator' to quality, shop_floor." in run("Quality", " shop floor ")
    assert roles() == ("quality", "shop_floor")
    with pytest.raises(SystemExit, match="on its own"):
        run("none", "office")
    with pytest.raises(SystemExit, match="No role is called 'Welders'. Roles: accounting"):
        run("Welders")
    assert roles() == ("quality", "shop_floor")
    assert "Set the business roles for 'operator' to none." in run("NONE")
    assert roles() == ()
