import json
import ssl
import tkinter as tk
from concurrent.futures import Future
from unittest.mock import Mock

import pytest

from erp_api.client import ApiClient, ApiError, AuthAuditEntry, UserSessionSummary, server_origin
from erp_api.access import role_template
from erp_api_testkit import make_certificates
from master_front_end import __version__
from master_front_end.server_workspace_dialog import ServerAccountsDialog, ServerSessionsDialog, ServerWorkspaceDialog
from master_front_end.workspace_connection import ServerProfiles, WorkspaceMismatch, connect_server
from master_schedule.schedule_model import ScheduleRow
from qms_common.database import DatabaseError

URL = "https://shop.example:9443"
WORKSPACE_ID = "c5525fbf-6977-43a8-8465-22dba79477da"


def as_role(role_id):
    """What /v1/auth/me says about an account holding just this template role."""
    template = role_template(role_id)
    return {"roles": [{"role_id": role_id, "name": template.name}], "permissions": sorted(template.permissions)}


@pytest.mark.parametrize("url", [
    "http://shop.example",
    "https://username:secret@shop.example",
    "https://shop.example/sign-in",
    "https://shop.example?password=secret",
    "https://shop.example#fragment",
])
def test_server_profile_rejects_non_https_or_credentials_in_url(url):
    with pytest.raises(ValueError, match="HTTPS server URL"):
        server_origin(url)


@pytest.fixture
def client(monkeypatch):
    api = Mock(base_url=URL)
    api.health.return_value = {"status": "ok", "api_version": "1"}
    api.workspace.return_value = {"workspace_id": WORKSPACE_ID, "backend": "postgresql", "api_version": "1"}
    api.current_user.return_value = {
        "id": "identity", "username": "operator", "is_admin": False, "roles": [], "permissions": [],
    }
    monkeypatch.setattr("erp_api.client.ApiClient.for_server", Mock(return_value=api))
    return api


def test_profile_remembers_only_the_verified_server_and_workspace(tmp_path, client):
    profiles = ServerProfiles(tmp_path / "servers.json")
    session = connect_server(profiles, URL, "operator", "an in-memory password")
    assert session.username == "operator"
    assert session.client is client
    assert not session.is_admin
    assert session.roles == () and session.access is None
    assert json.loads(profiles.path.read_text()) == {URL: WORKSPACE_ID}
    profiles.forget(URL)
    assert profiles.load() == {}


@pytest.fixture(scope="module")
def authority(tmp_path_factory):
    return make_certificates(tmp_path_factory.mktemp("tls")).authority.read_text(encoding="ascii")


def test_profile_trusts_a_connection_code_certificate_for_its_server_only(tmp_path, client, authority):
    profiles = ServerProfiles(tmp_path / "servers.json")
    profiles.trust(URL + "/", "Shop certificate:\n" + authority)
    assert profiles.authority(URL) == ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(authority))
    assert profiles.authority("https://other.example") is None
    assert profiles.servers() == [URL], "Listed before the first sign-in."
    connect_server(profiles, URL, "operator", "an in-memory password")
    ApiClient.for_server.assert_called_once_with(URL, authority=profiles.authority(URL), release=__version__)
    # Older versions read this file and expect addresses and workspaces only.
    assert json.loads(profiles.path.read_text()) == {URL: WORKSPACE_ID}
    profiles.forget(URL)
    assert profiles.authority(URL) is None and profiles.servers() == []

    profiles.authorities_path.write_text(json.dumps({URL: "not a certificate"}))
    with pytest.raises(DatabaseError, match="saved server certificates"):
        connect_server(profiles, URL, "operator", "an in-memory password")


def test_unready_or_replaced_server_revokes_session_without_updating_profile(tmp_path, client):
    profiles = ServerProfiles(tmp_path / "servers.json")
    client.current_user.return_value["roles"] = ["superuser"]
    with pytest.raises(ApiError, match="invalid account identity"):
        connect_server(profiles, URL, "operator", "an in-memory password")
    client.logout.assert_called_once()
    client.current_user.return_value["roles"] = []
    client.logout.reset_mock()
    client.workspace.reset_mock()

    client.health.return_value = {"status": "ok", "api_version": "99"}
    with pytest.raises(ApiError, match="incompatible"):
        connect_server(profiles, URL, "operator", "an in-memory password")
    client.logout.assert_called_once()
    assert not profiles.path.exists()
    client.workspace.assert_not_called()

    client.health.return_value["api_version"] = "1"
    profiles.remember(URL, WORKSPACE_ID)
    client.workspace.return_value["workspace_id"] = "207237cc-f7c4-4328-b2c5-e30f744e400a"
    with pytest.raises(WorkspaceMismatch, match="different workspace") as mismatch:
        connect_server(profiles, URL, "operator", "an in-memory password")
    assert client.logout.call_count == 2
    assert profiles.load() == {URL: WORKSPACE_ID}
    # An older prompt must not clear a workspace already confirmed in another window.
    profiles.forget(URL)
    replacement = client.workspace.return_value["workspace_id"]
    profiles.remember(URL, replacement)
    with pytest.raises(DatabaseError, match="changed since"):
        profiles.reset_workspace(URL, mismatch.value.saved_workspace_id)
    assert profiles.load() == {URL: replacement}


def test_server_session_offers_only_the_screens_the_server_serves(tmp_path, client):
    profiles = ServerProfiles(tmp_path / "servers.json")
    client.current_user.return_value.update(as_role("office"), modules=["customer_registry", "master_schedule"])
    access = connect_server(profiles, URL, "operator", "an in-memory password").access
    assert access.module_allowed("customer_registry") and access.module_allowed("master_schedule")
    assert not access.module_allowed("finance")
    assert not access.schedule_limited

    client.current_user.return_value["modules"] = "customer_registry"
    with pytest.raises(ApiError, match="invalid account identity"):
        connect_server(profiles, URL, "operator", "an in-memory password")
    # Servers from before the screen list: the role alone decides, as before.
    del client.current_user.return_value["modules"]
    assert connect_server(profiles, URL, "operator", "an in-memory password").access.module_allowed("finance")


def test_linked_server_account_shows_its_employee_and_keeps_time_tracker_to_it(tmp_path, client):
    profiles = ServerProfiles(tmp_path / "servers.json")
    client.current_user.return_value.update(
        as_role("shop_floor"), modules=["master_schedule", "time_tracker"], employee_id="emp-1", employee_name="Alice",
    )
    access = connect_server(profiles, URL, "operator", "an in-memory password").access
    assert (access.employee_name, access.employee_id, access.own_time_only) == ("Alice", "emp-1", "emp-1")
    assert access.module_allowed("time_tracker")

    client.current_user.return_value.update(as_role("admin"), modules=None)
    access = connect_server(profiles, URL, "operator", "an in-memory password").access
    assert access.own_time_only == ""  # the Admin role sees everyone's time
    client.current_user.return_value.update(as_role("office"), employee_id=None, employee_name=None)
    access = connect_server(profiles, URL, "operator", "an in-memory password").access
    assert (access.employee_name, access.employee_id) == ("operator", "")

    client.current_user.return_value["employee_name"] = 7
    with pytest.raises(ApiError, match="invalid account identity"):
        connect_server(profiles, URL, "operator", "an in-memory password")


@pytest.mark.parametrize(("role", "expected_tabs"), [
    ("shop_floor", ["Calendar", "Board"]),
    ("office", ["Schedule", "Calendar", "Board"]),
])
def test_server_workspace_opens_role_limited_master_schedule(tmp_path, client, monkeypatch, role, expected_tabs):
    profiles = ServerProfiles(tmp_path / "servers.json")
    root = tk.Tk()
    try:
        root.withdraw()
        dialog = ServerWorkspaceDialog(root, profiles)
        client.current_user.return_value.update(as_role(role))
        session = connect_server(profiles, URL, "operator", "an in-memory password")
        assert session.access.schedule_limited is (role == "shop_floor")
        client.master_schedule_rows.return_value = [
            ScheduleRow("line1", "po1", "PO1", "Sampleton", "PART", "A", 4, "2026-12-17",
                        po_unit_price=75.25, quoted_price=52.5),
        ]
        visible_tabs = []

        def capture(window):
            frame = next(child for child in window.winfo_children() if hasattr(child, "notebook"))
            visible_tabs.extend(
                frame.notebook.tab(tab, "text")
                for tab in frame.notebook.tabs()
                if frame.notebook.tab(tab, "state") != "hidden"
            )
            window.destroy()

        monkeypatch.setattr(dialog.window, "wait_window", capture)
        dialog.show_schedule(session)
        assert visible_tabs == expected_tabs
        client.master_schedule_rows.assert_called_once_with()
    finally:
        root.destroy()


def test_manual_lock_closes_schedule_and_returns_to_sign_in(tmp_path, client):
    root = tk.Tk()
    try:
        root.withdraw()
        dialog = ServerWorkspaceDialog(root, ServerProfiles(tmp_path / "servers.json"))
        session = connect_server(dialog.profiles, URL, "operator", "an in-memory password")
        dialog.session = session
        dialog._show_setup(session)
        schedule = tk.Toplevel(dialog.window)
        dialog.schedule_window = schedule

        dialog.lock_and_switch()

        assert dialog.session is None
        assert not schedule.winfo_exists()
        assert dialog.username.get() == dialog.password.get() == ""
        assert dialog.status.get().startswith("Signed out.")
        client.logout.assert_called_once()
        dialog.close()
    finally:
        root.destroy()


def test_session_role_change_closes_open_schedule_and_updates_access(tmp_path, client):
    root = tk.Tk()
    try:
        root.withdraw()
        dialog = ServerWorkspaceDialog(root, ServerProfiles(tmp_path / "servers.json"))
        client.current_user.return_value.update(as_role("office"))
        session = connect_server(dialog.profiles, URL, "operator", "an in-memory password")
        dialog.session = session
        dialog._show_setup(session)
        schedule = tk.Toplevel(dialog.window)
        dialog.schedule_window = schedule

        client.current_user.return_value.update(as_role("shop_floor"))
        dialog._apply_session_identity(client.current_user())

        assert dialog.session.roles == (("shop_floor", "Shop Floor"),)
        assert dialog.session.access.schedule_limited
        assert not schedule.winfo_exists()
        dialog.close()
    finally:
        root.destroy()


def test_switching_accounts_rebuilds_schedule_without_previous_user_view_state(tmp_path, client, monkeypatch):
    root = tk.Tk()
    try:
        root.withdraw()
        dialog = ServerWorkspaceDialog(root, ServerProfiles(tmp_path / "servers.json"))
        client.current_user.return_value.update({"id": "office-id", "username": "office", **as_role("office")})
        office_session = connect_server(dialog.profiles, URL, "office", "in-memory password")
        dialog.session = office_session
        private_row = ScheduleRow(
            "line1", "po1", "PO1", "Sampleton", "PART", "A", 4, "2026-12-17",
            po_unit_price=75.25, quoted_price=52.5, comment="office-only note",
        )
        shop_row = ScheduleRow("line1", "po1", "PO1", "Sampleton", "PART", "A", 4, "2026-12-17")
        client.master_schedule_rows.side_effect = [[private_row], [shop_row]]
        captured = []

        def capture(window):
            frame = next(child for child in window.winfo_children() if hasattr(child, "_all_rows"))
            if not captured:
                frame.search_var.set("private search")
            tabs = [
                frame.notebook.tab(tab, "text")
                for tab in frame.notebook.tabs()
                if frame.notebook.tab(tab, "state") != "hidden"
            ]
            captured.append((
                window, frame, tabs, frame.search_var.get(),
                tuple((row.comment, row.po_unit_price, row.quoted_price) for row in frame._all_rows),
            ))
            window.destroy()

        monkeypatch.setattr(dialog.window, "wait_window", capture)
        dialog.show_schedule(office_session)
        old_window, old_frame = captured[-1][:2]
        assert captured[-1][3] == "private search"
        assert captured[-1][4][0] == ("office-only note", 75.25, 52.5)
        assert not old_window.winfo_exists()

        dialog.lock_and_switch()
        client.current_user.return_value.update({"id": "shop-id", "username": "shop", **as_role("shop_floor")})
        shop_session = connect_server(dialog.profiles, URL, "shop", "in-memory password")
        dialog.session = shop_session
        dialog.show_schedule(shop_session)

        new_window, new_frame, visible_tabs, search, rows = captured[-1]
        assert new_frame is not old_frame
        assert search == ""
        assert visible_tabs == ["Calendar", "Board"]
        assert rows[0] == ("", None, None)
        assert not new_window.winfo_exists()
        dialog.close()
    finally:
        root.destroy()


def test_idle_timeout_locks_server_session(tmp_path, client, monkeypatch):
    root = tk.Tk()
    try:
        root.withdraw()
        dialog = ServerWorkspaceDialog(root, ServerProfiles(tmp_path / "servers.json"))
        session = connect_server(dialog.profiles, URL, "operator", "an in-memory password")
        dialog.session = session
        dialog._show_setup(session)
        dialog._idle_timeout_seconds = 1
        monkeypatch.setattr("master_front_end.server_workspace_dialog.monotonic", lambda: 10)
        dialog._last_activity = 0

        dialog._monitor_session()

        assert dialog.session is None
        assert dialog.status.get().startswith("Server session locked after inactivity.")
        client.logout.assert_called_once()
        dialog.close()
    finally:
        root.destroy()


def test_revoked_server_session_closes_schedule_and_requires_sign_in(tmp_path, client):
    root = tk.Tk()
    try:
        root.withdraw()
        dialog = ServerWorkspaceDialog(root, ServerProfiles(tmp_path / "servers.json"))
        session = connect_server(dialog.profiles, URL, "operator", "an in-memory password")
        dialog.session = session
        dialog._show_setup(session)
        schedule = tk.Toplevel(dialog.window)
        dialog.schedule_window = schedule
        check = Future()
        check.set_exception(ApiError("Session expired.", status=401))
        dialog.session_check = check

        dialog._monitor_session()

        assert dialog.session is None
        assert not schedule.winfo_exists()
        assert dialog.status.get().startswith("Server session ended")
        client.logout.assert_called_once()
        dialog.close()
    finally:
        root.destroy()


def test_admin_session_dialog_blocks_current_session_and_revokes_selected_other(tmp_path, client, monkeypatch):
    root = tk.Tk()
    try:
        root.withdraw()
        session = connect_server(ServerProfiles(tmp_path / "servers.json"), URL, "operator", "an in-memory password")
        client.user_sessions.return_value = [
            UserSessionSummary("current", "account1", "operator", "2026-12-17T10:00:00+00:00",
                               "2026-12-17T18:00:00+00:00", True),
            UserSessionSummary("other", "account2", "another", "2026-12-17T10:01:00+00:00",
                               "2026-12-17T18:01:00+00:00", False),
        ]
        dialog = ServerSessionsDialog(root, session)
        showinfo = Mock()
        monkeypatch.setattr("master_front_end.server_workspace_dialog.messagebox.showinfo", showinfo)
        dialog.listbox.selection_set(0)
        dialog.revoke()
        showinfo.assert_called_once()
        client.revoke_user_session.assert_not_called()

        dialog.listbox.selection_clear(0, tk.END)
        dialog.listbox.selection_set(1)
        monkeypatch.setattr("master_front_end.server_workspace_dialog.messagebox.askyesno", Mock(return_value=True))
        dialog.revoke()
        client.revoke_user_session.assert_called_once_with("other")
        assert client.user_sessions.call_count == 2
        dialog.window.destroy()
    finally:
        root.destroy()


def test_admin_can_view_account_audit_history(tmp_path, client, monkeypatch):
    root = tk.Tk()
    try:
        root.withdraw()
        session = connect_server(ServerProfiles(tmp_path / "servers.json"), URL, "operator", "password")
        client.user_accounts.return_value = []
        client.auth_audit_history.return_value = [
            AuthAuditEntry("event1", "2026-12-17T10:00:00+00:00", "account-id",
                           "operator", "account.disable", "account1"),
        ]
        dialog = ServerAccountsDialog(root, session)
        seen = []

        def capture(window):
            listing = next(child for child in window.winfo_children()[0].winfo_children() if isinstance(child, tk.Listbox))
            seen.extend(listing.get(0, tk.END))
            window.destroy()

        monkeypatch.setattr(tk.Toplevel, "wait_window", capture)
        dialog.open_audit()
        assert seen == ["2026-12-17T10:00:00+00:00 | operator | account.disable | account1"]
        dialog.window.destroy()
    finally:
        root.destroy()
