"""Fixtures shared by the erp-api tests: a temporary workspace database and a server running on it."""

import os
from pathlib import Path

import pytest

from erp_api.app import create_app
from qms_common import database
from qms_common.database import create_database_file
from qms_common.database_targets import PostgreSQLCredentialStore

from erp_api_testkit import POSTGRESQL_SWITCH, TRUSTED_PASSWORD, serving, throwaway_postgresql


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "sqlite_only: checks SQLite-file behaviour; skipped when OPEN_ERP_TEST_POSTGRESQL_BIN is set",
    )


def pytest_collection_modifyitems(config, items):
    if not os.environ.get(POSTGRESQL_SWITCH, "").strip():
        return
    skip = pytest.mark.skip(reason="checks SQLite-file behaviour that a PostgreSQL server does not use")
    for item in items:
        if item.get_closest_marker("sqlite_only"):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def postgresql_server(tmp_path_factory):
    """A throwaway PostgreSQL server for this run when OPEN_ERP_TEST_POSTGRESQL_BIN is set, else None."""
    bin_folder = os.environ.get(POSTGRESQL_SWITCH, "").strip()
    if not bin_folder:
        yield None
        return
    with throwaway_postgresql(Path(bin_folder), tmp_path_factory.mktemp("postgresql")) as fresh_database:
        yield fresh_database


@pytest.fixture
def auth_database(tmp_path, monkeypatch, postgresql_server):
    """The server's workspace: a new SQLite file, or a new PostgreSQL database with the switch on."""
    if postgresql_server is None:
        path = create_database_file(tmp_path / "auth.sqlite3")
        monkeypatch.setattr(database, "_database_path", path)
        yield path
        return
    monkeypatch.setattr(PostgreSQLCredentialStore, "load", lambda _store, _credential_id: TRUSTED_PASSWORD)
    # As on the server, deletes first save a pg_dump snapshot into the backup folder.
    backups = tmp_path / "postgresql-backups"
    backups.mkdir()
    monkeypatch.setenv("OPEN_ERP_POSTGRES_BACKUP_DIR", str(backups))
    monkeypatch.setenv("OPEN_ERP_PG_DUMP", str(postgresql_server.pg_dump))
    with postgresql_server() as target:
        monkeypatch.setattr(database, "_database_path", target)
        yield target


@pytest.fixture
def auth_api_url(auth_database):
    with serving(create_app(None)) as url:
        yield url
