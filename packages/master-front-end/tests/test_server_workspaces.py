import json
from unittest.mock import Mock

import pytest

from erp_api.client import ApiError, server_origin
from master_front_end.workspace_connection import ServerProfiles, connect_server
from qms_common.database import DatabaseError

URL = "https://shop.example:9443"
WORKSPACE_ID = "c5525fbf-6977-43a8-8465-22dba79477da"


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
    api.current_user.return_value = {"id": "identity", "username": "operator", "is_admin": False}
    monkeypatch.setattr("erp_api.client.ApiClient.for_server", Mock(return_value=api))
    return api


def test_profile_remembers_only_the_verified_server_and_workspace(tmp_path, client):
    profiles = ServerProfiles(tmp_path / "servers.json")
    session = connect_server(profiles, URL, "operator", "an in-memory password")
    assert session.username == "operator"
    assert session.client is client
    assert not session.is_admin
    assert json.loads(profiles.path.read_text()) == {URL: WORKSPACE_ID}
    profiles.forget(URL)
    assert profiles.load() == {}


def test_unready_or_replaced_server_revokes_session_without_updating_profile(tmp_path, client):
    profiles = ServerProfiles(tmp_path / "servers.json")
    client.health.return_value = {"status": "ok", "api_version": "99"}
    with pytest.raises(ApiError, match="incompatible"):
        connect_server(profiles, URL, "operator", "an in-memory password")
    client.logout.assert_called_once()
    assert not profiles.path.exists()
    client.workspace.assert_not_called()

    client.health.return_value["api_version"] = "1"
    profiles.remember(URL, WORKSPACE_ID)
    client.workspace.return_value["workspace_id"] = "207237cc-f7c4-4328-b2c5-e30f744e400a"
    with pytest.raises(DatabaseError, match="different workspace"):
        connect_server(profiles, URL, "operator", "an in-memory password")
    assert client.logout.call_count == 2
    assert profiles.load() == {URL: WORKSPACE_ID}
