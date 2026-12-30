"""Server shop-wide settings and Folder Cleanup (batch D): every role reads the idle timeout, only the
Admin role changes settings or cleans up folders, and the CPI update records the signed-in person.
Restoring backups, account permissions and the document folder setting stay on the server PC."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

from erp_api import accounts
from qms_common import inflation
from qms_common.database import open_connection
from quote_builder.margin import MarginLimits

from erp_api_testkit import raw_request, role_client, shop_and_office


REMINDER = {"root_id": "root-1", "today": "2026-01-15"}
ADMIN_ONLY = (
    ("PUT", "/v1/settings/timeout", {"minutes": 30}),
    ("PUT", "/v1/settings/todo", {}),
    ("PUT", "/v1/settings/margin-limits", {"red_below": "0.1", "green_above": "0.3"}),
    ("POST", "/v1/settings/cpi/check", {"manual": True, "updated_by": "Typed Name"}),
    ("PUT", "/v1/settings/cpi", {"values": {}, "updated_by": "Typed Name"}),
    ("GET", "/v1/documents/reminder?root_id=root-1&today=2026-01-15", None),
    ("PUT", "/v1/documents/reminder", REMINDER),
    ("GET", "/v1/documents/cleanup?root_id=root-1", None),
    ("POST", "/v1/documents/cleanup/check", {}),
    ("PUT", "/v1/documents/cleanup/deleted", {}),
    ("PUT", "/v1/documents/cleanup/renamed", {}),
)


def _new_entries(owner, before):
    return [entry for entry in owner.auth_audit_history() if entry not in before]


def test_shop_wide_settings_and_folder_cleanup_are_for_the_admin_role(auth_api_url):
    url = auth_api_url
    owner, shop, office = shop_and_office(url)
    boss, _ = role_client(url, owner, "boss", accounts.AccessRole.ADMIN)

    # Every role reads the idle timeout its desktop locks after, and the Schedule's To Do settings.
    for client in (shop, office, boss):
        assert client.timeout_minutes() == 60
        assert client.todo_settings() == boss.todo_settings()
    # The setup-only account must lock after the same interval without getting business permissions.
    for client in (shop, office, owner):
        for method, path, body in ADMIN_ONLY:
            assert raw_request(url, method, path, token=client._token, body=body)[0] == 403, (method, path)

    before = owner.auth_audit_history()
    boss.save_timeout_minutes(30)
    boss.save_todo_settings(replace(boss.todo_settings(), po_days=21))
    boss.save_margin_limits(MarginLimits(Decimal("0.12"), Decimal("0.35")))
    assert shop.timeout_minutes() == 30
    assert owner.timeout_minutes() == 30
    assert raw_request(url, "GET", "/v1/settings/todo", token=owner._token)[0] == 403
    assert shop.todo_settings().po_days == 21
    assert office.crystal_ball_margin_limits() == MarginLimits(Decimal("0.12"), Decimal("0.35"))

    reminder = f"/v1/documents/reminder?root_id={REMINDER['root_id']}&today={REMINDER['today']}"
    assert raw_request(url, "GET", reminder, token=boss._token)[:2] == (200, {"due": True})
    assert raw_request(url, "PUT", "/v1/documents/reminder", token=boss._token, body=REMINDER)[0] == 204
    assert raw_request(url, "GET", reminder, token=boss._token)[:2] == (200, {"due": False})
    assert raw_request(url, "GET", "/v1/documents/cleanup?root_id=root-1", token=boss._token)[0] == 200

    saved = {(entry.action, entry.actor_name) for entry in _new_entries(owner, before)}
    assert {
        ("PUT /v1/settings/timeout", "boss"),
        ("PUT /v1/settings/todo", "boss"),
        ("PUT /v1/settings/margin-limits", "boss"),
        ("PUT /v1/documents/reminder", "boss"),
    } <= saved


def test_cpi_update_records_the_signed_in_person(auth_api_url, monkeypatch):
    monkeypatch.setattr(inflation, "CPI_ANNUAL", inflation.CPI_ANNUAL.copy())
    monkeypatch.setattr(inflation, "_refresh_state", None)
    url = auth_api_url
    owner, _shop, _office = shop_and_office(url)
    boss, _ = role_client(url, owner, "boss", accounts.AccessRole.ADMIN)
    year = date.today().year - 1
    before = owner.auth_audit_history()

    assert boss.claim_cpi_check(True, "Typed Name") is True
    boss.save_cpi({year: 321.5}, "Typed Name")

    assert boss.cpi_values()[str(year)] == 321.5
    with open_connection() as connection:
        assert connection.execute(
            f"SELECT updated_by FROM {inflation.CPI_TABLE} WHERE year = ?", (year,),
        ).fetchone()[0] == "boss"
        assert connection.execute(f"SELECT last_attempt_by FROM {inflation.CPI_STATE_TABLE}").fetchone()[0] == "boss"
    saved = {(entry.action, entry.actor_name) for entry in _new_entries(owner, before)}
    assert {("POST /v1/settings/cpi/check", "boss"), ("PUT /v1/settings/cpi", "boss")} <= saved


def test_restore_permissions_and_the_document_folder_setting_stay_on_the_server_pc(auth_api_url):
    url = auth_api_url
    owner, _shop, _office = shop_and_office(url)
    boss, _ = role_client(url, owner, "boss", accounts.AccessRole.ADMIN)
    for client in (owner, boss):
        for method, path, status in (
            ("PUT", "/v1/settings/document-root", 405),
            ("GET", "/v1/access", 404),
            ("GET", "/v1/backups/snapshots", 405),
            ("POST", "/v1/backups/restore", 404),
        ):
            # No body: these answer before reading one, and Windows then resets the connection.
            assert raw_request(url, method, path, token=client._token)[0] == status, (method, path)
