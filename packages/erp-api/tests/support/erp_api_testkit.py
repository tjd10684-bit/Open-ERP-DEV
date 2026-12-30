"""Helpers shared by the erp-api test files that sign in to a real server.

pytest imports each test file on its own (importlib mode), so test files cannot import one
another. pytest.ini puts this folder on the import path instead. The fixtures that use these
helpers (auth_database and auth_api_url) are in ../conftest.py.
"""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import uvicorn

from erp_api import accounts
from erp_api.client import ApiClient


OWNER_PASSWORD = "correct horse battery staple"
OPERATOR_PASSWORD = "a different secure password"
NEW_PASSWORD = "the replacement password"


@contextmanager
def serving(app, *, certificate=None):
    """Run the app on a free local port; `certificate` (certificate and key files) serves HTTPS."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    tls = {} if certificate is None else {"ssl_certfile": str(certificate[0]), "ssl_keyfile": str(certificate[1])}
    server = uvicorn.Server(uvicorn.Config(
        app, log_level="error", access_log=False, lifespan="off", proxy_headers=False, **tls,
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
        yield f"{'http' if certificate is None else 'https'}://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()


def raw_request(url, method, path, *, token=None, body=None, headers=None):
    headers = {**({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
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


CA_CONFIG = """\
[req]
distinguished_name = subject
x509_extensions = ca
prompt = no
[subject]
CN = {name}
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
"""
SERVER_CONFIG = """\
[req]
distinguished_name = subject
prompt = no
[subject]
CN = Test server
[server]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
"""


@dataclass(frozen=True)
class ServerCertificates:
    authority: Path  # The shop's certificate authority (public)
    server: tuple[Path, Path]  # Certificate and key the shop server shows for 127.0.0.1
    other_authority: Path  # Someone else's authority
    other_server: tuple[Path, Path]  # An impostor's certificate and key for 127.0.0.1, from the other authority


def find_openssl():
    found = shutil.which("openssl")
    if found is None and os.name == "nt":
        git = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git"
        found = next(
            (str(path) for path in (git / "usr" / "bin" / "openssl.exe", git / "mingw64" / "bin" / "openssl.exe")
             if path.is_file()), None,
        )
    return found


def make_certificates(folder):
    """Two certificate authorities, each with a server certificate for 127.0.0.1, made with openssl."""
    openssl = find_openssl()
    if openssl is None:
        pytest.skip("Making test certificates needs openssl.")

    def run(*arguments):
        # Relative paths and config files only, so Git for Windows' openssl reads them unchanged.
        result = subprocess.run([openssl, *arguments], cwd=folder, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr

    key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")
    (folder / "server.cnf").write_text(SERVER_CONFIG, encoding="ascii")
    for name in ("shop", "other"):
        (folder / f"{name}-ca.cnf").write_text(CA_CONFIG.format(name=f"Test {name} CA"), encoding="ascii")
        run("req", "-x509", "-new", *key, "-sha256", "-days", "30", "-config", f"{name}-ca.cnf",
            "-keyout", f"{name}-ca-key.pem", "-out", f"{name}-ca.crt")
        run("req", "-new", *key, "-config", "server.cnf", "-keyout", f"{name}-server-key.pem",
            "-out", f"{name}-server.csr")
        run("x509", "-req", "-sha256", "-days", "30", "-in", f"{name}-server.csr", "-CA", f"{name}-ca.crt",
            "-CAkey", f"{name}-ca-key.pem", "-set_serial", "1", "-extfile", "server.cnf", "-extensions", "server",
            "-out", f"{name}-server.pem")
    return ServerCertificates(
        folder / "shop-ca.crt", (folder / "shop-server.pem", folder / "shop-server-key.pem"),
        folder / "other-ca.crt", (folder / "other-server.pem", folder / "other-server-key.pem"),
    )
