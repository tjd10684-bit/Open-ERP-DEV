"""Guards for the suite-wide test infrastructure in the repository-root conftest.py."""

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from qms_common import database

REPO_ROOT = Path(__file__).resolve().parents[1]
DURABLE_ENV = "OPEN_ERP_TEST_DURABLE_SQLITE"
SQLITE_DEFAULTS = (2, "delete")  # synchronous=FULL, rollback journal deleted after commit
FAST = (0, "memory")


def _modes(connection):
    return (connection.execute("PRAGMA synchronous").fetchone()[0],
            connection.execute("PRAGMA journal_mode").fetchone()[0])


def _modes_of(*args, **kwargs):
    connection = sqlite3.connect(*args, **kwargs)
    try:
        return _modes(connection)
    finally:
        connection.close()


def _expected_tmp_modes():
    return SQLITE_DEFAULTS if os.environ.get(DURABLE_ENV) == "1" else FAST


@pytest.fixture
def outside_basetemp(tmp_path_factory):
    folder = tmp_path_factory.getbasetemp().parent / f"conftest-external-{uuid.uuid4().hex}"
    folder.mkdir()
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def test_tmp_database_mode_matches_opt_out_setting(tmp_path):
    assert _modes_of(tmp_path / "scratch.sqlite3") == _expected_tmp_modes()
    path = database.create_database_file(tmp_path / "suite.sqlite3")
    with database.open_connection(path) as connection:
        assert _modes(connection) == _expected_tmp_modes()


def test_explicit_memory_database_is_fast():
    expected = SQLITE_DEFAULTS[0] if os.environ.get(DURABLE_ENV) == "1" else 0
    assert _modes_of(":memory:") == (expected, "memory")


def test_database_outside_basetemp_keeps_sqlite_defaults(outside_basetemp, tmp_path, monkeypatch):
    external = database.create_database_file(outside_basetemp / "external.sqlite3")
    assert _modes_of(external) == SQLITE_DEFAULTS
    assert _modes_of(str(tmp_path / ".." / ".." / outside_basetemp.name / "external.sqlite3")) == SQLITE_DEFAULTS
    monkeypatch.setattr(database, "_database_path", external)
    with database.open_connection() as connection:
        assert _modes(connection) == SQLITE_DEFAULTS


def test_uri_and_read_only_opens_keep_defaults_and_original_errors(tmp_path):
    path = database.create_database_file(tmp_path / "ro.sqlite3")
    uri = path.as_uri()
    assert _modes_of(uri + "?mode=ro", uri=True) == SQLITE_DEFAULTS
    with sqlite3.connect(uri + "?mode=ro", uri=True) as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE nope (id INTEGER)")
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        sqlite3.connect((tmp_path / "missing.sqlite3").as_uri() + "?mode=ro", uri=True)

    os.chmod(path, stat.S_IREAD)
    try:
        assert _modes_of(path) == SQLITE_DEFAULTS
        with sqlite3.connect(path) as connection:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                connection.execute("CREATE TABLE nope (id INTEGER)")
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


def test_invalid_files_and_directories_fail_like_plain_sqlite(tmp_path):
    bogus = tmp_path / "not-a-database.sqlite3"
    bogus.write_bytes(b"definitely not sqlite " * 20)
    connection = sqlite3.connect(bogus)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
            connection.execute("SELECT * FROM sqlite_master").fetchall()
    finally:
        connection.close()
    with pytest.raises(database.DatabaseError, match="file is not a database"):
        with database.open_connection(bogus) as connection:
            connection.execute("SELECT * FROM sqlite_master").fetchall()
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        sqlite3.connect(tmp_path)


def test_rollback_and_failed_transactions_are_preserved(tmp_path):
    path = database.create_database_file(tmp_path / "rollback.sqlite3")
    with database.open_connection(path) as connection:
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
    connection = sqlite3.connect(path)
    try:
        connection.execute("INSERT INTO item (name) VALUES ('rolled back')")
        connection.rollback()
    finally:
        connection.close()
    with pytest.raises(database.DatabaseError):
        with database.open_connection(path) as connection:
            connection.execute("INSERT INTO item (name) VALUES ('also rolled back')")
            connection.execute("INSERT INTO item (name) VALUES (NULL)")
    with database.open_connection(path) as connection:
        connection.execute("INSERT INTO item (name) VALUES ('kept')")
    with database.open_connection(path) as connection:
        assert [row["name"] for row in connection.execute("SELECT name FROM item")] == ["kept"]
        assert _modes(connection) == _expected_tmp_modes()


def test_connection_opened_inside_transaction_is_left_alone(tmp_path):
    connection = sqlite3.connect(tmp_path / "manual.sqlite3", autocommit=False)
    try:
        assert connection.in_transaction
        assert _modes(connection) == SQLITE_DEFAULTS
    finally:
        connection.close()


def test_measurement_modules_never_use_the_modules_installed_on_this_computer(tmp_path_factory):
    from qms_common.measurement_modules.paths import modules_home

    assert modules_home().resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve())


def test_durable_opt_out_restores_defaults_for_tmp_databases(tmp_path):
    env = {**os.environ, DURABLE_ENV: "1"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'child'}",
         f"{Path(__file__).resolve()}::test_tmp_database_mode_matches_opt_out_setting",
         f"{Path(__file__).resolve()}::test_explicit_memory_database_is_fast"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout


def test_dialog_guard_reports_unexpected_dialogs(tmp_path):
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "from tkinter import messagebox\n"
        "def test_unexpected():\n"
        "    messagebox.showerror('Probe', 'boom')\n",
        encoding="utf-8",
    )
    shutil.copy(REPO_ROOT / "conftest.py", tmp_path / "conftest.py")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'child'}",
         "--rootdir", str(tmp_path), str(probe)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Unexpected modal dialog(s)" in result.stdout
    assert "1 passed, 1 error" in result.stdout
