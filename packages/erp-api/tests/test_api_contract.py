"""The contract number check between clients and the server (erp_api.compatibility), and the record of
the server's routes and fields that reminds us to decide whether a change needs a new contract number."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from erp_api import accounts, app as app_module, client as client_module
from erp_api.accounts import SKIP_RELEASE_ACTION
from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError, IncompatibleServerError
from erp_api.compatibility import (
    CLIENT_TOO_OLD, COMPATIBILITY_PATH, CONTRACT, CONTRACT_HEADER, FIRST_CONTRACT, OLDEST_CLIENT_CONTRACT,
    RELEASE_HEADER, SERVER_TOO_OLD, ServerContract,
)

from erp_api_testkit import OPERATOR_PASSWORD, OWNER_PASSWORD, raw_request, serving

SNAPSHOT = Path(__file__).with_name("api_contract.json")
UPDATE_SNAPSHOT = "OPEN_ERP_UPDATE_CONTRACT_SNAPSHOT"


def test_server_states_its_contract_before_sign_in_and_refuses_clients_it_cannot_serve(auth_api_url, monkeypatch):
    status, body, _ = raw_request(auth_api_url, "GET", COMPATIBILITY_PATH)
    assert (status, body) == (200, {
        "api_version": "1", "contract": CONTRACT, "oldest_client_contract": OLDEST_CLIENT_CONTRACT,
    })
    # The 401 shows each request got past the contract check to the sign-in check.
    assert raw_request(auth_api_url, "GET", "/health")[0] == 401
    status, body, _ = raw_request(auth_api_url, "GET", "/health", contract=False)
    assert (status, body["detail"]["error"]) == (426, CLIENT_TOO_OLD), "No header is contract 1 (desktops up to 0.4.8)."

    monkeypatch.setattr(app_module, "SERVER_CONTRACT", ServerContract(3, 2))
    for sent, problem in ((None, CLIENT_TOO_OLD), ("1", CLIENT_TOO_OLD), ("4", SERVER_TOO_OLD)):
        status, body, _ = raw_request(auth_api_url, "GET", "/health", headers={CONTRACT_HEADER: sent} if sent else None,
                                      contract=sent is not None)
        assert status == 426
        assert body["detail"]["error"] == problem
        assert (body["detail"]["contract"], body["detail"]["oldest_client_contract"]) == (3, 2)
    assert raw_request(auth_api_url, "GET", "/health", headers={CONTRACT_HEADER: "2"})[0] == 401
    assert raw_request(auth_api_url, "GET", "/health", headers={CONTRACT_HEADER: "two"})[0] == 400
    status, body, _ = raw_request(auth_api_url, "GET", COMPATIBILITY_PATH, headers={CONTRACT_HEADER: "4"})
    assert (status, body["contract"], body["oldest_client_contract"]) == (200, 3, 2), "Always answers."


def test_desktop_checks_the_server_before_sign_in_and_names_the_side_to_update(auth_api_url, monkeypatch):
    client = ApiClient(auth_api_url)
    assert client.check_compatibility() == ServerContract(CONTRACT, OLDEST_CLIENT_CONTRACT)

    newer_server = ServerContract(CONTRACT + 2, CONTRACT + 1)
    monkeypatch.setattr(app_module, "SERVER_CONTRACT", newer_server)
    with pytest.raises(IncompatibleServerError, match="too old for the server") as raised:
        client.check_compatibility()
    assert (raised.value.problem, raised.value.server) == (CLIENT_TOO_OLD, newer_server)
    # A desktop left open while the server is updated gets the same explanation from its next request.
    with pytest.raises(IncompatibleServerError, match="too old for the server"):
        client.health()

    monkeypatch.setattr(client_module, "CONTRACT", CONTRACT + 3)
    with pytest.raises(IncompatibleServerError, match="newer than the server") as raised:
        client.check_compatibility()
    assert raised.value.problem == SERVER_TOO_OLD


def test_servers_from_before_the_check_count_as_the_first_contract(auth_database):
    app = create_app(None)
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", "") != COMPATIBILITY_PATH]
    with serving(app) as url:
        assert ApiClient(url).compatibility() == FIRST_CONTRACT


def test_server_tells_its_administrators_which_newer_desktops_it_refused_after_the_right_password(
        auth_api_url, monkeypatch):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(auth_api_url)
    owner.login("owner", OWNER_PASSWORD)
    owner.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    owner.create_user_account("helper", OPERATOR_PASSWORD, is_admin=False)

    def newer_sign_in(release, password=OPERATOR_PASSWORD, username="operator"):
        headers = {CONTRACT_HEADER: str(CONTRACT + 1), **({RELEASE_HEADER: release} if release else {})}
        return raw_request(auth_api_url, "POST", "/v1/auth/login",
                           body={"username": username, "password": password}, headers=headers)

    assert newer_sign_in("9.1.0", "not the password")[0] == 401
    status, body, _ = newer_sign_in("9.1.0")
    assert (status, body["detail"]["error"]) == (426, SERVER_TOO_OLD), "Refused, without a session."
    for release in ("9.1.0", "9.0.2", None):
        assert newer_sign_in(release)[0] == 426
    assert newer_sign_in("nine", OWNER_PASSWORD, "owner")[0] == 426
    assert [(item.release, item.contract, item.username, item.attempts) for item in owner.newer_clients()] == [
        ("9.1.0", CONTRACT + 1, "operator", 2), ("9.0.2", CONTRACT + 1, "operator", 1),
    ], "Only right passwords from a named release are noted."

    helper = ApiClient(auth_api_url)
    helper.login("helper", OPERATOR_PASSWORD)
    with pytest.raises(ApiError) as refused:
        helper.newer_clients()
    assert refused.value.status == 403, "Setup administrators only."
    original = app_module.SERVER_CONTRACT
    monkeypatch.setattr(app_module, "SERVER_CONTRACT", ServerContract(CONTRACT + 1, OLDEST_CLIENT_CONTRACT))
    assert owner.newer_clients() == [], "An updated server accepts them, so the message clears."
    monkeypatch.setattr(app_module, "SERVER_CONTRACT", original)

    owner.skip_newer_release("9.0.2")
    assert [item.release for item in owner.newer_clients()] == ["9.1.0"]
    owner.skip_newer_release("9.1.0")
    assert owner.newer_clients() == []
    with pytest.raises(ApiError) as refused:
        owner.skip_newer_release("nine")
    assert refused.value.status == 400
    assert sorted(entry.target_id for entry in owner.auth_audit_history() if entry.action == SKIP_RELEASE_ACTION) == [
        "9.0.2", "9.1.0",
    ]
    # A later version brings the message back; the desktop names its release itself.
    with monkeypatch.context() as newer_desktop:
        newer_desktop.setattr(client_module, "CONTRACT", CONTRACT + 1)
        with pytest.raises(IncompatibleServerError):
            ApiClient(auth_api_url, release="9.3.0").login("helper", OPERATOR_PASSWORD)
    assert [(item.release, item.username) for item in owner.newer_clients()] == [("9.3.0", "helper")]


def _without_wording(value):
    """The schema without descriptions and titles, which no client depends on."""
    if isinstance(value, dict):
        return {
            key: _without_wording(item) for key, item in value.items()
            if not (key in ("description", "summary", "title", "operationId") and isinstance(item, str))
        }
    if isinstance(value, list):
        return [_without_wording(item) for item in value]
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(_without_wording(value), sort_keys=True).encode()).hexdigest()[:12]


def _current_contract():
    schema = create_app(None).openapi()
    return {
        "contract": CONTRACT,
        "oldest_client_contract": OLDEST_CLIENT_CONTRACT,
        "routes": {
            f"{method.upper()} {path}": _digest(operation)
            for path, operations in schema["paths"].items() for method, operation in operations.items()
        },
        "models": {name: _digest(model) for name, model in schema.get("components", {}).get("schemas", {}).items()},
    }


def _differences(recorded, current):
    lines = [f"{name}: {recorded.get(name)} -> {current[name]}"
             for name in ("contract", "oldest_client_contract") if recorded.get(name) != current[name]]
    for section in ("routes", "models"):
        before, after = recorded.get(section, {}), current[section]
        lines += [f"added {name}" for name in sorted(after.keys() - before.keys())]
        lines += [f"removed {name}" for name in sorted(before.keys() - after.keys())]
        lines += [f"changed {name}" for name in sorted(before.keys() & after.keys()) if before[name] != after[name]]
    return lines


def test_server_routes_and_fields_match_the_recorded_contract():
    current = _current_contract()
    if os.environ.get(UPDATE_SNAPSHOT) == "1":
        SNAPSHOT.write_text(json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
        return
    differences = _differences(json.loads(SNAPSHOT.read_text(encoding="utf-8")), current)
    if differences:
        shown = "\n  ".join(differences[:30] + ([f"... and {len(differences) - 30} more"] if len(differences) > 30 else []))
        pytest.fail(
            f"The server's routes or fields changed since {SNAPSHOT.name} was recorded:\n  {shown}\n"
            "Decide in erp_api/compatibility.py: raise CONTRACT when desktops will rely on this change, and "
            "OLDEST_CLIENT_CONTRACT too when older desktops can no longer work. Additions that desktops only "
            "use after checking the /health features need neither. Then record the result by running this test "
            f"with {UPDATE_SNAPSHOT}=1.",
            pytrace=False,
        )
