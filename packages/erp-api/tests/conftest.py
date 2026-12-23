"""Fixtures shared by the erp-api tests: a temporary workspace database and a server running on it."""

import pytest

from erp_api.app import create_app
from qms_common import database
from qms_common.database import create_database_file

from erp_api_testkit import serving


@pytest.fixture
def auth_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "auth.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def auth_api_url(auth_database):
    with serving(create_app(None)) as url:
        yield url
