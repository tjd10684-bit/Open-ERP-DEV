import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from erp_api import local
from erp_api.client import ApiClient, ApiError
from qms_common import database

NETWORK_NAME_DELETED = OSError(22, "The specified network name is no longer available", None, 64)


class _FailFirstAccept(socket.socket):
    failed = False

    def accept(self):
        # Only the event loop's non-blocking listener; socketpair() also accepts while setting up a loop.
        if not _FailFirstAccept.failed and self.gettimeout() == 0.0:
            _FailFirstAccept.failed = True
            raise NETWORK_NAME_DELETED
        return super().accept()


def test_local_api_keeps_listening_after_one_failed_accept(monkeypatch):
    """Windows can fail a single accept after sleep or a network change; that must not end the API."""
    _FailFirstAccept.failed = False
    monkeypatch.setattr(local.socket, "socket", _FailFirstAccept)

    with local.LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token, timeout=5)
        assert client.health()["status"] == "ok"
        assert client.health()["status"] == "ok"
    assert _FailFirstAccept.failed


def test_unreachable_local_api_names_the_cause():
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    with pytest.raises(ApiError) as raised:
        ApiClient(f"http://127.0.0.1:{port}", timeout=5).health()
    assert "not running" in str(raised.value)


def test_shutdown_drains_slow_request_before_switching_databases(tmp_path, monkeypatch):
    first, second = (database.create_database_file(tmp_path / name) for name in ("a.db", "b.db"))
    monkeypatch.setattr(database, "_database_path", first)
    entered, release = Event(), Event()
    seen = []

    def prepare():
        seen.append(database.get_database_path())
        entered.set()
        assert release.wait(15)
        seen.append(database.get_database_path())

    with local.LocalApiServer(workspace_preparer=prepare) as server, ThreadPoolExecutor(2) as pool:
        client = ApiClient(server.base_url, server.token, timeout=15)

        def switch():
            server.stop()
            database.configure_database(second)

        request = pool.submit(client.prepare_workspace)
        try:
            assert entered.wait(3)
            switching = pool.submit(switch)
            with pytest.raises(TimeoutError):
                switching.result(timeout=5.2)
        finally:
            release.set()
        request.result(timeout=3)
        switching.result(timeout=3)
        assert seen == [first, first]
        assert database.get_database_path() == second
