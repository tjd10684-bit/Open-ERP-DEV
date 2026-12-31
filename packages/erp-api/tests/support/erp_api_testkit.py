"""Helpers shared by the erp-api test files that sign in to a real server.

pytest imports each test file on its own (importlib mode), so test files cannot import one
another. pytest.ini puts this folder on the import path instead. The fixtures that use these
helpers (auth_database and auth_api_url) are in ../conftest.py.
"""

import itertools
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
from erp_api.compatibility import CONTRACT, CONTRACT_HEADER
from qms_common.database_adapter import connect_postgresql
from qms_common.database_targets import PostgreSQLTarget


OWNER_PASSWORD = "correct horse battery staple"
OPERATOR_PASSWORD = "a different secure password"
NEW_PASSWORD = "the replacement password"

# Set to PostgreSQL's bin folder to run the server tests on PostgreSQL instead of SQLite.
POSTGRESQL_SWITCH = "OPEN_ERP_TEST_POSTGRESQL_BIN"
# The throwaway server trusts every sign-in from this PC, so it ignores this password.
TRUSTED_PASSWORD = "throwaway-test-server"


@contextmanager
def throwaway_postgresql(bin_folder, folder):
    """Run a private PostgreSQL server in `folder`; stop it and delete the folder afterwards.

    It listens only on 127.0.0.1 and lets anyone on this PC sign in without a password, so it must
    never hold real data. Yields `fresh_database`: a context manager giving the PostgreSQLTarget of
    a new database with all of Open ERP's tables, deleted again when the test ends. Its `pg_dump`
    is this server's backup tool, which the API uses for snapshots before deleting anything.
    """
    import psycopg
    from erp_api.server_migration import schema_steps

    suffix = ".exe" if os.name == "nt" else ""
    initdb, pg_ctl, pg_dump, pg_restore = (
        Path(bin_folder) / f"{name}{suffix}" for name in ("initdb", "pg_ctl", "pg_dump", "pg_restore")
    )
    if not all(tool.is_file() for tool in (initdb, pg_ctl, pg_dump, pg_restore)):
        pytest.fail(f"{POSTGRESQL_SWITCH} must be PostgreSQL's bin folder (with initdb, pg_ctl, pg_dump and "
                    f"pg_restore): {bin_folder}", pytrace=False)
    data, log = folder / "data", folder / "server.log"
    made = subprocess.run(
        [str(initdb), "-D", str(data), "-U", "postgres", "-A", "trust", "-E", "UTF8", "--no-locale"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180,
    )
    if made.returncode:
        pytest.fail(f"Could not create the throwaway PostgreSQL server:\n{made.stderr}", pytrace=False)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Speed over crash safety: everything is deleted at the end anyway.
    with (data / "postgresql.conf").open("a", encoding="utf-8") as settings:
        settings.write(
            f"\nport = {port}\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = ''\n"
            "fsync = off\nsynchronous_commit = off\nfull_page_writes = off\n"
        )
    # The server keeps running after pg_ctl exits, so it must not inherit pipes that would make
    # subprocess.run wait for it; its messages go to the log file instead.
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    started = subprocess.run([str(pg_ctl), "start", "-D", str(data), "-l", str(log), "-w", "-t", "60"],
                             timeout=120, **quiet)
    try:
        if started.returncode:
            pytest.fail("The throwaway PostgreSQL server did not start:\n"
                        + (log.read_text(errors="replace") if log.exists() else ""), pytrace=False)

        def target(name):
            return PostgreSQLTarget("127.0.0.1", name, "postgres", port=port, sslmode="disable")

        def run_as_postgres(statement):
            with psycopg.connect(host="127.0.0.1", port=port, user="postgres", dbname="postgres",
                                 autocommit=True) as connection:
                connection.execute(statement)

        # Built once, then copied for each test: much faster than creating every table each time.
        run_as_postgres("CREATE DATABASE open_erp_template")
        connection = connect_postgresql(target("open_erp_template"), TRUSTED_PASSWORD)
        try:
            for step in schema_steps():
                step(connection)
            connection.commit()
        finally:
            connection.close()
        numbers = itertools.count(1)

        @contextmanager
        def fresh_database():
            name = f"open_erp_test_{next(numbers)}"
            run_as_postgres(f"CREATE DATABASE {name} TEMPLATE open_erp_template")
            try:
                yield target(name)
            finally:
                run_as_postgres(f"DROP DATABASE {name} WITH (FORCE)")

        fresh_database.pg_dump = pg_dump
        yield fresh_database
    finally:
        subprocess.run([str(pg_ctl), "stop", "-D", str(data), "-m", "immediate", "-w", "-t", "60"],
                       timeout=120, **quiet)
        shutil.rmtree(folder, ignore_errors=True)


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


def raw_request(url, method, path, *, token=None, body=None, headers=None, contract=True):
    """One request as this release's desktop sends it; ``contract=False`` leaves out its contract number."""
    headers = {
        **({CONTRACT_HEADER: str(CONTRACT)} if contract else {}),
        **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {}),
    }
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
    accounts.set_account_roles(username, [role] if isinstance(role, str) else list(role), password=NEW_PASSWORD)
    client = ApiClient(url)
    client.login(username, NEW_PASSWORD)
    return client, account


def set_role_permissions(role_id, permissions):
    """Give a server role exactly these permissions, as Edit Roles would; returns what it had.

    Signed-in holders get the change on their next request."""
    from qms_common.database import begin_write, open_connection

    with open_connection() as connection:
        begin_write(connection)
        before = {row[0] for row in connection.execute(
            "SELECT permission FROM access_role_permissions WHERE role_id = ?", (role_id,),
        ).fetchall()}
        connection.execute("DELETE FROM access_role_permissions WHERE role_id = ?", (role_id,))
        for permission in permissions:
            connection.execute(
                "INSERT INTO access_role_permissions (role_id, permission) VALUES (?, ?)", (role_id, permission),
            )
        connection.commit()
    return before


def shop_and_office(url):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    owner = ApiClient(url)
    owner.login("owner", OWNER_PASSWORD)
    shop, _ = role_client(url, owner, "shop", "shop_floor")
    office, _ = role_client(url, owner, "office", "office")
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
