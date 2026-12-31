"""Server shop-floor screens (batch B): Time Tracker's own-time rule and account-employee links,
Quality Builder's lookups without prices, and the role checks of Material Certs, Metrology and
Employee Registry."""

from dataclasses import replace
from datetime import date

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from erp_api import accounts, auth, auth_admin, server_routes
from erp_api.client import ApiClient, ApiError
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from time_tracker.persistence import SessionStore, WorkSession

from erp_api_testkit import NEW_PASSWORD, raw_request, role_client, shop_and_office


DAY = date(2027, 1, 4)
LINK_NEEDED = "Link this account to an employee on the server PC before using Time Tracker."


def _session(employee: Employee, start: str, end: str) -> WorkSession:
    return WorkSession(employee_id=employee.entity_id, start=f"2027-01-04T{start}", end=f"2027-01-04T{end}")


def _status(call) -> int:
    with pytest.raises(ApiError) as error:
        call()
    return error.value.status


def _link(monkeypatch, capsys, username: str, number: str) -> str:
    answers = iter([username, number])
    monkeypatch.setattr("sys.argv", ["auth_admin", "--employee"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    auth_admin.main()
    return capsys.readouterr().out


def test_time_tracker_keeps_linked_accounts_to_their_own_time(auth_api_url, monkeypatch, capsys):
    url = auth_api_url
    alice = Employee(name="Alice Turner", employee_number="E1")
    bob = Employee(name="Bob Miller", employee_number="E2")
    for employee in (alice, bob, Employee(name="Carl Retired", employee_number="E3", active=False)):
        EmployeeStore.save(employee)
    bobs = _session(bob, "07:00", "11:00")
    SessionStore.save(bobs)
    owner, shop, office = shop_and_office(url)
    shop_account = next(account for account in owner.user_accounts() if account.username == "shop")

    assert "time_tracker" not in shop.current_user()["modules"]
    assert shop.current_user()["employee_name"] is None
    for client in (shop, office):
        with pytest.raises(ApiError) as error:
            client.time_sessions(alice.entity_id, DAY, DAY)
        assert (error.value.status, error.value.detail) == (403, LINK_NEEDED)

    with pytest.raises(ValueError, match="No employee has that employee number"):
        accounts.set_account_employee("shop", "E9")
    with pytest.raises(ValueError, match="inactive"):
        accounts.set_account_employee("shop", "E3")
    with pytest.raises(accounts.AccountNotFound):
        accounts.set_account_employee("nobody", "E1")
    assert "Linked 'shop' to employee Alice Turner." in _link(monkeypatch, capsys, "SHOP", " e1 ")
    assert _status(shop.current_user) == 401  # the link signs the account out everywhere
    shop.login("shop", NEW_PASSWORD)
    identity = shop.current_user()
    assert (identity["employee_id"], identity["employee_name"]) == (alice.entity_id, "Alice Turner")
    assert "time_tracker" in identity["modules"]
    link = next(entry for entry in owner.auth_audit_history() if entry.action == "account.employee.link")
    assert (link.target_id, link.actor_name) == (shop_account.account_id, "trusted_host")

    # Shop Floor saves, reads and deletes its own time.
    mine = _session(alice, "07:00", "11:30")
    shop.save_time_session_checked(mine, None)
    assert shop.time_sessions(alice.entity_id, DAY, DAY) == [mine]
    assert shop.time_session(mine.entity_id) == mine
    moved = replace(mine, end="2027-01-04T12:00")
    shop.save_time_session_checked(moved, mine)
    assert SessionStore.load(mine.entity_id) == moved
    assert [entry.action for entry in owner.auth_audit_history()].count(
        "POST /v1/time-sessions/{entity_id}/checked",
    ) == 2

    # Another employee's time is closed, whichever way the request names it.
    assert _status(lambda: shop.time_sessions(bob.entity_id, DAY, DAY)) == 403
    assert _status(lambda: shop.time_session(bobs.entity_id)) == 403
    assert _status(lambda: shop.save_time_session_checked(_session(bob, "13:00", "14:00"), None)) == 403
    assert _status(lambda: shop.save_time_session_checked(replace(bobs, employee_id=alice.entity_id), bobs)) == 403
    assert _status(lambda: shop.save_time_session_checked(replace(moved, employee_id=bob.entity_id), moved)) == 403
    assert _status(lambda: shop.delete_time_session(bobs.entity_id)) == 403
    assert SessionStore.load(bobs.entity_id) == bobs and SessionStore.load(mine.entity_id) == moved
    # A brand-new session with another session's id cannot take it over either.
    with pytest.raises(ValueError, match="changed or was deleted"):
        shop.save_time_session_checked(replace(bobs, employee_id=alice.entity_id, start="2027-01-04T13:00",
                                               end="2027-01-04T14:00"), None)
    assert SessionStore.load(bobs.entity_id) == bobs
    # The unchecked overwrite is not served.
    assert raw_request(url, "PUT", f"/v1/time-sessions/{mine.entity_id}", token=shop._token,
                       body={"employee_id": alice.entity_id, "start": mine.start, "end": mine.end,
                             "notes": "", "entity_id": mine.entity_id})[0] == 405
    shop.delete_time_session(mine.entity_id)
    assert SessionStore.load(mine.entity_id) is None

    # The Admin role sees everyone's time without a link.
    boss, _ = role_client(url, owner, "boss", "admin")
    assert "time_tracker" in boss.current_user()["modules"]
    assert boss.time_sessions(bob.entity_id, DAY, DAY) == [bobs]
    # So does any role with everyone's time; the Auditor's view-only role reads it but cannot change it.
    people, _ = role_client(url, owner, "people", "hr")
    assert people.time_sessions(bob.entity_id, DAY, DAY) == [bobs]
    auditor, _ = role_client(url, owner, "auditor", "auditor")
    assert auditor.time_sessions(bob.entity_id, DAY, DAY) == [bobs]
    with pytest.raises(ApiError) as error:
        auditor.delete_time_session(bobs.entity_id)
    assert (error.value.status, error.value.detail) == (403, auth.VIEW_ONLY)
    assert SessionStore.load(bobs.entity_id) == bobs

    assert "Unlinked 'shop' from its employee." in _link(monkeypatch, capsys, "shop", "")
    shop.login("shop", NEW_PASSWORD)
    assert "time_tracker" not in shop.current_user()["modules"]
    assert _status(lambda: shop.time_sessions(alice.entity_id, DAY, DAY)) == 403
    unlink = next(entry for entry in owner.auth_audit_history() if entry.action == "account.employee.unlink")
    assert unlink.target_id == shop_account.account_id


def test_shop_floor_screens_hide_prices_and_keep_to_their_roles(auth_api_url):
    url = auth_api_url
    order = PurchaseOrder(po_number="Q-100", customer="Sampleton")
    line = order.add_line_item("P100", "A", 8, "2027-02-15", unit_price=75.25)
    PurchaseOrderStore.save(order)
    owner, shop, office = shop_and_office(url)
    boss, _ = role_client(url, owner, "boss", "admin")

    def status(client, method, path, body=None):
        return raw_request(url, method, path, token=client._token, body=body)

    assert shop.current_user()["modules"] == ["inspection_front_end", "job_traveler", "master_schedule"]
    quality_line = f"/v1/quality/orders/{order.entity_id}/lines/{line.entity_id}"
    code, shop_order, _ = status(shop, "GET", quality_line)
    assert code == 200 and [item["unit_price"] for item in shop_order["line_items"]] == [None]
    assert [item["unit_price"] for item in status(office, "GET", quality_line)[1]["line_items"]] == ["75.25"]

    # Quality Builder's lookups are open to Shop Floor; the screens that change them are not.
    for path in ("/v1/material-certificates", "/v1/material-classes", "/v1/metrology/asset-options",
                 "/v1/metrology/inspection-methods", "/v1/employees/choices"):
        assert status(shop, "GET", path)[0] == 200, path
    for method, path in (("PUT", "/v1/material-certificates/x"), ("POST", "/v1/material-classes"),
                         ("GET", "/v1/metrology/tools"), ("GET", "/v1/metrology/lookup-lists"),
                         ("GET", "/v1/employees"), ("PUT", "/v1/employees/x")):
        code, body, _ = status(shop, method, path, {} if method != "GET" else None)
        assert (code, body["detail"]) == (403, "Your business role cannot use this screen on the server."), path

    # Office runs Metrology and Employee Registry; Asset Tag settings stay with the Admin role.
    for path in ("/v1/metrology/tools", "/v1/metrology/lookup-lists", "/v1/employees"):
        assert status(office, "GET", path)[0] == 200, path
    for path in ("/v1/metrology/tag-settings", "/v1/metrology/type-codes"):
        assert status(office, "GET", path)[0] == 403, path
        assert status(boss, "GET", path)[0] == 200, path
    assert set(server_routes.modules_for(accounts.template_access("office"), None)) == (
        server_routes.SERVER_MODULES - {server_routes.TIME}
    )
