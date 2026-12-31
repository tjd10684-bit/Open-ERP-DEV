"""Server Master Schedule and Shop Board: role grants, hidden prices and audited changes."""

import pytest

from erp_api import accounts, auth_admin
from erp_api.client import ApiClient, ApiError, RemoteBoardStore, RemoteMachineCapacityStore
from master_schedule.board_model import BoardCard
from master_schedule.capacity import Machine
from master_schedule.board_store import BoardStore
from master_schedule.persistence import ScheduleStore
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import DatabaseError, open_connection

from erp_api_testkit import NEW_PASSWORD, OPERATOR_PASSWORD, OWNER_PASSWORD, raw_request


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
    accounts.set_account_roles("operator", ["shop_floor"], password=NEW_PASSWORD)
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
    assert shop.current_user()["roles"] == [{"role_id": "shop_floor", "name": "Shop Floor"}]
    assert next(item for item in board.load_state([])[1] if item.row.line_id == line.entity_id).steps[0].machine_id == ""

    board.assign_machines(unchanged, {0: machine.entity_id})
    updated = next(item for item in board.load_state([])[1] if item.row.line_id == line.entity_id)
    assert updated.steps[0].machine_id == machine.entity_id
    entry = next(entry for entry in owner.auth_audit_history() if entry.action == "shop_board.machines.assign")
    assert entry.actor_id == operator.account_id and entry.target_id == line.entity_id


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
    assert raw_request(auth_api_url, "GET", path, token="unrelated-application-token")[0] == 401
    with pytest.raises(ApiError) as error:
        owner.pilot_schedule()
    assert error.value.status == 403
    assert owner.current_user()["roles"] == []
    assert office.current_user()["roles"] == []
    assert raw_request(auth_api_url, "GET", "/v1/master-schedule/rows", token=owner._token)[0] == 403
    assert raw_request(auth_api_url, "GET", "/v1/shop-board", token=owner._token)[0] == 403

    monkeypatch.setattr("sys.argv", ["auth_admin", "--role", "shop_floor"])
    monkeypatch.setattr("builtins.input", lambda _prompt: "SHOP")
    monkeypatch.setattr(auth_admin, "getpass", lambda _prompt: NEW_PASSWORD)
    auth_admin.main()
    assert "shop_floor" in capsys.readouterr().out
    accounts.set_account_roles("office", ["office"], password=NEW_PASSWORD)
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

    _, login, _ = raw_request(auth_api_url, "POST", "/v1/auth/login", body={
        "username": "shop", "password": NEW_PASSWORD,
    })
    shop_token = login["access_token"]
    shop = ApiClient(auth_api_url, shop_token)
    assert shop.current_user()["roles"] == [{"role_id": "shop_floor", "name": "Shop Floor"}]
    status, data, headers = raw_request(auth_api_url, "GET", path + "?show_prices=true&role=office", token=shop_token)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert data == {"show_prices": False, "rows": [{
        "po_number": "12357", "part_number": "P100", "revision": "A", "quantity": 8, "due_date": "2026-10-15",
    }]}
    assert raw_request(auth_api_url, "POST", path, token=shop_token)[0] == 405
    status, schedule, headers = raw_request(
        auth_api_url, "GET", "/v1/master-schedule/rows", token=shop_token,
    )
    assert status == 200 and headers["Cache-Control"] == "no-store"
    row = schedule["rows"][0]
    assert row["po_unit_price"] is None and row["quoted_price"] is None
    assert row["comment"] == "" and row["invoices"] == [] and row["terms"] == ""
    assert raw_request(auth_api_url, "PUT", f"/v1/master-schedule/rows/{row['line_id']}/comment",
                    body={"comment": "forbidden"}, token=shop_token)[0] == 403
    assert raw_request(auth_api_url, "POST", "/v1/master-schedule/auto-close", body={}, token=shop_token)[0] == 403
    status, board, _ = raw_request(auth_api_url, "GET", "/v1/shop-board", token=shop_token)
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
    snapshot_rows, (_, snapshot_cards, _) = remote_board.load_snapshot()
    assert snapshot_rows == shop.master_schedule_rows()
    assert snapshot_cards and snapshot_cards[0].row == snapshot_rows[0]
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
        status, error, _ = raw_request(
            auth_api_url, "PUT", f"/v1/master-schedule/rows/{office_rows[0].line_id}/comment",
            token=office._token, body={"comment": original_comment},
        )
    assert status == 503
    assert "not saved" in error["detail"]
    assert ScheduleStore.load_rows(include_closed=True, include_components=True)[0].comment == "Office-only note"
    show_prices, (row,) = office.pilot_schedule()
    assert show_prices is True and row.po_unit_price == "75.25" and row.part_number == "P100"
    accounts.set_account_roles("office", ["admin"], password=NEW_PASSWORD)
    office.login("office", NEW_PASSWORD)
    identity = office.current_user()
    assert identity["roles"] == [{"role_id": "admin", "name": "Admin"}] and identity["is_admin"] is False
    assert office.pilot_schedule()[0] is True

    accounts.set_account_roles("shop", [])
    assert shop.current_user()["roles"] == []
    assert raw_request(auth_api_url, "GET", path, token=shop_token)[0] == 403
