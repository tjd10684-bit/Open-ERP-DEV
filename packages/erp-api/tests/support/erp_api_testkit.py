"""Helpers shared by the erp-api test files that sign in to a real server.

pytest imports each test file on its own (importlib mode), so test files cannot import one
another. pytest.ini puts this folder on the import path instead. The fixtures that use these
helpers (auth_database and auth_api_url) are in ../conftest.py.
"""

import json
import socket
import threading
import time
from contextlib import contextmanager
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import uvicorn

from erp_api import accounts
from erp_api.client import ApiClient


OWNER_PASSWORD = "correct horse battery staple"
OPERATOR_PASSWORD = "a different secure password"
NEW_PASSWORD = "the replacement password"


@contextmanager
def serving(app):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        app, log_level="error", access_log=False, lifespan="off", proxy_headers=False,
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


def raw_request(url, method, path, *, token=None, body=None):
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


def role_client(url, owner, username, role):
    account = owner.create_user_account(username, OPERATOR_PASSWORD, is_admin=False)
    accounts.set_account_role(username, role, password=NEW_PASSWORD)
    client = ApiClient(url)
    client.login(username, NEW_PASSWORD)
    return client, account


def shop_and_office(url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(url)
    owner.login("owner", OWNER_PASSWORD)
    shop, _ = role_client(url, owner, "shop", accounts.AccessRole.SHOP_FLOOR)
    office, _ = role_client(url, owner, "office", accounts.AccessRole.OFFICE)
    return owner, shop, office
